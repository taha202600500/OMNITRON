
import sqlite3
from contextlib import contextmanager
import os
import time
import threading
from pathlib import Path
from datetime import datetime, timezone

from rubika_api import RubikaClient, RubikaAPIError
from security import decrypt_token

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(
    os.environ.get("OMNITRON_DATA_DIR", str(BASE_DIR))
).expanduser()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "omnitron.db"


@contextmanager
def connect_db():
    conn = sqlite3.connect(str(DB_PATH), timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def extract_updates(data):
    if isinstance(data, list):
        return data

    if not isinstance(data, dict):
        return []

    updates = data.get("updates")
    if isinstance(updates, list):
        return updates

    for key in ("messages", "results"):
        value = data.get(key)
        if isinstance(value, list):
            return value

    nested = data.get("data")
    if isinstance(nested, dict):
        return extract_updates(nested)

    if data.get("type") or data.get("update"):
        inner = data.get("update")
        if isinstance(inner, dict):
            return [inner]
        return [data]

    return []


def extract_message(update):
    if not isinstance(update, dict):
        return None

    update_type = str(update.get("type") or "").lower()
    if update_type not in ("newmessage", "updatedmessage", ""):
        return None

    message = (
        update.get("new_message")
        or update.get("updated_message")
        or update.get("message")
        or update
    )

    if not isinstance(message, dict):
        return None

    chat = update.get("chat")
    if not isinstance(chat, dict):
        chat = {}

    chat_id = (
        update.get("chat_id")
        or message.get("chat_id")
        or chat.get("chat_id")
        or chat.get("id")
    )

    text = message.get("text")
    if text is None:
        body = message.get("body")
        if isinstance(body, dict):
            text = body.get("text")

    if not chat_id or not isinstance(text, str):
        return None

    sender = message.get("from") or message.get("sender") or {}
    if not isinstance(sender, dict):
        sender = {}

    sender_id = message.get("sender_id") or sender.get("user_id") or sender.get("id")
    sender_name = (
        sender.get("first_name")
        or sender.get("name")
        or message.get("sender_name")
        or ""
    )

    chat_type = (
        update.get("chat_type")
        or chat.get("chat_type")
        or chat.get("type")
        or message.get("chat_type")
        or ""
    )

    kind = str(chat_type).lower()
    if "group" in kind or "channel" in kind:
        scope = "group"
    elif "user" in kind or "private" in kind:
        scope = "private"
    else:
        scope = "unknown"

    return {
        "chat_id": str(chat_id),
        "text": text,
        "sender_id": str(sender_id) if sender_id else "",
        "sender_name": str(sender_name),
        "chat_title": str(chat.get("title") or ""),
        "scope": scope,
        "update_id": (
            message.get("message_id")
            or update.get("update_id")
            or update.get("updateId")
            or update.get("id")
        ),
        "sender_type": str(message.get("sender_type") or ""),
    }


def find_reply(conn, bot_id, text, scope):
    rows = conn.execute("""
        SELECT question, answer, scope, match_type, action_type
        FROM quick_replies
        WHERE bot_id=? AND enabled=1
        ORDER BY id ASC
    """, (bot_id,)).fetchall()

    normalized = text.strip().casefold()

    for row in rows:
        wanted_scope = str(row["scope"] or "all").lower()

        if wanted_scope not in ("all", "both", scope):
            continue

        question = str(row["question"] or "").strip()
        if not question:
            continue

        match_type = str(row["match_type"] or "exact").lower()

        if match_type in ("contains", "include"):
            matched = question.casefold() in normalized
        else:
            matched = question.casefold() == normalized

        if matched:
            return row["answer"], row["action_type"]

    return None, None


def save_event(conn, bot_id, message):
    conn.execute("""
        INSERT INTO bot_events (
            bot_id, chat_id, chat_title, event_type,
            message_text, sender_id, sender_name, created_at
        )
        VALUES (?, ?, ?, 'message', ?, ?, ?, ?)
    """, (
        bot_id,
        message["chat_id"],
        message["chat_title"],
        message["text"][:4000],
        message["sender_id"],
        message["sender_name"],
        datetime.now(timezone.utc).isoformat()
    ))


def save_offset(conn, bot_id, offset):
    if offset is None:
        return

    conn.execute("""
        INSERT INTO bot_runtime (bot_id, offset_id, last_poll_at, last_error)
        VALUES (?, ?, CURRENT_TIMESTAMP, NULL)
        ON CONFLICT(bot_id) DO UPDATE SET
            offset_id=excluded.offset_id,
            last_poll_at=CURRENT_TIMESTAMP,
            last_error=NULL
    """, (bot_id, str(offset)))


def record_error(bot_id, error):
    with connect_db() as conn:
        conn.execute("""
            INSERT INTO bot_runtime (bot_id, last_error, last_poll_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(bot_id) DO UPDATE SET
                last_error=excluded.last_error,
                last_poll_at=CURRENT_TIMESTAMP
        """, (bot_id, str(error)[:500]))


class MessageEngine:
    def __init__(self, client_factory=None):
        self.client_factory = client_factory or RubikaClient

    def process_batch(self, bot_id, client, updates):
        processed = 0
        chat_types = {}

        with connect_db() as conn:
            settings = conn.execute("""
                SELECT welcome_enabled, welcome_text,
                       quick_enabled, group_enabled, private_enabled
                FROM bot_settings
                WHERE bot_id=?
            """, (bot_id,)).fetchone()

        welcome_enabled = settings["welcome_enabled"] if settings else 0
        welcome_text = settings["welcome_text"] if settings else ""
        quick_enabled = settings["quick_enabled"] if settings else 1
        group_enabled = settings["group_enabled"] if settings else 1
        private_enabled = settings["private_enabled"] if settings else 1

        for update in extract_updates(updates):
            if not isinstance(update, dict):
                continue

            update_type = str(update.get("type") or "").lower()
            chat_id = update.get("chat_id")

            if update_type == "startedbot":
                if chat_id and welcome_enabled and str(welcome_text).strip():
                    client.send_message(str(chat_id), str(welcome_text))
                    processed += 1
                continue

            message = extract_message(update)
            if not message:
                continue

            if str(message.get("sender_type") or "").lower() == "bot":
                continue

            chat_id = message["chat_id"]
            scope = message["scope"]

            if scope == "unknown":
                if chat_id not in chat_types:
                    try:
                        info = client.get_chat(chat_id)
                        if not isinstance(info, dict):
                            info = {}
                        chat = info.get("chat")
                        if not isinstance(chat, dict):
                            chat = {}

                        chat_type = str(
                            chat.get("chat_type")
                            or chat.get("type")
                            or info.get("chat_type")
                            or info.get("type")
                            or ""
                        ).lower()

                        if "group" in chat_type or "channel" in chat_type:
                            chat_types[chat_id] = "group"
                        elif "user" in chat_type or "private" in chat_type:
                            chat_types[chat_id] = "private"
                        else:
                            chat_types[chat_id] = "unknown"
                    except Exception:
                        chat_types[chat_id] = "unknown"

                scope = chat_types[chat_id]
                message["scope"] = scope

            # Database work is completed before any message is sent.
            with connect_db() as conn:
                save_event(conn, bot_id, message)

            processed += 1

            if scope == "private" and welcome_enabled:
                if message["text"].strip().lower() in ("/start", "start"):
                    if str(welcome_text).strip():
                        client.send_message(chat_id, str(welcome_text))
                    continue

            if scope not in ("group", "private"):
                continue

            scope_enabled = group_enabled if scope == "group" else private_enabled

            if quick_enabled and scope_enabled:
                with connect_db() as conn:
                    answer, action = find_reply(
                        conn, bot_id, message["text"], scope
                    )

                action = str(action or "").lower()
                if answer and action in ("", "reply", "text"):
                    client.send_message(chat_id, str(answer))

        return processed

    def run_once(self, bot_id=None):
        with connect_db() as conn:
            if bot_id is None:
                bots = conn.execute("""
                    SELECT id, token_encrypted
                    FROM bots
                    WHERE enabled=1
                    ORDER BY id
                """).fetchall()
            else:
                bots = conn.execute("""
                    SELECT id, token_encrypted
                    FROM bots
                    WHERE id=? AND enabled=1
                """, (bot_id,)).fetchall()

        total = 0

        for bot in bots:
            current_bot_id = bot["id"]
            try:
                token = decrypt_token(bot["token_encrypted"])
                client = self.client_factory(token)

                with connect_db() as conn:
                    row = conn.execute(
                        "SELECT offset_id FROM bot_runtime WHERE bot_id=?",
                        (current_bot_id,)
                    ).fetchone()
                    offset = row["offset_id"] if row else None

                response = client.get_updates(offset_id=offset)

                if isinstance(response, dict):
                    next_offset = response.get("next_offset_id")
                else:
                    next_offset = None

                total += self.process_batch(current_bot_id, client, response)

                if next_offset:
                    with connect_db() as conn:
                        save_offset(conn, current_bot_id, next_offset)

            except Exception as exc:
                record_error(
                    current_bot_id,
                    type(exc).__name__ + ": " + str(exc)
                )

        return total

    def run_forever(self, interval=3, stop_event=None):
        while stop_event is None or not stop_event.is_set():
            self.run_once()
            delay = max(1, interval)
            if stop_event is None:
                time.sleep(delay)
            else:
                stop_event.wait(delay)


_engine_thread = None
_engine_stop = None
_engine_lock = threading.Lock()


def start_engine():
    global _engine_thread, _engine_stop

    with _engine_lock:
        if _engine_thread is not None and _engine_thread.is_alive():
            return _engine_thread

        _engine_stop = threading.Event()
        worker = MessageEngine()

        _engine_thread = threading.Thread(
            target=worker.run_forever,
            kwargs={"stop_event": _engine_stop},
            daemon=True,
            name="OMNITRON-MessageEngine"
        )
        _engine_thread.start()
        return _engine_thread


def stop_engine(timeout=5):
    global _engine_thread, _engine_stop

    with _engine_lock:
        if _engine_stop is not None:
            _engine_stop.set()

        thread = _engine_thread

    if thread is not None:
        thread.join(timeout)

    with _engine_lock:
        if thread is not None and not thread.is_alive():
            _engine_thread = None
            _engine_stop = None
            return True

    return thread is None or not thread.is_alive()


def self_test():
    import tempfile
    from unittest.mock import patch

    class FakeClient:
        sent = []

        def __init__(self, token):
            self.token = token

        def send_message(self, chat_id, text):
            self.sent.append((chat_id, text))
            return {"status": "OK"}

    with tempfile.TemporaryDirectory() as temp:
        test_db = Path(temp) / "test.db"

        conn = sqlite3.connect(str(test_db))
        conn.executescript("""
            CREATE TABLE bot_events (
                id INTEGER PRIMARY KEY,
                bot_id INTEGER, chat_id TEXT, chat_title TEXT,
                event_type TEXT, message_text TEXT, sender_id TEXT,
                sender_name TEXT, created_at TEXT
            );

            CREATE TABLE quick_replies (
                id INTEGER PRIMARY KEY,
                bot_id INTEGER, question TEXT, answer TEXT,
                scope TEXT, match_type TEXT, action_type TEXT,
                enabled INTEGER, created_at TEXT
            );

            CREATE TABLE bot_settings (
                bot_id INTEGER PRIMARY KEY,
                quick_enabled INTEGER,
                group_enabled INTEGER DEFAULT 1,
                private_enabled INTEGER DEFAULT 1,
                welcome_enabled INTEGER DEFAULT 0,
                welcome_text TEXT DEFAULT ''
            );

            CREATE TABLE bot_runtime (
                bot_id INTEGER PRIMARY KEY,
                offset_id TEXT,
                last_poll_at TEXT,
                last_error TEXT
            );

            INSERT INTO quick_replies
            (bot_id, question, answer, scope, match_type, action_type, enabled)
            VALUES (1, 'سلام', 'سلام! ربات فعاله.', 'all', 'exact', 'reply', 1);

            INSERT INTO bot_settings
            (bot_id, quick_enabled, welcome_enabled, welcome_text)
            VALUES (1, 1, 0, '');

            INSERT INTO bot_runtime
            (bot_id, offset_id)
            VALUES (1, NULL);
        """)
        conn.commit()
        conn.close()

        global DB_PATH
        old_path = DB_PATH
        DB_PATH = test_db

        try:
            client = FakeClient("test-token")
            engine = MessageEngine(lambda token: client)

            sample = [{
                "update_id": "test-101",
                "message": {
                    "chat_id": "chat-test",
                    "text": "سلام",
                    "chat_type": "private",
                    "from": {"user_id": "user-test", "name": "Tester"}
                }
            }]

            count = engine.process_batch(1, client, sample)

            # Offset is persisted by run_once, not process_batch.
            with connect_db() as conn:
                save_offset(conn, 1, "test-101")

            with connect_db() as conn:
                events = conn.execute(
                    "SELECT COUNT(*) FROM bot_events"
                ).fetchone()[0]
                offset = conn.execute(
                    "SELECT offset_id FROM bot_runtime WHERE bot_id=1"
                ).fetchone()[0]

            assert count == 1, "message processing failed"
            assert events == 1, "event was not saved"
            assert offset == "test-101", "offset was not saved"
            assert client.sent == [
                ("chat-test", "سلام! ربات فعاله.")
            ], "quick reply failed"

            print("TEST 1: message extraction OK")
            print("TEST 2: event storage OK")
            print("TEST 3: offset storage OK")
            print("TEST 4: quick reply OK")
            print("ALL ENGINE TESTS PASSED")

        finally:
            DB_PATH = old_path


if __name__ == "__main__":
    self_test()
