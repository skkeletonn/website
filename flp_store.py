"""Storage layer for the Wifiskeleton Drive archive.

Uses Postgres (DATABASE_URL) when available - durable across Render restarts -
and falls back to JSON files in data/ for local development.

Tables (Postgres):
  drive_users    - registered accounts (username + hashed password + points)
  drive_requests - submitted name/cover/soundcloud requests
  drive_points   - legacy per-client points (kept for migration safety)
  drive_overrides- approved changes merged over flps_data.py
"""

import os
import re
import json
import logging
import threading
import secrets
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
        _conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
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
                has_instrumental BOOLEAN,
                updated_at       TIMESTAMP NOT NULL
            )
        """)
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS drive_file_ids (
                flp_id   TEXT PRIMARY KEY,
                drive_id TEXT NOT NULL
            )
        """)
        _conn.commit()
        _cur.close()
        _conn.close()
        _pg_available = True
        logger.info("Drive store: Postgres ready")
    except Exception as e:
        logger.warning(f"Drive store: Postgres unavailable ({e}), using JSON files")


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
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            cur.execute("SELECT uid, username, points, created_at FROM drive_users WHERE LOWER(username) = LOWER(%s)", (username,))
            row = cur.fetchone()
            cur.close()
            conn.close()
            return {"uid": row[0], "username": row[1], "points": row[2], "created_at": row[3]} if row else None
        except Exception as e:
            logger.error(f"Drive store: get_user_by_username failed: {e}")
            return None
    for u in _json_load("drive_users.json", {}).values():
        if u["username"].lower() == username.lower():
            return {"uid": u["uid"], "username": u["username"], "points": u.get("points", 0), "created_at": u.get("created_at")}
    return None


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
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("SELECT 1 FROM drive_users WHERE username = %s", (username,))
                if cur.fetchone():
                    cur.close()
                    conn.close()
                    return None, "That username is taken."
                cur.execute(
                    "INSERT INTO drive_users (uid, username, password_hash, points, created_at) VALUES (%s, %s, %s, 0, %s)",
                    (uid, username, pw_hash, datetime.utcnow()),
                )
                conn.commit()
                cur.close()
                conn.close()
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
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            cur.execute(
                "SELECT uid, username, password_hash, points FROM drive_users WHERE username = %s",
                (username,),
            )
            row = cur.fetchone()
            cur.close()
            conn.close()
            if row and check_password_hash(row[2], password):
                return {"uid": row[0], "username": row[1], "points": row[3]}
            return None
        except Exception as e:
            logger.error(f"Drive store: verify_user failed: {e}")
            return None
    user = next((u for u in _json_load("drive_users.json", {}).values()
                 if u["username"].lower() == username.lower()), None)
    if user and check_password_hash(user["password_hash"], password):
        return {"uid": user["uid"], "username": user["username"], "points": user.get("points", 0)}
    return None


def get_user(uid):
    if not uid:
        return None
    if _pg_available:
        try:
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            cur.execute("SELECT uid, username, points FROM drive_users WHERE uid = %s", (uid,))
            row = cur.fetchone()
            cur.close()
            conn.close()
            return {"uid": row[0], "username": row[1], "points": row[2]} if row else None
        except Exception as e:
            logger.error(f"Drive store: get_user failed: {e}")
            return None
    user = _json_load("drive_users.json", {}).get(uid)
    if not user:
        return None
    return {"uid": user["uid"], "username": user["username"], "points": user.get("points", 0)}


# --------------------------------------------------------------------------
# Overrides
# --------------------------------------------------------------------------

def get_overrides():
    """Return {flp_id: {name, cover, soundcloud, has_instrumental}}."""
    if _pg_available:
        try:
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            cur.execute("SELECT flp_id, name, cover, soundcloud, has_instrumental FROM drive_overrides")
            rows = cur.fetchall()
            cur.close()
            conn.close()
            return {
                r[0]: {"name": r[1], "cover": r[2], "soundcloud": r[3],
                       "has_instrumental": r[4]}
                for r in rows
            }
        except Exception as e:
            logger.error(f"Drive store: get_overrides failed: {e}")
            return {}
    return _json_load("drive_overrides.json", {})


def save_override(flp_id, data):
    """Merge a dict of override fields for one FLP."""
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO drive_overrides (flp_id, name, cover, soundcloud, has_instrumental, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (flp_id) DO UPDATE SET
                        name = COALESCE(EXCLUDED.name, drive_overrides.name),
                        cover = COALESCE(EXCLUDED.cover, drive_overrides.cover),
                        soundcloud = COALESCE(EXCLUDED.soundcloud, drive_overrides.soundcloud),
                        has_instrumental = COALESCE(EXCLUDED.has_instrumental, drive_overrides.has_instrumental),
                        updated_at = EXCLUDED.updated_at
                """, (
                    flp_id, data.get("name"), data.get("cover"),
                    data.get("soundcloud"), data.get("has_instrumental"),
                    datetime.utcnow(),
                ))
                conn.commit()
                cur.close()
                conn.close()
                return True
            except Exception as e:
                logger.error(f"Drive store: save_override failed: {e}")
                return False
        overrides = _json_load("drive_overrides.json", {})
        entry = overrides.setdefault(flp_id, {})
        for key in ("name", "cover", "soundcloud", "has_instrumental"):
            if key in data and data[key] is not None:
                entry[key] = data[key]
        _json_save("drive_overrides.json", overrides)
        return True


def delete_override(flp_id):
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("DELETE FROM drive_overrides WHERE flp_id = %s", (flp_id,))
                conn.commit()
                cur.close()
                conn.close()
                return True
            except Exception as e:
                logger.error(f"Drive store: delete_override failed: {e}")
                return False
        overrides = _json_load("drive_overrides.json", {})
        if flp_id in overrides:
            del overrides[flp_id]
            _json_save("drive_overrides.json", overrides)
        return True


# --------------------------------------------------------------------------
# Per-FLP Drive file IDs (maps a project to its own file, not the whole zip)
# --------------------------------------------------------------------------

def get_drive_file_ids():
    """Return {flp_id: drive_file_id} for projects with their own Drive file."""
    if _pg_available:
        try:
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            cur.execute("SELECT flp_id, drive_id FROM drive_file_ids")
            rows = cur.fetchall()
            cur.close()
            conn.close()
            return {r[0]: r[1] for r in rows}
        except Exception as e:
            logger.error(f"Drive store: get_drive_file_ids failed: {e}")
            return {}
    return _json_load("drive_file_ids.json", {})


def set_drive_file_ids(mapping):
    """Replace the entire drive_file_ids map. mapping = {flp_id: drive_id}."""
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("DELETE FROM drive_file_ids")
                for flp_id, drive_id in mapping.items():
                    cur.execute(
                        "INSERT INTO drive_file_ids (flp_id, drive_id) VALUES (%s, %s)",
                        (flp_id, drive_id),
                    )
                conn.commit()
                cur.close()
                conn.close()
                return True
            except Exception as e:
                logger.error(f"Drive store: set_drive_file_ids failed: {e}")
                return False
        _json_save("drive_file_ids.json", mapping)
        return True


def set_drive_file_id(flp_id, drive_id):
    """Set a single project's Drive file ID (used by the per-row admin editor)."""
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO drive_file_ids (flp_id, drive_id) VALUES (%s, %s) "
                    "ON CONFLICT (flp_id) DO UPDATE SET drive_id = EXCLUDED.drive_id",
                    (flp_id, drive_id),
                )
                conn.commit()
                cur.close()
                conn.close()
                return True
            except Exception as e:
                logger.error(f"Drive store: set_drive_file_id failed: {e}")
                return False
        ids = _json_load("drive_file_ids.json", {})
        ids[flp_id] = drive_id
        _json_save("drive_file_ids.json", ids)
        return True


def delete_drive_file_id(flp_id):
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("DELETE FROM drive_file_ids WHERE flp_id = %s", (flp_id,))
                conn.commit()
                cur.close()
                conn.close()
                return True
            except Exception as e:
                logger.error(f"Drive store: delete_drive_file_id failed: {e}")
                return False
        ids = _json_load("drive_file_ids.json", {})
        if flp_id in ids:
            del ids[flp_id]
            _json_save("drive_file_ids.json", ids)
        return True


# --------------------------------------------------------------------------
# Requests
# --------------------------------------------------------------------------

def add_request(flp_id, kind, value, notes, user_uid, username, points):
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO drive_requests
                        (flp_id, kind, value, notes, status, user_uid, username, points, created_at)
                    VALUES (%s, %s, %s, %s, 'pending', %s, %s, %s, %s)
                    RETURNING id
                """, (flp_id, kind, value, notes, user_uid, username, points, datetime.utcnow()))
                rid = cur.fetchone()[0]
                conn.commit()
                cur.close()
                conn.close()
                return rid
            except Exception as e:
                logger.error(f"Drive store: add_request failed: {e}")
                return None
        requests = _json_load("drive_requests.json", [])
        rid = len(requests) + 1
        requests.append({
            "id": rid, "flp_id": flp_id, "kind": kind, "value": value,
            "notes": notes, "status": "pending", "user_uid": user_uid,
            "username": username, "points": points,
            "created_at": datetime.utcnow().isoformat(),
        })
        _json_save("drive_requests.json", requests)
        return rid


def list_requests(status=None, flp_id=None, user_uid=None):
    if _pg_available:
        try:
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            query = "SELECT id, flp_id, kind, value, notes, status, user_uid, username, points, created_at FROM drive_requests"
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
            conn.close()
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
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("UPDATE drive_requests SET status = %s WHERE id = %s", (status, rid))
                conn.commit()
                cur.close()
                conn.close()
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
    since = (datetime.utcnow() - timedelta(hours=24)).isoformat()
    return len([r for r in list_requests(user_uid=user_uid)
                if r.get("created_at", "") >= since])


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
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                if username:
                    cur.execute("UPDATE drive_users SET points = points + %s, username = %s WHERE uid = %s",
                                (points, username, user_uid))
                else:
                    cur.execute("UPDATE drive_users SET points = points + %s WHERE uid = %s",
                                (points, user_uid))
                conn.commit()
                cur.close()
                conn.close()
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
    if _pg_available:
        try:
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            cur.execute("SELECT username, points FROM drive_users ORDER BY points DESC, username LIMIT %s", (limit,))
            rows = cur.fetchall()
            cur.close()
            conn.close()
            return [{"username": r[0], "points": r[1]} for r in rows]
        except Exception as e:
            logger.error(f"Drive store: get_leaderboard failed: {e}")
            return []
    users = _json_load("drive_users.json", {}).values()
    board = [{"username": u["username"], "points": u.get("points", 0)} for u in users]
    board.sort(key=lambda x: (-x["points"], x["username"].lower()))
    return board[:limit]


# --------------------------------------------------------------------------
# Legacy client-uid points (kept so old localStorage ids don't break)
# --------------------------------------------------------------------------

def award_points_legacy(uid, username, points):
    if not points:
        return
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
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
                conn.close()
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
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            cur.execute("SELECT username, points FROM drive_points WHERE uid = %s", (uid,))
            row = cur.fetchone()
            cur.close()
            conn.close()
            return {"username": row[0], "points": row[1]} if row else {"username": "", "points": 0}
        except Exception as e:
            logger.error(f"Drive store: get_points_legacy failed: {e}")
            return {"username": "", "points": 0}
    entry = _json_load("drive_points.json", {}).get(uid)
    return entry or {"username": "", "points": 0}
