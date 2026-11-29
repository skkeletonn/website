"""Storage layer for the Wifiskeleton Drive archive.

One SQL implementation, two backends:
  * Postgres when DATABASE_URL is set (durable on Render)
  * SQLite file in FLP_DATA_DIR (default ./data) for local development

Old JSON files from the previous version (drive_users.json etc.) are imported
into SQLite automatically the first time it is created, so nothing is lost.

Tables
  drive_users      accounts (+ profile, role, google link)
  drive_requests   suggested changes (name / cover / soundcloud / about / ...)
  drive_votes      community up/down votes on pending suggestions
  drive_ledger     every point ever awarded (powers weekly/monthly boards)
  drive_history    accepted changes, per project, with old + new value
  drive_overrides  accepted values merged over flps_data.py
  drive_file_ids   per-project Google Drive file ids
"""

import os
import re
import json
import sqlite3
import logging
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

try:
    from werkzeug.security import generate_password_hash, check_password_hash
except ImportError:  # pragma: no cover
    def generate_password_hash(pw):
        return "plain:" + pw

    def check_password_hash(h, pw):
        return h == "plain:" + pw

logger = logging.getLogger(__name__)

DATA_DIR = os.environ.get("FLP_DATA_DIR", "data")
os.makedirs(DATA_DIR, exist_ok=True)
SQLITE_PATH = os.path.join(DATA_DIR, "drive.sqlite3")

_lock = threading.RLock()

try:
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool
    DATABASE_URL = os.environ.get("DATABASE_URL")
except ImportError:  # pragma: no cover
    psycopg2 = None
    DATABASE_URL = None

_pool = None
USE_PG = False

if psycopg2 and DATABASE_URL:
    try:
        _pool = psycopg2.pool.ThreadedConnectionPool(
            1, 5, DATABASE_URL, sslmode=os.environ.get("DATABASE_SSLMODE", "require"), connect_timeout=5
        )
        USE_PG = True
    except Exception as e:  # pragma: no cover
        logger.warning(f"Drive store: Postgres unavailable ({e}), using SQLite")


# ---------------------------------------------------------------------------
# Tiny DB layer. Queries are written with ? placeholders for both backends.
# ---------------------------------------------------------------------------

def _now():
    return datetime.utcnow().isoformat(timespec="seconds")


def _norm(row):
    if row is None:
        return None
    out = {}
    for k, v in dict(row).items():
        out[k] = v.isoformat(timespec="seconds") if isinstance(v, datetime) else v
    return out


@contextmanager
def _conn():
    if USE_PG:
        conn = _pool.getconn()
        broken = False
        try:
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                broken = True
            raise
        finally:
            if getattr(conn, "closed", 0):
                broken = True
            _pool.putconn(conn, close=broken)
    else:
        conn = sqlite3.connect(SQLITE_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _exec(conn, sql, params=()):
    if USE_PG:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(sql.replace("?", "%s"), params)
    else:
        cur = conn.execute(sql, params)
    return cur


def _all(sql, params=()):
    with _conn() as c:
        cur = _exec(c, sql, params)
        return [_norm(r) for r in cur.fetchall()]


def _one(sql, params=()):
    with _conn() as c:
        return _norm(_exec(c, sql, params).fetchone())


def _run(sql, params=()):
    with _conn() as c:
        cur = _exec(c, sql, params)
        return cur.rowcount


def _insert(sql, params=()):
    """INSERT that returns the new integer id."""
    with _conn() as c:
        if USE_PG:
            cur = _exec(c, sql + " RETURNING id", params)
            return cur.fetchone()["id"]
        return _exec(c, sql, params).lastrowid


# ---------------------------------------------------------------------------
# Schema + migrations
# ---------------------------------------------------------------------------

def _init():
    pk = "SERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    stamp = "TIMESTAMP" if USE_PG else "TEXT"
    ddl = [
        f"""CREATE TABLE IF NOT EXISTS drive_users (
            uid TEXT PRIMARY KEY, username TEXT NOT NULL, password_hash TEXT NOT NULL DEFAULT '',
            points INT NOT NULL DEFAULT 0, created_at {stamp} NOT NULL)""",
        f"""CREATE TABLE IF NOT EXISTS drive_requests (
            id {pk}, flp_id TEXT NOT NULL, kind TEXT NOT NULL, value TEXT, notes TEXT,
            status TEXT NOT NULL DEFAULT 'pending', user_uid TEXT, username TEXT,
            points INT NOT NULL DEFAULT 0, created_at {stamp} NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS drive_overrides (
            flp_id TEXT PRIMARY KEY, name TEXT, cover TEXT, soundcloud TEXT,
            has_instrumental BOOLEAN, updated_at TEXT)""",
        "CREATE TABLE IF NOT EXISTS drive_file_ids (flp_id TEXT PRIMARY KEY, drive_id TEXT NOT NULL)",
        f"""CREATE TABLE IF NOT EXISTS drive_ledger (
            id {pk}, user_uid TEXT NOT NULL, points INT NOT NULL, reason TEXT,
            flp_id TEXT, request_id INT, created_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS drive_votes (
            request_id INT NOT NULL, user_uid TEXT NOT NULL, value INT NOT NULL,
            PRIMARY KEY (request_id, user_uid))""",
        f"""CREATE TABLE IF NOT EXISTS drive_history (
            id {pk}, flp_id TEXT NOT NULL, kind TEXT NOT NULL, old_value TEXT, new_value TEXT,
            author_uid TEXT, author_name TEXT, reviewer TEXT, request_id INT, created_at TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS ix_ledger_user ON drive_ledger (user_uid)",
        "CREATE INDEX IF NOT EXISTS ix_ledger_flp ON drive_ledger (flp_id)",
        "CREATE INDEX IF NOT EXISTS ix_ledger_time ON drive_ledger (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_req_flp ON drive_requests (flp_id)",
        "CREATE INDEX IF NOT EXISTS ix_hist_flp ON drive_history (flp_id)",
    ]
    new_cols = {
        "drive_users": {
            "bio": "TEXT", "avatar": "TEXT", "email": "TEXT", "google_sub": "TEXT",
            "role": "TEXT", "name_changed_at": "TEXT",
        },
        "drive_requests": {"reviewer": "TEXT", "reviewed_at": "TEXT", "reason": "TEXT", "old_value": "TEXT"},
        "drive_overrides": {"about": "TEXT", "credits": "TEXT"},
    }
    with _conn() as c:
        if USE_PG:
            first_run = _exec(c, "SELECT to_regclass('drive_ledger') AS t").fetchone()["t"] is None
        else:
            first_run = not _exec(c, "SELECT 1 FROM sqlite_master WHERE name = 'drive_ledger'").fetchone()
        for stmt in ddl:
            _exec(c, stmt)
        if first_run:
            # The old system paid points at submission. Requests still pending from
            # then were already paid, so they must not pay a second time on approval.
            _exec(c, "UPDATE drive_requests SET points = 0 WHERE status = 'pending'")
    for table, cols in new_cols.items():
        for col, typ in cols.items():
            try:
                with _conn() as c:
                    if USE_PG:
                        _exec(c, f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {typ}")
                    else:
                        have = [r["name"] for r in _exec(c, f"PRAGMA table_info({table})").fetchall()]
                        if col not in have:
                            _exec(c, f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            except Exception as e:
                logger.error(f"Drive store: migration {table}.{col} failed: {e}")
    try:
        with _conn() as c:
            _exec(c, "CREATE UNIQUE INDEX IF NOT EXISTS ux_users_google ON drive_users (google_sub)")
    except Exception as e:
        logger.warning(f"Drive store: google index skipped: {e}")

    _import_json_once()
    _backfill_ledger()


def _import_json_once():
    """SQLite only: pull data from the old JSON files into a fresh database."""
    if USE_PG:
        return
    if _one("SELECT 1 AS x FROM drive_users LIMIT 1") or _one("SELECT 1 AS x FROM drive_requests LIMIT 1"):
        return

    def load(name, default):
        try:
            with open(os.path.join(DATA_DIR, name), "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    users = load("drive_users.json", {})
    for u in users.values():
        _run("INSERT INTO drive_users (uid, username, password_hash, points, created_at) VALUES (?,?,?,?,?)",
             (u["uid"], u["username"], u.get("password_hash", ""), u.get("points", 0),
              u.get("created_at") or _now()))
    for r in load("drive_requests.json", []):
        _run("""INSERT INTO drive_requests (id, flp_id, kind, value, notes, status, user_uid, username, points, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
             (r.get("id"), r.get("flp_id"), r.get("kind"), r.get("value"), r.get("notes"),
              r.get("status", "pending"), r.get("user_uid"), r.get("username"), r.get("points", 0),
              r.get("created_at") or _now()))
    for flp_id, ov in load("drive_overrides.json", {}).items():
        save_override(flp_id, ov)
    ids = load("drive_file_ids.json", {})
    if ids:
        set_drive_file_ids(ids)
    if users:
        logger.info(f"Drive store: imported {len(users)} users from JSON")


def _backfill_ledger():
    """Accounts from before the ledger existed get one 'legacy' row so the
    all-time board is unchanged. It is dated to when the account was made."""
    rows = _all("""SELECT uid, points, created_at FROM drive_users
                   WHERE points > 0 AND uid NOT IN (SELECT DISTINCT user_uid FROM drive_ledger)""")
    for r in rows:
        _run("INSERT INTO drive_ledger (user_uid, points, reason, created_at) VALUES (?,?,?,?)",
             (r["uid"], r["points"], "legacy", str(r["created_at"]).replace(" ", "T")[:19]))


# ---------------------------------------------------------------------------
# Ranks
# ---------------------------------------------------------------------------

RANKS = [(0, "Newcomer"), (30, "Contributor"), (120, "Curator"), (400, "Archivist"), (1000, "Keeper")]


def rank_for(points):
    name = RANKS[0][1]
    for floor, label in RANKS:
        if points >= floor:
            name = label
    return name


def next_rank(points):
    for floor, label in RANKS:
        if points < floor:
            return {"name": label, "at": floor, "needs": floor - points}
    return None


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

RESERVED_NAMES = {"admin", "administrator", "vadrifts", "skeleton", "wifiskeleton", "system",
                  "moderator", "mod", "staff", "support", "deleted user", "anonymous"}
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,24}$")
NAME_COOLDOWN_DAYS = 30


def validate_username(username):
    username = (username or "").strip()
    if not USERNAME_RE.match(username):
        return None, "Usernames are 3–24 characters: letters, numbers, dots, dashes, underscores."
    if username.lower() in RESERVED_NAMES:
        return None, "That username is reserved."
    return username, None


def _public(row):
    """User row -> dict safe to hand to templates (no hash, no email)."""
    if not row:
        return None
    pts = row.get("points") or 0
    return {
        "uid": row["uid"],
        "username": row["username"],
        "points": pts,
        "bio": row.get("bio") or "",
        "avatar": row.get("avatar") or "",
        "role": row.get("role") or "member",
        "rank": rank_for(pts),
        "created_at": row.get("created_at"),
        "has_password": bool(row.get("password_hash")),
        "has_google": bool(row.get("google_sub")),
        "name_changed_at": row.get("name_changed_at"),
    }


_USER_COLS = "uid, username, password_hash, points, created_at, bio, avatar, email, google_sub, role, name_changed_at"


def _username_taken(username, except_uid=None):
    row = _one("SELECT uid FROM drive_users WHERE LOWER(username) = LOWER(?)", (username,))
    return bool(row and row["uid"] != except_uid)


def register_user(username, password=None, google=None):
    """Create an account. Returns (user, error). `google` = {sub, email, picture}."""
    username, err = validate_username(username)
    if err:
        return None, err
    if not google:
        if not password or len(password) < 8:
            return None, "Password needs at least 8 characters."
        if len(password) > 200:
            return None, "Password is too long."
    uid = secrets.token_urlsafe(16)
    with _lock:
        if _username_taken(username):
            return None, "That username is taken."
        try:
            _run(
                """INSERT INTO drive_users (uid, username, password_hash, points, created_at,
                                            avatar, email, google_sub, role)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (uid, username, generate_password_hash(password) if password else "", 0, _now(),
                 (google or {}).get("picture") or "", (google or {}).get("email") or "",
                 (google or {}).get("sub"), "member"),
            )
        except Exception as e:
            logger.error(f"Drive store: register_user failed: {e}")
            return None, "Could not create account. Try again."
    return get_user(uid), None


def verify_user(username, password):
    """Check credentials. Accepts username (any case). Returns user or None."""
    username = (username or "").strip()[:60]
    row = _one(f"SELECT {_USER_COLS} FROM drive_users WHERE LOWER(username) = LOWER(?) ORDER BY created_at LIMIT 1",
               (username,))
    if not row or not row.get("password_hash"):
        return None
    try:
        ok = check_password_hash(row["password_hash"], password or "")
    except Exception:
        ok = False
    return _public(row) if ok else None


def get_user(uid):
    if not uid:
        return None
    return _public(_one(f"SELECT {_USER_COLS} FROM drive_users WHERE uid = ?", (uid,)))


def get_user_by_name(username):
    row = _one(f"SELECT {_USER_COLS} FROM drive_users WHERE LOWER(username) = LOWER(?) ORDER BY created_at LIMIT 1",
               ((username or "").strip(),))
    return _public(row)


def get_user_by_google(sub):
    if not sub:
        return None
    return _public(_one(f"SELECT {_USER_COLS} FROM drive_users WHERE google_sub = ?", (sub,)))


def link_google(uid, sub, email=""):
    with _lock:
        other = _one("SELECT uid FROM drive_users WHERE google_sub = ?", (sub,))
        if other and other["uid"] != uid:
            return False, "That Google account is already linked to another profile."
        _run("UPDATE drive_users SET google_sub = ?, email = ? WHERE uid = ?", (sub, email or "", uid))
    return True, None


def unlink_google(uid):
    user = get_user(uid)
    if not user or not user["has_password"]:
        return False, "Set a password first so you can still log in."
    _run("UPDATE drive_users SET google_sub = NULL WHERE uid = ?", (uid,))
    return True, None


def update_profile(uid, bio=None, avatar=None):
    if bio is not None:
        _run("UPDATE drive_users SET bio = ? WHERE uid = ?", (bio, uid))
    if avatar is not None:
        _run("UPDATE drive_users SET avatar = ? WHERE uid = ?", (avatar, uid))


def rename_user(uid, new_name):
    new_name, err = validate_username(new_name)
    if err:
        return None, err
    user = get_user(uid)
    if not user:
        return None, "Account not found."
    if new_name == user["username"]:
        return user, None
    if user["name_changed_at"]:
        try:
            last = datetime.fromisoformat(str(user["name_changed_at"]))
            wait = last + timedelta(days=NAME_COOLDOWN_DAYS) - datetime.utcnow()
            if wait.total_seconds() > 0:
                return None, f"You can change your username again in {wait.days + 1} day(s)."
        except ValueError:
            pass
    with _lock:
        if _username_taken(new_name, except_uid=uid):
            return None, "That username is taken."
        _run("UPDATE drive_users SET username = ?, name_changed_at = ? WHERE uid = ?", (new_name, _now(), uid))
        _run("UPDATE drive_requests SET username = ? WHERE user_uid = ?", (new_name, uid))
        _run("UPDATE drive_history SET author_name = ? WHERE author_uid = ?", (new_name, uid))
    return get_user(uid), None


def change_password(uid, current, new):
    row = _one(f"SELECT {_USER_COLS} FROM drive_users WHERE uid = ?", (uid,))
    if not row:
        return False, "Account not found."
    if row.get("password_hash"):
        if not check_password_hash(row["password_hash"], current or ""):
            return False, "Current password is wrong."
    if not new or len(new) < 8:
        return False, "New password needs at least 8 characters."
    if len(new) > 200:
        return False, "Password is too long."
    _run("UPDATE drive_users SET password_hash = ? WHERE uid = ?", (generate_password_hash(new), uid))
    return True, None


def delete_user(uid):
    with _lock:
        _run("DELETE FROM drive_votes WHERE user_uid = ?", (uid,))
        _run("DELETE FROM drive_ledger WHERE user_uid = ?", (uid,))
        _run("UPDATE drive_requests SET user_uid = NULL, username = 'deleted user' WHERE user_uid = ?", (uid,))
        _run("UPDATE drive_history SET author_uid = NULL, author_name = 'deleted user' WHERE author_uid = ?", (uid,))
        _run("DELETE FROM drive_users WHERE uid = ?", (uid,))


def set_role(username, role):
    if role not in ("member", "editor"):
        return False
    return _run("UPDATE drive_users SET role = ? WHERE LOWER(username) = LOWER(?)", (role, username)) > 0


def list_staff():
    return [_public(r) for r in _all(
        f"SELECT {_USER_COLS} FROM drive_users WHERE role = 'editor' ORDER BY username")]


def user_stats(uid):
    rows = _all("SELECT status, COUNT(*) AS n FROM drive_requests WHERE user_uid = ? GROUP BY status", (uid,))
    by = {r["status"]: r["n"] for r in rows}
    user = get_user(uid)
    pts = user["points"] if user else 0
    ahead = _one("SELECT COUNT(*) AS n FROM drive_users WHERE points > ?", (pts,))["n"]
    return {
        "approved": by.get("approved", 0),
        "pending": by.get("pending", 0),
        "rejected": by.get("rejected", 0),
        "position": (ahead + 1) if pts > 0 else None,
        "next": next_rank(pts),
    }


# ---------------------------------------------------------------------------
# Overrides + file ids
# ---------------------------------------------------------------------------

def get_overrides():
    """{flp_id: {name, cover, soundcloud, has_instrumental, about, credits}} with unset fields omitted."""
    out = {}
    for r in _all("SELECT flp_id, name, cover, soundcloud, has_instrumental, about, credits FROM drive_overrides"):
        ov = {}
        for k in ("name", "cover", "soundcloud", "about"):
            if r.get(k):
                ov[k] = r[k]
        if r.get("has_instrumental") is not None:
            ov["has_instrumental"] = bool(r["has_instrumental"])
        if r.get("credits"):
            try:
                ov["credits"] = json.loads(r["credits"])
            except ValueError:
                pass
        out[r["flp_id"]] = ov
    return out


def save_override(flp_id, data):
    """Merge fields into one project's override. None values are ignored."""
    with _lock:
        cur = get_overrides().get(flp_id, {})
        merged = dict(cur)
        for k in ("name", "cover", "soundcloud", "about", "has_instrumental", "credits"):
            if k in data and data[k] is not None:
                merged[k] = data[k]
        credits = json.dumps(merged["credits"]) if merged.get("credits") else None
        hi = merged.get("has_instrumental")
        hi = None if hi is None else bool(hi)
        existing = _one("SELECT flp_id FROM drive_overrides WHERE flp_id = ?", (flp_id,))
        vals = (merged.get("name"), merged.get("cover"), merged.get("soundcloud"), hi,
                merged.get("about"), credits, _now())
        if existing:
            _run("""UPDATE drive_overrides SET name=?, cover=?, soundcloud=?, has_instrumental=?,
                    about=?, credits=?, updated_at=? WHERE flp_id=?""", vals + (flp_id,))
        else:
            _run("""INSERT INTO drive_overrides (name, cover, soundcloud, has_instrumental, about, credits,
                    updated_at, flp_id) VALUES (?,?,?,?,?,?,?,?)""", vals + (flp_id,))
    return True


def delete_override(flp_id):
    _run("DELETE FROM drive_overrides WHERE flp_id = ?", (flp_id,))
    return True


def get_drive_file_ids():
    return {r["flp_id"]: r["drive_id"] for r in _all("SELECT flp_id, drive_id FROM drive_file_ids")}


def set_drive_file_ids(mapping):
    with _lock:
        _run("DELETE FROM drive_file_ids")
        for flp_id, drive_id in mapping.items():
            _run("INSERT INTO drive_file_ids (flp_id, drive_id) VALUES (?,?)", (flp_id, drive_id))
    return True


def set_drive_file_id(flp_id, drive_id):
    with _lock:
        _run("DELETE FROM drive_file_ids WHERE flp_id = ?", (flp_id,))
        _run("INSERT INTO drive_file_ids (flp_id, drive_id) VALUES (?,?)", (flp_id, drive_id))
    return True


def delete_drive_file_id(flp_id):
    _run("DELETE FROM drive_file_ids WHERE flp_id = ?", (flp_id,))
    return True


# ---------------------------------------------------------------------------
# Requests (suggested changes) + votes
# ---------------------------------------------------------------------------

_REQ_SELECT = """
    SELECT r.id, r.flp_id, r.kind, r.value, r.notes, r.status, r.user_uid, r.username, r.points,
           r.created_at, r.reviewer, r.reviewed_at, r.reason, r.old_value,
           u.avatar AS author_avatar, u.role AS author_role,
           COALESCE((SELECT SUM(v.value) FROM drive_votes v WHERE v.request_id = r.id), 0) AS score
    FROM drive_requests r LEFT JOIN drive_users u ON u.uid = r.user_uid
"""


def add_request(flp_id, kind, value, notes, user_uid, username, points, old_value=None):
    return _insert(
        """INSERT INTO drive_requests (flp_id, kind, value, notes, status, user_uid, username, points,
                                       created_at, old_value)
           VALUES (?,?,?,?,'pending',?,?,?,?,?)""",
        (flp_id, kind, value, notes, user_uid, username, points, _now(), old_value),
    )


def find_pending_duplicate(flp_id, kind, value):
    return _one(
        "SELECT id, user_uid FROM drive_requests WHERE flp_id = ? AND kind = ? AND status = 'pending' "
        "AND LOWER(value) = LOWER(?) LIMIT 1", (flp_id, kind, value))


def get_request(rid):
    return _one(_REQ_SELECT + " WHERE r.id = ?", (rid,))


def list_requests(status=None, flp_id=None, user_uid=None, limit=None, viewer_uid=None):
    """Requests newest first, each with `score` (net votes) and `my_vote` for viewer_uid."""
    clauses, params = [], []
    if status:
        clauses.append("r.status = ?")
        params.append(status)
    if flp_id:
        clauses.append("r.flp_id = ?")
        params.append(flp_id)
    if user_uid:
        clauses.append("r.user_uid = ?")
        params.append(user_uid)
    sql = _REQ_SELECT
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY r.id DESC"
    if limit:
        sql += " LIMIT %d" % int(limit)
    rows = _all(sql, tuple(params))
    mine = {}
    if viewer_uid and rows:
        mine = {r["request_id"]: r["value"] for r in _all(
            "SELECT request_id, value FROM drive_votes WHERE user_uid = ?", (viewer_uid,))}
    for r in rows:
        r["my_vote"] = mine.get(r["id"], 0)
    return rows


def pending_counts():
    """{flp_id: number of pending suggestions} for the grid."""
    return {r["flp_id"]: r["n"] for r in _all(
        "SELECT flp_id, COUNT(*) AS n FROM drive_requests WHERE status = 'pending' GROUP BY flp_id")}


def total_requests():
    return _one("SELECT COUNT(*) AS n FROM drive_requests")["n"]


def set_request_status(rid, status, reviewer=None, reason=None):
    """Only moves a request that is still pending. Returns True if it changed."""
    return _run(
        "UPDATE drive_requests SET status = ?, reviewer = ?, reviewed_at = ?, reason = ? "
        "WHERE id = ? AND status = 'pending'", (status, reviewer, _now(), reason, rid)) > 0


def request_count_today(user_uid):
    since = (datetime.utcnow() - timedelta(hours=24)).isoformat(timespec="seconds")
    return _one("SELECT COUNT(*) AS n FROM drive_requests WHERE user_uid = ? AND created_at >= ?",
                (user_uid, since))["n"]


def cast_vote(rid, uid, value):
    """value: 1, -1, or 0 to clear. Returns the new net score."""
    with _lock:
        _run("DELETE FROM drive_votes WHERE request_id = ? AND user_uid = ?", (rid, uid))
        if value in (1, -1):
            _run("INSERT INTO drive_votes (request_id, user_uid, value) VALUES (?,?,?)", (rid, uid, value))
    return _one("SELECT COALESCE(SUM(value), 0) AS s FROM drive_votes WHERE request_id = ?", (rid,))["s"]


# ---------------------------------------------------------------------------
# Points, leaderboard, history
# ---------------------------------------------------------------------------

def award_points(user_uid, points, reason="", flp_id=None, request_id=None):
    if not points or not user_uid:
        return False
    with _lock:
        if not _one("SELECT uid FROM drive_users WHERE uid = ?", (user_uid,)):
            return False
        _run("UPDATE drive_users SET points = points + ? WHERE uid = ?", (points, user_uid))
        _run("INSERT INTO drive_ledger (user_uid, points, reason, flp_id, request_id, created_at) VALUES (?,?,?,?,?,?)",
             (user_uid, points, reason, flp_id, request_id, _now()))
    return True


def _since(period):
    if period == "week":
        return (datetime.utcnow() - timedelta(days=7)).isoformat(timespec="seconds")
    if period == "month":
        return (datetime.utcnow() - timedelta(days=30)).isoformat(timespec="seconds")
    return None


def get_leaderboard(period="all", page=1, per_page=10):
    """Returns {rows, total, page, pages}. Each row: rank, username, avatar, role, total, score, tier."""
    per_page = max(1, min(int(per_page), 50))
    since = _since(period)
    where, params = "", []
    if since:
        where, params = "WHERE l.created_at >= ?", [since]
    total = _one(f"SELECT COUNT(*) AS n FROM (SELECT l.user_uid FROM drive_ledger l {where} "
                 f"GROUP BY l.user_uid HAVING SUM(l.points) > 0) t", tuple(params))["n"]
    pages = max(1, -(-total // per_page))
    page = max(1, min(int(page), pages))
    offset = (page - 1) * per_page
    rows = _all(
        f"""SELECT u.username, u.avatar, u.role, u.points AS total, SUM(l.points) AS score
            FROM drive_ledger l JOIN drive_users u ON u.uid = l.user_uid {where}
            GROUP BY u.uid, u.username, u.avatar, u.role, u.points
            HAVING SUM(l.points) > 0
            ORDER BY SUM(l.points) DESC, u.username
            LIMIT {per_page} OFFSET {offset}""", tuple(params))
    for i, r in enumerate(rows):
        r["rank"] = offset + i + 1
        r["tier"] = rank_for(r["total"])
    return {"rows": rows, "total": total, "page": page, "pages": pages}


def top_scholars(flp_id, limit=5):
    rows = _all(
        """SELECT u.username, u.avatar, u.role, u.points AS total, SUM(l.points) AS score
           FROM drive_ledger l JOIN drive_users u ON u.uid = l.user_uid
           WHERE l.flp_id = ?
           GROUP BY u.uid, u.username, u.avatar, u.role, u.points
           HAVING SUM(l.points) > 0
           ORDER BY SUM(l.points) DESC, u.username LIMIT %d""" % int(limit), (flp_id,))
    for i, r in enumerate(rows):
        r["rank"] = i + 1
        r["tier"] = rank_for(r["total"])
    return rows


def add_history(flp_id, kind, old_value, new_value, author_uid, author_name, reviewer, request_id=None):
    return _insert(
        """INSERT INTO drive_history (flp_id, kind, old_value, new_value, author_uid, author_name,
                                      reviewer, request_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
        (flp_id, kind, old_value, new_value, author_uid, author_name, reviewer, request_id, _now()))


def get_history(flp_id=None, limit=20):
    if flp_id:
        return _all("SELECT * FROM drive_history WHERE flp_id = ? ORDER BY id DESC LIMIT %d" % int(limit), (flp_id,))
    return _all("SELECT * FROM drive_history ORDER BY id DESC LIMIT %d" % int(limit))


_init()
