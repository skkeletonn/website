"""Aggregate submitted Drive searches using the existing Postgres database."""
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
_ttl = 300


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
                        CREATE TABLE IF NOT EXISTS drive_search_counts (
                            term TEXT NOT NULL,
                            day DATE NOT NULL DEFAULT CURRENT_DATE,
                            hits BIGINT NOT NULL DEFAULT 1,
                            PRIMARY KEY (term, day)
                        )
                    """)
            _db_ready = True
        return conn
    except Exception:
        conn.close()
        raise


def record(title):
    """Count a canonical project title supplied by the catalog."""
    global _last_cleanup
    term = normalize(title)
    if not 1 <= len(term) <= 500:
        return
    with _lock:
        conn = None
        try:
            conn = _connect()
            if conn is None:
                if len(_memory) < 2000 or term in _memory:
                    _memory[term] += 1
                return
            with conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO drive_search_counts (term, day, hits)
                        VALUES (%s, CURRENT_DATE, 1)
                        ON CONFLICT (term, day)
                        DO UPDATE SET hits = drive_search_counts.hits + 1
                    """, (term,))
                    if time.time() - _last_cleanup > 86400:
                        cur.execute("DELETE FROM drive_search_counts WHERE day < CURRENT_DATE - 29")
                        _last_cleanup = time.time()
        except Exception as exc:
            log.warning("Drive search count unavailable: %s", exc)
        finally:
            if conn is not None:
                conn.close()


def popular(titles):
    """Return matching canonical titles from the last 30 days, cached for five minutes."""
    global _cache
    with _lock:
        now = time.time()
        if now < _cache[0]:
            return list(_cache[1])
        conn = None
        try:
            conn = _connect()
            if conn is None:
                terms = [term for term, _ in _memory.most_common() if term in titles][:8]
            else:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            SELECT term FROM drive_search_counts
                            WHERE day >= CURRENT_DATE - 29 AND term = ANY(%s)
                            GROUP BY term ORDER BY SUM(hits) DESC, term LIMIT 8
                        """, (titles,))
                        terms = [row[0] for row in cur.fetchall()]
        except Exception as exc:
            log.warning("Popular Drive searches unavailable: %s", exc)
            terms = []
        finally:
            if conn is not None:
                conn.close()
        _cache = (now + _ttl, terms)
        return list(terms)
