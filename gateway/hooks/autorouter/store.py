"""Writes autorouter decisions to Postgres (table autorouter.decisions), off the request path.

Rows are queued in memory and inserted in batches by one background task per LiteLLM process,
over LiteLLM's own database URL (DATABASE_URL, user `litellm`, which may only INSERT into this
table). A slow or unavailable database never delays a response: the queue is bounded and the
oldest rows are dropped (and counted in the log) when it is full.

The table and the admin-only reporting views over it are created by db-setup from
gateway/hooks/autorouter/sql/ (copied to .build/db/ by build.py).
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

COLUMNS = (
    "request_id", "spend_log_id", "team_id", "team", "key_alias", "status", "decision", "lane", "model",
    "route", "fallback", "cache_hit", "prompt_tokens", "completion_tokens", "cost_usd", "baseline_model",
    "baseline_cost_usd", "saved_usd", "decision_ms", "policy", "excerpted", "lane_fallback",
)
INSERT = (
    f"INSERT INTO autorouter.decisions ({', '.join(COLUMNS)}) VALUES ({', '.join(['%s'] * len(COLUMNS))})"
)
# LiteLLM appends Prisma-only options to DATABASE_URL (connection_limit, pool_timeout, ...), which
# libpq rejects ("invalid URI query parameter"): keep only parameters libpq knows.
LIBPQ_PARAMS = {"sslmode", "sslrootcert", "sslcert", "sslkey", "connect_timeout", "options",
                "target_session_attrs", "application_name", "keepalives", "keepalives_idle"}


def libpq_dsn(url: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k in LIBPQ_PARAMS]
    if not any(k == "application_name" for k, _ in query):
        query.append(("application_name", "gateway-autorouter"))
    return urlunsplit(parts._replace(query=urlencode(query)))


BATCH = 200
FLUSH_EVERY_S = 2.0
QUEUE_MAX = 10_000
RETRIES = 3


class DecisionStore:
    def __init__(self, dsn: str, log: logging.Logger | None = None):
        self.dsn = dsn
        self.log = log or logging.getLogger("gateway.hooks.autorouter.store")
        self._queue: asyncio.Queue | None = None
        self._task: asyncio.Task | None = None
        self._conn = None
        self.dropped = 0

    def put(self, row: dict) -> None:
        """Queue one row (never blocks, never raises)."""
        if not self.dsn:
            return
        try:
            if self._queue is None:
                self._queue = asyncio.Queue(maxsize=QUEUE_MAX)
            if self._task is None or self._task.done():
                self._task = asyncio.get_running_loop().create_task(self._run())
            if self._queue.full():
                self._queue.get_nowait()
                self.dropped += 1
                if self.dropped % 1000 == 1:
                    self.log.warning("autorouter: decision queue full, %d row(s) dropped so far", self.dropped)
            self._queue.put_nowait(tuple(row.get(c) for c in COLUMNS))
        except Exception:  # noqa: BLE001 - recording must never break a request
            self.log.exception("autorouter: could not queue a decision row")

    async def _run(self) -> None:
        assert self._queue is not None
        while True:
            rows = [await self._queue.get()]
            deadline = asyncio.get_running_loop().time() + FLUSH_EVERY_S
            while len(rows) < BATCH:
                timeout = deadline - asyncio.get_running_loop().time()
                if timeout <= 0:
                    break
                try:
                    rows.append(await asyncio.wait_for(self._queue.get(), timeout))
                except asyncio.TimeoutError:
                    break
            await self._insert(rows)

    async def _insert(self, rows: list[tuple]) -> None:
        for attempt in range(1, RETRIES + 1):
            try:
                conn = await self._connection()
                async with conn.cursor() as cur:
                    await cur.executemany(INSERT, rows)
                return
            except Exception as error:  # noqa: BLE001
                await self._close()
                if attempt == RETRIES:
                    self.dropped += len(rows)
                    self.log.warning("autorouter: %d decision row(s) not stored (%s: %s)",
                                     len(rows), type(error).__name__, str(error)[:200])
                    return
                await asyncio.sleep(2 * attempt)

    async def _connection(self):
        if self._conn is None or self._conn.closed:
            import psycopg  # in the LiteLLM image (psycopg 3)

            self._conn = await psycopg.AsyncConnection.connect(libpq_dsn(self.dsn), autocommit=True, connect_timeout=5)
        return self._conn

    async def _close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:  # noqa: BLE001
                pass
