"""
PostgreSQL client (psycopg2) — replaces Supabase SDK for SatTrack.

DATABASE_URL: postgresql://user:pass@host:5432/dbname

Public API mirrors the Supabase client interface so ALL routes continue to
work without changes:
  get_client()   → _SBCompat   (Supabase-compatible query-builder façade)
  is_conn_err()  → bool
  reset_client() → None

Direct upsert helpers (used by the scheduler / fetcher pipeline):
  upsert_satellites, upsert_tle_batch, upsert_space_weather,
  mark_satellites_active, upsert_conjunctions, log_source_health,
  upsert_satellite_enrichment, upsert_maneuver_events,
  upsert_decay_predictions
"""
from __future__ import annotations

import os
import re
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

import psycopg2
import psycopg2.extras
from psycopg2.pool import ThreadedConnectionPool
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

_pool: ThreadedConnectionPool | None = None
_UPSERT_CHUNK = 200
_RPC_CHUNK    = 500

# FK relationships used by the join-syntax parser.
# All SatTrack joins happen on norad_id.
_JOIN_FK: dict[str, tuple[str, str]] = {
    "satellites":           ("norad_id", "norad_id"),
    "tle_history":          ("norad_id", "norad_id"),
    "satellite_enrichment": ("norad_id", "norad_id"),
    "maneuver_events":      ("norad_id", "norad_id"),
    "decay_predictions":    ("norad_id", "norad_id"),
}


# ── Connection pool ───────────────────────────────────────────────────────────

def _get_pool() -> ThreadedConnectionPool:
    global _pool
    if _pool is None or _pool.closed:
        # Serialize Python dicts to JSON when inserted into JSONB columns
        import psycopg2.extensions as _ext
        _ext.register_adapter(dict, psycopg2.extras.Json)
        dsn = os.environ["DATABASE_URL"]
        _pool = ThreadedConnectionPool(minconn=1, maxconn=10, dsn=dsn)
        logger.info("db.client: connection pool initialised")
    return _pool


@contextmanager
def _conn():
    pool = _get_pool()
    conn = pool.getconn()
    # Decode JSONB columns → Python dicts automatically
    psycopg2.extras.register_default_jsonb(conn)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn)


def is_conn_err(exc: Exception) -> bool:
    return isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))


def reset_client() -> None:
    global _pool
    if _pool and not _pool.closed:
        _pool.closeall()
    _pool = None
    logger.warning("db.client: pool reset")


# ── Select-string parser ──────────────────────────────────────────────────────

def _parse_select(cols_str: str) -> tuple[str, list[dict]]:
    """
    Parse Supabase select syntax into (base_cols, joins).

    "*, satellites(name, orbit_class)"
      → ("*", [{"join_type": "LEFT", "table": "satellites",
                 "cols": ["name", "orbit_class"]}])

    "norad_id, name, tle_history!inner(is_current)"
      → ("norad_id, name",
         [{"join_type": "INNER", "table": "tle_history", "cols": ["is_current"]}])
    """
    join_re = re.compile(r'(\w+)(!inner|!left)?\s*\(([^)]+)\)')
    joins: list[dict] = []
    for m in join_re.finditer(cols_str):
        qualifier = (m.group(2) or "").lower()
        joins.append({
            "join_type": "INNER" if qualifier == "!inner" else "LEFT",
            "table":     m.group(1),
            "cols":      [c.strip() for c in m.group(3).split(",")],
        })
    base       = join_re.sub("", cols_str)
    base_parts = [p.strip() for p in base.split(",") if p.strip()]
    return (", ".join(base_parts) if base_parts else "*"), joins


# ── Result wrapper ────────────────────────────────────────────────────────────

class _Result:
    __slots__ = ("data", "count")

    def __init__(self, data=None, count: int | None = None):
        self.data  = data if data is not None else []
        self.count = count


# ── Not-accessor ──────────────────────────────────────────────────────────────

class _NotAccessor:
    def __init__(self, builder: "_QueryBuilder"):
        self._b = builder

    def is_(self, col: str, val: str) -> "_QueryBuilder":
        if val == "null":
            if "." in col:
                t, c = col.split(".", 1)
                self._b._conds.append((f'{t}."{c}" IS NOT NULL', []))
            else:
                self._b._conds.append((f'"{col}" IS NOT NULL', []))
        return self._b

    def in_(self, col: str, vals) -> "_QueryBuilder":
        vals = list(vals)
        if vals:
            ph = ", ".join(["%s"] * len(vals))
            self._b._conds.append((f'"{col}" NOT IN ({ph})', vals))
        return self._b


# ── Query builder ─────────────────────────────────────────────────────────────

class _QueryBuilder:
    def __init__(self, pool: ThreadedConnectionPool, table: str):
        self._pool       = pool
        self._table      = table
        self._base_cols  = "*"
        self._joins: list[dict] = []
        self._conds: list[tuple[str, list]] = []  # (sql_fragment, [params])
        self._order_col: str | None  = None
        self._order_desc: bool       = False
        self._limit_val: int | None  = None
        self._offset_val: int | None = None
        self._single_mode  = False
        self._maybe_mode   = False
        self._count_mode: str | None = None
        self._write_mode: str | None = None
        self._write_records: list[dict] = []
        self._conflict_cols: list[str]  = []
        self._ignore_dupes = False
        self.not_ = _NotAccessor(self)

    # ── Filter chain ────────────────────────────────────────────────────────

    def select(self, cols: str = "*", *, count: str | None = None) -> "_QueryBuilder":
        self._base_cols, self._joins = _parse_select(cols)
        self._count_mode = count
        return self

    def _add_cond(self, frag: str, val) -> "_QueryBuilder":
        self._conds.append((frag, [val]))
        return self

    def eq(self, col: str, val) -> "_QueryBuilder":
        if "." in col:
            t, c = col.split(".", 1)
            return self._add_cond(f'{t}."{c}" = %s', val)
        return self._add_cond(f'"{col}" = %s', val)

    def gt(self, col: str, val)  -> "_QueryBuilder":
        return self._add_cond(f'"{col}" > %s', val)

    def gte(self, col: str, val) -> "_QueryBuilder":
        return self._add_cond(f'"{col}" >= %s', val)

    def lte(self, col: str, val) -> "_QueryBuilder":
        return self._add_cond(f'"{col}" <= %s', val)

    def lt(self, col: str, val)  -> "_QueryBuilder":
        return self._add_cond(f'"{col}" < %s', val)

    def is_(self, col: str, val: str) -> "_QueryBuilder":
        if val == "null":
            self._conds.append((f'"{col}" IS NULL', []))
        return self

    def in_(self, col: str, vals) -> "_QueryBuilder":
        vals = list(vals)
        if vals:
            self._conds.append((f'"{col}" = ANY(%s)', [vals]))
        return self

    def ilike(self, col: str, pattern: str) -> "_QueryBuilder":
        return self._add_cond(f'"{col}" ILIKE %s', pattern)

    def order(self, col: str, *, desc: bool = False) -> "_QueryBuilder":
        self._order_col  = col
        self._order_desc = desc
        return self

    def limit(self, n: int) -> "_QueryBuilder":
        self._limit_val = n
        return self

    def range(self, start: int, end: int) -> "_QueryBuilder":
        self._limit_val  = end - start + 1
        self._offset_val = start
        return self

    def single(self) -> "_QueryBuilder":
        self._single_mode = True
        self._limit_val   = 1
        return self

    def maybe_single(self) -> "_QueryBuilder":
        self._maybe_mode = True
        self._limit_val  = 1
        return self

    # ── Write chain ─────────────────────────────────────────────────────────

    def upsert(self, records, *, on_conflict: str = "",
               ignore_duplicates: bool = False) -> "_QueryBuilder":
        self._write_mode    = "upsert"
        self._write_records = [records] if isinstance(records, dict) else list(records)
        self._conflict_cols = [c.strip() for c in on_conflict.split(",")] if on_conflict else []
        self._ignore_dupes  = ignore_duplicates
        return self

    def insert(self, records) -> "_QueryBuilder":
        self._write_mode    = "insert"
        self._write_records = [records] if isinstance(records, dict) else list(records)
        return self

    def update(self, record: dict) -> "_QueryBuilder":
        self._write_mode    = "update"
        self._write_records = [record]
        return self

    # ── Execute ─────────────────────────────────────────────────────────────

    def execute(self) -> _Result:
        if self._write_mode == "upsert":  return self._exec_upsert()
        if self._write_mode == "insert":  return self._exec_insert()
        if self._write_mode == "update":  return self._exec_update()
        if self._count_mode == "exact":   return self._exec_count()
        return self._exec_select()

    # ── Internal helpers ────────────────────────────────────────────────────

    def _where_clause(self, qualify_t: bool = False) -> tuple[str, list]:
        if not self._conds:
            return "", []
        parts, params = [], []
        for frag, ps in self._conds:
            # Unqualified fragments (start with '"col"') need "t." prefix
            # when a JOIN is present to avoid ambiguity.
            if qualify_t and frag[0] == '"':
                frag = "t." + frag
            parts.append(frag)
            params.extend(ps)
        return " WHERE " + " AND ".join(parts), params

    def _from_and_extras(self) -> tuple[str, str]:
        """Returns (FROM clause string, extra SELECT cols for joined tables)."""
        tbl = self._table
        if not self._joins:
            return f'FROM "{tbl}"', ""

        from_parts = [f'FROM "{tbl}" t']
        extras: list[str] = []
        for j in self._joins:
            jt, jtype, jcols = j["table"], j["join_type"], j["cols"]
            mc, jc = _JOIN_FK.get(jt, ("norad_id", "norad_id"))
            from_parts.append(f'{jtype} JOIN "{jt}" ON "{jt}".{jc} = t.{mc}')
            if jcols:
                obj = ", ".join(f"'{c}', \"{jt}\".{c}" for c in jcols)
                extras.append(f"json_build_object({obj}) AS {jt}")
        return " ".join(from_parts), ", ".join(extras)

    def _select_cols(self, extra: str) -> str:
        has_joins = bool(self._joins)
        base = self._base_cols

        if has_joins:
            if base == "*":
                base = "t.*"
            else:
                parts = []
                for c in base.split(","):
                    c = c.strip()
                    parts.append(f't."{c}"' if c and "." not in c and c != "*" else c)
                base = ", ".join(parts)

        # Do NOT use DISTINCT — json_build_object columns have no equality operator.
        # Callers must ensure uniqueness via query filters (e.g. is_current=TRUE).
        return f"{base}, {extra}" if extra else base

    def _exec_select(self) -> _Result:
        has_joins = bool(self._joins)
        from_sql, extras = self._from_and_extras()
        sel              = self._select_cols(extras)
        where, params    = self._where_clause(qualify_t=has_joins)
        sql              = f"SELECT {sel} {from_sql}{where}"

        if self._order_col:
            direction = "DESC" if self._order_desc else "ASC"
            qcol      = f't."{self._order_col}"' if has_joins else f'"{self._order_col}"'
            sql      += f" ORDER BY {qcol} {direction}"
        if self._limit_val  is not None: sql += f" LIMIT {self._limit_val}"
        if self._offset_val is not None: sql += f" OFFSET {self._offset_val}"

        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params)
                rows = [dict(r) for r in cur.fetchall()]

        if self._single_mode or self._maybe_mode:
            return _Result(data=rows[0] if rows else None)
        return _Result(data=rows)

    def _exec_count(self) -> _Result:
        where, params = self._where_clause()
        sql = f'SELECT COUNT(*) FROM "{self._table}"{where}'
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                count = cur.fetchone()[0]
        return _Result(data=[], count=count)

    def _exec_upsert(self) -> _Result:
        if not self._write_records:
            return _Result()
        cols        = list(self._write_records[0].keys())
        col_sql     = ", ".join(f'"{c}"' for c in cols)
        conf_sql    = ", ".join(f'"{c}"' for c in self._conflict_cols)
        update_cols = [c for c in cols if c not in self._conflict_cols]

        if self._ignore_dupes or not update_cols:
            action = "DO NOTHING"
        else:
            sets   = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in update_cols)
            action = f"DO UPDATE SET {sets}"

        sql    = (f'INSERT INTO "{self._table}" ({col_sql}) VALUES %s '
                  f'ON CONFLICT ({conf_sql}) {action}')
        values = [tuple(r.get(c) for c in cols) for r in self._write_records]
        with _conn() as conn:
            with conn.cursor() as cur:
                psycopg2.extras.execute_values(cur, sql, values, page_size=200)
        return _Result(data=self._write_records)

    def _exec_insert(self) -> _Result:
        for r in self._write_records:
            cols    = list(r.keys())
            col_sql = ", ".join(f'"{c}"' for c in cols)
            ph      = ", ".join(["%s"] * len(cols))
            with _conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f'INSERT INTO "{self._table}" ({col_sql}) VALUES ({ph})',
                        [r[c] for c in cols],
                    )
        return _Result(data=self._write_records)

    def _exec_update(self) -> _Result:
        if not self._write_records:
            return _Result()
        record  = self._write_records[0]
        cols    = list(record.keys())
        set_sql = ", ".join(f'"{c}" = %s' for c in cols)
        where, where_params = self._where_clause()
        sql     = f'UPDATE "{self._table}" SET {set_sql}{where}'
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, [record[c] for c in cols] + where_params)
                return _Result(data=[], count=cur.rowcount)


# ── RPC builder ───────────────────────────────────────────────────────────────

class _RpcBuilder:
    def __init__(self, pool: ThreadedConnectionPool, func: str, params: dict):
        self._pool   = pool
        self._func   = func
        self._params = params

    def execute(self) -> _Result:
        if not self._params:
            sql, pg_params = f"SELECT * FROM {self._func}()", []
        else:
            named     = ", ".join(f"{k} => %s" for k in self._params)
            sql       = f"SELECT * FROM {self._func}({named})"
            pg_params = list(self._params.values())

        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, pg_params)
                rows = [dict(r) for r in cur.fetchall()]
        return _Result(data=rows)


# ── Supabase-compatible façade ────────────────────────────────────────────────

class _SBCompat:
    """Thin compatibility shim — routes call get_client() and chain methods."""

    def __init__(self, pool: ThreadedConnectionPool):
        self._pool = pool

    def table(self, name: str) -> _QueryBuilder:
        return _QueryBuilder(self._pool, name)

    def rpc(self, func: str, params: dict) -> _RpcBuilder:
        return _RpcBuilder(self._pool, func, params)


def get_client() -> _SBCompat:
    return _SBCompat(_get_pool())


# ── Direct upsert helpers (ingestion pipeline) ────────────────────────────────

def _upsert(
    table: str,
    records: list[dict[str, Any]],
    conflict_cols: list[str],
    ignore_duplicates: bool = False,
) -> int:
    if not records:
        return 0
    cols        = list(records[0].keys())
    col_sql     = ", ".join(f'"{c}"' for c in cols)
    conf_sql    = ", ".join(f'"{c}"' for c in conflict_cols)
    update_cols = [c for c in cols if c not in conflict_cols]

    if ignore_duplicates or not update_cols:
        action = "DO NOTHING"
    else:
        sets   = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in update_cols)
        action = f"DO UPDATE SET {sets}"

    sql    = f'INSERT INTO "{table}" ({col_sql}) VALUES %s ON CONFLICT ({conf_sql}) {action}'
    values = [tuple(r.get(c) for c in cols) for r in records]
    total  = 0
    with _conn() as conn:
        with conn.cursor() as cur:
            for i in range(0, len(values), _UPSERT_CHUNK):
                psycopg2.extras.execute_values(
                    cur, sql, values[i: i + _UPSERT_CHUNK], page_size=_UPSERT_CHUNK,
                )
                total += max(cur.rowcount, 0)
    return total


def upsert_satellites(records: list[dict[str, Any]]) -> int:
    count = _upsert("satellites", records, ["norad_id"])
    logger.debug("upsert_satellites: %d rows", count)
    return count


def upsert_tle_batch(records: list[dict[str, Any]]) -> int:
    if not records:
        return 0
    total = _upsert("tle_history", records, ["norad_id", "epoch", "source"],
                    ignore_duplicates=True)

    norad_ids = list({r["norad_id"] for r in records})
    for i in range(0, len(norad_ids), _RPC_CHUNK):
        chunk = norad_ids[i: i + _RPC_CHUNK]
        try:
            with _conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT refresh_current_tle(%s::integer[])", (chunk,))
        except Exception as exc:
            logger.warning(
                "upsert_tle_batch: refresh_current_tle failed chunk [%d:%d]: %s",
                i, i + _RPC_CHUNK, exc,
            )

    logger.info("upsert_tle_batch: %d records for %d satellites", total, len(norad_ids))
    return total


def upsert_space_weather(records: list[dict[str, Any]]) -> int:
    count = _upsert("space_weather", records, ["observed_at"])
    logger.debug("upsert_space_weather: %d rows", count)
    return count


def mark_satellites_active(norad_ids: list[int]) -> int:
    if not norad_ids:
        return 0
    _NON_PAYLOAD = ["ROCKET BODY", "DEBRIS", "R", "Rb", "D", "DEB"]
    total = 0
    with _conn() as conn:
        with conn.cursor() as cur:
            for i in range(0, len(norad_ids), 500):
                chunk = norad_ids[i: i + 500]
                for status_cond in ["status IS NULL", "status = 'unknown'"]:
                    cur.execute(
                        f"""UPDATE satellites SET status = 'active'
                            WHERE norad_id = ANY(%s)
                              AND decay_date IS NULL
                              AND {status_cond}
                              AND object_type NOT IN %s""",
                        (chunk, tuple(_NON_PAYLOAD)),
                    )
                    total += cur.rowcount
    logger.info("mark_satellites_active: promoted %d to active", total)
    return total


def upsert_conjunctions(records: list[dict[str, Any]]) -> int:
    count = _upsert("conjunctions", records, ["norad_id_1", "norad_id_2", "tca_time"])
    logger.info("upsert_conjunctions: %d rows written", count)
    return count


def log_source_health(
    source: str,
    status: str,
    count: int = 0,
    response_time_ms: int = 0,
    freshest_epoch: datetime | None = None,
    error: str | None = None,
) -> None:
    record: dict[str, Any] = {
        "source":           source,
        "status":           status,
        "objects_returned": count,
        "response_time_ms": response_time_ms,
        "checked_at":       datetime.now(timezone.utc).isoformat(),
    }
    if freshest_epoch:
        record["freshest_epoch"] = freshest_epoch.isoformat()
    if error:
        record["error_message"] = str(error)[:500]
    cols    = list(record.keys())
    col_sql = ", ".join(f'"{c}"' for c in cols)
    ph      = ", ".join(["%s"] * len(cols))
    try:
        with _conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f'INSERT INTO "source_health" ({col_sql}) VALUES ({ph})',
                    [record[c] for c in cols],
                )
    except Exception as exc:
        logger.error("log_source_health failed: %s", exc)


def upsert_satellite_enrichment(records: list[dict[str, Any]]) -> int:
    count = _upsert("satellite_enrichment", records, ["norad_id"])
    logger.debug("upsert_satellite_enrichment: %d rows", count)
    return count


def upsert_maneuver_events(records: list[dict[str, Any]]) -> int:
    count = _upsert("maneuver_events", records, ["norad_id", "detected_epoch"],
                    ignore_duplicates=True)
    logger.debug("upsert_maneuver_events: %d rows", count)
    return count


def upsert_decay_predictions(records: list[dict[str, Any]]) -> int:
    count = _upsert("decay_predictions", records, ["norad_id"])
    logger.debug("upsert_decay_predictions: %d rows", count)
    return count
