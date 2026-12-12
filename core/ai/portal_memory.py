"""Navigation memory, AI response cache and AI usage accounting in the app database.

All tables live in the existing SQLite database and are created with
backward-compatible ``CREATE TABLE IF NOT EXISTS`` / ``ALTER TABLE ADD COLUMN``
migrations. Nothing here stores credentials, cookies or DOM element handles:
navigation hints are semantic labels that are re-validated on every visit.
"""

from datetime import datetime, timedelta, timezone
import json
import threading
import time

from config.settings import settings
from database.database import Database

_schema_lock = threading.Lock()
_schema_ready: set[str] = set()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_columns(conn, table: str, columns: dict[str, str]):
    existing = _columns(conn, table)
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def ensure_schema(db) -> None:
    """Create or migrate agentic tables once per database file."""
    key = str(getattr(db, "db_path", id(db)))
    with _schema_lock:
        if key in _schema_ready:
            return
        conn = db.get_connection()
        conn.execute("""CREATE TABLE IF NOT EXISTS portal_memory (
            company_key TEXT PRIMARY KEY, portal_url TEXT NOT NULL,
            last_success TEXT NOT NULL, failure_count INTEGER NOT NULL DEFAULT 0)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS search_ai_usage (
            search_id INTEGER PRIMARY KEY, calls INTEGER NOT NULL DEFAULT 0,
            reserved_tokens INTEGER NOT NULL DEFAULT 0, actual_tokens INTEGER NOT NULL DEFAULT 0,
            cache_hits INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)""")
        _add_columns(conn, "search_ai_usage", {
            "cache_hits": "INTEGER NOT NULL DEFAULT 0",
            "input_tokens": "INTEGER NOT NULL DEFAULT 0",
            "output_tokens": "INTEGER NOT NULL DEFAULT 0",
            "estimated_tokens": "INTEGER NOT NULL DEFAULT 0",
            "retry_calls": "INTEGER NOT NULL DEFAULT 0",
            "fallback_calls": "INTEGER NOT NULL DEFAULT 0",
        })
        conn.execute("""CREATE TABLE IF NOT EXISTS ai_response_cache (
            cache_key TEXT PRIMARY KEY, page_url TEXT NOT NULL, schema_name TEXT NOT NULL,
            response_json TEXT NOT NULL, saved_at TEXT NOT NULL)""")
        _add_columns(conn, "ai_response_cache", {"hits": "INTEGER NOT NULL DEFAULT 0"})
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_cache_page ON ai_response_cache(page_url)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_cache_saved ON ai_response_cache(saved_at)")
        conn.execute("""CREATE TABLE IF NOT EXISTS portal_structures (
            page_url TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
            last_seen TEXT NOT NULL, changed_at TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS portal_navigation_paths (
            company_key TEXT PRIMARY KEY, path_json TEXT NOT NULL, last_success TEXT NOT NULL,
            search_url TEXT)""")
        _add_columns(conn, "portal_navigation_paths", {
            "search_url": "TEXT",
            "domain": "TEXT",
            "platform": "TEXT",
            "hints_json": "TEXT",
            "search_field_hints": "TEXT",
            "pagination_strategy": "TEXT",
            "extraction_strategy": "TEXT",
            "structure_fingerprint": "TEXT",
            "failure_count": "INTEGER NOT NULL DEFAULT 0",
            "confidence": "REAL NOT NULL DEFAULT 1.0",
            "expires_at": "TEXT",
        })
        conn.execute("""CREATE TABLE IF NOT EXISTS portal_compatibility (
            id INTEGER PRIMARY KEY AUTOINCREMENT, company_key TEXT, domain TEXT, platform TEXT,
            mode TEXT, outcome TEXT NOT NULL, jobs_found INTEGER NOT NULL DEFAULT 0,
            pages_visited INTEGER NOT NULL DEFAULT 0, ai_calls INTEGER NOT NULL DEFAULT 0,
            tokens INTEGER NOT NULL DEFAULT 0, duration_seconds REAL NOT NULL DEFAULT 0,
            detail TEXT, created_at TEXT NOT NULL)""")
        _add_columns(conn, "portal_compatibility", {"jobs_discovered": "INTEGER NOT NULL DEFAULT 0",
                                                     "diagnostics": "TEXT"})
        conn.execute("CREATE INDEX IF NOT EXISTS idx_portal_compat_platform ON portal_compatibility(platform)")
        conn.execute("""CREATE TABLE IF NOT EXISTS search_statistics (
            search_id TEXT PRIMARY KEY, stats_json TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS job_evidence (
            job_id INTEGER NOT NULL, field TEXT NOT NULL, value TEXT, source_url TEXT,
            method TEXT, extracted_at TEXT NOT NULL, PRIMARY KEY (job_id, field))""")
        conn.commit()
        _schema_ready.add(key)


class PortalMemory:
    def __init__(self, db=None):
        self.db = db or Database()
        ensure_schema(self.db)

    # ------------------------------------------------------------------ portal URL
    def get(self, company_key: str, days: int = 30):
        row = self.db.get_connection().execute(
            "SELECT portal_url, last_success, failure_count FROM portal_memory WHERE company_key=?",
            (company_key,),
        ).fetchone()
        if not row or row[2] >= 3:
            return None
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row[1])
            return row[0] if age <= timedelta(days=days) else None
        except ValueError:
            return None

    def success(self, company_key: str, portal_url: str):
        conn = self.db.get_connection()
        conn.execute("""
            INSERT INTO portal_memory(company_key, portal_url, last_success, failure_count)
            VALUES (?, ?, ?, 0)
            ON CONFLICT(company_key) DO UPDATE SET
                portal_url=excluded.portal_url,
                last_success=excluded.last_success,
                failure_count=0
        """, (company_key, portal_url, _now()))
        conn.commit()

    def failure(self, company_key: str):
        conn = self.db.get_connection()
        conn.execute("UPDATE portal_memory SET failure_count=failure_count+1 WHERE company_key=?",
                     (company_key,))
        conn.commit()

    # ------------------------------------------------------------------ response cache
    def cached_response(self, cache_key: str, hours: int = None):
        hours = hours if hours is not None else int(getattr(settings.get_config(), "ai_cache_ttl_hours", 24))
        conn = self.db.get_connection()
        row = conn.execute(
            "SELECT response_json, saved_at FROM ai_response_cache WHERE cache_key=?", (cache_key,)
        ).fetchone()
        if not row:
            return None
        try:
            if datetime.now(timezone.utc) - datetime.fromisoformat(row[1]) > timedelta(hours=hours):
                conn.execute("DELETE FROM ai_response_cache WHERE cache_key=?", (cache_key,))
                conn.commit()
                return None
            conn.execute("UPDATE ai_response_cache SET hits=hits+1 WHERE cache_key=?", (cache_key,))
            conn.commit()
            return json.loads(row[0])
        except (ValueError, TypeError, json.JSONDecodeError):
            return None

    def save_response(self, cache_key: str, page_url: str, schema_name: str, payload: dict):
        cfg = settings.get_config()
        limit = max(10, int(getattr(cfg, "ai_cache_max_entries", 5000)))
        retention_days = max(1, int(getattr(cfg, "ai_cache_ttl_hours", 24)) // 24 + 6)
        conn = self.db.get_connection()
        conn.execute("""INSERT INTO ai_response_cache(cache_key,page_url,schema_name,response_json,saved_at)
            VALUES(?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET
            page_url=excluded.page_url,schema_name=excluded.schema_name,
            response_json=excluded.response_json,saved_at=excluded.saved_at""",
            (cache_key, page_url, schema_name, json.dumps(payload, ensure_ascii=False), _now()))
        conn.execute("DELETE FROM ai_response_cache WHERE saved_at < ?",
                     ((datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat(),))
        conn.execute("""DELETE FROM ai_response_cache WHERE cache_key IN (
            SELECT cache_key FROM ai_response_cache ORDER BY saved_at DESC LIMIT -1 OFFSET ?)""", (limit,))
        conn.commit()

    def delete_response(self, cache_key: str):
        conn = self.db.get_connection()
        conn.execute("DELETE FROM ai_response_cache WHERE cache_key=?", (cache_key,))
        conn.commit()

    def invalidate_cache(self, page_url: str = None, schema_name: str = None) -> int:
        conn = self.db.get_connection()
        clauses, params = [], []
        if page_url is not None:
            clauses.append("page_url=?")
            params.append(page_url)
        if schema_name is not None:
            clauses.append("schema_name=?")
            params.append(schema_name)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        removed = conn.execute("DELETE FROM ai_response_cache" + where, params).rowcount
        conn.commit()
        return removed

    def cache_stats(self) -> dict:
        conn = self.db.get_connection()
        rows = conn.execute("""SELECT schema_name, COUNT(*), COALESCE(SUM(hits),0)
            FROM ai_response_cache GROUP BY schema_name""").fetchall()
        return {"entries": sum(row[1] for row in rows), "hits": sum(row[2] for row in rows),
                "by_schema": {row[0]: {"entries": row[1], "hits": row[2]} for row in rows}}

    # ------------------------------------------------------------------ structure
    def record_structure(self, page_url: str, fingerprint: str) -> bool:
        """Record page shape; return True when a known shape has changed."""
        conn = self.db.get_connection()
        now = _now()
        row = conn.execute("SELECT fingerprint FROM portal_structures WHERE page_url=?", (page_url,)).fetchone()
        changed = bool(row and row[0] != fingerprint)
        conn.execute("""INSERT INTO portal_structures(page_url,fingerprint,last_seen,changed_at)
            VALUES(?,?,?,?) ON CONFLICT(page_url) DO UPDATE SET
            fingerprint=excluded.fingerprint,last_seen=excluded.last_seen,
            changed_at=CASE WHEN portal_structures.fingerprint != excluded.fingerprint
                THEN excluded.last_seen ELSE portal_structures.changed_at END""",
            (page_url, fingerprint, now, now if changed else None))
        if changed:
            conn.execute("DELETE FROM ai_response_cache WHERE page_url=?", (page_url,))
            # One penalty per path: paths through this page lose confidence once, and a
            # learned search entry on this page is dropped so it is re-validated.
            like = '%' + json.dumps(page_url)[1:-1] + '%'
            conn.execute("""UPDATE portal_navigation_paths SET confidence=confidence*0.5,
                search_url=CASE WHEN search_url=? THEN NULL ELSE search_url END
                WHERE search_url=? OR path_json LIKE ?""", (page_url, page_url, like))
        conn.commit()
        return changed

    # ------------------------------------------------------------------ navigation paths
    def save_path(self, company_key: str, path: list[str], search_url: str | None = None,
                  hints: list[dict] | None = None, platform: str | None = None,
                  domain: str | None = None, search_field_hints: list[str] | None = None,
                  pagination_strategy: str | None = None, extraction_strategy: str | None = None,
                  structure_fingerprint: str | None = None, days: int = 30):
        if not path:
            return
        expires = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        conn = self.db.get_connection()
        if hints:
            row = conn.execute("SELECT hints_json FROM portal_navigation_paths WHERE company_key=?",
                               (company_key,)).fetchone()
            try:
                previous = json.loads(row[0]) if row and row[0] else []
            except (TypeError, json.JSONDecodeError):
                previous = []
            merged, seen = [], set()
            for hint in [*previous, *hints]:
                if not isinstance(hint, dict) or not isinstance(hint.get("label"), str):
                    continue
                key = (hint.get("action"), hint["label"].casefold())
                if key not in seen:
                    seen.add(key)
                    merged.append({"action": hint.get("action", "click"), "label": hint["label"][:80]})
            hints = merged[-20:]
        conn.execute("""INSERT INTO portal_navigation_paths(company_key,path_json,last_success,search_url,
                domain,platform,hints_json,search_field_hints,pagination_strategy,extraction_strategy,
                structure_fingerprint,failure_count,confidence,expires_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,0,1.0,?) ON CONFLICT(company_key) DO UPDATE SET
            path_json=excluded.path_json,last_success=excluded.last_success,
            search_url=excluded.search_url,domain=COALESCE(excluded.domain,domain),
            platform=COALESCE(excluded.platform,platform),
            hints_json=COALESCE(excluded.hints_json,hints_json),
            search_field_hints=COALESCE(excluded.search_field_hints,search_field_hints),
            pagination_strategy=COALESCE(excluded.pagination_strategy,pagination_strategy),
            extraction_strategy=COALESCE(excluded.extraction_strategy,extraction_strategy),
            structure_fingerprint=COALESCE(excluded.structure_fingerprint,structure_fingerprint),
            failure_count=0,confidence=1.0,expires_at=excluded.expires_at""",
            (company_key, json.dumps(path), _now(), search_url, domain, platform,
             json.dumps(hints) if hints else None,
             json.dumps(search_field_hints) if search_field_hints else None,
             pagination_strategy, extraction_strategy, structure_fingerprint, expires))
        conn.commit()

    def get_navigation(self, company_key: str, min_confidence: float = 0.3) -> dict | None:
        row = self.db.get_connection().execute(
            """SELECT path_json,last_success,search_url,platform,hints_json,search_field_hints,
                      pagination_strategy,extraction_strategy,failure_count,confidence,expires_at,domain
               FROM portal_navigation_paths WHERE company_key=?""", (company_key,)).fetchone()
        if not row:
            return None
        try:
            expires = row["expires_at"] or (datetime.fromisoformat(row["last_success"]) + timedelta(days=30)).isoformat()
            if datetime.now(timezone.utc) > datetime.fromisoformat(expires):
                return None
            if row["failure_count"] >= 3 or row["confidence"] < min_confidence:
                return None
            hints = json.loads(row["hints_json"]) if row["hints_json"] else []
            hints = [hint for hint in hints if isinstance(hint, dict) and isinstance(hint.get("label"), str)]
            return {"path": json.loads(row["path_json"]), "search_url": row["search_url"],
                    "platform": row["platform"], "hints": hints,
                    "search_field_hints": json.loads(row["search_field_hints"]) if row["search_field_hints"] else [],
                    "pagination_strategy": row["pagination_strategy"],
                    "extraction_strategy": row["extraction_strategy"],
                    "failure_count": row["failure_count"], "confidence": row["confidence"],
                    "domain": row["domain"]}
        except (ValueError, TypeError, json.JSONDecodeError):
            return None

    def path_failure(self, company_key: str):
        conn = self.db.get_connection()
        conn.execute("""UPDATE portal_navigation_paths SET failure_count=failure_count+1,
            confidence=confidence*0.5,
            search_url=CASE WHEN failure_count+1 >= 2 THEN NULL ELSE search_url END
            WHERE company_key=?""", (company_key,))
        conn.commit()

    def get_search_url(self, company_key: str, days: int = 30):
        row = self.db.get_connection().execute(
            "SELECT search_url,last_success FROM portal_navigation_paths WHERE company_key=?", (company_key,)
        ).fetchone()
        if not row or not row[0]:
            return None
        try:
            return row[0] if datetime.now(timezone.utc) - datetime.fromisoformat(row[1]) <= timedelta(days=days) else None
        except ValueError:
            return None

    def get_path(self, company_key: str, days: int = 30):
        row = self.db.get_connection().execute(
            "SELECT path_json,last_success FROM portal_navigation_paths WHERE company_key=?", (company_key,)
        ).fetchone()
        if not row:
            return []
        try:
            if datetime.now(timezone.utc) - datetime.fromisoformat(row[1]) > timedelta(days=days):
                return []
            result = json.loads(row[0])
            return result if isinstance(result, list) and all(isinstance(url, str) for url in result) else []
        except (ValueError, TypeError, json.JSONDecodeError):
            return []

    # ------------------------------------------------------------------ compatibility & stats
    def record_compatibility(self, company_key: str, domain: str, platform: str, mode: str,
                             outcome: str, jobs_found: int = 0, pages_visited: int = 0,
                             ai_calls: int = 0, tokens: int = 0, duration_seconds: float = 0.0,
                             detail: str = "", jobs_discovered: int = 0, diagnostics: dict | None = None):
        conn = self.db.get_connection()
        conn.execute("""INSERT INTO portal_compatibility(company_key,domain,platform,mode,outcome,jobs_found,
            pages_visited,ai_calls,tokens,duration_seconds,detail,created_at,jobs_discovered,diagnostics)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (company_key, domain, platform or "custom", mode, outcome, int(jobs_found), int(pages_visited),
             int(ai_calls), int(tokens), float(duration_seconds), (detail or "")[:300], _now(),
             int(jobs_discovered or 0),
             json.dumps(diagnostics, ensure_ascii=False, default=str)[:20000] if diagnostics else None))
        conn.commit()

    def latest_diagnostics(self, company_key: str) -> dict | None:
        """Most recent discovery diagnostics for a company (explains zero-job results)."""
        row = self.db.get_connection().execute(
            "SELECT outcome, jobs_found, jobs_discovered, detail, diagnostics, created_at FROM portal_compatibility "
            "WHERE company_key=? ORDER BY id DESC LIMIT 1", (company_key,)).fetchone()
        if not row:
            return None
        data = dict(row)
        try:
            data["diagnostics"] = json.loads(data["diagnostics"]) if data.get("diagnostics") else None
        except (ValueError, TypeError):
            data["diagnostics"] = None
        return data

    def compatibility_report(self, limit: int = 50) -> list[dict]:
        rows = self.db.get_connection().execute("""SELECT platform, COUNT(*) runs,
                SUM(CASE WHEN outcome IN ('SUCCESS','PARTIAL_SUCCESS') THEN 1 ELSE 0 END) successes,
                SUM(CASE WHEN outcome = 'NO_MATCHING_JOBS' THEN 1 ELSE 0 END) no_matching_jobs,
                SUM(jobs_found) jobs, SUM(jobs_discovered) vacancies_discovered, AVG(ai_calls) avg_ai_calls, AVG(duration_seconds) avg_duration,
                MAX(created_at) last_run
            FROM portal_compatibility GROUP BY platform ORDER BY runs DESC LIMIT ?""", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def recent_compatibility(self, limit: int = 20) -> list[dict]:
        rows = self.db.get_connection().execute(
            "SELECT * FROM portal_compatibility ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def save_search_stats(self, search_id, stats: dict):
        conn = self.db.get_connection()
        conn.execute("""INSERT INTO search_statistics(search_id,stats_json,updated_at) VALUES(?,?,?)
            ON CONFLICT(search_id) DO UPDATE SET stats_json=excluded.stats_json,updated_at=excluded.updated_at""",
            (str(search_id), json.dumps(stats, ensure_ascii=False, default=str), _now()))
        conn.commit()

    def get_search_stats(self, search_id) -> dict | None:
        row = self.db.get_connection().execute(
            "SELECT stats_json FROM search_statistics WHERE search_id=?", (str(search_id),)).fetchone()
        return json.loads(row[0]) if row else None

    def save_evidence(self, job_id: int, evidence: dict, source_url: str, method: str):
        if not job_id or not evidence:
            return
        conn = self.db.get_connection()
        now = _now()
        conn.executemany("""INSERT INTO job_evidence(job_id,field,value,source_url,method,extracted_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(job_id,field) DO UPDATE SET value=excluded.value,
            source_url=excluded.source_url,method=excluded.method,extracted_at=excluded.extracted_at""",
            [(job_id, field, str(value)[:500], source_url, method, now)
             for field, value in evidence.items() if value not in (None, "")])
        conn.commit()

    def get_evidence(self, job_id: int) -> list[dict]:
        rows = self.db.get_connection().execute(
            "SELECT field,value,source_url,method,extracted_at FROM job_evidence WHERE job_id=?", (job_id,)).fetchall()
        return [dict(row) for row in rows]


class SearchAIBudget:
    """Atomic token/call reservation shared by every agent and thread in one saved search."""

    def __init__(self, db, search_id: int, max_tokens: int, max_calls: int, max_seconds: float = None):
        self.db = db
        ensure_schema(db)
        self.search_id = int(search_id)
        self.max_tokens = max(0, int(max_tokens))
        self.max_calls = max(0, int(max_calls))
        self.deadline = time.monotonic() + max_seconds if max_seconds else None

    def time_exceeded(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def reserve(self, tokens: int):
        if self.time_exceeded():
            return None
        tokens = max(1, int(tokens))
        conn = self.db.get_connection()
        now = _now()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO search_ai_usage(search_id,updated_at) VALUES(?,?)",
                         (self.search_id, now))
            conn.execute("""UPDATE search_ai_usage SET calls=calls+1,
                reserved_tokens=reserved_tokens+?, updated_at=?
                WHERE search_id=? AND calls < ? AND reserved_tokens+actual_tokens+? <= ?""",
                (tokens, now, self.search_id, self.max_calls, tokens, self.max_tokens))
            allowed = conn.execute("SELECT changes()").fetchone()[0] == 1
            conn.commit()
            return tokens if allowed else None
        except Exception:
            conn.rollback()
            raise

    def settle(self, reserved: int, actual: int, input_tokens: int = 0, output_tokens: int = 0,
               estimated: bool = False, retry: bool = False, fallback: bool = False):
        conn = self.db.get_connection()
        conn.execute("""UPDATE search_ai_usage SET reserved_tokens=MAX(0,reserved_tokens-?),
            actual_tokens=actual_tokens+?, input_tokens=input_tokens+?, output_tokens=output_tokens+?,
            estimated_tokens=estimated_tokens+?, retry_calls=retry_calls+?, fallback_calls=fallback_calls+?,
            updated_at=? WHERE search_id=?""",
            (max(0, int(reserved or 0)), max(0, int(actual)), max(0, int(input_tokens)),
             max(0, int(output_tokens)), max(0, int(actual)) if estimated else 0,
             int(bool(retry)), int(bool(fallback)), _now(), self.search_id))
        conn.commit()

    def usage(self):
        row = self.db.get_connection().execute(
            """SELECT calls,reserved_tokens,actual_tokens,cache_hits,input_tokens,output_tokens,
                      estimated_tokens,retry_calls,fallback_calls
               FROM search_ai_usage WHERE search_id=?""", (self.search_id,)).fetchone()
        return dict(row) if row else {"calls": 0, "reserved_tokens": 0, "actual_tokens": 0, "cache_hits": 0,
                                      "input_tokens": 0, "output_tokens": 0, "estimated_tokens": 0,
                                      "retry_calls": 0, "fallback_calls": 0}

    def exhausted(self) -> bool:
        usage = self.usage()
        return self.time_exceeded() or usage["calls"] >= self.max_calls or \
            usage["reserved_tokens"] + usage["actual_tokens"] >= self.max_tokens

    def record_cache_hit(self):
        conn = self.db.get_connection()
        now = _now()
        conn.execute("INSERT OR IGNORE INTO search_ai_usage(search_id,updated_at) VALUES(?,?)",
                     (self.search_id, now))
        conn.execute("UPDATE search_ai_usage SET cache_hits=cache_hits+1,updated_at=? WHERE search_id=?",
                     (now, self.search_id))
        conn.commit()
