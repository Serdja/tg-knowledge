"""SQLite-хранилище: сообщения, подключение, настройки, журнал."""

import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    chat_id INTEGER, message_id INTEGER, ts INTEGER,
    author TEXT CHECK (author IN ('them', 'owner', 'bot')), text TEXT,
    PRIMARY KEY (chat_id, message_id));
CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY, name TEXT, connection_id TEXT, pending INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS connections (
    id TEXT PRIMARY KEY, owner_id INTEGER, active INTEGER);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events (ts INTEGER, chat_id INTEGER, kind TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS events_by_chat ON events (chat_id, kind, ts);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # --- настройки ---
    def get(self, key, default=""):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))

    # --- подключение к аккаунту ---
    def save_connection(self, connection_id, owner_id, active):
        self.db.execute(
            "INSERT OR REPLACE INTO connections VALUES (?, ?, ?)",
            (connection_id, owner_id, int(active)),
        )

    def connection(self, connection_id):
        return self.db.execute("SELECT * FROM connections WHERE id=?", (connection_id,)).fetchone()

    # --- чаты и сообщения ---
    def save_chat(self, chat_id, name, connection_id):
        self.db.execute(
            "INSERT INTO chats (chat_id, name, connection_id) VALUES (?, ?, ?) "
            "ON CONFLICT (chat_id) DO UPDATE SET name=excluded.name, "
            "connection_id=excluded.connection_id",
            (chat_id, name, connection_id),
        )

    def chat(self, chat_id):
        return self.db.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()

    def set_pending(self, chat_id, pending):
        self.db.execute("UPDATE chats SET pending=? WHERE chat_id=?", (int(pending), chat_id))

    def clear_pending(self):
        self.db.execute("UPDATE chats SET pending=0")

    def pending(self):
        return [r["chat_id"] for r in self.db.execute("SELECT chat_id FROM chats WHERE pending=1")]

    def add_message(self, chat_id, message_id, ts, author, text):
        """False, если такое сообщение уже есть (повторная доставка)."""
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO messages VALUES (?, ?, ?, ?, ?)",
            (chat_id, message_id, ts, author, text),
        )
        return cursor.rowcount == 1

    def edit_message(self, chat_id, message_id, text):
        self.db.execute(
            "UPDATE messages SET text=? WHERE chat_id=? AND message_id=?",
            (text, chat_id, message_id),
        )

    def delete_messages(self, chat_id, message_ids):
        self.db.executemany(
            "DELETE FROM messages WHERE chat_id=? AND message_id=?",
            [(chat_id, m) for m in message_ids],
        )

    def history(self, chat_id, limit):
        rows = self.db.execute(
            "SELECT * FROM messages WHERE chat_id=? ORDER BY ts DESC, message_id DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
        return rows[::-1]

    def last_incoming_ts(self, chat_id):
        return self.db.execute(
            "SELECT COALESCE(MAX(ts), 0) FROM messages WHERE chat_id=? AND author='them'", (chat_id,)
        ).fetchone()[0]

    # --- журнал ---
    def log(self, chat_id, kind, detail=""):
        self.db.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?)", (int(time.time()), chat_id, kind, detail)
        )

    def count(self, chat_id, kind, since):
        return self.db.execute(
            "SELECT COUNT(*) FROM events WHERE chat_id=? AND kind=? AND ts>=?", (chat_id, kind, since)
        ).fetchone()[0]

    def recent_events(self, limit):
        return self.db.execute(
            "SELECT e.*, c.name FROM events e LEFT JOIN chats c USING (chat_id) "
            "ORDER BY e.rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def purge(self, before):
        self.db.execute("DELETE FROM messages WHERE ts<?", (before,))
        self.db.execute("DELETE FROM events WHERE ts<?", (before,))
