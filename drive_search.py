"""Count selected, named Drive projects in the existing database."""
import logging
import os
import threading
import time
from collections import Counter

log = logging.getLogger(__name__)
_lock = threading.Lock()
_cache = (0, [])
_memory = Counter()
_last_cleanup = 0
_db_ready = False


def normalize(value):
    return " ".join(str(value or "").casefold().split())


def _connect():
    global _db_ready
    url = os.environ.get("DATABASE_URL")
    if not url:
        return None
    import psycopg2
    conn = psycopg2.connect(url, sslmode="require", connect_timeout=3)
    try:
        if not _db_ready:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS drive_title_search_counts (
                            project_id TEXT NOT NULL,
                            day DATE NOT NULL DEFAULT CURRENT_DATE,
                            hits BIGINT NOT NULL DEFAULT 1,
                            PRIMARY KEY (project_id, day)
                        )
                    """)
            _db_ready = True
        return conn
    except Exception:
        conn.close()
        raise


def record(project_id):
    """The caller resolves a selection to a known, named project first."""
    global _last_cleanup
    if not project_id:
        return
    with _lock:
        conn = None
        try:
            conn = _connect()
            if conn is None:
                _memory[project_id] += 1
                return
            with conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO drive_title_search_counts (project_id, day, hits)
                        VALUES (%s, CURRENT_DATE, 1)
                        ON CONFLICT (project_id, day)
                        DO UPDATE SET hits = drive_title_search_counts.hits + 1
                    """, (project_id,))
                    if time.time() - _last_cleanup > 86400:
                        cur.execute("DELETE FROM drive_title_search_counts WHERE day < CURRENT_DATE - 29")
                        _last_cleanup = time.time()
        except Exception as exc:
            log.warning("Drive title count unavailable: %s", exc)
        finally:
            if conn is not None:
                conn.close()


def popular():
    """Return project IDs, cached for five minutes."""
    global _cache
    with _lock:
        now = time.time()
        if now < _cache[0]:
            return list(_cache[1])
        conn = None
        try:
            conn = _connect()
            if conn is None:
                ids = [key for key, _ in _memory.most_common(1000)]
            else:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            SELECT project_id FROM drive_title_search_counts
                            WHERE day >= CURRENT_DATE - 29
                            GROUP BY project_id ORDER BY SUM(hits) DESC, project_id LIMIT 1000
                        """)
                        ids = [row[0] for row in cur.fetchall()]
        except Exception as exc:
            log.warning("Popular Drive titles unavailable: %s", exc)
            ids = []
        finally:
            if conn is not None:
                conn.close()
        _cache = (now + 300, ids)
        return list(ids)
