from flask import Flask, render_template, request, redirect, url_for, session, flash
from werkzeug.security import generate_password_hash, check_password_hash
from pathlib import Path
from datetime import timedelta
from contextlib import contextmanager
import sqlite3
import os
import secrets
from security import encrypt_token
from rubika_api import RubikaClient, RubikaAPIError

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(
    os.environ.get("OMNITRON_DATA_DIR", str(BASE_DIR))
).expanduser()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "omnitron.db"

app = Flask(__name__)
_secret = os.environ.get("OMNITRON_SECRET")
if not _secret:
    if os.environ.get("OMNITRON_ENV") == "production":
        raise RuntimeError("OMNITRON_SECRET must be configured.")
    _secret = "change-this-local-secret-before-deployment"

app.secret_key = _secret

# OMNITRON SESSION SECURITY
IS_PRODUCTION = os.environ.get("OMNITRON_ENV") == "production"

app.config.update(
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                role TEXT NOT NULL DEFAULT 'USER'
            )
        """)

        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }

        if "role" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'USER'"
            )


def current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None

    with db() as conn:
        user = conn.execute(
            "SELECT id, username, role FROM users WHERE id = ?",
            (user_id,)
        ).fetchone()

    if user is None:
        session.clear()
        return None

    return user


def user_destination(user):
    if user and user["role"] == "OWNER":
        return redirect(url_for("owner"))
    return redirect(url_for("dashboard"))


@app.get("/")
def home():
    user = current_user()
    if user:
        return user_destination(user)

    return render_template("index.html", username=None)


@app.post("/register")
def register():
    if current_user():
        return user_destination(current_user())

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")

    if len(username) < 3 or len(username) > 32:
        flash("نام کاربری باید بین ۳ تا ۳۲ نویسه باشد.", "error")
        return redirect(url_for("home"))

    if len(password) < 8:
        flash("رمز عبور باید حداقل ۸ نویسه باشد.", "error")
        return redirect(url_for("home"))

    try:
        with db() as conn:
            cursor = conn.execute(
                """
                INSERT INTO users (username, password_hash, role)
                VALUES (?, ?, 'USER')
                """,
                (username, generate_password_hash(password))
            )
            new_id = cursor.lastrowid

        session.clear()
        session["user_id"] = new_id
        session.permanent = True
        flash("حساب OMNITRON ساخته شد.", "success")
        return redirect(url_for("dashboard"))

    except sqlite3.IntegrityError:
        flash("این نام کاربری قبلاً ثبت شده است.", "error")
        return redirect(url_for("home"))


@app.post("/login")
def login():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")

    with db() as conn:
        user = conn.execute(
            """
            SELECT id, username, password_hash, role
            FROM users
            WHERE username = ?
            """,
            (username,)
        ).fetchone()

    if not user or not check_password_hash(user["password_hash"], password):
        flash("نام کاربری یا رمز عبور درست نیست.", "error")
        return redirect(url_for("home"))

    session.clear()
    session["user_id"] = user["id"]
    session.permanent = True

    return user_destination(user)


@app.get("/dashboard")
def dashboard():
    user = current_user()

    if not user:
        return redirect(url_for("home"))

    if user["role"] == "OWNER":
        return user_destination(user)

    with db() as conn:
        stats = {
            "bots": conn.execute(
                "SELECT COUNT(*) FROM bots WHERE owner_id=?",
                (user["id"],)
            ).fetchone()[0],

            "active_bots": conn.execute(
                "SELECT COUNT(*) FROM bots WHERE owner_id=? AND enabled=1",
                (user["id"],)
            ).fetchone()[0],

            "groups": conn.execute("""
                SELECT COUNT(*)
                FROM bot_groups g
                JOIN bots b ON b.id = g.bot_id
                WHERE b.owner_id=?
            """, (user["id"],)).fetchone()[0],

            "events": conn.execute("""
                SELECT COUNT(*)
                FROM bot_events e
                JOIN bots b ON b.id = e.bot_id
                WHERE b.owner_id=?
            """, (user["id"],)).fetchone()[0]
        }

        recent_bots = conn.execute("""
            SELECT id, name, username, status, enabled,
                   last_error, created_at
            FROM bots
            WHERE owner_id=?
            ORDER BY id DESC
            LIMIT 10
        """, (user["id"],)).fetchall()

        recent_events = conn.execute("""
            SELECT e.event_type, e.message_text,
                   e.sender_name, e.created_at, e.chat_title,
                   b.name AS bot_name
            FROM bot_events e
            JOIN bots b ON b.id = e.bot_id
            WHERE b.owner_id=?
            ORDER BY e.id DESC
            LIMIT 8
        """, (user["id"],)).fetchall()

    return render_template(
        "dashboard.html",
        username=user["username"],
        stats=stats,
        recent_bots=recent_bots,
        recent_events=recent_events
    )


@app.get("/owner")
def owner():
    user = current_user()

    if not user:
        return redirect(url_for("home"))

    if user["role"] != "OWNER":
        flash("دسترسی به پنل مالک مجاز نیست.", "error")
        return redirect(url_for("dashboard"))

    csrf_token = session.setdefault("_csrf_token", secrets.token_hex(32))

    with db() as con:
        stats = {
            "users": con.execute(
                "SELECT COUNT(*) FROM users"
            ).fetchone()[0],
            "owners": con.execute(
                "SELECT COUNT(*) FROM users WHERE role='OWNER'"
            ).fetchone()[0],
            "members": con.execute(
                "SELECT COUNT(*) FROM users WHERE role='USER'"
            ).fetchone()[0],
            "bots": con.execute(
                "SELECT COUNT(*) FROM bots"
            ).fetchone()[0],
            "active_bots": con.execute(
                "SELECT COUNT(*) FROM bots WHERE enabled=1"
            ).fetchone()[0],
            "groups": con.execute(
                "SELECT COUNT(*) FROM bot_groups"
            ).fetchone()[0],
            "events": con.execute(
                "SELECT COUNT(*) FROM bot_events"
            ).fetchone()[0],
            "quick_replies": con.execute(
                "SELECT COUNT(*) FROM quick_replies"
            ).fetchone()[0],
            "polls": con.execute(
                "SELECT COUNT(*) FROM polls"
            ).fetchone()[0],
        }

        users = con.execute(
            "SELECT id, username, role, created_at "
            "FROM users ORDER BY id"
        ).fetchall()

        recent_events = con.execute("""
            SELECT e.event_type, e.message_text, e.sender_name,
                   e.created_at, e.chat_title, b.name AS bot_name
            FROM bot_events e
            LEFT JOIN bots b ON b.id = e.bot_id
            ORDER BY e.id DESC
            LIMIT 12
        """).fetchall()

    return render_template(
        "owner.html",
        username=user["username"],
        stats=stats,
        users=users,
        recent_events=recent_events,
        current_user_id=user["id"],
        csrf_token=csrf_token
    )




# OMNITRON USER MANAGEMENT ROUTES
def verify_owner_post():
    user = current_user()
    if not user or user["role"] != "OWNER":
        return None
    token = session.get("_csrf_token", "")
    submitted = request.form.get("csrf_token", "")
    if not token or not submitted or not secrets.compare_digest(token, submitted):
        return None
    return user


@app.post("/owner/users/<int:user_id>/role")
def change_user_role(user_id):
    owner_user = verify_owner_post()

    if not owner_user:
        flash("درخواست نامعتبر یا منقضی شده است.", "error")
        return redirect(url_for("owner"))

    if user_id == 1 or user_id == owner_user["id"]:
        flash("تغییر نقش مالک اصلی یا حساب فعلی مجاز نیست.", "error")
        return redirect(url_for("owner"))

    new_role = request.form.get("role", "").strip().upper()

    if new_role not in ("OWNER", "USER"):
        flash("نقش انتخاب‌شده معتبر نیست.", "error")
        return redirect(url_for("owner"))

    with db() as con:
        target = con.execute(
            "SELECT id, role FROM users WHERE id=?",
            (user_id,)
        ).fetchone()

        if not target:
            flash("کاربر موردنظر پیدا نشد.", "error")
            return redirect(url_for("owner"))

        owner_count = con.execute(
            "SELECT COUNT(*) FROM users WHERE role='OWNER'"
        ).fetchone()[0]

        if target["role"] == "OWNER" and new_role == "USER":
            if owner_count <= 1:
                flash("تغییر نقش آخرین مالک مجاز نیست.", "error")
                return redirect(url_for("owner"))

        con.execute(
            "UPDATE users SET role=? WHERE id=?",
            (new_role, user_id)
        )

    flash("نقش کاربر با موفقیت به‌روزرسانی شد.", "success")
    return redirect(url_for("owner"))


@app.post("/owner/users/<int:user_id>/delete")
def delete_user(user_id):
    owner_user = verify_owner_post()

    if not owner_user:
        flash("درخواست نامعتبر یا منقضی شده است.", "error")
        return redirect(url_for("owner"))

    if user_id == 1 or user_id == owner_user["id"]:
        flash("حذف مالک اصلی یا حساب فعلی مجاز نیست.", "error")
        return redirect(url_for("owner"))

    with db() as con:
        target = con.execute(
            "SELECT id, role FROM users WHERE id=?",
            (user_id,)
        ).fetchone()

        if not target:
            flash("کاربر موردنظر پیدا نشد.", "error")
            return redirect(url_for("owner"))

        if target["role"] == "OWNER":
            owner_count = con.execute(
                "SELECT COUNT(*) FROM users WHERE role='OWNER'"
            ).fetchone()[0]

            if owner_count <= 1:
                flash("حذف آخرین مالک مجاز نیست.", "error")
                return redirect(url_for("owner"))

        bot_count = con.execute(
            "SELECT COUNT(*) FROM bots WHERE owner_id=?",
            (user_id,)
        ).fetchone()[0]

        if bot_count > 0:
            flash(
                "این حساب ربات ثبت‌شده دارد؛ حذف آن برای حفظ اطلاعات مسدود شد.",
                "error"
            )
            return redirect(url_for("owner"))

        con.execute("DELETE FROM users WHERE id=?", (user_id,))

    flash("حساب کاربر با موفقیت حذف شد.", "success")
    return redirect(url_for("owner"))




# OMNITRON BOT MANAGEMENT ROUTES
def verify_bot_post():
    user = current_user()

    if not user or user["role"] != "USER":
        return None

    token = session.get("_csrf_token", "")
    submitted = request.form.get("csrf_token", "")

    if not token or not submitted:
        return None

    if not secrets.compare_digest(token, submitted):
        return None

    return user




@app.post("/bots/add")
def add_bot():
    user = verify_bot_post()

    if not user:
        flash("درخواست معتبر نیست یا دسترسی ندارید.", "error")
        return redirect(url_for("dashboard"))

    name = request.form.get("name", "").strip()
    token = request.form.get("token", "").strip()

    if not name or len(name) > 60:
        flash("نام ربات باید بین ۱ تا ۶۰ نویسه باشد.", "error")
        return redirect(url_for("bots"))

    if not token or len(token) > 1024:
        flash("توکن واردشده معتبر نیست.", "error")
        return redirect(url_for("bots"))

    try:
        bot_data = RubikaClient(token).get_me()

        if not isinstance(bot_data, dict) or not bot_data:
            flash("پاسخ روبیکا معتبر نبود.", "error")
            return redirect(url_for("bots"))

    except RubikaAPIError:
        flash("اعتبارسنجی ربات ناموفق بود. توکن و اتصال را بررسی کن.", "error")
        return redirect(url_for("bots"))

    except Exception:
        flash("خطای داخلی هنگام بررسی ربات رخ داد.", "error")
        return redirect(url_for("bots"))

    username = bot_data.get("username") or bot_data.get("bot_username")
    rubika_bot_id = bot_data.get("bot_id") or bot_data.get("id")

    try:
        encrypted = encrypt_token(token)

        with db() as conn:
            if rubika_bot_id:
                existing = conn.execute(
                    "SELECT id FROM bots WHERE owner_id=? AND rubika_bot_id=?",
                    (user["id"], str(rubika_bot_id))
                ).fetchone()

                if existing:
                    flash("این ربات قبلاً به حساب شما اضافه شده است.", "error")
                    return redirect(url_for("bots"))

            conn.execute("""
                INSERT INTO bots (
                    owner_id, name, username, rubika_bot_id,
                    token_encrypted, status, enabled
                )
                VALUES (?, ?, ?, ?, ?, 'connected', 0)
            """, (
                user["id"],
                name,
                str(username) if username else None,
                str(rubika_bot_id) if rubika_bot_id else None,
                encrypted
            ))

    except Exception:
        flash("ذخیره امن ربات انجام نشد. تنظیمات رمزنگاری را بررسی کن.", "error")
        return redirect(url_for("bots"))

    flash("ربات اعتبارسنجی و به‌صورت رمزنگاری‌شده ذخیره شد.", "success")
    return redirect(url_for("bots"))


@app.get("/bots")
def bots():
    user = current_user()

    if not user:
        return redirect(url_for("home"))

    if user["role"] == "OWNER":
        return user_destination(user)

    with db() as conn:
        user_bots = conn.execute("""
            SELECT id, name, username, status, enabled,
                   last_error, created_at
            FROM bots
            WHERE owner_id=?
            ORDER BY id DESC
        """, (user["id"],)).fetchall()

    return render_template(
        "bots.html",
        bots=user_bots,
        csrf_token=session.setdefault("_csrf_token", secrets.token_hex(32))
    )


@app.post("/bots/<int:bot_id>/toggle")
def toggle_bot(bot_id):
    user = verify_bot_post()

    if not user:
        flash("درخواست معتبر نیست یا دسترسی ندارید.", "error")
        return redirect(url_for("dashboard"))

    with db() as conn:
        result = conn.execute("""
            UPDATE bots
            SET enabled = CASE WHEN enabled=1 THEN 0 ELSE 1 END
            WHERE id=? AND owner_id=?
        """, (bot_id, user["id"]))

        if result.rowcount:
            flash("وضعیت ربات تغییر کرد.", "success")
        else:
            flash("ربات پیدا نشد یا متعلق به حساب شما نیست.", "error")

    return redirect(url_for("bots"))


@app.post("/bots/<int:bot_id>/delete")
def delete_bot(bot_id):
    user = verify_bot_post()

    if not user:
        flash("درخواست معتبر نیست یا دسترسی ندارید.", "error")
        return redirect(url_for("dashboard"))

    with db() as conn:
        result = conn.execute(
            "DELETE FROM bots WHERE id=? AND owner_id=?",
            (bot_id, user["id"])
        )

        if result.rowcount:
            flash("ربات و اطلاعات وابسته به آن حذف شدند.", "success")
        else:
            flash("ربات پیدا نشد یا متعلق به حساب شما نیست.", "error")

    return redirect(url_for("bots"))


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


# OMNITRON_STAGE_18_FEATURES



def verify_owned_feature_post(bot_id):
    user = current_user()

    if not user or user["role"] not in ("USER", "OWNER"):
        return None

    token = session.get("_csrf_token", "")
    submitted = request.form.get("csrf_token", "")

    if not token or not submitted:
        return None

    if not secrets.compare_digest(token, submitted):
        return None

    with db() as conn:
        owned = conn.execute(
            "SELECT id FROM bots WHERE id=? AND owner_id=?",
            (bot_id, user["id"])
        ).fetchone()

    if not owned:
        return None

    return user


@app.get("/bots/<int:bot_id>/features")
def bot_features(bot_id):
    user = current_user()
    if not user:
        return redirect(url_for("home"))
    if user["role"] not in ("USER", "OWNER"):
        return user_destination(user)

    with db() as conn:
        bot = conn.execute(
            "SELECT id, name, username FROM bots WHERE id=? AND owner_id=?",
            (bot_id, user["id"])
        ).fetchone()

        if not bot:
            flash("ربات پیدا نشد یا متعلق به حساب شما نیست.", "error")
            return redirect(url_for("bots"))

        conn.execute("""
            INSERT OR IGNORE INTO bot_settings
            (bot_id, welcome_enabled, welcome_text,
             quick_enabled, group_enabled, private_enabled)
            VALUES (?, 0, '', 0, 1, 1)
        """, (bot_id,))

        settings = conn.execute(
            "SELECT * FROM bot_settings WHERE bot_id=?",
            (bot_id,)
        ).fetchone()

        replies = conn.execute("""
            SELECT id, question, answer, scope, match_type, enabled
            FROM quick_replies
            WHERE bot_id=?
            ORDER BY id DESC
        """, (bot_id,)).fetchall()

    return render_template(
        "features.html",
        bot=bot,
        settings=settings,
        replies=replies,
        csrf_token=session.setdefault("_csrf_token", secrets.token_hex(32))
    )


@app.post("/bots/<int:bot_id>/features/settings")
def bot_features_settings(bot_id):
    user = verify_owned_feature_post(bot_id)
    if not user:
        flash("درخواست معتبر نیست یا دسترسی ندارید.", "error")
        return redirect(url_for("dashboard"))

    welcome_enabled = 1 if request.form.get("welcome_enabled") == "1" else 0
    quick_enabled = 1 if request.form.get("quick_enabled") == "1" else 0
    group_enabled = 1 if request.form.get("group_enabled") == "1" else 0
    private_enabled = 1 if request.form.get("private_enabled") == "1" else 0
    welcome_text = request.form.get("welcome_text", "").strip()

    if len(welcome_text) > 2000:
        flash("متن خوشامدگویی نباید بیشتر از ۲۰۰۰ نویسه باشد.", "error")
        return redirect(url_for("bot_features", bot_id=bot_id))

    with db() as conn:
        bot = conn.execute(
            "SELECT id FROM bots WHERE id=? AND owner_id=?",
            (bot_id, user["id"])
        ).fetchone()

        if not bot:
            flash("ربات پیدا نشد.", "error")
            return redirect(url_for("bots"))

        conn.execute("""
            INSERT OR IGNORE INTO bot_settings
            (bot_id, welcome_enabled, welcome_text,
             quick_enabled, group_enabled, private_enabled)
            VALUES (?, 0, '', 0, 1, 1)
        """, (bot_id,))

        conn.execute("""
            UPDATE bot_settings
            SET welcome_enabled=?, welcome_text=?,
                quick_enabled=?, group_enabled=?, private_enabled=?
            WHERE bot_id=?
        """, (
            welcome_enabled, welcome_text,
            quick_enabled, group_enabled, private_enabled,
            bot_id
        ))

    flash("تنظیمات قابلیت‌های ربات ذخیره شد.", "success")
    return redirect(url_for("bot_features", bot_id=bot_id))


@app.post("/bots/<int:bot_id>/features/replies/add")
def bot_features_add_reply(bot_id):
    user = verify_owned_feature_post(bot_id)
    if not user:
        flash("درخواست معتبر نیست یا دسترسی ندارید.", "error")
        return redirect(url_for("dashboard"))

    question = request.form.get("question", "").strip()
    answer = request.form.get("answer", "").strip()
    scope = request.form.get("scope", "all").strip()
    match_type = request.form.get("match_type", "exact").strip()

    if not question or len(question) > 300:
        flash("عبارت ورودی باید بین ۱ تا ۳۰۰ نویسه باشد.", "error")
        return redirect(url_for("bot_features", bot_id=bot_id))

    if not answer or len(answer) > 3000:
        flash("پاسخ باید بین ۱ تا ۳۰۰۰ نویسه باشد.", "error")
        return redirect(url_for("bot_features", bot_id=bot_id))

    if scope not in {"all", "group", "private"}:
        flash("محدوده پاسخ معتبر نیست.", "error")
        return redirect(url_for("bot_features", bot_id=bot_id))

    if match_type not in {"exact", "contains"}:
        flash("نوع تطبیق معتبر نیست.", "error")
        return redirect(url_for("bot_features", bot_id=bot_id))

    with db() as conn:
        bot = conn.execute(
            "SELECT id FROM bots WHERE id=? AND owner_id=?",
            (bot_id, user["id"])
        ).fetchone()

        if not bot:
            flash("ربات پیدا نشد.", "error")
            return redirect(url_for("bots"))

        conn.execute("""
            INSERT INTO quick_replies
            (bot_id, question, answer, scope, match_type, action_type, enabled)
            VALUES (?, ?, ?, ?, ?, 'text', 1)
        """, (bot_id, question, answer, scope, match_type))

        conn.execute("""
            INSERT OR IGNORE INTO bot_settings
            (bot_id, welcome_enabled, welcome_text,
             quick_enabled, group_enabled, private_enabled)
            VALUES (?, 0, '', 0, 1, 1)
        """, (bot_id,))

        conn.execute(
            "UPDATE bot_settings SET quick_enabled=1 WHERE bot_id=?",
            (bot_id,)
        )

    flash("پاسخ سریع اضافه شد. برای اجرا، موتور ربات نیز باید فعال باشد.", "success")
    return redirect(url_for("bot_features", bot_id=bot_id))


@app.post("/bots/<int:bot_id>/features/replies/<int:reply_id>/delete")
def bot_features_delete_reply(bot_id, reply_id):
    user = verify_owned_feature_post(bot_id)
    if not user:
        flash("درخواست معتبر نیست یا دسترسی ندارید.", "error")
        return redirect(url_for("dashboard"))

    with db() as conn:
        bot = conn.execute(
            "SELECT id FROM bots WHERE id=? AND owner_id=?",
            (bot_id, user["id"])
        ).fetchone()

        if not bot:
            flash("ربات پیدا نشد.", "error")
            return redirect(url_for("bots"))

        result = conn.execute("""
            DELETE FROM quick_replies
            WHERE id=? AND bot_id=?
        """, (reply_id, bot_id))

    flash(
        "پاسخ سریع حذف شد." if result.rowcount else "پاسخ سریع پیدا نشد.",
        "success" if result.rowcount else "error"
    )
    return redirect(url_for("bot_features", bot_id=bot_id))


@app.post("/bots/<int:bot_id>/features/send-file")
def bot_features_send_file(bot_id):
    user = verify_owned_feature_post(bot_id)
    if not user:
        flash("درخواست معتبر نیست یا دسترسی ندارید.", "error")
        return redirect(url_for("dashboard"))

    import json
    import mimetypes
    import secrets as secure_random
    from urllib.request import Request as URLRequest, urlopen
    from urllib.parse import urlparse
    from security import decrypt_token

    chat_id = request.form.get("chat_id", "").strip()
    uploaded = request.files.get("file")

    if not chat_id or len(chat_id) > 200:
        flash("شناسه چت معتبر نیست.", "error")
        return redirect(url_for("bot_features", bot_id=bot_id))

    if not uploaded or not uploaded.filename:
        flash("ابتدا یک فایل انتخاب کن.", "error")
        return redirect(url_for("bot_features", bot_id=bot_id))

    # Generic Rubika File upload limit: 50 MB.
    max_size = 50 * 1024 * 1024
    file_data = uploaded.stream.read(max_size + 1)

    if not file_data:
        flash("فایل خالی است یا خوانده نشد.", "error")
        return redirect(url_for("bot_features", bot_id=bot_id))

    if len(file_data) > max_size:
        flash("حجم فایل بیشتر از ۵۰ مگابایت است.", "error")
        return redirect(url_for("bot_features", bot_id=bot_id))

    with db() as conn:
        bot = conn.execute("""
            SELECT id, token_encrypted
            FROM bots
            WHERE id=? AND owner_id=?
        """, (bot_id, user["id"])).fetchone()

    if not bot:
        flash("ربات پیدا نشد یا متعلق به حساب شما نیست.", "error")
        return redirect(url_for("bots"))

    try:
        token = decrypt_token(bot["token_encrypted"])
        client = RubikaClient(token)

        # Ask Rubika for a temporary upload URL.
        upload_data = client.call("requestSendFile", {"type": "File"})
        upload_url = upload_data.get("upload_url") if isinstance(upload_data, dict) else None

        if not upload_url:
            raise RuntimeError("Rubika did not return an upload URL.")

        parsed = urlparse(upload_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise RuntimeError("Rubika returned an invalid upload URL.")

        boundary = "----OMNITRON" + secure_random.token_hex(16)
        filename = Path(uploaded.filename).name.replace('"', "")
        mime = uploaded.mimetype or mimetypes.guess_type(filename)[0] or "application/octet-stream"

        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8") + file_data + f"\r\n--{boundary}--\r\n".encode("utf-8")

        upload_request = URLRequest(
            upload_url,
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST"
        )

        with urlopen(upload_request, timeout=60) as response:
            upload_raw = response.read(2 * 1024 * 1024).decode("utf-8")

        upload_result = json.loads(upload_raw)
        if not isinstance(upload_result, dict):
            raise RuntimeError("Invalid upload response.")

        upload_payload = upload_result.get("data", upload_result)
        file_id = upload_payload.get("file_id") if isinstance(upload_payload, dict) else None

        if not file_id:
            raise RuntimeError("Rubika did not return a file ID.")

        client.call("sendFile", {
            "chat_id": chat_id,
            "file_id": file_id
        })

        flash("درخواست ارسال فایل با موفقیت توسط روبیکا پذیرفته شد.", "success")

    except Exception as exc:
        # Never expose tokens, upload URLs, or raw server details.
        print("OMNITRON STAGE18 FILE SEND ERROR:", type(exc).__name__)
        flash("ارسال فایل انجام نشد. اتصال ربات، شناسه چت و پاسخ روبیکا را بررسی کن.", "error")

    return redirect(url_for("bot_features", bot_id=bot_id))
if __name__ == "__main__":
    init_db()
    if os.environ.get("OMNITRON_ENGINE_AUTOSTART") == "1":
        from message_engine import start_engine
        start_engine()

    app.run(host="0.0.0.0", port=5000, debug=False)
