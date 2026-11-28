"""Storage layer for the FLP archive.

Uses Postgres (DATABASE_URL) when available - durable across Render restarts -
and falls back to JSON files in data/ for local development.

Tables (Postgres):
  flp_requests  - submitted name/cover/soundcloud requests
  flp_points    - Genius-style contribution points per user
  flp_overrides - approved changes merged over flps_data.py
"""

import os
import json
import logging
import threading
from datetime import datetime, timedelta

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
            CREATE TABLE IF NOT EXISTS flp_requests (
                id          SERIAL PRIMARY KEY,
                flp_id      TEXT NOT NULL,
                kind        TEXT NOT NULL,
                value       TEXT,
                notes       TEXT,
                status      TEXT NOT NULL DEFAULT 'pending',
                requester   TEXT,
                requester_uid TEXT,
                points      INT NOT NULL DEFAULT 0,
                created_at  TIMESTAMP NOT NULL
            )
        """)
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS flp_points (
                uid        TEXT PRIMARY KEY,
                username   TEXT NOT NULL,
                points     INT NOT NULL DEFAULT 0,
                updated_at TIMESTAMP NOT NULL
            )
        """)
        _cur.execute("""
            CREATE TABLE IF NOT EXISTS flp_overrides (
                flp_id           TEXT PRIMARY KEY,
                name             TEXT,
                cover            TEXT,
                soundcloud       TEXT,
                has_instrumental BOOLEAN,
                updated_at       TIMESTAMP NOT NULL
            )
        """)
        _conn.commit()
        _cur.close()
        _conn.close()
        _pg_available = True
        logger.info("FLP store: Postgres ready")
    except Exception as e:
        logger.warning(f"FLP store: Postgres unavailable ({e}), using JSON files")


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
        logger.error(f"FLP store: failed to write {name}: {e}")


# --------------------------------------------------------------------------
# Overrides
# --------------------------------------------------------------------------

def get_overrides():
    """Return {flp_id: {name, cover, soundcloud, has_instrumental}}."""
    if _pg_available:
        try:
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            cur.execute("SELECT flp_id, name, cover, soundcloud, has_instrumental FROM flp_overrides")
            rows = cur.fetchall()
            cur.close()
            conn.close()
            return {
                r[0]: {"name": r[1], "cover": r[2], "soundcloud": r[3],
                       "has_instrumental": r[4]}
                for r in rows
            }
        except Exception as e:
            logger.error(f"FLP store: get_overrides failed: {e}")
            return {}
    return _json_load("flp_overrides.json", {})


def save_override(flp_id, data):
    """Merge a dict of override fields for one FLP."""
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO flp_overrides (flp_id, name, cover, soundcloud, has_instrumental, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (flp_id) DO UPDATE SET
                        name = COALESCE(EXCLUDED.name, flp_overrides.name),
                        cover = COALESCE(EXCLUDED.cover, flp_overrides.cover),
                        soundcloud = COALESCE(EXCLUDED.soundcloud, flp_overrides.soundcloud),
                        has_instrumental = COALESCE(EXCLUDED.has_instrumental, flp_overrides.has_instrumental),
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
                logger.error(f"FLP store: save_override failed: {e}")
                return False
        overrides = _json_load("flp_overrides.json", {})
        entry = overrides.setdefault(flp_id, {})
        for key in ("name", "cover", "soundcloud", "has_instrumental"):
            if key in data and data[key] is not None:
                entry[key] = data[key]
        _json_save("flp_overrides.json", overrides)
        return True


def delete_override(flp_id):
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("DELETE FROM flp_overrides WHERE flp_id = %s", (flp_id,))
                conn.commit()
                cur.close()
                conn.close()
                return True
            except Exception as e:
                logger.error(f"FLP store: delete_override failed: {e}")
                return False
        overrides = _json_load("flp_overrides.json", {})
        if flp_id in overrides:
            del overrides[flp_id]
            _json_save("flp_overrides.json", overrides)
        return True


# --------------------------------------------------------------------------
# Requests
# --------------------------------------------------------------------------

def add_request(flp_id, kind, value, notes, requester, requester_uid, points):
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO flp_requests
                        (flp_id, kind, value, notes, status, requester, requester_uid, points, created_at)
                    VALUES (%s, %s, %s, %s, 'pending', %s, %s, %s, %s)
                    RETURNING id
                """, (flp_id, kind, value, notes, requester, requester_uid, points, datetime.utcnow()))
                rid = cur.fetchone()[0]
                conn.commit()
                cur.close()
                conn.close()
                return rid
            except Exception as e:
                logger.error(f"FLP store: add_request failed: {e}")
                return None
        requests = _json_load("flp_requests.json", [])
        rid = len(requests) + 1
        requests.append({
            "id": rid, "flp_id": flp_id, "kind": kind, "value": value,
            "notes": notes, "status": "pending", "requester": requester,
            "requester_uid": requester_uid, "points": points,
            "created_at": datetime.utcnow().isoformat(),
        })
        _json_save("flp_requests.json", requests)
        return rid


def list_requests(status=None, flp_id=None):
    if _pg_available:
        try:
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            query = "SELECT id, flp_id, kind, value, notes, status, requester, requester_uid, points, created_at FROM flp_requests"
            params = []
            clauses = []
            if status:
                clauses.append("status = %s")
                params.append(status)
            if flp_id:
                clauses.append("flp_id = %s")
                params.append(flp_id)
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
            logger.error(f"FLP store: list_requests failed: {e}")
            return []
    requests = _json_load("flp_requests.json", [])
    out = requests
    if status:
        out = [r for r in out if r.get("status") == status]
    if flp_id:
        out = [r for r in out if r.get("flp_id") == flp_id]
    return list(reversed(out))


def set_request_status(rid, status):
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("UPDATE flp_requests SET status = %s WHERE id = %s", (status, rid))
                conn.commit()
                cur.close()
                conn.close()
                return True
            except Exception as e:
                logger.error(f"FLP store: set_request_status failed: {e}")
                return False
        requests = _json_load("flp_requests.json", [])
        for r in requests:
            if r.get("id") == rid:
                r["status"] = status
        _json_save("flp_requests.json", requests)
        return True


# --------------------------------------------------------------------------
# Points
# --------------------------------------------------------------------------

def award_points(uid, username, points):
    """Add points to a user (uid is a client-generated localStorage id)."""
    if not points:
        return
    with _lock:
        if _pg_available:
            try:
                conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO flp_points (uid, username, points, updated_at)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (uid) DO UPDATE SET
                        points = flp_points.points + EXCLUDED.points,
                        username = EXCLUDED.username,
                        updated_at = EXCLUDED.updated_at
                """, (uid, username, points, datetime.utcnow()))
                conn.commit()
                cur.close()
                conn.close()
                return True
            except Exception as e:
                logger.error(f"FLP store: award_points failed: {e}")
                return False
        points_db = _json_load("flp_points.json", {})
        entry = points_db.setdefault(uid, {"username": username, "points": 0})
        entry["points"] += points
        entry["username"] = username
        _json_save("flp_points.json", points_db)
        return True


def get_points(uid):
    if _pg_available:
        try:
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            cur.execute("SELECT username, points FROM flp_points WHERE uid = %s", (uid,))
            row = cur.fetchone()
            cur.close()
            conn.close()
            return {"username": row[0], "points": row[1]} if row else {"username": "", "points": 0}
        except Exception as e:
            logger.error(f"FLP store: get_points failed: {e}")
            return {"username": "", "points": 0}
    entry = _json_load("flp_points.json", {}).get(uid)
    return entry or {"username": "", "points": 0}


def get_leaderboard(limit=50):
    if _pg_available:
        try:
            conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=5)
            cur = conn.cursor()
            cur.execute("SELECT username, points FROM flp_points ORDER BY points DESC, username LIMIT %s", (limit,))
            rows = cur.fetchall()
            cur.close()
            conn.close()
            return [{"username": r[0], "points": r[1]} for r in rows]
        except Exception as e:
            logger.error(f"FLP store: get_leaderboard failed: {e}")
            return []
    points_db = _json_load("flp_points.json", {})
    board = [{"username": v["username"], "points": v.get("points", 0)} for v in points_db.values()]
    board.sort(key=lambda x: (-x["points"], x["username"].lower()))
    return board[:limit]


def request_count_today(uid):
    """Count requests submitted by this uid in the last 24h (anti-farm cap)."""
    since = (datetime.utcnow() - timedelta(hours=24)).isoformat()
    return len([r for r in list_requests() if r.get("requester_uid") == uid and r.get("created_at", "") >= since])
