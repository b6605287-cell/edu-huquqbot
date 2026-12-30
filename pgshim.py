"""
aiosqlite o'rnini bosuvchi qatlam: SQLite SQL'ni PostgreSQL (Neon) ga aylantiradi.

Modullar «import pgshim as aiosqlite» deb ishlatadi. Ishlatiladigan API:
    async with aiosqlite.connect(...) as db:
        await db.execute(sql, args)  -> cursor (fetchall/fetchone/lastrowid/rowcount)
        await db.executemany(sql, seq)
        await db.executescript(script)
        await db.commit()
    aiosqlite.Row  (row_factory uchun; natijalar dict bo'lib qaytadi)

Kerakli muhit o'zgaruvchisi: DATABASE_URL (postgresql://...)
"""
import os
import re

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

Row = dict  # aiosqlite.Row o'rnida

_pool = None
_pk = {}            # jadval -> primary key ustunlari
_serial = set()     # id ustuni SERIAL bo'lgan jadvallar


async def _get_pool():
    global _pool
    if _pool is None:
        url = os.environ["DATABASE_URL"]
        pool = AsyncConnectionPool(
            url, min_size=1, max_size=8, open=False,
            kwargs={"row_factory": dict_row},
        )
        await pool.open()
        async with pool.connection() as conn:
            await _load_meta(conn)
            await conn.commit()
        _pool = pool
    return _pool


async def _load_meta(conn):
    cur = await conn.execute(
        "SELECT c.relname AS t, a.attname AS col "
        "FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid "
        "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey) "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE i.indisprimary AND n.nspname = 'public' ORDER BY a.attnum"
    )
    for r in await cur.fetchall():
        _pk.setdefault(r["t"], [])
        if r["col"] not in _pk[r["t"]]:
            _pk[r["t"]].append(r["col"])
    cur = await conn.execute(
        "SELECT table_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND column_name = 'id' "
        "AND column_default LIKE 'nextval%'"
    )
    for r in await cur.fetchall():
        _serial.add(r["table_name"])


_QMARK = re.compile(r"\?")
_LIKE = re.compile(r"\bLIKE\b", re.I)
_INS_IGNORE = re.compile(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", re.I)
_INS_REPLACE = re.compile(r"\bINSERT\s+OR\s+REPLACE\s+INTO\s+(\w+)\s*\(([^)]*)\)", re.I)
_INS_TABLE = re.compile(r"^\s*INSERT\s+(?:OR\s+\w+\s+)?INTO\s+(\w+)", re.I)
_PRAGMA_TI = re.compile(r"^\s*PRAGMA\s+table_info\((\w+)\)\s*$", re.I)


def _translate(sql, params):
    """SQLite SQL -> PostgreSQL SQL."""
    s = sql
    if params is not None:
        s = s.replace("%", "%%")          # psycopg: foiz belgisini escape qilamiz
        s = _QMARK.sub("%s", s)
    s = _LIKE.sub("ILIKE", s)

    conflict = None
    m = _INS_REPLACE.search(s)
    if m:
        table, cols_raw = m.group(1), m.group(2)
        cols = [c.strip() for c in cols_raw.split(",")]
        pk = _pk.get(table, [])
        upd = [f"{c}=EXCLUDED.{c}" for c in cols if c not in pk]
        target = f"({', '.join(pk)})" if pk else ""
        if upd and pk:
            conflict = f" ON CONFLICT {target} DO UPDATE SET {', '.join(upd)}"
        else:
            conflict = f" ON CONFLICT {target} DO NOTHING" if pk else ""
        s = s[:m.start()] + f"INSERT INTO {table}({cols_raw})" + s[m.end():]
    elif _INS_IGNORE.search(s):
        s = _INS_IGNORE.sub("INSERT INTO", s, count=1)
        conflict = " ON CONFLICT DO NOTHING"

    if conflict:
        s = s.rstrip().rstrip(";") + conflict

    t = _INS_TABLE.match(s)
    if t and t.group(1) in _serial and not re.search(r"\bRETURNING\b", s, re.I):
        s = s.rstrip().rstrip(";") + " RETURNING id"
    return s


def _ddl(stmt):
    s = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "BIGSERIAL PRIMARY KEY", stmt, flags=re.I)
    s = re.sub(r"\bINTEGER\b", "BIGINT", s, flags=re.I)
    s = re.sub(r"\bADD\s+COLUMN\s+(?!IF\b)", "ADD COLUMN IF NOT EXISTS ", s, flags=re.I)
    return s


class _Cursor:
    def __init__(self, cur, lastrowid=None, pragma=None):
        self._cur = cur
        self._lastrowid = lastrowid
        self._pragma = pragma

    async def fetchall(self):
        if self._pragma is not None:
            return self._pragma
        if self._cur is None or self._cur.description is None:
            return []
        return await self._cur.fetchall()

    async def fetchone(self):
        if self._pragma is not None:
            return self._pragma[0] if self._pragma else None
        if self._cur is None or self._cur.description is None:
            return None
        return await self._cur.fetchone()

    @property
    def lastrowid(self):
        return self._lastrowid

    @property
    def rowcount(self):
        return self._cur.rowcount if self._cur is not None else -1


class _Conn:
    def __init__(self, conn):
        self._c = conn
        self.row_factory = None  # uyg'unlik uchun; natijalar baribir dict

    async def execute(self, sql, args=()):
        pm = _PRAGMA_TI.match(sql)
        if pm:
            table = pm.group(1)
            cur = await self._c.execute(
                "SELECT ordinal_position - 1 AS cid, column_name AS name, data_type AS type, "
                "CASE WHEN is_nullable='NO' THEN 1 ELSE 0 END AS notnull, column_default AS dflt, 0 AS pk "
                "FROM information_schema.columns WHERE table_schema='public' AND table_name=%s "
                "ORDER BY ordinal_position", (table,))
            rows = [(r["cid"], r["name"], r["type"], r["notnull"], r["dflt"], r["pk"])
                    for r in await cur.fetchall()]
            return _Cursor(None, pragma=rows)
        params = tuple(args) if args is not None else None
        s = _translate(sql, params)
        cur = await self._c.execute(s, params)
        lastrowid = None
        if re.search(r"\bRETURNING\s+id\b", s, re.I):
            row = await cur.fetchone() if cur.description else None
            lastrowid = row["id"] if row else None
        return _Cursor(cur, lastrowid=lastrowid)

    async def executemany(self, sql, seq):
        s = _translate(sql, ())
        async with self._c.cursor() as cur:
            await cur.executemany(s, [tuple(x) for x in seq])

    async def executescript(self, script):
        for stmt in script.split(";"):
            if not stmt.strip():
                continue
            await self._c.execute(_ddl(stmt.strip()))
        await self._c.commit()
        await _load_meta(self._c)  # yangi jadvallarning pk/serial ma'lumoti

    async def commit(self):
        await self._c.commit()

    async def rollback(self):
        await self._c.rollback()


class _Ctx:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        pool = await _get_pool()
        self._cm = pool.connection()
        self._conn = await self._cm.__aenter__()
        return _Conn(self._conn)

    async def __aexit__(self, et, ev, tb):
        try:
            if et is None:
                await self._conn.commit()
            else:
                await self._conn.rollback()
        finally:
            await self._cm.__aexit__(et, ev, tb)


def connect(*args, **kwargs):
    """aiosqlite.connect o'rnida. Argumentlar (fayl nomi) e'tiborga olinmaydi."""
    return _Ctx()
