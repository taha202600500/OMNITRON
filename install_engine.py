from pathlib import Path
from datetime import datetime
import shutil
import sqlite3
import ast
import sys
import importlib


# OMNITRON_STAGE25_SAFE_MAIN
def main():
    ROOT = Path(__file__).resolve().parent
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = ROOT / f"backup_engine_{stamp}"
    backup.mkdir()

    print("\n[1/6] BACKUP")
    for name in ("app.py", "rubika_api.py", "security.py", "omnitron.db"):
        src = ROOT / name
        if src.exists():
            shutil.copy2(src, backup / name)
            print("BACKUP:", name)

    print("\n[2/6] CHECK SECURITY")
    security = importlib.import_module("security")
    decrypt = (
        getattr(security, "decrypt_token", None)
        or getattr(security, "decrypt", None)
    )
    if not callable(decrypt):
        raise RuntimeError(
            "تابع رمزگشایی در security.py پیدا نشد؛ هیچ تغییری در دیتابیس انجام نشد."
        )

    print("TOKEN DECRYPT FUNCTION: OK")

    print("\n[3/6] FIX RUBIKA API URL")
    api_file = ROOT / "rubika_api.py"
    api_text = api_file.read_text(encoding="utf-8")

    bad = "https://botapi.rubika.ir/v3"
    bad_markdown = f"[{bad}]({bad})"

    if bad_markdown in api_text:
        api_text = api_text.replace(
            f"'{bad_markdown}'", f"'{bad}'"
        )
        api_file.write_text(api_text, encoding="utf-8")
        print("API URL FIXED")
    elif f"'{bad}'" in api_text:
        print("API URL ALREADY CORRECT")
    else:
        raise RuntimeError(
            "آدرس API با الگوی مورد انتظار مطابقت ندارد؛ فایل تغییر داده نشد."
        )

    print("\n[4/6] CREATE MESSAGE ENGINE")

    engine_code = r'''
    import sqlite3
    import time
    from pathlib import Path
    from datetime import datetime, timezone

    from rubika_api import RubikaClient, RubikaAPIError
    from security import decrypt_token

    BASE_DIR = Path(__file__).resolve().parent
    DB_PATH = BASE_DIR / "omnitron.db"


    def connect_db():
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        return conn


    def extract_updates(data):
        if isinstance(data, list):
            return data

        if not isinstance(data, dict):
            return []

        for key in ("updates", "messages", "results"):
            value = data.get(key)
            if isinstance(value, list):
                return value

        return []


    def extract_message(update):
        if not isinstance(update, dict):
            return None

        message = (
            update.get("message")
            or update.get("new_message")
            or update.get("edited_message")
            or update
        )

        if not isinstance(message, dict):
            return None

        chat = message.get("chat")
        if not isinstance(chat, dict):
            chat = {}

        chat_id = (
            message.get("chat_id")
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

        chat_type = (
            message.get("chat_type")
            or chat.get("type")
            or message.get("type")
            or ""
        )

        kind = str(chat_type).lower()
        scope = "group" if "group" in kind or "channel" in kind else "private"

        update_id = (
            update.get("update_id")
            or update.get("updateId")
            or update.get("id")
            or message.get("message_id")
            or message.get("messageId")
        )

        return {
            "chat_id": str(chat_id),
            "text": text.strip(),
            "sender_id": str(
                sender.get("user_id")
                or sender.get("id")
                or message.get("sender_id")
                or ""
            ),
            "sender_name": str(
                sender.get("first_name")
                or sender.get("name")
                or sender.get("username")
                or ""
            ),
            "chat_title": str(
                chat.get("title")
                or message.get("chat_title")
                or ""
            ),
            "scope": scope,
            "update_id": str(update_id) if update_id is not None else None,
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

            with connect_db() as conn:
                settings = conn.execute("""
                    SELECT quick_enabled
                    FROM bot_settings WHERE bot_id=?
                """, (bot_id,)).fetchone()

                quick_enabled = (
                    settings["quick_enabled"] if settings else 1
                )

                for update in extract_updates(updates):
                    message = extract_message(update)
                    if not message:
                        continue

                    save_event(conn, bot_id, message)

                    if quick_enabled:
                        answer, action = find_reply(
                            conn, bot_id,
                            message["text"], message["scope"]
                        )

                        if answer and action in (None, "", "reply"):
                            client.send_message(
                                message["chat_id"], str(answer)
                            )

                    save_offset(conn, bot_id, message["update_id"])
                    processed += 1

            return processed

        def run_once(self, bot_id=None):
            with connect_db() as conn:
                if bot_id is None:
                    bots = conn.execute("""
                        SELECT id, token_encrypted
                        FROM bots WHERE enabled=1
                        ORDER BY id
                    """).fetchall()
                else:
                    bots = conn.execute("""
                        SELECT id, token_encrypted
                        FROM bots WHERE id=? AND enabled=1
                    """, (bot_id,)).fetchall()

            total = 0

            for bot in bots:
                try:
                    token = decrypt_token(bot["token_encrypted"])
                    client = self.client_factory(token)

                    with connect_db() as conn:
                        row = conn.execute(
                            "SELECT offset_id FROM bot_runtime WHERE bot_id=?",
                            (bot["id"],)
                        ).fetchone()
                        offset = row["offset_id"] if row else None

                    updates = client.get_updates(offset_id=offset)
                    total += self.process_batch(bot["id"], client, updates)

                except Exception as exc:
                    record_error(bot["id"], type(exc).__name__ + ": " + str(exc))

            return total

        def run_forever(self, interval=3):
            while True:
                self.run_once()
                time.sleep(max(1, interval))


    def start_engine():
        MessageEngine().run_forever()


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
                    quick_enabled INTEGER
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

                INSERT INTO bot_settings (bot_id, quick_enabled)
                VALUES (1, 1);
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
    '''

    engine_file = ROOT / "message_engine.py"
    if engine_file.exists():
        print('EXISTING ENGINE PRESERVED:', engine_file.name)
    else:
        engine_file.write_text(engine_code, encoding='utf-8')
        print('CREATED:', engine_file.name)
    print("CREATED:", engine_file.name)

    print("\n[5/6] COMPILE AND SELF TEST")
    for name in ("app.py", "security.py", "rubika_api.py", "message_engine.py"):
        compile((ROOT / name).read_text(encoding="utf-8"), name, "exec")
        print("COMPILE OK:", name)

    sys.path.insert(0, str(ROOT))
    import message_engine
    message_engine.self_test()

    print("\n[6/6] FINISHED")
    print("BACKUP:", backup)
    print("ENGINE:", engine_file)
    print("API URL:", importlib.import_module("rubika_api").API_BASE)
    print("\nENGINE INSTALLED. REAL RUBIKA POLLING NOT STARTED YET.")


if __name__ == "__main__":
    main()
