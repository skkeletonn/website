"""Storage layer for the Wifiskeleton Drive archive.

Uses Postgres (DATABASE_URL) when available - durable across Render restarts -
and falls back to JSON files in data/ for local development.

Tables (Postgres):
  drive_users    - registered accounts (username + hashed password + points)
  drive_requests - submitted name/cover/soundcloud requests
  drive_points   - legacy per-client points (kept for migration safety)
  drive_overrides- approved changes merged over flps_data.py (incl. "verified")
  drive_notifications - per-user inbox (owner gets suggestion alerts)

Users have a role: "user" (default) or "owner" (set from env by ensure_owner).
"""

import os
import re
import json
import logging
import threading
import time
import secrets
import mimetypes
from datetime import datetime, timedelta

try:
    from werkzeug.security import generate_password_hash, check_password_hash
except ImportError:
    def generate_password_hash(pw):
        return "plain:" + pw

    def check_password_hash(h, pw):
        return h == "plain:" + pw

logger = logging.getLogger(__name__)

DATA_DIR = os.environ.get("FLP_DATA_DIR", "data")
# Audio extensions accepted for instrumental uploads (matches main.py).
_AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac"}
if not os.path.exists(DATA_DIR):
    os.makedirs(DATA_DIR, exist_ok=True)

_lock = threading.Lock()

try:
    import psycopg2
    DATABASE_URL = os.environ.get("DATABASE_URL")
except ImportError:
    psycopg2 = None
    DATABASE_URL = None

_pg_available = False
if psycopg2 and DATABASE_URL:
    try:
        # Retry the initial connection: a single transient failure (DB still
        # spinning up, a network blip, sslmode hiccup) must NOT permanently
        # switch the whole app to ephemeral JSON storage — that silently wipes
        # all data on the next deploy. Retry with backoff before giving up.
        _conn = None
        for _pg_attempt in range(6):
            try:
                _conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                break
            except Exception as _e:
                logger.warning(
                    f"Drive store: Postgres connect attempt {_pg_attempt + 1}/6 failed ({_e}); retrying in 3s...")
                time.sleep(3)
        if not _conn:
            raise RuntimeError("Postgres unreachable after 6 connect attempts")
        _cur = _conn.cursor()
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_users (
                uid            TEXT PRIMARY KEY,
                username       TEXT NOT NULL,
                password_hash  TEXT NOT NULL,
                points         INT NOT NULL DEFAULT 0,
                created_at     TIMESTAMP NOT NULL
            )
        """)
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_requests (
                id          SERIAL PRIMARY KEY,
                flp_id      TEXT NOT NULL,
                kind        TEXT NOT NULL,
                value       TEXT,
                notes       TEXT,
                status      TEXT NOT NULL DEFAULT 'pending',
                user_uid    TEXT,
                username    TEXT,
                points      INT NOT NULL DEFAULT 0,
                extra       TEXT,
                created_at  TIMESTAMP NOT NULL
            )
        """)
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_points (
                uid        TEXT PRIMARY KEY,
                username   TEXT NOT NULL,
                points     INT NOT NULL DEFAULT 0,
                updated_at TIMESTAMP NOT NULL
            )
        """)
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_overrides (
                flp_id           TEXT PRIMARY KEY,
                name             TEXT,
                cover            TEXT,
                soundcloud       TEXT,
                about            TEXT,
                lyrics           TEXT,
                instrumental_url TEXT,
                instrumental_filename TEXT,
                vocals_url       TEXT,
                vocals_filename  TEXT,
                has_instrumental BOOLEAN,
                has_vocals       BOOLEAN,
                verified         BOOLEAN,
                alt_titles       TEXT,
                soundcloud_links TEXT,
                soundcloud_tracks TEXT,
                primary_track_cover TEXT,
                updated_at       TIMESTAMP NOT NULL
            )
        """)
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_file_ids (
                flp_id   TEXT PRIMARY KEY,
                drive_id TEXT NOT NULL
            )
        """)
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'user'")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS display_name TEXT")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS username_changed_at TIMESTAMP")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS display_name_changed_at TIMESTAMP")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS bio TEXT")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS links TEXT")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS avatar BYTEA")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS avatar_v BIGINT NOT NULL DEFAULT 0")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS profile_done BOOLEAN NOT NULL DEFAULT FALSE")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS google_id TEXT")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS email TEXT")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS verified_sc TEXT")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS discord_id TEXT")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS discord_username TEXT")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS discord_review BOOLEAN NOT NULL DEFAULT FALSE")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS totp_secret TEXT")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS totp_verified BOOLEAN NOT NULL DEFAULT FALSE")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS avatar_approved BOOLEAN NOT NULL DEFAULT FALSE")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE")
        _cur.execute("ALTER TABLE drive_users ADD COLUMN IF NOT EXISTS verified BOOLEAN NOT NULL DEFAULT FALSE")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS verified BOOLEAN")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS about TEXT")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS lyrics TEXT")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS instrumental_url TEXT")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS instrumental_filename TEXT")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS vocals_url TEXT")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS vocals_filename TEXT")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS has_vocals BOOLEAN")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS alt_titles TEXT")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS soundcloud_links TEXT")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS soundcloud_tracks TEXT")
        _cur.execute("ALTER TABLE drive_overrides ADD COLUMN IF NOT EXISTS primary_track_cover TEXT")
        _cur.execute("ALTER TABLE drive_requests ADD COLUMN IF NOT EXISTS extra TEXT")
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_notifications (
                id         SERIAL PRIMARY KEY,
                user_uid   TEXT NOT NULL,
                kind       TEXT NOT NULL,
                title      TEXT NOT NULL,
                body       TEXT,
                link       TEXT,
                is_read    BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMP NOT NULL
            )
        """)
        _cur.execute("CREATE INDEX IF NOT EXISTS drive_notifications_user ON drive_notifications (user_uid, id DESC)")
        # ---- comments ----
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_comments (
                id          SERIAL PRIMARY KEY,
                flp_id      TEXT NOT NULL,
                user_uid    TEXT,
                username    TEXT,
                body        TEXT NOT NULL,
                created_at  TIMESTAMP NOT NULL
            )
        """)
        _cur.execute("CREATE INDEX IF NOT EXISTS drive_comments_flp ON drive_comments (flp_id, id DESC)")
        # ---- follows (tracks and users share one table) ----
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_follows (
                id          SERIAL PRIMARY KEY,
                follower_uid TEXT,
                target_type TEXT NOT NULL,
                target_id   TEXT NOT NULL,
                created_at  TIMESTAMP NOT NULL,
                UNIQUE (follower_uid, target_type, target_id)
            )
        """)
        _cur.execute("CREATE INDEX IF NOT EXISTS drive_follows_target ON drive_follows (target_type, target_id)")
        # ---- changelog (Genius-style "what changed" feed) ----
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_changelog (
                id          SERIAL PRIMARY KEY,
                flp_id      TEXT NOT NULL,
                user_uid    TEXT,
                username    TEXT,
                kind        TEXT NOT NULL,
                detail      TEXT,
                created_at  TIMESTAMP NOT NULL
            )
        """)
        _cur.execute("CREATE INDEX IF NOT EXISTS drive_changelog_flp ON drive_changelog (flp_id, id DESC)")
        # ---- avatar moderation flags ----
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_avatar_flags (
                uid      TEXT PRIMARY KEY,
                flagged BOOLEAN NOT NULL DEFAULT FALSE,
                reason   TEXT
            )
        """)
        # Instrumental audio stored as BYTEA so the files survive Render's
        # ephemeral disk (wiped on every redeploy). The disk path is only a
        # local-dev fallback when Postgres is unavailable.
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_instrumental_files (
                flp_id     TEXT PRIMARY KEY,
                filename  TEXT NOT NULL,
                mimetype  TEXT,
                size      INT NOT NULL,
                github_url TEXT,
                created_at TIMESTAMP NOT NULL
            )
        """)
        # Vocals stored as BYTEA (durable). Unlike instrumentals (one per FLP),
        # a folder can contain multiple vocal stems, so this table allows many
        # rows per flp_id. Uses an auto-increment id as PK; flp_id is indexed.
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_vocals_files (
                id         SERIAL PRIMARY KEY,
                flp_id     TEXT NOT NULL,
                filename  TEXT NOT NULL,
                mimetype  TEXT,
                size      INT NOT NULL,
                github_url TEXT,
                created_at TIMESTAMP NOT NULL
            )
        """)
        # Migration for existing DBs: the old table used flp_id as PK (one row
        # per FLP). Add an id column with a proper sequence, drop the old PK,
        # re-key on id, and index flp_id so multiple vocal stems per FLP are
        # supported. Each step is kept simple and separate so a failure in one
        # doesn't block the rest. SERIAL is NOT used in ALTER TABLE (it's only
        # valid in CREATE TABLE) - we build the sequence explicitly.
        try:
            _cur.execute("ALTER TABLE drive_vocals_files ADD COLUMN IF NOT EXISTS id INTEGER")
            _cur.execute("CREATE SEQUENCE IF NOT EXISTS drive_vocals_files_id_seq")
            _cur.execute("ALTER TABLE drive_vocals_files ALTER COLUMN id SET DEFAULT nextval('drive_vocals_files_id_seq')")
            # Existing rows have NULL id (column was just added). Populate them
            # from the sequence BEFORE setting NOT NULL, otherwise SET NOT NULL
            # fails and the whole migration rolls back (leaving flp_id as PK).
            _cur.execute("UPDATE drive_vocals_files SET id = nextval('drive_vocals_files_id_seq') WHERE id IS NULL")
            _cur.execute("ALTER TABLE drive_vocals_files ALTER COLUMN id SET NOT NULL")
            _cur.execute("ALTER TABLE drive_vocals_files DROP CONSTRAINT IF EXISTS drive_vocals_files_pkey")
            _cur.execute("ALTER TABLE drive_vocals_files ADD PRIMARY KEY (id)")
            _cur.execute("CREATE INDEX IF NOT EXISTS drive_vocals_files_flp_id_idx ON drive_vocals_files(flp_id)")
            _conn.commit()
            logger.info("Drive store: vocals table migrated to multi-row schema")
        except Exception as e:
            logger.error(f"Drive store: vocals table migration FAILED: {e}")
            _conn.rollback()
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_vocal_names (
                flp_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                original_name TEXT NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY (flp_id, filename)
            )
        """)
        _conn.commit()
        _cur.close()
        _conn.close()
        _pg_available = True
        logger.info("Drive store: Postgres ready (durable storage active)")
    except Exception as e:
        logger.error(f"Drive store: Postgres unavailable ({e}); falling back to ephemeral JSON")
        logger.error(
            "*** CRITICAL: Postgres is unreachable. ALL data (accounts, points, "
            "requests, overrides, comments, instrumentals) is being stored in "
            "EPHEMERAL JSON files that WILL BE WIPED on every restart/redeploy. "
            "Reconnect the database and redeploy immediately to avoid data loss. ***"
        )


# Persistent connection pool. Opening a new Postgres connection per query
# means a full TLS handshake for every read/write — with a remote database
# (Supabase) that's tens of ms each, which multiplied into dozens of calls
# per page load made the whole site feel very slow. A small thread-safe
# pool keeps connections alive and reuses them.
_pg_pool = None
if _pg_available:
    try:
        from psycopg2.pool import ThreadedConnectionPool
        _pg_pool = ThreadedConnectionPool(
            minconn=2, maxconn=10,
            dsn=DATABASE_URL,
            sslmode="require",
        )
        logger.info("Drive store: connection pool initialized")
    except Exception as e:
        logger.warning(f"Drive store: connection pool failed ({e}); falling back to per-call connects")


def _get_conn(retries=4, base_delay=0.6):
    """Return a live Postgres connection, retrying through transient outages.

    Supabase periodically restarts/restarts its pooler, which kills pooled
    connections ("SSL connection has been closed unexpectedly") and rejects
    new ones during maintenance windows ("Hot standby mode is disabled"). A
    single attempt would fail every op during those brief blips, so we:
      1. Try the pool, validating the connection is still open (discard dead ones).
      2. Fall back to a fresh connect, retrying with backoff to ride out
         the maintenance window.
    Raises the last error after retries are exhausted.
    """
    last_err = None
    for attempt in range(retries):
        # 1. Try a pooled connection, but only if it's still alive.
        if _pg_pool is not None:
            try:
                conn = _pg_pool.getconn()
                # A pooled connection can be dead (server restarted) - discard it.
                if conn.closed == 0:
                    return conn
                _pg_pool.putconn(conn, close=True)  # throw away the dead one
            except Exception:
                pass
        # 2. Fresh connect with backoff (handles maintenance windows).
        try:
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            return conn
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(base_delay * (attempt + 1))
    raise last_err


def _put_conn(conn):
    """Return a connection to the pool, discarding it if it's dead/broken."""
    if _pg_pool is not None:
        try:
            # Only reuse healthy connections; a connection that errored mid-query
            # (server restarted) would poison the pool for every later request.
            if conn.closed == 0:
                _pg_pool.putconn(conn)
                return
            _pg_pool.putconn(conn, close=True)
            return
        except Exception:
            pass
    try:
        conn.close()
    except Exception:
        pass


def _pg_retry_op(op_fn, max_retries=3):
    """Run a PG operation function with retry on transient SSL/connection errors.

    Supabase periodically drops connections mid-query (SSL SYSCALL EOF,
    "connection has been closed"). Retry with backoff so a brief blip doesn't
    surface as an empty result to the user.
    """
    for attempt in range(max_retries):
        try:
            return op_fn()
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            msg = str(e)
            if any(x in msg for x in ["SSL SYSCALL", "EOF", "closed unexpectedly", "Hot standby"]):
                if attempt < max_retries - 1:
                    logger.warning(
                        f"Drive store: transient PG error, retry {attempt+1}/{max_retries}: {msg}")
                    time.sleep(0.8 * (attempt + 1))
                    continue
            raise
        except Exception:
            raise
    return None


# Short-TTL in-memory cache for read-heavy, rarely-changing data. Every
# page load calls get_overrides() and get_drive_file_ids(); each is a
# separate round-trip to a remote database (Supabase). Caching them cuts
# most of the per-page DB latency. Writes (save_override,
# set_drive_file_ids) invalidate the cache so edits stay instant.
_CACHE_TTL = 30  # seconds
_cache = {}  # key -> (expires_at, value)
_cache_lock = threading.Lock()


def _cache_get(key):
    with _cache_lock:
        entry = _cache.get(key)
        if entry and entry[0] > time.time():
            return entry[1]
        _cache.pop(key, None)
    return None


def _cache_set(key, value):
    with _cache_lock:
        _cache[key] = (time.time() + _CACHE_TTL, value)


def _cache_invalidate(*keys):
    with _cache_lock:
        for k in keys:
            _cache.pop(k, None)


# --------------------------------------------------------------------------
# JSON fallback helpers
# --------------------------------------------------------------------------

def _json_path(name):
    return os.path.join(DATA_DIR, name)


def _json_load(name, default):
    try:
        with open(_json_path(name), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _json_save(name, data):
    try:
        with open(_json_path(name), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Drive store: failed to write {name}: {e}")


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,24}$")


def get_user_by_username(username):
    """Public lookup for profile pages (case-insensitive). No password hash."""
    username = (username or "").strip()[:40]
    if not username:
        return None
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT uid, username, points, created_at, role FROM drive_users WHERE LOWER(username) = LOWER(%s)", (username,))
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            return {"uid": row[0], "username": row[1], "points": row[2], "created_at": row[3], "role": row[4]} if row else None
        except Exception as e:
            logger.error(f"Drive store: get_user_by_username failed: {e}")
            return None
    for u in _json_load("drive_users.json", {}).values():
        if u["username"].lower() == username.lower():
            return {"uid": u["uid"], "username": u["username"], "points": u.get("points", 0), "created_at": u.get("created_at"), "role": u.get("role", "user")}
    return None


def get_user_card(username):
    """One-shot lookup for hover usercards: combines user + profile fields
    in a single SELECT, avoiding two separate DB round-trips."""
    username = (username or "").strip()[:40]
    if not username:
        return None
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute(
                "SELECT uid, username, points, role, display_name, bio, avatar_v, "
                "verified, discord_id, discord_review "
                "FROM drive_users WHERE LOWER(username) = LOWER(%s)",
                (username,),
            )
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            if not row:
                return None
            return {
                "uid": row[0], "username": row[1], "points": row[2],
                "role": row[3], "display_name": row[4] or "",
                "bio": row[5] or "", "avatar_v": int(row[6] or 0),
                "verified": bool(row[7]), "discord_id": row[8] or "",
                "discord_review": bool(row[9]),
            }
        except Exception as e:
            logger.error(f"Drive store: get_user_card failed: {e}")
            return None
    u = _json_load("drive_users.json", {}).get(username) or {}
    if not u:
        for u2 in _json_load("drive_users.json", {}).values():
            if u2["username"].lower() == username.lower():
                u = u2
                break
    if not u:
        return None
    return {
        "uid": u.get("uid"), "username": u.get("username"),
        "points": u.get("points", 0),
        "role": u.get("role", "user"),
        "display_name": u.get("display_name") or "", "bio": u.get("bio") or "",
        "avatar_v": int(u.get("avatar_v") or 0),
        "verified": bool(u.get("verified")),
        "discord_id": u.get("discord_id") or "",
        "discord_review": bool(u.get("discord_review")),
    }


def register_user(username, password):
    """Create an account. Returns the user dict or None on failure."""
    username = (username or "").strip()[:40]
    if not _USERNAME_RE.match(username):
        return None, "Username: 3-24 characters, letters, numbers, . _ - only."
    if len(password) < 6:
        return None, "Password needs at least 6 characters."
    pw_hash = generate_password_hash(password)
    uid = secrets.token_urlsafe(16)
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("SELECT 1 FROM drive_users WHERE username = %s", (username,))
                if cur.fetchone():
                    cur.close()
                    _put_conn(conn)
                    return None, "That username is taken."
                cur.execute(
                    "INSERT INTO drive_users (uid, username, password_hash, points, created_at) VALUES (%s, %s, %s, 0, %s)",
                    (uid, username, pw_hash, datetime.utcnow()),
                )
                conn.commit()
                cur.close()
                _put_conn(conn)
                return {"uid": uid, "username": username, "points": 0}, None
            except Exception as e:
                logger.error(f"Drive store: register_user failed: {e}")
                return None, "Could not create account. Try again."
        users = _json_load("drive_users.json", {})
        if username.lower() in {u["username"].lower() for u in users.values()}:
            return None, "That username is taken."
        users[uid] = {
            "uid": uid, "username": username,
            "password_hash": pw_hash, "points": 0,
            "created_at": datetime.utcnow().isoformat(),
        }
        _json_save("drive_users.json", users)
        return {"uid": uid, "username": username, "points": 0}, None


def verify_user(username, password):
    """Check credentials. Returns the user dict (without hash) or None."""
    username = (username or "").strip()[:40]
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute(
                "SELECT uid, username, password_hash, points, role, email, email_verified, totp_secret FROM drive_users WHERE LOWER(username) = LOWER(%s)",
                (username,),
            )
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            if row and check_password_hash(row[2], password):
                return {"uid": row[0], "username": row[1], "points": row[3], "role": row[4],
                        "email": row[5] or "", "email_verified": bool(row[6]),
                        "totp_secret": row[7] or ""}
            return None
        except Exception as e:
            logger.error(f"Drive store: verify_user failed: {e}")
            return None
    user = next((u for u in _json_load("drive_users.json", {}).values()
                 if u["username"].lower() == username.lower()), None)
    if user and check_password_hash(user["password_hash"], password):
        return {"uid": user["uid"], "username": user["username"], "points": user.get("points", 0),
                "role": user.get("role", "user"), "email": user.get("email") or "",
                "email_verified": bool(user.get("email_verified")),
                "totp_secret": user.get("totp_secret") or ""}
    return None


def get_user(uid):
    if not uid:
        return None
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT uid, username, points, role FROM drive_users WHERE uid = %s", (uid,))
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            return {"uid": row[0], "username": row[1], "points": row[2], "role": row[3]} if row else None
        except Exception as e:
            logger.error(f"Drive store: get_user failed: {e}")
            return None
    user = _json_load("drive_users.json", {}).get(uid)
    if not user:
        return None
    return {"uid": user["uid"], "username": user["username"], "points": user.get("points", 0), "role": user.get("role", "user")}


def rename_user(uid, username, changed_at=None):
    """Change an account handle and refresh its denormalized public labels."""
    username = (username or "").strip()
    if not uid or not _USERNAME_RE.match(username):
        return False, "Username: 3-24 characters, letters, numbers, . _ - only."
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("SELECT 1 FROM drive_users WHERE LOWER(username) = LOWER(%s) AND uid <> %s", (username, uid))
                if cur.fetchone():
                    cur.close(); _put_conn(conn)
                    return False, "That username is taken."
                cur.execute("SELECT username FROM drive_users WHERE uid = %s", (uid,))
                old_row = cur.fetchone()
                old_username = old_row[0] if old_row else None
                cur.execute("UPDATE drive_users SET username = %s, username_changed_at = %s WHERE uid = %s", (username, changed_at, uid))
                if cur.rowcount != 1:
                    conn.rollback(); cur.close(); _put_conn(conn)
                    return False, "Account not found."
                cur.execute("UPDATE drive_points SET username = %s WHERE uid = %s", (username, uid))
                for table in ("drive_requests", "drive_comments", "drive_changelog"):
                    cur.execute(f"UPDATE {table} SET username = %s WHERE user_uid = %s", (username, uid))
                if old_username:
                    cur.execute("UPDATE drive_follows SET target_id = %s WHERE target_type = 'user' AND target_id = %s", (username, old_username))
                conn.commit(); cur.close(); _put_conn(conn)
                _cache_invalidate("leaderboard")
                _cache_invalidate("requests")
                return True, None
            except Exception as e:
                logger.error(f"Drive store: rename_user failed: {e}")
                return False, "Could not save your username."
        users = _json_load("drive_users.json", {})
        if uid not in users:
            return False, "Account not found."
        if any(u.get("uid") != uid and u.get("username", "").lower() == username.lower() for u in users.values()):
            return False, "That username is taken."
        old = users[uid].get("username")
        users[uid]["username"] = username
        users[uid]["username_changed_at"] = changed_at.isoformat() if hasattr(changed_at, "isoformat") else changed_at
        _json_save("drive_users.json", users)
        points = _json_load("drive_points.json", {})
        if uid in points:
            points[uid]["username"] = username
        _json_save("drive_points.json", points)
        for fname in ("drive_requests.json", "drive_comments.json", "drive_changelog.json"):
            records = _json_load(fname, [])
            values = records.values() if isinstance(records, dict) else records
            for rec in values:
                if rec.get("user_uid") == uid:
                    rec["username"] = username
            _json_save(fname, records)
        follows = _json_load("drive_follows.json", [])
        for follow in (follows.values() if isinstance(follows, dict) else follows):
            if follow.get("target_type") == "user" and follow.get("target_id", "").lower() == (old or "").lower():
                follow["target_id"] = username
        _json_save("drive_follows.json", follows)
        _cache_invalidate("leaderboard")
        _cache_invalidate("requests")
        return True, None


# --------------------------------------------------------------------------
# Google Sign-In
# --------------------------------------------------------------------------

def link_google_id(uid, google_id):
    """Attach a Google account ID to an existing user (first-time sign-in)."""
    if not uid or not google_id:
        return False
    google_id = google_id.strip()
    if not google_id:
        return False
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                # If the google_id is already bound to someone else, don't steal it.
                cur.execute("SELECT uid FROM drive_users WHERE google_id = %s", (google_id,))
                existing = cur.fetchone()
                if existing and existing[0] != uid:
                    cur.close()
                    _put_conn(conn)
                    return False
                cur.execute("UPDATE drive_users SET google_id = %s WHERE uid = %s", (google_id, uid))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: link_google_id failed: {e}")
                return False
        users = _json_load("drive_users.json", {})
        u = users.get(uid)
        if not u:
            return False
        # If the google_id is already bound to a different user, don't steal it.
        for other in users.values():
            if other.get("google_id") == google_id and other["uid"] != uid:
                return False
        if u.get("google_id") and u["google_id"] != google_id:
            return False  # already bound to a different google account
        u["google_id"] = google_id
        _json_save("drive_users.json", users)
        return True


def get_user_by_google_id(google_id):
    """Look up a user by their Google account ID. Returns user dict or None."""
    if not google_id:
        return None
    google_id = google_id.strip()
    if not google_id:
        return None
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute(
                "SELECT uid, username, points, role FROM drive_users WHERE google_id = %s",
                (google_id,),
            )
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            return {"uid": row[0], "username": row[1], "points": row[2], "role": row[3]} if row else None
        except Exception as e:
            logger.error(f"Drive store: get_user_by_google_id failed: {e}")
            return None
    for u in _json_load("drive_users.json", {}).values():
        if u.get("google_id") == google_id:
            return {"uid": u["uid"], "username": u["username"],
                    "points": u.get("points", 0), "role": u.get("role", "user")}
    return None


def get_user_by_email(email):
    """Find an account by its stored verified email address."""
    email = (email or "").strip().lower()
    if not email:
        return None
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT uid, username, points, role FROM drive_users WHERE LOWER(email) = %s AND email_verified = TRUE LIMIT 2", (email,))
            rows = cur.fetchall()
            cur.close(); _put_conn(conn)
            if len(rows) != 1:
                return None
            row = rows[0]
            return {"uid": row[0], "username": row[1], "points": row[2], "role": row[3]}
        except Exception as e:
            logger.error(f"Drive store: get_user_by_email failed: {e}")
            return None
    matches = [u for u in _json_load("drive_users.json", {}).values()
               if u.get("email_verified") and (u.get("email") or "").strip().lower() == email]
    if len(matches) != 1:
        return None
    user = matches[0]
    return {"uid": user["uid"], "username": user["username"],
            "points": user.get("points", 0), "role": user.get("role", "user")}


def get_user_by_discord_id(discord_id):
    """Look up a user by their linked Discord account ID. Returns user dict or None."""
    if not discord_id:
        return None
    discord_id = str(discord_id).strip()
    if not discord_id:
        return None
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute(
                "SELECT uid, username, points, role FROM drive_users WHERE discord_id = %s",
                (discord_id,),
            )
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            return {"uid": row[0], "username": row[1], "points": row[2], "role": row[3]} if row else None
        except Exception as e:
            logger.error(f"Drive store: get_user_by_discord_id failed: {e}")
            return None
    for u in _json_load("drive_users.json", {}).values():
        if u.get("discord_id") == discord_id:
            return {"uid": u["uid"], "username": u["username"],
                    "points": u.get("points", 0), "role": u.get("role", "user")}
    return None


# --------------------------------------------------------------------------
# Profiles (display name, bio, links, avatar)
# --------------------------------------------------------------------------

_UID_SAFE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
_PROFILE_DEFAULT = {"display_name": "", "bio": "", "links": {}, "avatar_v": 0, "profile_done": False,
                    "username_changed_at": None, "display_name_changed_at": None,
                    "email": "", "email_verified": False, "verified_sc": "", "totp_secret": "", "totp_verified": False,
                    "avatar_approved": False, "verified": False,
                    "discord_id": "", "discord_username": "", "discord_review": False}


def _avatar_dir():
    d = os.path.join(DATA_DIR, "avatars")
    os.makedirs(d, exist_ok=True)
    return d


def get_profile(uid):
    """Profile fields for one account (always returns a full dict)."""
    out = dict(_PROFILE_DEFAULT, links={})
    if not uid:
        return out
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT display_name, bio, links, avatar_v, profile_done, email, email_verified, verified_sc, totp_secret, totp_verified, avatar_approved, verified, discord_id, discord_username, discord_review, username_changed_at, display_name_changed_at FROM drive_users WHERE uid = %s", (uid,))
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            if row:
                try:
                    links = json.loads(row[2]) if row[2] else {}
                except Exception:
                    links = {}
                out.update(display_name=row[0] or "", bio=row[1] or "", links=links if isinstance(links, dict) else {},
                           avatar_v=int(row[3] or 0), profile_done=bool(row[4]),
                           email=row[5] or "", email_verified=bool(row[6]),
                           verified_sc=row[7] or "",
                           totp_secret=row[8] or "", totp_verified=bool(row[9]),
                           avatar_approved=bool(row[10]), verified=bool(row[11]),
                           discord_id=row[12] or "", discord_username=row[13] or "", discord_review=bool(row[14]),
                           username_changed_at=row[15], display_name_changed_at=row[16])
            return out
        except Exception as e:
            logger.error(f"Drive store: get_profile failed: {e}")
            return out
    u = _json_load("drive_users.json", {}).get(uid) or {}
    out.update(display_name=u.get("display_name") or "", bio=u.get("bio") or "",
               links=u.get("links") if isinstance(u.get("links"), dict) else {},
               avatar_v=int(u.get("avatar_v") or 0), profile_done=bool(u.get("profile_done")),
               email=u.get("email") or "", email_verified=bool(u.get("email_verified")),
               verified_sc=u.get("verified_sc") or "",
               totp_secret=u.get("totp_secret") or "", totp_verified=bool(u.get("totp_verified")),
               avatar_approved=bool(u.get("avatar_approved")), verified=bool(u.get("verified")),
               discord_id=u.get("discord_id") or "", discord_username=u.get("discord_username") or "",
               discord_review=bool(u.get("discord_review")), username_changed_at=u.get("username_changed_at"),
               display_name_changed_at=u.get("display_name_changed_at"))
    return out


def update_profile(uid, fields):
    """Save profile fields and their cooldown timestamps."""
    allowed = {k: fields[k] for k in ("display_name", "bio", "links", "profile_done", "email", "email_verified", "verified_sc", "totp_secret", "totp_verified", "avatar_approved", "verified", "discord_id", "discord_username", "discord_review", "username_changed_at", "display_name_changed_at") if k in fields}
    if not uid or not allowed:
        return False
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                sets, params = [], []
                for k, v in allowed.items():
                    if k == "links":
                        v = json.dumps(v or {})
                    sets.append(f"{k} = %s")
                    params.append(v)
                params.append(uid)
                cur.execute(f"UPDATE drive_users SET {', '.join(sets)} WHERE uid = %s", params)
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: update_profile failed: {e}")
                return False
        users = _json_load("drive_users.json", {})
        if uid not in users:
            return False
        for key in ("username_changed_at", "display_name_changed_at"):
            if hasattr(allowed.get(key), "isoformat"):
                allowed[key] = allowed[key].isoformat()
        users[uid].update(allowed)
        _json_save("drive_users.json", users)
        return True


def set_avatar(uid, data):
    """Store processed avatar bytes (webp), or clear it with data=None."""
    if not uid or not _UID_SAFE.match(uid):
        return False
    version = int(datetime.utcnow().timestamp()) if data else 0
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("UPDATE drive_users SET avatar = %s, avatar_v = %s, avatar_approved = FALSE WHERE uid = %s",
                            (psycopg2.Binary(data) if data else None, version, uid))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: set_avatar failed: {e}")
                return False
        users = _json_load("drive_users.json", {})
        if uid not in users:
            return False
        path = os.path.join(_avatar_dir(), uid + ".webp")
        try:
            if data:
                with open(path, "wb") as f:
                    f.write(data)
            elif os.path.exists(path):
                os.remove(path)
        except OSError as e:
            logger.error(f"Drive store: avatar file error: {e}")
            return False
        users[uid]["avatar_v"] = version
        users[uid]["avatar_approved"] = False
        _json_save("drive_users.json", users)
        return True


def get_avatar(uid):
    """Avatar bytes or None."""
    if not uid or not _UID_SAFE.match(uid):
        return None
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT avatar FROM drive_users WHERE uid = %s", (uid,))
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            return bytes(row[0]) if row and row[0] else None
        except Exception as e:
            logger.error(f"Drive store: get_avatar failed: {e}")
            return None
    try:
        with open(os.path.join(_avatar_dir(), uid + ".webp"), "rb") as f:
            return f.read()
    except OSError:
        return None


def reset_profile(uid):
    """Owner moderation: wipe display name, bio, links and avatar."""
    ok = update_profile(uid, {"display_name": "", "bio": "", "links": {}})
    return set_avatar(uid, None) and ok


# --------------------------------------------------------------------------
# Overrides
# --------------------------------------------------------------------------

def get_overrides():
    """Return {flp_id: {name, cover, soundcloud, has_instrumental}}."""
    cached = _cache_get("overrides")
    if cached is not None:
        return cached
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT flp_id, name, cover, soundcloud, about, lyrics, instrumental_url, instrumental_filename, vocals_url, vocals_filename, has_instrumental, has_vocals, verified, alt_titles, soundcloud_links, soundcloud_tracks, primary_track_cover FROM drive_overrides")
            rows = cur.fetchall()
            cur.close()
            _put_conn(conn)
            result = {
                r[0]: {"name": r[1], "cover": r[2], "soundcloud": r[3],
                       "about": r[4], "lyrics": r[5], "instrumental_url": r[6],
                       "instrumental_filename": r[7], "vocals_url": r[8],
                       "vocals_filename": r[9],
                       "has_instrumental": r[10], "has_vocals": r[11],
                       "verified": r[12], "alt_titles": r[13],
                       "soundcloud_links": r[14], "soundcloud_tracks": r[15], "primary_track_cover": r[16]}
                for r in rows
            }
            _cache_set("overrides", result)
            return result
        except Exception as e:
            logger.error(f"Drive store: get_overrides failed: {e}")
            return {}
    result = _json_load("drive_overrides.json", {})
    _cache_set("overrides", result)
    return result


def save_override(flp_id, data):
    """Merge a dict of override fields for one FLP."""
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO drive_overrides (flp_id, name, cover, soundcloud, about, lyrics, instrumental_url, instrumental_filename, vocals_url, vocals_filename, has_instrumental, has_vocals, verified, alt_titles, soundcloud_links, soundcloud_tracks, primary_track_cover, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (flp_id) DO UPDATE SET
                        name = COALESCE(EXCLUDED.name, drive_overrides.name),
                        cover = COALESCE(EXCLUDED.cover, drive_overrides.cover),
                        soundcloud = COALESCE(EXCLUDED.soundcloud, drive_overrides.soundcloud),
                        about = COALESCE(EXCLUDED.about, drive_overrides.about),
                        lyrics = COALESCE(EXCLUDED.lyrics, drive_overrides.lyrics),
                        instrumental_url = COALESCE(EXCLUDED.instrumental_url, drive_overrides.instrumental_url),
                        instrumental_filename = COALESCE(EXCLUDED.instrumental_filename, drive_overrides.instrumental_filename),
                        vocals_url = COALESCE(EXCLUDED.vocals_url, drive_overrides.vocals_url),
                        vocals_filename = COALESCE(EXCLUDED.vocals_filename, drive_overrides.vocals_filename),
                        has_instrumental = COALESCE(EXCLUDED.has_instrumental, drive_overrides.has_instrumental),
                        has_vocals = COALESCE(EXCLUDED.has_vocals, drive_overrides.has_vocals),
                        verified = COALESCE(EXCLUDED.verified, drive_overrides.verified),
                        alt_titles = COALESCE(EXCLUDED.alt_titles, drive_overrides.alt_titles),
                        soundcloud_links = COALESCE(EXCLUDED.soundcloud_links, drive_overrides.soundcloud_links),
                        soundcloud_tracks = COALESCE(EXCLUDED.soundcloud_tracks, drive_overrides.soundcloud_tracks),
                        primary_track_cover = COALESCE(EXCLUDED.primary_track_cover, drive_overrides.primary_track_cover),
                        updated_at = EXCLUDED.updated_at
                """, (
                    flp_id, data.get("name"), data.get("cover"),
                    data.get("soundcloud"), data.get("about"), data.get("lyrics"),
                    data.get("instrumental_url"), data.get("instrumental_filename"),
                    data.get("vocals_url"), data.get("vocals_filename"),
                    data.get("has_instrumental"), data.get("has_vocals"), data.get("verified"),
                    json.dumps(data.get("alt_titles")) if isinstance(data.get("alt_titles"), list) else data.get("alt_titles"),
                    json.dumps(data.get("soundcloud_links")) if isinstance(data.get("soundcloud_links"), list) else data.get("soundcloud_links"),
                    json.dumps(data.get("soundcloud_tracks")) if isinstance(data.get("soundcloud_tracks"), (list, dict)) else data.get("soundcloud_tracks"),
                    data.get("primary_track_cover"),
                    datetime.utcnow(),
                ))
                conn.commit()
                cur.close()
                _put_conn(conn)
                _cache_invalidate("overrides")
                return True
            except Exception as e:
                logger.error(f"Drive store: save_override failed: {e}")
                return False
        overrides = _json_load("drive_overrides.json", {})
        entry = overrides.setdefault(flp_id, {})
        for key in ("name", "cover", "soundcloud", "about", "lyrics", "instrumental_url", "instrumental_filename", "vocals_url", "vocals_filename", "has_instrumental", "has_vocals", "verified", "alt_titles", "soundcloud_links", "soundcloud_tracks", "primary_track_cover"):
            if key in data and data[key] is not None:
                entry[key] = data[key]
        _json_save("drive_overrides.json", overrides)
        _cache_invalidate("overrides")
        return True


# Audio "slots": each FLP can hold an instrumental and/or a vocals file.
# Table name and disk folder per slot. Table names are hardcoded (not user
# input) so f-string interpolation is safe.
_AUDIO_SLOTS = {
    "instrumental": {"table": "drive_instrumental_files", "dir": "instrumentals"},
    "vocals":       {"table": "drive_vocals_files",       "dir": "vocals"},
}

# Last error from save_audio_file (for the sync to detect read-only mode etc.)
_last_save_error = ""


def save_audio_file(slot, flp_id, filename, mimetype, data, github_url=None):
    """Store audio metadata durably for a slot (instrumental/vocals).

    Audio bytes are NOT stored in the database - they live on GitHub Releases
    (unlimited bandwidth, $0). The DB only stores metadata (filename, size,
    github_url) so the database stays small and never hits disk limits.
    Returns True on success.
    """
    meta = _AUDIO_SLOTS.get(slot)
    if not meta:
        return False
    table = meta["table"]
    # data can be raw bytes or a file path (str). If it's a path, resolve
    # the size from the file and read from it for the disk fallback.
    if isinstance(data, str):
        try:
            data_size = os.path.getsize(data)
        except OSError:
            logger.error(f"Drive store: save_audio_file ({slot}) file not found: {data}")
            return False
    else:
        data_size = len(data)
    # Instrumental: one file per FLP (ON CONFLICT replaces it).
    # Vocals: multiple stems per FLP (plain INSERT adds a new row each time).
    conflict_clause = (
        " ON CONFLICT (flp_id) DO UPDATE SET "
        "filename = EXCLUDED.filename, mimetype = EXCLUDED.mimetype, "
        "size = EXCLUDED.size, github_url = EXCLUDED.github_url, "
        "created_at = EXCLUDED.created_at"
        if slot == "instrumental" else ""
    )
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute(f"""
                    INSERT INTO {table}
                        (flp_id, filename, mimetype, size, github_url, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s){conflict_clause}
                """, (flp_id, filename, mimetype, data_size,
                      github_url, datetime.utcnow()))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                err_msg = str(e)
                # Supabase enters read-only mode during maintenance/restarts.
                # Retry once after a short pause instead of failing outright.
                if "read-only" in err_msg or "read only" in err_msg:
                    try:
                        time.sleep(3)
                        conn2 = _get_conn()
                        cur2 = conn2.cursor()
                        cur2.execute(f"""
                            INSERT INTO {table}
                                (flp_id, filename, mimetype, size, github_url, created_at)
                            VALUES (%s, %s, %s, %s, %s, %s){conflict_clause}
                        """, (flp_id, filename, mimetype, data_size,
                              github_url, datetime.utcnow()))
                        conn2.commit()
                        cur2.close()
                        _put_conn(conn2)
                        return True
                    except Exception as e2:
                        logger.error(f"Drive store: save_audio_file ({slot}) retry failed: {e2}")
                        return False
                global _last_save_error
                _last_save_error = str(e)
                logger.error(f"Drive store: save_audio_file ({slot}) failed: {e}")
        # JSON fallback: write to disk under the per-FLP slot folder.
        directory = os.path.join(DATA_DIR, meta["dir"], flp_id)
        try:
            os.makedirs(directory, exist_ok=True)
            if isinstance(data, str):
                with open(data, "rb") as src, open(os.path.join(directory, filename), "wb") as f:
                    f.write(src.read())
            else:
                with open(os.path.join(directory, filename), "wb") as f:
                    f.write(data)
            return True
        except OSError as e:
            logger.error(f"Drive store: save_audio_file ({slot}, disk) failed: {e}")
            return False


def get_audio_file(slot, flp_id, filename=None):
    """Return (filename, mimetype, github_url) for a slot's audio, or None.

    Audio bytes live on GitHub Releases - the DB only stores metadata.
    Falls back to disk for local-dev (where bytes still exist on disk).
    """
    meta = _AUDIO_SLOTS.get(slot)
    if not meta:
        return None
    table = meta["table"]
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                if slot == "vocals" and filename:
                    cur.execute(
                        f"SELECT filename, mimetype, github_url FROM {table} WHERE flp_id = %s AND filename = %s",
                        (flp_id, filename))
                else:
                    cur.execute(
                        f"SELECT filename, mimetype, github_url FROM {table} WHERE flp_id = %s ORDER BY created_at DESC LIMIT 1",
                        (flp_id,))
                row = cur.fetchone()
                cur.close()
                _put_conn(conn)
                if row:
                    return row[0], row[1], row[2]
                return None
            except Exception as e:
                logger.error(f"Drive store: get_audio_file ({slot}) failed: {e}")
                return None
        # JSON fallback: read from disk.
        directory = os.path.join(DATA_DIR, meta["dir"], flp_id)
        if not os.path.isdir(directory):
            return None
        name = filename
        if not name:
            files = [f for f in os.listdir(directory)
                     if os.path.splitext(f)[1].lower() in _AUDIO_EXTS]
            if not files:
                return None
            name = sorted(files)[0]
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            return None
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return name, mime, None



def get_vocal_names(flp_id):
    """Return original display names keyed by the stored audio filename."""
    if _pg_available:
        try:
            with _lock:
                conn = _get_conn()
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT filename, original_name, source FROM drive_vocal_names WHERE flp_id = %s", (flp_id,))
                    result = {row[0]: {"name": row[1], "source": row[2]} for row in cur.fetchall()}
                    cur.close()
                    return result
                finally:
                    _put_conn(conn)
        except Exception as exc:
            logger.warning("Could not read vocal names: %s", exc)
            return {}
    if not re.fullmatch(r"[A-Za-z0-9_-]+", flp_id):
        return {}
    path = os.path.join(DATA_DIR, "vocal_names", flp_id + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def set_vocal_name(flp_id, filename, original_name, source="original"):
    """Save a display name without changing the stored audio or its URL."""
    name = str(original_name).replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable()).strip()[:250]
    if not name or not re.fullmatch(r"[A-Za-z0-9_-]+", flp_id):
        return False
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                try:
                    cur = conn.cursor()
                    cur.execute(
                        "INSERT INTO drive_vocal_names (flp_id, filename, original_name, source) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT (flp_id, filename) DO NOTHING",
                        (flp_id, filename, name, source))
                    conn.commit()
                    cur.close()
                    return True
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    _put_conn(conn)
            except Exception as exc:
                logger.warning("Could not save vocal name: %s", exc)
                return False
        path = os.path.join(DATA_DIR, "vocal_names", flp_id + ".json")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            names = get_vocal_names(flp_id)
            names.setdefault(filename, {"name": name, "source": source})
            with open(path, "w", encoding="utf-8") as f:
                json.dump(names, f, ensure_ascii=False)
            return True
        except OSError as exc:
            logger.warning("Could not save vocal name: %s", exc)
            return False


def list_audio_files(slot, flp_id):
    """Return a list of {filename, mimetype, size, url} for all audio files in
    a slot for one FLP. Used for the vocals tab to show every stem.
    Instrumental still returns at most one (one-per-FLP design)."""
    meta = _AUDIO_SLOTS.get(slot)
    if not meta:
        return []
    table = meta["table"]
    results = []
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            if slot == "vocals":
                cur.execute(
                    f"SELECT filename, mimetype, size, github_url, created_at FROM {table} "
                    f"WHERE flp_id = %s ORDER BY created_at ASC", (flp_id,))
            else:
                cur.execute(
                    f"SELECT filename, mimetype, size, github_url, created_at FROM {table} "
                    f"WHERE flp_id = %s LIMIT 1", (flp_id,))
            rows = cur.fetchall()
            cur.close()
            _put_conn(conn)
            for r in rows:
                gh_url = r[3]
                results.append({
                    "filename": r[0], "mimetype": r[1], "size": r[2],
                    "url": gh_url or f"/drive/media/{slot}/{flp_id}/{r[0]}",
                })
            return results
        except Exception as e:
            logger.error(f"Drive store: list_audio_files ({slot}) failed: {e}")
            return []
    # JSON/disk fallback
    directory = os.path.join(DATA_DIR, meta["dir"], flp_id)
    if not os.path.isdir(directory):
        return []
    files = [f for f in os.listdir(directory)
             if os.path.splitext(f)[1].lower() in _AUDIO_EXTS]
    for fname in sorted(files):
        size = os.path.getsize(os.path.join(directory, fname))
        results.append({
            "filename": fname,
            "mimetype": mimetypes.guess_type(fname)[0] or "application/octet-stream",
            "size": size,
            "url": f"/drive/media/{slot}/{flp_id}/{fname}",
        })
    return results


def last_save_error():
    """Return the last error string from save_audio_file (empty if none)."""
    return _last_save_error


# Backward-compat wrappers (instrumental-only).
def save_instrumental_file(flp_id, filename, mimetype, data):
    return save_audio_file("instrumental", flp_id, filename, mimetype, data)


def get_instrumental_file(flp_id, filename=None):
    return get_audio_file("instrumental", flp_id, filename)


def delete_override(flp_id):
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("DELETE FROM drive_overrides WHERE flp_id = %s", (flp_id,))
                conn.commit()
                cur.close()
                _put_conn(conn)
                _cache_invalidate("overrides")
                return True
            except Exception as e:
                logger.error(f"Drive store: delete_override failed: {e}")
                return False
        overrides = _json_load("drive_overrides.json", {})
        if flp_id in overrides:
            del overrides[flp_id]
            _json_save("drive_overrides.json", overrides)
            _cache_invalidate("overrides")
        return True


# --------------------------------------------------------------------------
# Per-FLP Drive file IDs (maps a project to its own file, not the whole zip)
# --------------------------------------------------------------------------

def get_drive_file_ids():
    """Return {flp_id: drive_file_id} for projects with their own Drive file.

    Base layer is the static FLP_DRIVE_FILE_IDS dict in flps_data.py; the
    data store (PG table or JSON file) layer sits on top so runtime imports
    via the admin endpoint add/override entries without editing code.
    """
    cached = _cache_get("drive_file_ids")
    if cached is not None:
        return cached
    static = {}
    try:
        from flps_data import FLP_DRIVE_FILE_IDS
        static = {k: v for k, v in (FLP_DRIVE_FILE_IDS or {}).items() if k and v}
    except Exception:
        static = {}
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT flp_id, drive_id FROM drive_file_ids")
            rows = cur.fetchall()
            cur.close()
            _put_conn(conn)
            merged = dict(static)
            merged.update({r[0]: r[1] for r in rows})
            _cache_set("drive_file_ids", merged)
            return merged
        except Exception as e:
            logger.error(f"Drive store: get_drive_file_ids failed: {e}")
            return static
    stored = _json_load("drive_file_ids.json", {}) or {}
    merged = dict(static)
    merged.update(stored)
    _cache_set("drive_file_ids", merged)
    return merged


def set_drive_file_ids(mapping, merge=True):
    """Save the drive_file_ids map. mapping = {flp_id: drive_id}.

    With merge=True (default), existing entries are kept and only the new
    mappings are added/updated — so importing a second Drive folder (e.g. when
    files are split across multiple Drive accounts) adds to the map instead of
    wiping the first folder's mappings. With merge=False, the map is replaced.
    """
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                if not merge:
                    cur.execute("DELETE FROM drive_file_ids")
                for flp_id, drive_id in mapping.items():
                    cur.execute(
                        "INSERT INTO drive_file_ids (flp_id, drive_id) VALUES (%s, %s) "
                        "ON CONFLICT (flp_id) DO UPDATE SET drive_id = EXCLUDED.drive_id",
                        (flp_id, drive_id),
                    )
                conn.commit()
                cur.close()
                _put_conn(conn)
                _cache_invalidate("drive_file_ids")
                return True
            except Exception as e:
                logger.error(f"Drive store: set_drive_file_ids failed: {e}")
                return False
        # JSON fallback
        existing = _json_load("drive_file_ids.json", {}) or {}
        if merge:
            existing.update(mapping)
        else:
            existing = dict(mapping)
        _json_save("drive_file_ids.json", existing)
        _cache_invalidate("drive_file_ids")
        return True


def set_drive_file_id(flp_id, drive_id):
    """Set a single project's Drive file ID (used by the per-row admin editor)."""
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO drive_file_ids (flp_id, drive_id) VALUES (%s, %s) "
                    "ON CONFLICT (flp_id) DO UPDATE SET drive_id = EXCLUDED.drive_id",
                    (flp_id, drive_id),
                )
                conn.commit()
                cur.close()
                _put_conn(conn)
                _cache_invalidate("drive_file_ids")
                return True
            except Exception as e:
                logger.error(f"Drive store: set_drive_file_id failed: {e}")
                return False
        ids = _json_load("drive_file_ids.json", {})
        ids[flp_id] = drive_id
        _json_save("drive_file_ids.json", ids)
        _cache_invalidate("drive_file_ids")
        return True


def delete_drive_file_id(flp_id):
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("DELETE FROM drive_file_ids WHERE flp_id = %s", (flp_id,))
                conn.commit()
                cur.close()
                _put_conn(conn)
                _cache_invalidate("drive_file_ids")
                return True
            except Exception as e:
                logger.error(f"Drive store: delete_drive_file_id failed: {e}")
                return False
        ids = _json_load("drive_file_ids.json", {})
        if flp_id in ids:
            del ids[flp_id]
            _json_save("drive_file_ids.json", ids)
            _cache_invalidate("drive_file_ids")
        return True


# --------------------------------------------------------------------------
# Requests
# --------------------------------------------------------------------------

def add_request(flp_id, kind, value, notes, user_uid, username, points, extra=""):
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO drive_requests
                        (flp_id, kind, value, notes, status, user_uid, username, points, extra, created_at)
                    VALUES (%s, %s, %s, %s, 'pending', %s, %s, %s, %s, %s)
                    RETURNING id
                """, (flp_id, kind, value, notes, user_uid, username, points, extra, datetime.utcnow()))
                rid = cur.fetchone()[0]
                conn.commit()
                cur.close()
                _put_conn(conn)
                return rid
            except Exception as e:
                logger.error(f"Drive store: add_request failed: {e}")
                return None
        requests = _json_load("drive_requests.json", [])
        rid = len(requests) + 1
        requests.append({
            "id": rid, "flp_id": flp_id, "kind": kind, "value": value,
            "notes": notes, "status": "pending", "user_uid": user_uid,
            "username": username, "points": points, "extra": extra,
            "created_at": datetime.utcnow().isoformat(),
        })
        _json_save("drive_requests.json", requests)
        return rid


def list_requests(status=None, flp_id=None, user_uid=None):
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            query = "SELECT id, flp_id, kind, value, notes, status, user_uid, username, points, extra, created_at FROM drive_requests"
            params = []
            clauses = []
            if status:
                clauses.append("status = %s")
                params.append(status)
            if flp_id:
                clauses.append("flp_id = %s")
                params.append(flp_id)
            if user_uid:
                clauses.append("user_uid = %s")
                params.append(user_uid)
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY id DESC"
            cur.execute(query, params)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            cur.close()
            _put_conn(conn)
            return rows
        except Exception as e:
            logger.error(f"Drive store: list_requests failed: {e}")
            return []
    requests = _json_load("drive_requests.json", [])
    out = requests
    if status:
        out = [r for r in out if r.get("status") == status]
    if flp_id:
        out = [r for r in out if r.get("flp_id") == flp_id]
    if user_uid:
        out = [r for r in out if r.get("user_uid") == user_uid]
    return list(reversed(out))


def set_request_status(rid, status):
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("UPDATE drive_requests SET status = %s WHERE id = %s", (status, rid))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: set_request_status failed: {e}")
                return False
        requests = _json_load("drive_requests.json", [])
        for r in requests:
            if r.get("id") == rid:
                r["status"] = status
        _json_save("drive_requests.json", requests)
        return True


def request_count_today(user_uid):
    """Count requests submitted by this user in the last 24h (anti-farm cap)."""
    since = datetime.utcnow() - timedelta(hours=24)
    def _created(r):
        v = r.get("created_at", "")
        # Postgres returns datetime objects; the JSON fallback stores ISO strings.
        if isinstance(v, datetime):
            return v
        try:
            return datetime.fromisoformat(v) if v else None
        except (ValueError, TypeError):
            return None
    return len([r for r in list_requests(user_uid=user_uid)
                if (_created(r) or since - timedelta(days=1)) >= since])


# --------------------------------------------------------------------------
# Points
# --------------------------------------------------------------------------

def award_points(user_uid, points, username=None):
    """Add points to a registered user."""
    if not points or not user_uid:
        return
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                if username:
                    cur.execute("UPDATE drive_users SET points = points + %s, username = %s WHERE uid = %s",
                                (points, username, user_uid))
                else:
                    cur.execute("UPDATE drive_users SET points = points + %s WHERE uid = %s",
                                (points, user_uid))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: award_points failed: {e}")
                return False
        users = _json_load("drive_users.json", {})
        if user_uid in users:
            users[user_uid]["points"] = users[user_uid].get("points", 0) + points
            if username:
                users[user_uid]["username"] = username
            _json_save("drive_users.json", users)
        return True


def get_leaderboard(limit=50):
    """[{username, points, display_name, avatar_v}] best first."""
    if _pg_available:
        def _op():
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT username, points, display_name, avatar_v FROM drive_users ORDER BY points DESC, username LIMIT %s", (limit,))
            rows = cur.fetchall()
            cur.close()
            _put_conn(conn)
            return [{"username": r[0], "points": r[1], "display_name": r[2] or "", "avatar_v": int(r[3] or 0)} for r in rows]
        try:
            return _pg_retry_op(_op)
        except Exception as e:
            logger.error(f"Drive store: get_leaderboard failed: {e}")
            return []
    users = _json_load("drive_users.json", {}).values()
    board = [{"username": u["username"], "points": u.get("points", 0),
              "display_name": u.get("display_name") or "", "avatar_v": int(u.get("avatar_v") or 0)} for u in users]
    board.sort(key=lambda x: (-x["points"], x["username"].lower()))
    return board[:limit]


# --------------------------------------------------------------------------
# Disk space monitoring
# --------------------------------------------------------------------------

def check_disk_usage():
    """Check Postgres database size and log a warning if approaching limits.

    Returns a dict with size info, or None if PG is unavailable.
    Called at sync start to prevent the DB from filling up silently.
    """
    if not _pg_available:
        return None
    try:
        conn = _get_conn()
        cur = conn.cursor()
        # Get the size of the current database in bytes.
        cur.execute("SELECT pg_database_size(current_database())")
        db_size = cur.fetchone()[0]
        cur.close()
        _put_conn(conn)
        # Free Plan limit is 500 MB (524288000 bytes) for database size.
        # 80% = warning, 90% = critical.
        limit = 500 * 1024 * 1024  # 500 MB
        pct = (db_size / limit) * 100
        result = {
            "db_size_bytes": db_size,
            "db_size_mb": db_size / (1024 * 1024),
            "limit_mb": 500,
            "percent": round(pct, 1),
        }
        if pct >= 90:
            logger.error(
                f"Drive store: CRITICAL disk usage - DB is {result['db_size_mb']:.1f}MB "
                f"({pct:.1f}% of 500MB limit). Audio must be hosted externally (GitHub). "
                f"Do NOT store BYTEA in the DB.")
        elif pct >= 80:
            logger.warning(
                f"Drive store: WARNING disk usage - DB is {result['db_size_mb']:.1f}MB "
                f"({pct:.1f}% of 500MB limit). Approaching read-only mode.")
        return result
    except Exception as e:
        logger.error(f"Drive store: check_disk_usage failed: {e}")
        return None


# --------------------------------------------------------------------------
# Legacy client-uid points (kept so old localStorage ids don't break)
# --------------------------------------------------------------------------

def award_points_legacy(uid, username, points):
    if not points:
        return
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO drive_points (uid, username, points, updated_at)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (uid) DO UPDATE SET
                        points = drive_points.points + EXCLUDED.points,
                        username = EXCLUDED.username,
                        updated_at = EXCLUDED.updated_at
                """, (uid, username, points, datetime.utcnow()))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: award_points_legacy failed: {e}")
                return False
        points_db = _json_load("drive_points.json", {})
        entry = points_db.setdefault(uid, {"username": username, "points": 0})
        entry["points"] += points
        entry["username"] = username
        _json_save("drive_points.json", points_db)
        return True


def get_points_legacy(uid):
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT username, points FROM drive_points WHERE uid = %s", (uid,))
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            return {"username": row[0], "points": row[1]} if row else {"username": "", "points": 0}
        except Exception as e:
            logger.error(f"Drive store: get_points_legacy failed: {e}")
            return {"username": "", "points": 0}
    entry = _json_load("drive_points.json", {}).get(uid)
    return entry or {"username": "", "points": 0}


# --------------------------------------------------------------------------
# Owner account (credentials come from env vars, see main.py)
# --------------------------------------------------------------------------

def ensure_owner(username, password):
    """Create or refresh the single owner account. Returns its uid or None.

    Called on startup, so changing OWNER_PASSWORD in Render and redeploying
    changes the password. Any other account that held the owner role is demoted.
    """
    username = (username or "").strip()[:40]
    if not username or not password:
        return None
    pw_hash = generate_password_hash(password)
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("SELECT uid, password_hash FROM drive_users WHERE LOWER(username) = LOWER(%s)", (username,))
                row = cur.fetchone()
                if row:
                    uid = row[0]
                    if check_password_hash(row[1], password):
                        cur.execute("UPDATE drive_users SET role = 'owner' WHERE uid = %s", (uid,))
                    else:
                        cur.execute("UPDATE drive_users SET role = 'owner', password_hash = %s WHERE uid = %s", (pw_hash, uid))
                else:
                    uid = secrets.token_urlsafe(16)
                    cur.execute(
                        "INSERT INTO drive_users (uid, username, password_hash, points, created_at, role) "
                        "VALUES (%s, %s, %s, 0, %s, 'owner')",
                        (uid, username, pw_hash, datetime.utcnow()),
                    )
                cur.execute("UPDATE drive_users SET role = 'user' WHERE role = 'owner' AND uid <> %s", (uid,))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return uid
            except Exception as e:
                logger.error(f"Drive store: ensure_owner failed: {e}")
                return None
        users = _json_load("drive_users.json", {})
        uid = next((u["uid"] for u in users.values() if u["username"].lower() == username.lower()), None)
        if uid:
            if not check_password_hash(users[uid]["password_hash"], password):
                users[uid]["password_hash"] = pw_hash
        else:
            uid = secrets.token_urlsafe(16)
            users[uid] = {"uid": uid, "username": username, "password_hash": pw_hash,
                          "points": 0, "created_at": datetime.utcnow().isoformat()}
        for u in users.values():
            u["role"] = "owner" if u["uid"] == uid else ("user" if u.get("role") == "owner" else u.get("role", "user"))
        _json_save("drive_users.json", users)
        return uid


def get_owner_uids():
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT uid FROM drive_users WHERE role = 'owner'")
            rows = cur.fetchall()
            cur.close()
            _put_conn(conn)
            return [r[0] for r in rows]
        except Exception as e:
            logger.error(f"Drive store: get_owner_uids failed: {e}")
            return []
    return [u["uid"] for u in _json_load("drive_users.json", {}).values() if u.get("role") == "owner"]


def delete_user(uid):
    """Owner-only: remove a user account and all their related data.

    Removes the user from drive_users plus their points, notifications,
    comments, changelog entries, follows, avatar flags and pending
    requests. Returns True if a user was deleted, False otherwise.
    Never deletes an owner account.
    """
    uid = (uid or "").strip()
    if not uid:
        return False
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("SELECT role FROM drive_users WHERE uid = %s", (uid,))
                row = cur.fetchone()
                if not row:
                    cur.close(); _put_conn(conn); return False
                if (row[0] or "user") == "owner":
                    cur.close(); _put_conn(conn); return False
                for table, col in (
                    ("drive_points", "uid"),
                    ("drive_notifications", "user_uid"),
                    ("drive_comments", "user_uid"),
                    ("drive_changelog", "user_uid"),
                    ("drive_follows", "follower_uid"),
                    ("drive_avatar_flags", "uid"),
                    ("drive_requests", "user_uid"),
                ):
                    try:
                        cur.execute(f"DELETE FROM {table} WHERE {col} = %s", (uid,))
                    except Exception:
                        pass
                cur.execute("DELETE FROM drive_users WHERE uid = %s", (uid,))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: delete_user failed: {e}")
                return False
        users = _json_load("drive_users.json", {})
        if uid not in users or users[uid].get("role") == "owner":
            return False
        for name in ("drive_users", "drive_points", "drive_avatar_flags"):
            data = _json_load(name + ".json", {})
            if isinstance(data, dict):
                data.pop(uid, None)
                _json_save(name + ".json", data)
        for name in ("drive_notifications", "drive_comments", "drive_changelog", "drive_follows", "drive_requests"):
            data = _json_load(name + ".json", [])
            if isinstance(data, list):
                _json_save(name + ".json", [x for x in data if not _del_matches(x, uid)])
        return True


def _del_matches(item, uid):
    """True if a JSON-store record belongs to the given uid."""
    if not isinstance(item, dict):
        return False
    return (item.get("user_uid") == uid or item.get("uid") == uid
            or item.get("follower_uid") == uid)


# --------------------------------------------------------------------------
# Notifications
# --------------------------------------------------------------------------

def add_notification(user_uid, kind, title, body="", link=""):
    """Drop a notification in one user's inbox."""
    if not user_uid:
        return None
    title, body, link = (title or "")[:200], (body or "")[:500], (link or "")[:300]
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO drive_notifications (user_uid, kind, title, body, link, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (user_uid, kind, title, body, link, datetime.utcnow()),
                )
                nid = cur.fetchone()[0]
                conn.commit()
                cur.close()
                _put_conn(conn)
                return nid
            except Exception as e:
                logger.error(f"Drive store: add_notification failed: {e}")
                return None
        items = _json_load("drive_notifications.json", [])
        nid = (items[-1]["id"] + 1) if items else 1
        items.append({"id": nid, "user_uid": user_uid, "kind": kind, "title": title, "body": body,
                      "link": link, "read": False, "created_at": datetime.utcnow().isoformat()})
        _json_save("drive_notifications.json", items[-3000:])
        return nid


def list_notifications(user_uid, limit=30):
    if not user_uid:
        return []
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute(
                "SELECT id, kind, title, body, link, is_read, created_at FROM drive_notifications "
                "WHERE user_uid = %s ORDER BY id DESC LIMIT %s", (user_uid, limit))
            rows = cur.fetchall()
            cur.close()
            _put_conn(conn)
            return [{"id": r[0], "kind": r[1], "title": r[2], "body": r[3], "link": r[4],
                     "read": r[5], "created_at": r[6]} for r in rows]
        except Exception as e:
            logger.error(f"Drive store: list_notifications failed: {e}")
            return []
    mine = [n for n in _json_load("drive_notifications.json", []) if n.get("user_uid") == user_uid]
    return list(reversed(mine))[:limit]


def count_unread(user_uid):
    if not user_uid:
        return 0
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM drive_notifications WHERE user_uid = %s AND NOT is_read", (user_uid,))
            n = cur.fetchone()[0]
            cur.close()
            _put_conn(conn)
            return n
        except Exception as e:
            logger.error(f"Drive store: count_unread failed: {e}")
            return 0
    return sum(1 for n in _json_load("drive_notifications.json", [])
               if n.get("user_uid") == user_uid and not n.get("read"))


def mark_notifications_read(user_uid):
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("UPDATE drive_notifications SET is_read = TRUE WHERE user_uid = %s AND NOT is_read", (user_uid,))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: mark_notifications_read failed: {e}")
                return False
        items = _json_load("drive_notifications.json", [])
        for n in items:
            if n.get("user_uid") == user_uid:
                n["read"] = True
        _json_save("drive_notifications.json", items)
        return True


# --------------------------------------------------------------------------
# Comments
# --------------------------------------------------------------------------

def add_comment(flp_id, user_uid, username, body):
    body = (body or "").strip()[:1000]
    if not flp_id or not body:
        return None
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO drive_comments (flp_id, user_uid, username, body, created_at) "
                    "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    (flp_id, user_uid, username, body, datetime.utcnow()))
                cid = cur.fetchone()[0]
                conn.commit()
                cur.close()
                _put_conn(conn)
                return cid
            except Exception as e:
                logger.error(f"Drive store: add_comment failed: {e}")
                return None
        items = _json_load("drive_comments.json", [])
        cid = (items[-1]["id"] + 1) if items else 1
        items.append({"id": cid, "flp_id": flp_id, "user_uid": user_uid, "username": username,
                      "body": body, "created_at": datetime.utcnow().isoformat()})
        _json_save("drive_comments.json", items[-5000:])
        return cid


def list_comments(flp_id, limit=100):
    if not flp_id:
        return []
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT id, flp_id, user_uid, username, body, created_at FROM drive_comments "
                        "WHERE flp_id = %s ORDER BY id DESC LIMIT %s", (flp_id, limit))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            cur.close()
            _put_conn(conn)
            return rows
        except Exception as e:
            logger.error(f"Drive store: list_comments failed: {e}")
            return []
    items = [c for c in _json_load("drive_comments.json", []) if c.get("flp_id") == flp_id]
    return list(reversed(items))[:limit]


def count_comments(flp_id):
    return len(list_comments(flp_id, limit=100000))


def delete_comment(cid, user_uid=None, is_owner=False):
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("SELECT user_uid FROM drive_comments WHERE id = %s", (cid,))
                row = cur.fetchone()
                if not row:
                    cur.close()
                    _put_conn(conn)
                    return False
                if not is_owner and row[0] != user_uid:
                    cur.close()
                    _put_conn(conn)
                    return False
                cur.execute("DELETE FROM drive_comments WHERE id = %s", (cid,))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: delete_comment failed: {e}")
                return False
        items = _json_load("drive_comments.json", [])
        kept = []
        for c in items:
            if str(c.get("id")) != str(cid):
                kept.append(c)
                continue
            if not is_owner and c.get("user_uid") != user_uid:
                kept.append(c)
                continue
        if len(kept) != len(items):
            _json_save("drive_comments.json", kept)
            return True
        return False


# --------------------------------------------------------------------------
# Follows (tracks + users)
# --------------------------------------------------------------------------

def toggle_follow(follower_uid, target_type, target_id):
    """Follow/unfollow. Returns True if now following, False if unfollowed."""
    if not follower_uid or target_type not in ("flp", "user") or not target_id:
        return None
    target_id = target_id.strip()
    if not target_id:
        return None
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute("SELECT 1 FROM drive_follows WHERE follower_uid = %s AND target_type = %s AND target_id = %s",
                            (follower_uid, target_type, target_id))
                exists = cur.fetchone()
                if exists:
                    cur.execute("DELETE FROM drive_follows WHERE follower_uid = %s AND target_type = %s AND target_id = %s",
                                (follower_uid, target_type, target_id))
                    conn.commit()
                    cur.close()
                    _put_conn(conn)
                    return False
                cur.execute(
                    "INSERT INTO drive_follows (follower_uid, target_type, target_id, created_at) VALUES (%s, %s, %s, %s)",
                    (follower_uid, target_type, target_id, datetime.utcnow()))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: toggle_follow failed: {e}")
                return None
        items = _json_load("drive_follows.json", [])
        key = (follower_uid, target_type, target_id)
        matches = [f for f in items if (f.get("follower_uid"), f.get("target_type"), f.get("target_id")) == key]
        if matches:
            items = [f for f in items if (f.get("follower_uid"), f.get("target_type"), f.get("target_id")) != key]
            _json_save("drive_follows.json", items)
            return False
        items.append({"follower_uid": follower_uid, "target_type": target_type, "target_id": target_id,
                      "created_at": datetime.utcnow().isoformat()})
        _json_save("drive_follows.json", items[-50000:])
        return True


def is_following(follower_uid, target_type, target_id):
    if not follower_uid or not target_id:
        return False
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM drive_follows WHERE follower_uid = %s AND target_type = %s AND target_id = %s",
                        (follower_uid, target_type, target_id))
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            return bool(row)
        except Exception as e:
            logger.error(f"Drive store: is_following failed: {e}")
            return False
    for f in _json_load("drive_follows.json", []):
        if (f.get("follower_uid") == follower_uid and f.get("target_type") == target_type
                and f.get("target_id") == target_id):
            return True
    return False


def follow_count(target_type, target_id):
    if not target_id:
        return 0
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM drive_follows WHERE target_type = %s AND target_id = %s",
                        (target_type, target_id))
            n = cur.fetchone()[0]
            cur.close()
            _put_conn(conn)
            return n
        except Exception as e:
            logger.error(f"Drive store: follow_count failed: {e}")
            return 0
    return sum(1 for f in _json_load("drive_follows.json", [])
               if f.get("target_type") == target_type and f.get("target_id") == target_id)


def list_user_connections(username, relation="followers", limit=50):
    """List public user follows for a profile, newest first."""
    username = (username or "").strip()[:40]
    if not username or relation not in ("followers", "following"):
        return []
    limit = max(1, min(int(limit or 50), 100))
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            if relation == "followers":
                cur.execute(
                    "SELECT u.uid,u.username FROM drive_follows f "
                    "JOIN drive_users profile ON LOWER(profile.username)=LOWER(f.target_id) "
                    "JOIN drive_users u ON u.uid=f.follower_uid "
                    "WHERE f.target_type='user' AND LOWER(profile.username)=LOWER(%s) "
                    "ORDER BY f.created_at DESC LIMIT %s", (username, limit))
            else:
                cur.execute(
                    "SELECT u.uid,u.username FROM drive_follows f "
                    "JOIN drive_users profile ON profile.uid=f.follower_uid "
                    "JOIN drive_users u ON LOWER(u.username)=LOWER(f.target_id) "
                    "WHERE f.target_type='user' AND LOWER(profile.username)=LOWER(%s) "
                    "ORDER BY f.created_at DESC LIMIT %s", (username, limit))
            rows = cur.fetchall()
            cur.close()
            _put_conn(conn)
            return [{"uid": row[0], "username": row[1]} for row in rows]
        except Exception as e:
            logger.error("Drive store: list_user_connections failed: %s", e)
            return []
    users = _json_load("drive_users.json", {})
    profile = next((u for u in users.values() if u.get("username", "").lower() == username.lower()), None)
    if not profile:
        return []
    follows = _json_load("drive_follows.json", [])
    if relation == "followers":
        uids = [f.get("follower_uid") for f in follows
                if f.get("target_type") == "user" and f.get("target_id", "").lower() == username.lower()]
    else:
        uids = [next((u.get("uid") for u in users.values()
                      if u.get("username", "").lower() == f.get("target_id", "").lower()), None)
                for f in follows if f.get("follower_uid") == profile.get("uid") and f.get("target_type") == "user"]
    by_uid = {u.get("uid"): u for u in users.values()}
    return [{"uid": uid, "username": by_uid[uid].get("username")} for uid in reversed(uids)
            if uid in by_uid][:limit]


def list_flp_followers(flp_id, limit=100):
    """Return [{uid, username}] of users following a given FLP (track)."""
    flp_id = (flp_id or "").strip()
    if not flp_id:
        return []
    limit = max(1, min(int(limit or 100), 200))
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute(
                "SELECT u.uid,u.username FROM drive_follows f "
                "JOIN drive_users u ON u.uid=f.follower_uid "
                "WHERE f.target_type='flp' AND LOWER(f.target_id)=LOWER(%s) "
                "ORDER BY f.created_at DESC LIMIT %s", (flp_id, limit))
            rows = cur.fetchall()
            cur.close()
            _put_conn(conn)
            return [{"uid": row[0], "username": row[1]} for row in rows]
        except Exception as e:
            logger.error("Drive store: list_flp_followers failed: %s", e)
            return []
    follows = _json_load("drive_follows.json", [])
    users = _json_load("drive_users.json", {})
    uids = [f.get("follower_uid") for f in follows
            if f.get("target_type") == "flp" and f.get("target_id", "").lower() == flp_id.lower()]
    by_uid = {u.get("uid"): u for u in users.values()}
    return [{"uid": uid, "username": by_uid[uid].get("username")} for uid in uids
            if uid in by_uid][:limit]


def user_following_count(username):
    profile = get_user_by_username(username)
    if not profile:
        return 0
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM drive_follows WHERE follower_uid=%s AND target_type='user'", (profile["uid"],))
            count = cur.fetchone()[0]
            cur.close()
            _put_conn(conn)
            return count
        except Exception as e:
            logger.error("Drive store: user_following_count failed: %s", e)
            return 0
    return sum(1 for f in _json_load("drive_follows.json", [])
               if f.get("follower_uid") == profile["uid"] and f.get("target_type") == "user")


# --------------------------------------------------------------------------
# Changelog (Genius-style "what changed" feed per FLP)
# --------------------------------------------------------------------------

def add_changelog(flp_id, user_uid, username, kind, detail=""):
    if not flp_id or not kind:
        return None
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO drive_changelog (flp_id, user_uid, username, kind, detail, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (flp_id, user_uid, username, kind, detail[:500], datetime.utcnow()))
                cid = cur.fetchone()[0]
                conn.commit()
                cur.close()
                _put_conn(conn)
                return cid
            except Exception as e:
                logger.error(f"Drive store: add_changelog failed: {e}")
                return None
        items = _json_load("drive_changelog.json", [])
        cid = (items[-1]["id"] + 1) if items else 1
        items.append({"id": cid, "flp_id": flp_id, "user_uid": user_uid, "username": username,
                      "kind": kind, "detail": detail[:500], "created_at": datetime.utcnow().isoformat()})
        _json_save("drive_changelog.json", items[-5000:])
        return cid


def list_changelog(flp_id, limit=50):
    if not flp_id:
        return []
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT id, flp_id, user_uid, username, kind, detail, created_at FROM drive_changelog "
                        "WHERE flp_id = %s ORDER BY id DESC LIMIT %s", (flp_id, limit))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            cur.close()
            _put_conn(conn)
            return rows
        except Exception as e:
            logger.error(f"Drive store: list_changelog failed: {e}")
            return []
    items = [c for c in _json_load("drive_changelog.json", []) if c.get("flp_id") == flp_id]
    return list(reversed(items))[:limit]


# --------------------------------------------------------------------------
# Avatar moderation flags
# --------------------------------------------------------------------------

def flag_avatar(uid, flagged, reason=""):
    with _lock:
        if _pg_available:
            try:
                conn = _get_conn()
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO drive_avatar_flags (uid, flagged, reason) VALUES (%s, %s, %s) "
                    "ON CONFLICT (uid) DO UPDATE SET flagged = EXCLUDED.flagged, reason = EXCLUDED.reason",
                    (uid, bool(flagged), reason[:300]))
                conn.commit()
                cur.close()
                _put_conn(conn)
                return True
            except Exception as e:
                logger.error(f"Drive store: flag_avatar failed: {e}")
                return False
        flags = _json_load("drive_avatar_flags.json", {})
        flags[uid] = {"flagged": bool(flagged), "reason": reason[:300]}
        _json_save("drive_avatar_flags.json", flags)
        return True


def get_avatar_flag(uid):
    if not uid:
        return {"flagged": False, "reason": ""}
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT flagged, reason FROM drive_avatar_flags WHERE uid = %s", (uid,))
            row = cur.fetchone()
            cur.close()
            _put_conn(conn)
            return {"flagged": bool(row[0]), "reason": row[1] or ""} if row else {"flagged": False, "reason": ""}
        except Exception as e:
            logger.error(f"Drive store: get_avatar_flag failed: {e}")
            return {"flagged": False, "reason": ""}
    return _json_load("drive_avatar_flags.json", {}).get(uid) or {"flagged": False, "reason": ""}


def list_users_moderation():
    """All accounts with their avatar-moderation status (for the admin page)."""
    out = []
    if _pg_available:
        try:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute("SELECT uid, username, role, points, avatar_v, avatar_approved, verified FROM drive_users ORDER BY points DESC, username")
            users = [{"uid": r[0], "username": r[1], "role": r[2], "points": r[3],
                      "avatar_v": int(r[4] or 0), "avatar_approved": bool(r[5]),
                      "verified": bool(r[6])}
                     for r in cur.fetchall()]
            cur.close()
            _put_conn(conn)
        except Exception as e:
            logger.error(f"Drive store: list_users_moderation failed: {e}")
            return []
    else:
        users = [{"uid": u["uid"], "username": u["username"], "role": u.get("role", "user"),
                  "points": u.get("points", 0), "avatar_v": int(u.get("avatar_v") or 0),
                  "avatar_approved": bool(u.get("avatar_approved")),
                  "verified": bool(u.get("verified"))}
                 for u in _json_load("drive_users.json", {}).values()]
    flags = _json_load("drive_avatar_flags.json", {}) if not _pg_available else {}
    for u in users:
        if _pg_available:
            fl = get_avatar_flag(u["uid"])
        else:
            fl = flags.get(u["uid"]) or {"flagged": False, "reason": ""}
        avatar_url = f"/drive/avatar/{u['username']}?v={u['avatar_v']}" if u["avatar_v"] else ""
        out.append({"username": u["username"], "role": u["role"], "points": u["points"],
                    "avatar_url": avatar_url,
                    "has_avatar": bool(u["avatar_v"]),
                    "avatar_approved": bool(u["avatar_approved"]),
                    "verified": bool(u["verified"]),
                    "flagged": bool(fl["flagged"]), "reason": fl.get("reason") or ""})
    return out
