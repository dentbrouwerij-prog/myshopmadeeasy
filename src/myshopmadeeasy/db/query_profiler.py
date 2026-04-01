from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Sequence


_LITERAL_STR_RE = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_IN_LIST_RE = re.compile(r"\bIN\s*\((?:\s*\?\s*(?:,\s*\?\s*)+)\)", flags=re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_WHERE_CLAUSE_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\b\s*(=|IN|LIKE)\s*(\?|\([^\)]*\))",
    flags=re.IGNORECASE,
)
_ORDER_BY_RE = re.compile(r"\bORDER\s+BY\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s+(ASC|DESC))?", flags=re.IGNORECASE)
_FROM_RE = re.compile(r"\bFROM\s+([A-Za-z_][A-Za-z0-9_]*)", flags=re.IGNORECASE)
_LIKE_LITERAL_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\b\s+LIKE\s+('(?:''|[^'])*'|\"(?:\"\"|[^\"])*\")",
    flags=re.IGNORECASE,
)

_IGNORE_COLUMNS = {"status", "changed", "details_loaded"}
_IGNORE_JSON_HINTS = {"json", "raw_json", "_json"}


def _utc_now_sql(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT datetime('now')").fetchone()
    return str(row[0]) if row else ""


def _row_to_dict(row: Any, keys: Sequence[str]) -> Dict[str, Any]:
    if isinstance(row, sqlite3.Row):
        return dict(row)
    out: Dict[str, Any] = {}
    for i, k in enumerate(keys):
        out[k] = row[i] if i < len(row) else None
    return out


def _safe_ident(name: str) -> str:
    n = str(name or "").strip()
    if not n or (not n.replace("_", "").isalnum()) or n[0].isdigit():
        raise ValueError(f"Unsafe identifier: {name}")
    return n


def _normalize_cols(cols: Sequence[str]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for c in cols:
        col = str(c or "").strip().lower()
        if not col or col in seen:
            continue
        seen.add(col)
        out.append(col)
    return out


def _short_idx_name(table: str, cols: Sequence[str], max_len: int = 60) -> str:
    parts = [str(c).strip() for c in cols if str(c).strip()]
    base = f"idx_{table}_{'__'.join(parts)}"
    if len(base) <= max_len:
        return base
    h = hashlib.sha1(base.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
    keep = max(10, max_len - len(h) - 1)
    return f"{base[:keep]}_{h}"


@dataclass
class QueryRecommendation:
    table_name: str
    index_name: str
    columns: List[str]
    reason: str
    ddl: str
    status: str


class QueryProfiler:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        slow_ms_threshold: float = 50.0,
        max_rows: int = 5000,
        max_entries: int = 2000,
    ) -> None:
        self.conn = conn
        self.slow_ms_threshold = float(slow_ms_threshold)
        self.max_rows = int(max_rows)
        self.max_entries = int(max_entries)

    @staticmethod
    def normalize_sql(sql: str) -> str:
        s = str(sql or "").strip()
        if not s:
            return ""
        s = _LITERAL_STR_RE.sub("?", s)
        s = _NUM_RE.sub("?", s)
        s = _WS_RE.sub(" ", s)
        s = _IN_LIST_RE.sub("IN (?)", s)
        return s.strip()

    @staticmethod
    def fingerprint(normalized_sql: str) -> str:
        return hashlib.sha1(str(normalized_sql or "").encode("utf-8"), usedforsecurity=False).hexdigest()

    def record(self, sql: str, elapsed_ms: float, rows: int, plan_json: str | None = None) -> None:
        sample_sql = str(sql or "").strip()
        normalized = self.normalize_sql(sample_sql)
        if not normalized:
            return
        fp = self.fingerprint(normalized)
        now = _utc_now_sql(self.conn)

        row = self.conn.execute(
            "SELECT id, exec_count, total_ms, max_ms, total_rows, sample_sql FROM query_log WHERE fingerprint=? LIMIT 1",
            (fp,),
        ).fetchone()

        rows_i = max(0, int(rows or 0))
        elapsed = float(elapsed_ms or 0.0)

        if row:
            rec = _row_to_dict(row, ["id", "exec_count", "total_ms", "max_ms", "total_rows", "sample_sql"])
            new_count = int(rec.get("exec_count") or 0) + 1
            total_ms = float(rec.get("total_ms") or 0.0) + elapsed
            max_ms = max(float(rec.get("max_ms") or 0.0), elapsed)
            total_rows = int(rec.get("total_rows") or 0) + rows_i
            avg_ms = (total_ms / new_count) if new_count > 0 else 0.0

            prev_sample = str(rec.get("sample_sql") or "")
            chosen_sample = sample_sql
            if prev_sample:
                chosen_sample = prev_sample if len(prev_sample) <= len(sample_sql) else sample_sql

            self.conn.execute(
                """
                UPDATE query_log
                SET sample_sql=?, normalized_sql=?, last_seen=?, exec_count=?,
                    total_ms=?, max_ms=?, avg_ms=?, total_rows=?, last_rows=?, last_plan_json=COALESCE(?, last_plan_json)
                WHERE id=?
                """,
                (
                    chosen_sample,
                    normalized,
                    now,
                    new_count,
                    total_ms,
                    max_ms,
                    avg_ms,
                    total_rows,
                    rows_i,
                    plan_json,
                    int(rec["id"]),
                ),
            )
        else:
            self.conn.execute(
                """
                INSERT INTO query_log (
                    scope, fingerprint, sample_sql, normalized_sql,
                    first_seen, last_seen,
                    exec_count, total_ms, max_ms, avg_ms,
                    total_rows, last_rows, last_plan_json
                )
                VALUES ('db', ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fp,
                    sample_sql,
                    normalized,
                    now,
                    now,
                    elapsed,
                    elapsed,
                    elapsed,
                    rows_i,
                    rows_i,
                    plan_json,
                ),
            )

        self._trim_entries()
        self.conn.commit()

    def _trim_entries(self) -> None:
        row = self.conn.execute("SELECT COUNT(*) FROM query_log").fetchone()
        count = int(row[0] or 0) if row else 0
        overflow = count - self.max_entries
        if overflow <= 0:
            return
        self.conn.execute(
            """
            DELETE FROM query_log
            WHERE id IN (
                SELECT id FROM query_log ORDER BY last_seen ASC LIMIT ?
            )
            """,
            (overflow,),
        )

    def explain(self, sql: str) -> tuple[List[tuple], str]:
        q = str(sql or "").strip()
        if not q:
            return [], "[]"
        low = q.lower()
        if not low.startswith("explain"):
            q = f"EXPLAIN QUERY PLAN {q}"
        rows = self.conn.execute(q).fetchall()
        plan = [tuple(r) for r in rows]
        try:
            plan_json = json.dumps(plan, ensure_ascii=False)
        except Exception:
            plan_json = "[]"
        return plan, plan_json

    def explain_with_auto_limit(self, sql: str) -> tuple[List[tuple], str]:
        q = str(sql or "").strip()
        if not q:
            return [], "[]"
        low = q.lower()
        if " limit " not in low and low.startswith("select"):
            q = q.rstrip(";") + " LIMIT 10"
        return self.explain(q)

    def _existing_indexes(self) -> Dict[str, set[tuple[str, ...]]]:
        out: Dict[str, set[tuple[str, ...]]] = {}
        tables = self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        for tr in tables:
            table = str(tr[0] if not isinstance(tr, sqlite3.Row) else tr["name"])
            if not table:
                continue
            combos: set[tuple[str, ...]] = set()
            idx_rows = self.conn.execute(f"PRAGMA index_list('{table}')").fetchall()
            for ir in idx_rows:
                idx_name = str(ir[1] if not isinstance(ir, sqlite3.Row) else ir["name"])
                if not idx_name:
                    continue
                cols_info = self.conn.execute(f"PRAGMA index_info('{idx_name}')").fetchall()
                cols = _normalize_cols([c[2] if not isinstance(c, sqlite3.Row) else c["name"] for c in cols_info])
                if cols:
                    combos.add(tuple(cols))
            out[table.lower()] = combos
        return out

    def _parse_query_shape(self, normalized_sql: str) -> tuple[str, List[str], List[str]]:
        sql = str(normalized_sql or "")
        table = ""
        where_cols: List[str] = []
        order_cols: List[str] = []

        fm = _FROM_RE.search(sql)
        if fm:
            table = str(fm.group(1) or "").strip().lower()

        for m in _WHERE_CLAUSE_RE.finditer(sql):
            col = str(m.group(1) or "").strip().lower()
            op = str(m.group(2) or "").strip().upper()
            rhs = str(m.group(3) or "")
            if not col:
                continue
            if any(h in col for h in _IGNORE_JSON_HINTS):
                continue
            if col in _IGNORE_COLUMNS:
                continue
            if op == "LIKE" and "%" in rhs:
                # normalized LIKE '%...%' patterns are poor index candidates
                continue
            where_cols.append(col)

        om = _ORDER_BY_RE.search(sql)
        if om:
            col = str(om.group(1) or "").strip().lower()
            if col and col not in _IGNORE_COLUMNS and not any(h in col for h in _IGNORE_JSON_HINTS):
                order_cols.append(col)

        return table, _normalize_cols(where_cols), _normalize_cols(order_cols)

    def _like_cols_with_leading_wildcard(self, sample_sql: str) -> set[str]:
        out: set[str] = set()
        s = str(sample_sql or "")
        for m in _LIKE_LITERAL_RE.finditer(s):
            col = str(m.group(1) or "").strip().lower()
            lit = str(m.group(2) or "").strip()
            if not col or len(lit) < 2:
                continue
            content = lit[1:-1]
            if content.startswith("%"):
                out.add(col)
        return out

    def _plan_scan_without_index_for_table(self, table: str, plan_rows: Sequence[tuple]) -> bool:
        t = str(table or "").strip().lower()
        if not t:
            return False
        has_scan = False
        uses_index = False
        for p in plan_rows:
            try:
                detail = str(p[3] if len(p) > 3 else p[-1]).upper()
            except Exception:
                detail = str(p).upper()
            if t.upper() in detail:
                if "SCAN" in detail:
                    has_scan = True
                if "USING INDEX" in detail:
                    uses_index = True
        if has_scan:
            return not uses_index
        # Fallback for plan formats where table name is omitted.
        joined = "\n".join(str(p) for p in plan_rows).upper()
        return ("SCAN" in joined) and ("USING INDEX" not in joined)

    def recommend_indexes(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT id, sample_sql, normalized_sql, avg_ms, max_ms, exec_count
            FROM query_log
            WHERE (avg_ms >= 50 OR max_ms >= 200)
              AND exec_count >= 3
            ORDER BY avg_ms DESC, max_ms DESC, exec_count DESC
            """
        ).fetchall()

        existing = self._existing_indexes()
        recs: Dict[str, QueryRecommendation] = {}

        for row in rows:
            rec = _row_to_dict(row, ["id", "sample_sql", "normalized_sql", "avg_ms", "max_ms", "exec_count"])
            sample_sql = str(rec.get("sample_sql") or "").strip()
            norm_sql = str(rec.get("normalized_sql") or "").strip()
            if not sample_sql or not norm_sql:
                continue

            table, where_cols, order_cols = self._parse_query_shape(norm_sql)
            if not table:
                continue
            like_prefix_skip = self._like_cols_with_leading_wildcard(sample_sql)
            if like_prefix_skip:
                where_cols = [c for c in where_cols if c not in like_prefix_skip]
            if not where_cols and not order_cols:
                continue

            try:
                plan_rows, _ = self.explain_with_auto_limit(sample_sql)
            except Exception:
                plan_rows = []
            if not self._plan_scan_without_index_for_table(table, plan_rows):
                continue

            candidates: List[List[str]] = [[c] for c in where_cols]
            if where_cols and order_cols:
                combo = _normalize_cols(where_cols + [order_cols[0]])
                if combo:
                    candidates.append(combo)

            for cols in candidates:
                cols_norm = _normalize_cols(cols)
                if not cols_norm:
                    continue
                combo_tuple = tuple(cols_norm)
                if combo_tuple in existing.get(table, set()):
                    continue
                idx_name = _short_idx_name(table, cols_norm)
                ddl = f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table}({', '.join(cols_norm)});"
                key = f"{table}:{idx_name}"
                reason = "Observed slow SELECT with table scan"
                recs[key] = QueryRecommendation(
                    table_name=table,
                    index_name=idx_name,
                    columns=cols_norm,
                    reason=reason,
                    ddl=ddl,
                    status="Missing",
                )

        out: List[Dict[str, Any]] = []
        for r in sorted(recs.values(), key=lambda x: (x.table_name, x.index_name)):
            out.append(
                {
                    "table": r.table_name,
                    "index_name": r.index_name,
                    "columns": ", ".join(r.columns),
                    "reason": r.reason,
                    "ddl": r.ddl,
                    "status": r.status,
                }
            )
        return out


class TimedExecution:
    def __init__(self) -> None:
        self.t0 = time.perf_counter()

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self.t0) * 1000.0
