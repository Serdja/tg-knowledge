"""Настоящие обновления Telegram проходят через приложение, подменены только сеть и Claude."""

import asyncio
import json
import time

import pytest
from telegram import Update
from telegram.ext import ApplicationBuilder
from telegram.request import BaseRequest

from bot import Assistant, register
from brain import Decision
from store import Store

OWNER, CLIENT, STRANGER = 100, 200, 999


def user(uid, bot=False):
    return {"id": uid, "is_bot": bot, "first_name": f"U{uid}", "username": f"u{uid}"}


def connection(owner=OWNER, enabled=True, can_reply=True):
    return {
        "id": "c1", "user": user(owner), "user_chat_id": owner, "date": 1,
        "is_enabled": enabled, "rights": {"can_reply": can_reply},
    }


class Network(BaseRequest):
    def __init__(self):
        self.sent = []
        self.next_id = None
        self.remote_connection = connection()

    @property
    def read_timeout(self):
        return 1

    async def initialize(self): ...
    async def shutdown(self): ...

    async def do_request(self, url, method, request_data=None, **_):
        params = request_data.parameters if request_data else {}
        if url.endswith("getMe"):
            result = user(1, bot=True)
        elif url.endswith("getBusinessConnection"):
            result = self.remote_connection
        elif url.endswith("sendMessage"):
            self.sent.append(params)
            result = {
                "message_id": self.next_id(), "date": int(time.time()),
                "chat": {"id": params["chat_id"], "type": "private"}, "text": params["text"],
            }
        else:
            raise AssertionError(url)
        return 200, json.dumps({"ok": True, "result": result}).encode()


class FakeBrain:
    def __init__(self):
        self.decision = Decision("reply", "Привет!")
        self.calls = []
        self.during = None

    async def decide(self, name, history, sensitive):
        self.calls.append(([(m["author"], m["text"]) for m in history], sensitive))
        if self.during:
            await self.during()
        if isinstance(self.decision, Exception):
            raise self.decision
        return self.decision


class World:
    def __init__(self, path):
        self.net, self.brain, self.store = Network(), FakeBrain(), Store(path)
        self.app = ApplicationBuilder().token("1:x").request(self.net).get_updates_request(
            Network()).build()
        self.assistant = Assistant(self.app.bot, self.store, self.brain, OWNER, delay=0)
        register(self.app, self.assistant)
        self.n = 0
        self.net.next_id = self.count

    def count(self):
        self.n += 1
        return self.n

    async def push(self, **payload):
        self.n += 1
        await self.app.process_update(
            Update.de_json({"update_id": self.n, **payload}, self.app.bot))

    async def message(self, text="Привет", sender=CLIENT, chat=CLIENT, mid=None, ts=None, **extra):
        self.n += 1
        body = {
            "message_id": mid or self.n, "date": ts or int(time.time()), "text": text,
            "business_connection_id": "c1", "from": user(sender),
            "chat": {"id": chat, "type": "private", "first_name": "Клиент"}, **extra,
        }
        await self.push(business_message={k: v for k, v in body.items() if v is not None})

    async def command(self, text, sender=OWNER):
        await self.push(message={
            "message_id": 1, "date": 1, "text": text, "from": user(sender),
            "chat": {"id": sender, "type": "private"},
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}],
        })

    async def settle(self):
        while self.assistant.tasks:
            await asyncio.gather(*self.assistant.tasks)
            await asyncio.sleep(0)  # иначе завершённые задачи не успеют убраться из набора

    @property
    def replies(self):
        return [m["text"] for m in self.net.sent if m.get("business_connection_id") == "c1"]

    @property
    def notes(self):
        return [m["text"] for m in self.net.sent if "business_connection_id" not in m]


@pytest.fixture
def run(tmp_path):
    def runner(scenario):
        async def go():
            world = World(tmp_path / "t.db")
            await world.app.initialize()
            await scenario(world)
            await world.settle()
        asyncio.run(go())
    return runner


def test_replies_from_owner_account_with_context(run):
    async def scenario(w):
        await w.push(business_connection=connection())
        await w.message("Привет")
        await w.settle()
        await w.message("Как дела?")
        await w.settle()
        assert w.replies == ["Привет!", "Привет!"]
        assert w.net.sent[-1]["chat_id"] == CLIENT
        assert w.brain.calls[1][0] == [
            ("them", "Привет"), ("bot", "Привет!"), ("them", "Как дела?")]
    run(scenario)


def test_several_messages_get_one_reply(run):
    async def scenario(w):
        await w.message("Привет")
        await w.message("Есть вопрос")
        await w.settle()
        assert len(w.replies) == 1
    run(scenario)


def test_repeated_delivery_is_answered_once(run):
    async def scenario(w):
        await w.message(mid=7)
        await w.settle()
        await w.message(mid=7)
        await w.settle()
        assert len(w.replies) == 1
    run(scenario)


def test_chats_do_not_mix(run):
    async def scenario(w):
        await w.message("секрет", sender=201, chat=201)
        await w.settle()
        await w.message("что пишет другой?")
        await w.settle()
        assert w.brain.calls[1][0] == [("them", "что пишет другой?")]
    run(scenario)


def test_stop_and_go(run):
    async def scenario(w):
        await w.command("/stop")
        await w.message()
        await w.settle()
        assert w.replies == []
        await w.command("/go")
        await w.settle()
        assert w.replies == []
        await w.message("ещё")
        await w.settle()
        assert len(w.replies) == 1
    run(scenario)


def test_stop_cancels_reply_being_prepared_even_after_go(run):
    async def scenario(w):
        async def stop_go():
            await w.command("/stop")
            await w.command("/go")
        w.brain.during = stop_go
        await w.message()
        await w.settle()
        assert w.replies == []
    run(scenario)


def test_owner_answering_first_cancels_bot(run):
    async def scenario(w):
        async def owner_writes():
            await w.message("Я сам", sender=OWNER)
        w.brain.during = owner_writes
        await w.message()
        await w.settle()
        assert w.replies == []
        assert w.store.pending() == []
    run(scenario)


def test_handoff_goes_to_owner_only(run):
    async def scenario(w):
        w.brain.decision = Decision("handoff", "Черновик", "вопрос о цене")
        await w.message("Сколько стоит?")
        await w.settle()
        assert w.replies == []
        assert "вопрос о цене" in w.notes[0] and "Черновик" in w.notes[0]
        assert w.net.sent[0]["chat_id"] == OWNER
    run(scenario)


def test_money_switch(run):
    async def scenario(w):
        await w.message()
        await w.settle()
        await w.command("/money off")
        await w.message()
        await w.settle()
        assert [c[1] for c in w.brain.calls] == [True, False]
    run(scenario)


def test_strangers_cannot_use_bot(run):
    async def scenario(w):
        w.net.remote_connection = connection(owner=STRANGER)
        await w.push(business_connection=connection(owner=STRANGER))
        await w.message()
        await w.command("/stop", sender=STRANGER)
        await w.settle()
        assert w.net.sent == [] and w.brain.calls == [] and not w.assistant.stopped
    run(scenario)


def test_login_codes_and_bots_are_never_read(run):
    async def scenario(w):
        await w.message("Login code: 12345", sender=777000, chat=777000)
        await w.push(business_message={
            "message_id": 9, "date": 1, "text": "hi", "business_connection_id": "c1",
            "from": user(300, bot=True), "chat": {"id": 300, "type": "private"}})
        await w.settle()
        assert w.brain.calls == []
        assert w.store.history(777000, 10) == [] and w.store.history(300, 10) == []
    run(scenario)


def test_no_reply_after_24_hours(run):
    async def scenario(w):
        await w.message(ts=int(time.time()) - 86401)
        await w.settle()
        assert w.replies == [] and w.brain.calls == []
    run(scenario)


def test_disconnected_bot_is_silent(run):
    async def scenario(w):
        await w.push(business_connection=connection())
        await w.push(business_connection=connection(enabled=False))
        await w.message()
        await w.settle()
        assert w.replies == []
    run(scenario)


def test_missing_reply_right_is_reported(run):
    async def scenario(w):
        await w.push(business_connection=connection(can_reply=False))
        assert "нет права отвечать" in w.notes[0]
    run(scenario)


def test_hourly_limit(run):
    async def scenario(w):
        for _ in range(20):
            w.store.log(CLIENT, "ответ")
        await w.message()
        await w.settle()
        assert w.replies == [] and "слишком много" in w.notes[0]
    run(scenario)


def test_failure_is_reported_without_reply(run):
    async def scenario(w):
        w.brain.decision = RuntimeError("текст переписки")
        await w.message()
        await w.settle()
        assert w.replies == [] and "RuntimeError" in w.notes[0]
        assert "текст переписки" not in w.notes[0]
    run(scenario)


def test_unanswered_chat_is_resumed_after_restart(run):
    async def scenario(w):
        w.store.save_chat(CLIENT, "Клиент", "c1")
        w.store.add_message(CLIENT, 1, int(time.time()), "them", "Привет")
        w.store.set_pending(CLIENT, True)
        w.assistant.resume()
        await w.settle()
        assert len(w.replies) == 1 and w.store.pending() == []
    run(scenario)


def test_edit_and_delete_update_history(run):
    async def scenario(w):
        await w.command("/stop")
        await w.message("старое", mid=50)
        await w.push(edited_business_message={
            "message_id": 50, "date": 1, "edit_date": 2, "text": "новое",
            "business_connection_id": "c1", "from": user(CLIENT),
            "chat": {"id": CLIENT, "type": "private"}})
        assert w.store.history(CLIENT, 5)[0]["text"] == "новое"
        await w.push(deleted_business_messages={
            "business_connection_id": "c1", "chat": {"id": CLIENT, "type": "private"},
            "message_ids": [50]})
        assert w.store.history(CLIENT, 5) == []
    run(scenario)


def test_edit_while_preparing_answers_new_text(run):
    async def scenario(w):
        async def edit():
            w.brain.during = None
            await w.push(edited_business_message={
                "message_id": 50, "date": 1, "edit_date": 2, "text": "Не приезжайте",
                "business_connection_id": "c1", "from": user(CLIENT),
                "chat": {"id": CLIENT, "type": "private"}})
        w.brain.during = edit
        await w.message("Приезжайте", mid=50)
        await w.settle()
        assert len(w.replies) == 1
        assert w.brain.calls[-1][0] == [("them", "Не приезжайте")]
    run(scenario)


def test_delete_while_preparing_cancels_reply(run):
    async def scenario(w):
        async def delete():
            await w.push(deleted_business_messages={
                "business_connection_id": "c1", "chat": {"id": CLIENT, "type": "private"},
                "message_ids": [50]})
        w.brain.during = delete
        await w.message("Ой", mid=50)
        await w.settle()
        assert w.replies == [] and w.store.pending() == []
    run(scenario)


def test_voice_without_key_is_marked(run):
    async def scenario(w):
        await w.message(text=None, voice={
            "file_id": "f", "file_unique_id": "u", "duration": 3})
        await w.settle()
        assert w.brain.calls[0][0] == [("them", "[голосовое, текст недоступен]")]
    run(scenario)


def test_log_and_status(run):
    async def scenario(w):
        await w.message()
        await w.settle()
        await w.command("/log")
        await w.command("/status")
        assert "Клиент ответ: Привет!" in w.notes[0]
        assert "включены" in w.notes[1]
    run(scenario)
