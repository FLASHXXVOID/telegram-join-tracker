import os
import time
import uuid
import json
import hmac
import hashlib
import sqlite3
import logging
from urllib.parse import urlparse

import requests
from flask import Flask, request, jsonify, render_template, abort, make_response

app = Flask(__name__)
app.logger.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# Configuration
# Set these in Railway -> Variables. Never commit real secrets to GitHub.
# ---------------------------------------------------------------------------

def env_value(name, default=""):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


BOT_TOKEN = env_value("BOT_TOKEN")
CHANNEL_ID = env_value("CHANNEL_ID")
PIXEL_ID = env_value("PIXEL_ID")
CAPI_TOKEN = env_value("CAPI_TOKEN")
PUBLIC_URL = env_value(
    "PUBLIC_URL", "https://telegram-join-tracker-production.up.railway.app"
).rstrip("/")
WEBHOOK_SECRET = env_value("WEBHOOK_SECRET")
SETUP_KEY = env_value("SETUP_KEY")
TEST_EVENT_CODE = env_value("TEST_EVENT_CODE")
AUTO_APPROVE = env_value("AUTO_APPROVE", "false").lower() == "true"
COUNT_REPEAT = env_value("COUNT_REPEAT", "true").lower() == "true"
ALLOWED_ORIGINS = [
    item.strip().rstrip("/")
    for item in env_value("ALLOWED_ORIGINS", "").split(",")
    if item.strip()
]
# On Railway, mount a persistent volume (for example at /data) and set
# DB_PATH=/data/tracker.db. Without a volume, SQLite data may be lost on redeploy.
DB_PATH = env_value("DB_PATH", "tracker.db")

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}" if BOT_TOKEN else ""


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def db():
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def init_db():
    parent = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(parent, exist_ok=True)

    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS visits (
                invite_link TEXT PRIMARY KEY,
                visitor_id TEXT,
                fbp TEXT,
                fbc TEXT,
                ip TEXT,
                ua TEXT,
                source_url TEXT,
                created INTEGER NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS joins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_user_id INTEGER NOT NULL,
                invite_link TEXT,
                created INTEGER NOT NULL,
                matched INTEGER NOT NULL DEFAULT 0,
                sent_to_meta INTEGER NOT NULL DEFAULT 0,
                update_id INTEGER UNIQUE
            )
        """)
        # Upgrade databases created by the earlier app.py version.
        join_columns = {
            row["name"] for row in con.execute("PRAGMA table_info(joins)")
        }
        if "matched" not in join_columns:
            con.execute("ALTER TABLE joins ADD COLUMN matched INTEGER NOT NULL DEFAULT 0")
        if "sent_to_meta" not in join_columns:
            con.execute("ALTER TABLE joins ADD COLUMN sent_to_meta INTEGER NOT NULL DEFAULT 0")
        if "update_id" not in join_columns:
            con.execute("ALTER TABLE joins ADD COLUMN update_id INTEGER")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_joins_update_id ON joins(update_id)")

        con.execute("""
            CREATE TABLE IF NOT EXISTS pageviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created INTEGER NOT NULL,
                has_fbclid INTEGER NOT NULL DEFAULT 0,
                url TEXT
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS members (
                tg_user_id INTEGER PRIMARY KEY,
                name TEXT,
                username TEXT,
                status TEXT,
                source TEXT,
                requested_at INTEGER,
                joined_at INTEGER,
                left_at INTEGER,
                updated INTEGER
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS member_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_user_id INTEGER,
                name TEXT,
                username TEXT,
                event TEXT,
                source TEXT,
                created INTEGER
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS meta_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created INTEGER NOT NULL,
                tg_user_id INTEGER,
                event_id TEXT,
                ok INTEGER NOT NULL,
                error TEXT,
                payload TEXT,
                retries INTEGER NOT NULL DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS webhook_log (
                update_id INTEGER PRIMARY KEY,
                update_data TEXT,
                received_at INTEGER NOT NULL
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_visits_created ON visits(created)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_joins_user ON joins(tg_user_id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_joins_created ON joins(created)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_members_status ON members(status)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_meta_log_ok_created ON meta_log(ok, created)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_member_events_created ON member_events(created)")


init_db()


def now_ts():
    return int(time.time())


def full_name(user):
    parts = [user.get("first_name", ""), user.get("last_name", "")]
    return " ".join(part for part in parts if part).strip() or "Unknown"


def log_member(con, user, event, source, timestamp=None):
    con.execute(
        """INSERT INTO member_events
           (tg_user_id, name, username, event, source, created)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            user["id"],
            full_name(user),
            user.get("username", ""),
            event,
            source,
            timestamp or now_ts(),
        ),
    )


def save_webhook_log(con, update_id, update_data):
    con.execute(
        """INSERT OR IGNORE INTO webhook_log(update_id, update_data, received_at)
           VALUES (?, ?, ?)""",
        (update_id, json.dumps(update_data), now_ts()),
    )


def window_start(tab):
    current = now_ts()
    day_start = current - (current % 86400)
    if tab == "yesterday":
        return day_start - 86400, day_start
    if tab == "7d":
        return current - 7 * 86400, current + 1
    if tab == "30d":
        return current - 30 * 86400, current + 1
    if tab == "today":
        return day_start, current + 1
    return 0, current + 1


# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------

def telegram_api(method, payload=None):
    if not BOT_TOKEN:
        return False, None, "BOT_TOKEN is not configured"

    try:
        response = requests.post(
            f"{TELEGRAM_API}/{method}",
            json=payload or {},
            timeout=20,
        )
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.ok and body.get("ok"):
            return True, body.get("result"), None
        return False, None, body.get("description", f"Telegram HTTP {response.status_code}")
    except requests.RequestException as exc:
        app.logger.exception("Telegram API request failed")
        return False, None, str(exc)[:300]


def create_join_request_link():
    if not CHANNEL_ID:
        return False, None, "CHANNEL_ID is not configured"

    # A separate join-request link for every button tap is what enables
    # click-to-join attribution. The bot must be an admin with invite-link rights.
    payload = {
        "chat_id": CHANNEL_ID,
        "name": f"web-{int(time.time())}-{uuid.uuid4().hex[:8]}",
        "creates_join_request": True,
    }
    return telegram_api("createChatInviteLink", payload)


def approve_telegram_join(chat_id, user_id):
    ok, _, error = telegram_api(
        "approveChatJoinRequest",
        {"chat_id": chat_id, "user_id": user_id},
    )
    return ok, error


# ---------------------------------------------------------------------------
# Meta Conversions API
# ---------------------------------------------------------------------------

def post_to_meta(payload):
    if not PIXEL_ID or not CAPI_TOKEN:
        return False, "PIXEL_ID or CAPI_TOKEN is not configured"

    if TEST_EVENT_CODE:
        payload["test_event_code"] = TEST_EVENT_CODE

    try:
        response = requests.post(
            f"https://graph.facebook.com/v21.0/{PIXEL_ID}/events",
            params={"access_token": CAPI_TOKEN},
            json=payload,
            timeout=20,
        )
        try:
            body = response.json()
        except ValueError:
            body = {}

        if response.ok and isinstance(body, dict) and body.get("events_received", 0) >= 1:
            return True, ""
        error = body.get("error", {}).get("message") or response.text
        return False, f"Meta HTTP {response.status_code}: {str(error)[:250]}"
    except requests.RequestException as exc:
        app.logger.exception("Meta CAPI request failed")
        return False, str(exc)[:250]


def send_subscribe_event(visit, user_id, event_id):
    user_data = {}
    if visit.get("fbp"):
        user_data["fbp"] = visit["fbp"]
    if visit.get("fbc"):
        user_data["fbc"] = visit["fbc"]

    # Use the click's visitor ID as an external ID when available.
    visitor_id = visit.get("visitor_id")
    if visitor_id:
        user_data["external_id"] = [
            hashlib.sha256(visitor_id.encode("utf-8")).hexdigest()
        ]

    payload = {
        "data": [{
            "event_name": "Subscribe",
            "event_time": now_ts(),
            "event_id": event_id,
            "action_source": "website",
            "event_source_url": visit.get("source_url") or PUBLIC_URL,
            "user_data": user_data,
        }]
    }
    return post_to_meta(payload), payload


def record_meta_result(user_id, event_id, payload, result):
    (ok, error), _ = result
    with db() as con:
        con.execute(
            """INSERT INTO meta_log(created, tg_user_id, event_id, ok, error, payload)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                now_ts(),
                user_id,
                event_id,
                1 if ok else 0,
                error,
                json.dumps(payload),
            ),
        )
    return ok


# ---------------------------------------------------------------------------
# Request security / CORS
# ---------------------------------------------------------------------------

def request_origin_allowed():
    origin = request.headers.get("Origin", "").rstrip("/")
    if not origin:
        # Same-origin requests and non-browser clients may omit Origin.
        return True
    if origin == PUBLIC_URL:
        return True
    if "*" in ALLOWED_ORIGINS:
        return True
    return origin in ALLOWED_ORIGINS


@app.before_request
def enforce_api_origin():
    if request.path.startswith("/api/") and request.method in ("POST", "OPTIONS"):
        if not request_origin_allowed():
            abort(403)


@app.after_request
def add_cors(response):
    origin = request.headers.get("Origin", "").rstrip("/")
    if origin and request_origin_allowed():
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


def verify_webhook_signature():
    configured = WEBHOOK_SECRET
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    return bool(configured and received and hmac.compare_digest(configured, received))


# ---------------------------------------------------------------------------
# Landing page APIs
# ---------------------------------------------------------------------------

@app.route("/api/link", methods=["POST", "OPTIONS"])
def api_link():
    if request.method == "OPTIONS":
        return "", 204

    data = request.get_json(silent=True) or {}
    fbp = str(data.get("fbp") or "")[:250]
    fbc = str(data.get("fbc") or "")[:250]
    source_url = str(data.get("url") or request.referrer or PUBLIC_URL)[:2000]
    visitor_id = str(data.get("visitor_id") or uuid.uuid4().hex)[:100]

    ok, invite, error = create_join_request_link()
    if not ok or not invite:
        app.logger.error("Could not create Telegram invite link: %s", error)
        return jsonify({
            "ok": False,
            "error": "Could not create a Telegram invite link. Check bot admin permissions and Railway variables.",
        }), 502

    invite_url = invite.get("invite_link")
    if not invite_url:
        return jsonify({"ok": False, "error": "Telegram did not return an invite link"}), 502

    forwarded_ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    ip = forwarded_ip or request.remote_addr or ""
    user_agent = request.headers.get("User-Agent", "")[:500]

    try:
        with db() as con:
            con.execute(
                """INSERT INTO visits
                   (invite_link, visitor_id, fbp, fbc, ip, ua, source_url, created)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (invite_url, visitor_id, fbp, fbc, ip[:100], user_agent,
                 source_url, now_ts()),
            )
    except sqlite3.Error:
        app.logger.exception("Could not save visit")
        return jsonify({"ok": False, "error": "Could not save click record"}), 500

    # Return several common property names for compatibility with the page JS.
    return jsonify({
        "ok": True,
        "url": invite_url,
        "link": invite_url,
        "invite_link": invite_url,
        "invite_url": invite_url,
        "visitor_id": visitor_id,
    })


@app.route("/api/pageview", methods=["POST", "OPTIONS"])
def api_pageview():
    if request.method == "OPTIONS":
        return "", 204

    data = request.get_json(silent=True) or {}
    page_url = str(data.get("url") or request.referrer or "")[:2000]
    fbclid = str(data.get("fbclid") or "")
    # If the landing page only sends the URL, also detect fbclid in its query string.
    if not fbclid:
        fbclid = urlparse(page_url).query
        has_fbclid = "fbclid=" in fbclid
    else:
        has_fbclid = True

    with db() as con:
        con.execute(
            "INSERT INTO pageviews(created, has_fbclid, url) VALUES (?, ?, ?)",
            (now_ts(), 1 if has_fbclid else 0, page_url),
        )
    return "", 204


# ---------------------------------------------------------------------------
# Telegram webhook
# ---------------------------------------------------------------------------

def source_of(invite_link):
    if not invite_link:
        return "Direct / other link"
    with db() as con:
        row = con.execute(
            "SELECT source_url FROM visits WHERE invite_link = ?",
            (invite_link,),
        ).fetchone()
    if not row:
        return "Other link"
    return (row["source_url"] or "").split("?")[0] or "Landing page"


def process_join_request(update, update_id, join_request):
    user = join_request.get("from") or {}
    user_id = user.get("id")
    if not user_id:
        return

    invite_link = (join_request.get("invite_link") or {}).get("invite_link")
    visit = None
    if invite_link:
        with db() as con:
            row = con.execute(
                "SELECT * FROM visits WHERE invite_link = ?",
                (invite_link,),
            ).fetchone()
        visit = dict(row) if row else None

    source = source_of(invite_link)
    timestamp = now_ts()
    event_id = f"join_{update_id}"

    sent_to_meta = False
    if visit:
        result = send_subscribe_event(visit, user_id, event_id)
        sent_to_meta = record_meta_result(user_id, event_id, result[1], result)

    with db() as con:
        con.execute(
            """INSERT OR IGNORE INTO joins
               (tg_user_id, invite_link, created, matched, sent_to_meta, update_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, invite_link, timestamp, 1 if visit else 0,
             1 if sent_to_meta else 0, update_id),
        )
        con.execute(
            """INSERT INTO members
               (tg_user_id, name, username, status, source, requested_at, joined_at, left_at, updated)
               VALUES (?, ?, ?, 'pending', ?, ?, NULL, NULL, ?)
               ON CONFLICT(tg_user_id) DO UPDATE SET
                   name=excluded.name,
                   username=excluded.username,
                   status='pending',
                   source=excluded.source,
                   requested_at=excluded.requested_at,
                   updated=excluded.updated""",
            (user_id, full_name(user), user.get("username", ""),
             source, timestamp, timestamp),
        )
        log_member(con, user, "requested", source, timestamp)

    if AUTO_APPROVE:
        chat_id = join_request.get("chat", {}).get("id") or CHANNEL_ID
        approved, error = approve_telegram_join(chat_id, user_id)
        if not approved:
            app.logger.error("Auto-approval failed for %s: %s", user_id, error)


def process_chat_member(update, chat_member):
    new_member = chat_member.get("new_chat_member") or {}
    old_member = chat_member.get("old_chat_member") or {}
    user = new_member.get("user") or {}
    if not user.get("id"):
        return

    old_status = old_member.get("status", "")
    new_status = new_member.get("status", "")
    actor_id = (chat_member.get("from") or {}).get("id")
    invite_link = (chat_member.get("invite_link") or {}).get("invite_link")

    active_statuses = {"member", "administrator", "creator", "restricted"}
    event = None
    if new_status in active_statuses and old_status not in active_statuses:
        event = "joined"
    elif new_status == "left" and old_status in active_statuses:
        event = "left" if actor_id == user["id"] else "removed"
    elif new_status == "kicked":
        event = "removed"

    if not event:
        return

    timestamp = now_ts()
    with db() as con:
        previous = con.execute(
            "SELECT source FROM members WHERE tg_user_id = ?",
            (user["id"],),
        ).fetchone()
    source = source_of(invite_link) if invite_link else (
        previous["source"] if previous else "Direct / other link"
    )

    status = "member" if event == "joined" else event
    with db() as con:
        con.execute(
            """INSERT INTO members
               (tg_user_id, name, username, status, source, requested_at, joined_at, left_at, updated)
               VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)
               ON CONFLICT(tg_user_id) DO UPDATE SET
                   name=excluded.name,
                   username=excluded.username,
                   status=excluded.status,
                   source=excluded.source,
                   joined_at=COALESCE(excluded.joined_at, members.joined_at),
                   left_at=excluded.left_at,
                   updated=excluded.updated""",
            (
                user["id"], full_name(user), user.get("username", ""),
                status, source,
                timestamp if event == "joined" else None,
                timestamp if event in ("left", "removed") else None,
                timestamp,
            ),
        )
        log_member(con, user, event, source, timestamp)


@app.post("/telegram/webhook")
def telegram_webhook():
    if not verify_webhook_signature():
        abort(403)

    update = request.get_json(silent=True) or {}
    update_id = update.get("update_id")
    if update_id is None:
        return "ok"

    # Claim the update first. Telegram may retry delivery; an already claimed
    # update is ignored to avoid duplicate join rows and duplicate Meta events.
    try:
        with db() as con:
            cursor = con.execute(
                """INSERT OR IGNORE INTO webhook_log(update_id, update_data, received_at)
                   VALUES (?, ?, ?)""",
                (update_id, json.dumps(update), now_ts()),
            )
            if cursor.rowcount == 0:
                return "ok"
    except sqlite3.Error:
        app.logger.exception("Could not record webhook update")
        return "temporary database error", 500

    try:
        if update.get("chat_join_request"):
            process_join_request(update, update_id, update["chat_join_request"])
        elif update.get("chat_member"):
            process_chat_member(update, update["chat_member"])
    except Exception:
        app.logger.exception("Webhook processing failed for update %s", update_id)
        # Return 500 so Telegram retries. The update has been claimed already,
        # so remove that claim to allow safe retry.
        with db() as con:
            con.execute("DELETE FROM webhook_log WHERE update_id = ?", (update_id,))
        return "processing error", 500

    return "ok"


# ---------------------------------------------------------------------------
# Dashboard / reporting APIs
# ---------------------------------------------------------------------------

@app.get("/api/dashboard")
def dashboard_api():
    if not SETUP_KEY or request.args.get("key") != SETUP_KEY:
        abort(403)

    tab = request.args.get("tab", "today")
    start, end = window_start(tab)

    with db() as con:
        def count(sql, params=()):
            return con.execute(sql, params).fetchone()[0]

        total_requests = count(
            "SELECT COUNT(*) FROM joins WHERE created >= ? AND created < ?",
            (start, end),
        )

        def outcome(status):
            return count(
                """SELECT COUNT(*) FROM members WHERE status = ? AND tg_user_id IN
                   (SELECT DISTINCT tg_user_id FROM joins WHERE created >= ? AND created < ?)""",
                (status, start, end),
            )

        in_channel = outcome("member")
        left = outcome("left")
        removed = outcome("removed")
        pending = outcome("pending")
        unknown = max(total_requests - in_channel - left - removed - pending, 0)

        funnel = {
            "page_visits": count(
                "SELECT COUNT(*) FROM pageviews WHERE created >= ? AND created < ?",
                (start, end),
            ),
            "from_ads": count(
                """SELECT COUNT(*) FROM pageviews WHERE has_fbclid = 1
                   AND created >= ? AND created < ?""",
                (start, end),
            ),
            "button_taps": count(
                "SELECT COUNT(*) FROM visits WHERE created >= ? AND created < ?",
                (start, end),
            ),
            "join_requests": total_requests,
            "joined_channel": count(
                """SELECT COUNT(DISTINCT tg_user_id) FROM member_events
                   WHERE event = 'joined' AND created >= ? AND created < ?""",
                (start, end),
            ),
        }
        member_status = {
            "in_channel": count("SELECT COUNT(*) FROM members WHERE status = 'member'"),
            "left": count("SELECT COUNT(*) FROM members WHERE status = 'left'"),
            "removed": count("SELECT COUNT(*) FROM members WHERE status = 'removed'"),
            "pending": count("SELECT COUNT(*) FROM members WHERE status = 'pending'"),
        }
        meta = {
            "sent_ok": count(
                "SELECT COUNT(*) FROM meta_log WHERE ok = 1 AND created >= ? AND created < ?",
                (start, end),
            ),
            "failed": count(
                "SELECT COUNT(*) FROM meta_log WHERE ok = 0 AND created >= ? AND created < ?",
                (start, end),
            ),
            "recent_errors": [
                dict(row) for row in con.execute(
                    """SELECT id, created, tg_user_id, error, retries FROM meta_log
                       WHERE ok = 0 ORDER BY id DESC LIMIT 10"""
                )
            ],
        }

    return jsonify(
        tab=tab,
        total_requests=total_requests,
        outcome={
            "in_channel": in_channel,
            "left": left,
            "removed": removed,
            "pending": pending,
            "unknown": unknown,
        },
        funnel=funnel,
        member_status=member_status,
        meta=meta,
    )


@app.post("/api/meta/retry")
def meta_retry():
    if not SETUP_KEY or request.args.get("key") != SETUP_KEY:
        abort(403)

    with db() as con:
        rows = con.execute(
            "SELECT id, tg_user_id, event_id, payload FROM meta_log WHERE ok = 0 AND retries < 5"
        ).fetchall()

    succeeded = 0
    for row in rows:
        payload = json.loads(row["payload"])
        ok, error = post_to_meta(payload)
        with db() as con:
            con.execute(
                """UPDATE meta_log SET ok = ?, error = ?, retries = retries + 1
                   WHERE id = ?""",
                (1 if ok else 0, error, row["id"]),
            )
        succeeded += 1 if ok else 0

    return jsonify(retried=len(rows), succeeded=succeeded)


# ---------------------------------------------------------------------------
# Pages / health / Telegram webhook setup
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    try:
        with db() as con:
            con.execute("SELECT 1").fetchone()
        return jsonify({"status": "ok", "database": "connected"})
    except Exception:
        app.logger.exception("Health check failed")
        return jsonify({"status": "error", "database": "disconnected"}), 500


@app.get("/")
def landing():
    return render_template("index.html", pixel_id=PIXEL_ID)


@app.get("/report")
def report():
    if not SETUP_KEY or request.args.get("key") != SETUP_KEY:
        abort(403)
    return render_template("report.html", key=SETUP_KEY)


@app.get("/setup")
def setup():
    if not SETUP_KEY or request.args.get("key") != SETUP_KEY:
        abort(403)
    if not WEBHOOK_SECRET:
        return jsonify({"ok": False, "error": "WEBHOOK_SECRET is not configured"}), 500
    if not PUBLIC_URL.startswith("https://"):
        return jsonify({"ok": False, "error": "PUBLIC_URL must be the public HTTPS Railway URL"}), 400

    ok, result, error = telegram_api(
        "setWebhook",
        {
            "url": f"{PUBLIC_URL}/telegram/webhook",
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": ["chat_join_request", "chat_member"],
        },
    )
    if not ok:
        return jsonify({"ok": False, "error": error}), 502
    return jsonify({"ok": True, "telegram": result})


@app.get("/api/config-check")
def config_check():
    # Does not reveal secret values.
    return jsonify({
        "bot_token_set": bool(BOT_TOKEN),
        "channel_id_set": bool(CHANNEL_ID),
        "pixel_id_set": bool(PIXEL_ID),
        "capi_token_set": bool(CAPI_TOKEN),
        "public_url_set": bool(PUBLIC_URL),
        "webhook_secret_set": bool(WEBHOOK_SECRET),
        "setup_key_set": bool(SETUP_KEY),
        "database_path_set": bool(DB_PATH),
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
