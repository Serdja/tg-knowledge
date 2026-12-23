"""Бот-ассистент: отвечает в личных чатах от аккаунта владельца (Telegram, «Автоматизация чатов»)."""

import asyncio
import logging
import os
import time
from pathlib import Path

import httpx
from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    BusinessConnectionHandler,
    BusinessMessagesDeletedHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from brain import Brain
from store import Store

log = logging.getLogger("assistant")

DAY = 86400
TELEGRAM_SERVICE_ID = 777000  # служебный чат Telegram, туда приходят коды входа
HISTORY = 40
MAX_REPLIES_PER_HOUR = 20

HELP = (
    "/stop: остановить все ответы\n"
    "/go: включить снова\n"
    "/status: что сейчас включено\n"
    "/log: последние действия\n"
    "/money on|off: передавать ли вам вопросы о деньгах, сроках и обещаниях"
)


class Assistant:
    def __init__(self, bot, store, brain, owner_id, delay=8, keep_days=90, speech_key=""):
        self.bot, self.store, self.brain = bot, store, brain
        self.owner_id = owner_id
        self.delay, self.keep_days, self.speech_key = delay, keep_days, speech_key
        self.version = {}  # chat_id -> номер последнего сообщения, чтобы не отвечать на устаревшее
        self.tasks = set()

    # --- подключение ---
    def is_mine(self, connection):
        return connection.user.id == self.owner_id

    async def on_connection(self, update, _context):
        connection = update.business_connection
        if not self.is_mine(connection):
            log.warning("Чужое подключение проигнорировано")
            return
        self.store.save_connection(connection.id, connection.user.id, connection.is_enabled)
        if not connection.is_enabled:
            await self.tell_owner("Бот отключён от аккаунта.")
        elif not (connection.rights and connection.rights.can_reply):
            await self.tell_owner("Подключено, но нет права отвечать. Включите его в настройках бота.")
        else:
            await self.tell_owner("Подключено, отвечаю в выбранных чатах.\n\n" + HELP)

    async def connection_ok(self, connection_id):
        known = self.store.connection(connection_id)
        if known is None:
            connection = await self.bot.get_business_connection(connection_id)
            if not self.is_mine(connection):
                return False
            self.store.save_connection(connection_id, connection.user.id, connection.is_enabled)
            return connection.is_enabled
        return bool(known["active"]) and known["owner_id"] == self.owner_id

    # --- входящие ---
    async def on_message(self, update, _context):
        message = update.business_message
        chat_id = message.chat.id
        if chat_id in (TELEGRAM_SERVICE_ID, self.owner_id) or message.sender_business_bot:
            return
        if message.from_user is None or message.from_user.is_bot:
            return
        if not await self.connection_ok(message.business_connection_id):
            return

        self.purge_daily()
        by_owner = message.from_user.id == self.owner_id
        text = await self.message_text(message, transcribe=not by_owner)
        name = message.chat.full_name or message.chat.username or str(chat_id)
        self.store.save_chat(chat_id, name, message.business_connection_id)
        author = "owner" if by_owner else "them"
        if not self.store.add_message(
            chat_id, message.message_id, int(message.date.timestamp()), author, text
        ):
            return

        self.version[chat_id] = self.version.get(chat_id, 0) + 1
        if by_owner or message.is_from_offline:
            # владелец ответил сам или это автоматическое сообщение
            self.store.set_pending(chat_id, False)
        elif not self.stopped:
            self.store.set_pending(chat_id, True)
            self.schedule(chat_id)

    async def on_edit(self, update, _context):
        message = update.edited_business_message
        if not await self.connection_ok(message.business_connection_id):
            return
        if message.text or message.caption:
            self.store.edit_message(
                message.chat.id, message.message_id, message.text or message.caption
            )
            self.restart_answer(message.chat.id)

    async def on_delete(self, update, _context):
        deleted = update.deleted_business_messages
        if not await self.connection_ok(deleted.business_connection_id):
            return
        self.store.delete_messages(deleted.chat.id, deleted.message_ids)
        self.restart_answer(deleted.chat.id)

    def restart_answer(self, chat_id):
        """Переписка изменилась, пока готовился ответ: отвечаем на новый вариант."""
        if chat_id not in self.store.pending():
            return
        self.version[chat_id] = self.version.get(chat_id, 0) + 1
        last = self.store.history(chat_id, 1)
        if last and last[0]["author"] == "them":
            self.schedule(chat_id)
        else:
            self.store.set_pending(chat_id, False)

    async def message_text(self, message, transcribe):
        if message.text:
            return message.text
        caption = f" {message.caption}" if message.caption else ""
        voice = message.voice or message.audio
        if voice and transcribe and self.speech_key:
            try:
                return "[голосовое] " + await self.transcribe(voice)
            except Exception as error:
                log.error("Голосовое не расшифровано: %s", type(error).__name__)
        if voice:
            return "[голосовое, текст недоступен]" + caption
        if message.document:
            return f"[файл {message.document.file_name or ''}, содержимое недоступно]" + caption
        if message.sticker:
            return f"[стикер {message.sticker.emoji or ''}]"
        return "[фото, видео или другое вложение, содержимое недоступно]" + caption

    async def transcribe(self, voice):
        file = await self.bot.get_file(voice.file_id)
        audio = bytes(await file.download_as_bytearray())
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                "https://api.elevenlabs.io/v1/speech-to-text",
                headers={"xi-api-key": self.speech_key},
                data={"model_id": "scribe_v2"},
                files={"file": ("voice.ogg", audio)},
            )
        response.raise_for_status()
        return response.json()["text"]

    # --- ответ ---
    @property
    def stopped(self):
        return self.store.get("stopped") == "1"

    @property
    def sensitive(self):
        return self.store.get("sensitive", "1") == "1"

    def schedule(self, chat_id):
        task = asyncio.create_task(self.answer(chat_id, self.version.setdefault(chat_id, 0)))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def outdated(self, chat_id, version):
        return self.stopped or self.version.get(chat_id) != version

    async def answer(self, chat_id, version):
        await asyncio.sleep(self.delay)  # собеседник часто пишет несколькими сообщениями
        if self.outdated(chat_id, version):
            return
        chat = self.store.chat(chat_id)
        try:
            now = time.time()
            if now - self.store.last_incoming_ts(chat_id) >= DAY:
                self.store.log(chat_id, "просрочено", "прошло больше 24 часов")
            elif self.store.count(chat_id, "ответ", now - 3600) >= MAX_REPLIES_PER_HOUR:
                await self.hand_off(chat, "", "слишком много ответов за час")
            else:
                decision = await self.brain.decide(
                    chat["name"], self.store.history(chat_id, HISTORY), self.sensitive
                )
                if self.outdated(chat_id, version):
                    return
                if decision.action == "reply":
                    await self.send(chat, decision.text)
                elif decision.action == "handoff":
                    await self.hand_off(chat, decision.text, decision.reason)
                else:
                    self.store.log(chat_id, "без ответа", decision.reason)
        except Exception as error:
            # Текст ошибки может содержать переписку, поэтому пишем только тип
            log.error("Ошибка в чате: %s", type(error).__name__)
            self.store.log(chat_id, "ошибка", type(error).__name__)
            await self.tell_owner(f"{chat['name']}: не смог ответить ({type(error).__name__}).")
        if self.version.get(chat_id) == version:
            self.store.set_pending(chat_id, False)

    async def send(self, chat, text):
        if not await self.connection_ok(chat["connection_id"]):
            return
        sent = await self.bot.send_message(
            chat["chat_id"], text, business_connection_id=chat["connection_id"]
        )
        self.store.add_message(
            chat["chat_id"], sent.message_id, int(sent.date.timestamp()), "bot", text
        )
        self.store.log(chat["chat_id"], "ответ", text)

    async def hand_off(self, chat, draft, reason):
        self.store.log(chat["chat_id"], "передано вам", reason)
        text = f"{chat['name']} ждёт вашего ответа: {reason}"
        if draft:
            text += f"\n\nЧерновик:\n{draft}"
        await self.tell_owner(text[:4000])

    async def tell_owner(self, text):
        try:
            await self.bot.send_message(self.owner_id, text)
        except Exception as error:
            log.error("Не смог написать владельцу: %s", type(error).__name__)

    def purge_daily(self):
        now = int(time.time())
        if now - int(self.store.get("purged", "0")) > DAY:
            self.store.purge(now - self.keep_days * DAY)
            self.store.set("purged", str(now))

    def resume(self):
        """После перезапуска отвечаем тем, кому не успели."""
        for chat_id in self.store.pending():
            self.schedule(chat_id)

    # --- команды владельца ---
    async def cmd_help(self, update, _context):
        await update.message.reply_text(HELP)

    async def cmd_stop(self, update, _context):
        self.store.set("stopped", "1")
        self.store.clear_pending()
        for chat_id in self.version:  # ответы, которые уже готовятся, тоже отменяем
            self.version[chat_id] += 1
        self.store.log(None, "стоп")
        await update.message.reply_text("Остановлен. Никому не отвечаю. Включить: /go")

    async def cmd_go(self, update, _context):
        self.store.set("stopped", "0")
        self.store.log(None, "пуск")
        await update.message.reply_text("Работаю. Отвечаю на новые сообщения.")

    async def cmd_status(self, update, _context):
        await update.message.reply_text(
            f"Ответы: {'остановлены' if self.stopped else 'включены'}\n"
            f"Деньги, сроки, обещания: {'передаю вам' if self.sensitive else 'отвечаю сам'}\n"
            f"Голосовые: {'расшифровываю' if self.speech_key else 'не расшифровываю'}"
        )

    async def cmd_log(self, update, _context):
        lines = [
            f"{time.strftime('%d.%m %H:%M', time.localtime(e['ts']))} "
            f"{e['name'] or ''} {e['kind']}: {(e['detail'] or '')[:150]}"
            for e in self.store.recent_events(15)
        ]
        await update.message.reply_text("\n".join(lines) or "Журнал пуст.")

    async def cmd_money(self, update, context):
        choice = context.args[0].lower() if context.args else ""
        if choice not in ("on", "off"):
            await update.message.reply_text("/money on: передавать вам. /money off: отвечать самому.")
            return
        self.store.set("sensitive", "1" if choice == "on" else "0")
        await self.cmd_status(update, context)


def register(app: Application, assistant: Assistant):
    app.add_handler(BusinessConnectionHandler(assistant.on_connection))
    app.add_handler(BusinessMessagesDeletedHandler(assistant.on_delete))
    app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, assistant.on_message))
    app.add_handler(MessageHandler(filters.UpdateType.EDITED_BUSINESS_MESSAGE, assistant.on_edit))
    owner = filters.User(assistant.owner_id) & filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
    for name in ("stop", "go", "status", "log", "money"):
        app.add_handler(CommandHandler(name, getattr(assistant, f"cmd_{name}"), filters=owner))
    app.add_handler(CommandHandler(["start", "help"], assistant.cmd_help, filters=owner))


async def show_id(update, _context):
    await update.message.reply_text(f"Ваш ID: {update.effective_user.id}. Впишите его в OWNER_ID.")


def main():
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # иначе в лог попадёт токен из адреса

    token = os.environ["TELEGRAM_BOT_TOKEN"]
    owner_id = int(os.environ.get("OWNER_ID") or 0)
    if not owner_id:
        app = ApplicationBuilder().token(token).build()
        app.add_handler(CommandHandler("start", show_id, filters=filters.UpdateType.MESSAGE))
        log.info("OWNER_ID не задан: бот только сообщает ID по команде /start")
        app.run_polling()
        return

    data = Path(os.environ.get("DATA_DIR", "data"))
    data.mkdir(parents=True, exist_ok=True)
    os.umask(0o077)
    profile = data / "profile.md"
    brain = Brain(
        os.environ.get("CLAUDE_MODEL") or "claude-opus-5-6",
        profile.read_text(encoding="utf-8") if profile.exists() else "",
    )
    store = Store(data / "assistant.db")

    async def on_start(app):
        app.bot_data["assistant"].resume()

    app = ApplicationBuilder().token(token).post_init(on_start).build()
    assistant = Assistant(
        app.bot, store, brain, owner_id, speech_key=os.environ.get("ELEVENLABS_API_KEY", "")
    )
    app.bot_data["assistant"] = assistant
    register(app, assistant)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
