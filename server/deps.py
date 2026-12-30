from __future__ import annotations

import asyncio
import math
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import kuzu
import lancedb
import pyarrow as pa

from schema.migrate import apply_migrations
from server import config

# An IVF index needs enough rows to train meaningful partitions; below this we
# leave the table index-free (a flat scan over a few hundred vectors is fast).
_MIN_ROWS_FOR_INDEX = 256


def _embeddings_schema(dim: int) -> pa.Schema:
    return pa.schema(
        [
            pa.field("id", pa.string()),
            pa.field("node_type", pa.string()),
            pa.field("text", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), list_size=dim)),
            pa.field("project_id", pa.string()),
            pa.field("kind", pa.string()),
            pa.field("created_at", pa.timestamp("us", tz="UTC")),
            pa.field("model_version", pa.string()),
            pa.field("retracted_at", pa.timestamp("us", tz="UTC")),
        ]
    )


@dataclass
class AppState:
    kuzu_db: kuzu.Database
    lance_db: "lancedb.DBConnection"
    embeddings: "lancedb.table.Table"
    http: httpx.AsyncClient
    # Client for config.ollama_fallback_url; None when no fallback is set.
    http_fallback: httpx.AsyncClient | None = None
    # Inserts since the last optimize pass. record() bumps this and triggers
    # maintenance every config.maint_interval rows so the index/fragments
    # don't drift between restarts.
    inserts_since_optimize: int = 0
    # Held reference to the in-flight background optimize task. Both prevents
    # GC of a bare create_task and acts as the "already running" guard so we
    # never stack concurrent optimize() passes on the same table.
    _optimize_task: "asyncio.Task[None] | None" = field(
        default=None, repr=False
    )

    def kuzu_conn(self) -> kuzu.Connection:
        return kuzu.Connection(self.kuzu_db)

    def note_insert_and_maybe_optimize(self) -> None:
        """Call after each embedding insert. Every Nth row, kick off a
        background optimize so record() can return without waiting on it.

        optimize() is blocking LanceDB I/O, so it runs via asyncio.to_thread
        on a worker thread rather than on the event loop. If a previous pass
        is still running we skip (and don't reset the counter), so the work
        coalesces instead of piling up under a burst of writes.
        """
        interval = config.settings.maint_interval
        if interval <= 0:
            return
        self.inserts_since_optimize += 1
        if self.inserts_since_optimize < interval:
            return
        if self._optimize_task is not None and not self._optimize_task.done():
            # Previous optimize still running; let it finish, try again next
            # insert. Counter stays at/above interval so we retry promptly.
            return
        self.inserts_since_optimize = 0
        self._optimize_task = asyncio.create_task(self._run_optimize())

    async def _run_optimize(self) -> None:
        try:
            await asyncio.to_thread(optimize_embeddings, self.embeddings)
        except Exception as exc:  # pragma: no cover - defensive
            print(f"knowitall.maint background optimize failed: {exc}",
                  file=sys.stderr, flush=True)

    async def aclose(self) -> None:
        # Let an in-flight optimize finish so we don't tear down its thread
        # mid-write; it's bounded and idempotent so the wait is short.
        if self._optimize_task is not None and not self._optimize_task.done():
            try:
                await self._optimize_task
            except Exception:  # pragma: no cover - already logged in _run_optimize
                pass
        await self.http.aclose()
        if self.http_fallback is not None:
            await self.http_fallback.aclose()


def build_state() -> AppState:
    s = config.settings
    data_dir = Path(s.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    kuzu_db = kuzu.Database(str(data_dir / "kuzu"))
    apply_migrations(kuzu_db)

    lance_db = lancedb.connect(str(data_dir / "lance"))
    tables = lance_db.list_tables()
    # v2 cuts over: drop the v1 `episodes` table if it lingers. User has no
    # data to migrate (per PLAN_V2.md), so this is safe.
    if "episodes" in tables:
        lance_db.drop_table("episodes")
    if "embeddings" in tables:
        embeddings = lance_db.open_table("embeddings")
    else:
        embeddings = lance_db.create_table(
            "embeddings",
            schema=_embeddings_schema(s.embedding_dim),
            exist_ok=True,
        )

    # Startup maintenance: compact fragments + (re)index. Once per deploy;
    # self-heals a table that fragmented or grew since the last boot.
    optimize_embeddings(embeddings)

    timeout = httpx.Timeout(s.embed_timeout_s, connect=5.0)
    http = httpx.AsyncClient(base_url=s.ollama_url, timeout=timeout)
    http_fallback = (
        httpx.AsyncClient(base_url=s.ollama_fallback_url, timeout=timeout)
        if s.ollama_fallback_url
        else None
    )
    return AppState(
        kuzu_db=kuzu_db,
        lance_db=lance_db,
        embeddings=embeddings,
        http=http,
        http_fallback=http_fallback,
    )


def _has_vector_index(table: "lancedb.table.Table") -> bool:
    try:
        return any("vector" in idx.columns for idx in table.list_indices())
    except Exception:
        return False


def optimize_embeddings(table: "lancedb.table.Table") -> None:
    """Compact fragments and (re)build the IVF_PQ vector index.

    Two problems this fixes, both observed via KNOWITALL_PROFILE:
      - record() appends one row per call, so the table accrues many tiny
        fragments; `optimize()` compacts them, which is what keeps both
        writes and scans fast.
      - query_memory() with no ANN index does a brute-force flat scan
        (~300ms for 8 hits). An IVF_PQ index turns that into a partition
        probe.

    Safe to call repeatedly. No-op below _MIN_ROWS_FOR_INDEX rows, where a
    flat scan is already fast and IVF training would be ill-conditioned.
    """
    try:
        rows = table.count_rows()
    except Exception as exc:  # pragma: no cover - defensive
        print(f"knowitall.maint optimize skipped: count failed: {exc}",
              file=sys.stderr, flush=True)
        return
    if rows < _MIN_ROWS_FOR_INDEX:
        return

    # Compact fragments + merge any pending index deltas. Cheap relative to a
    # full reindex and the main lever for write/scan latency.
    try:
        table.optimize()
    except Exception as exc:  # pragma: no cover - defensive
        print(f"knowitall.maint optimize() failed: {exc}",
              file=sys.stderr, flush=True)

    # Size partitions to ~sqrt(rows): the IVF rule of thumb. num_sub_vectors
    # must divide the embedding dim (768 / 96 = 8). replace=True rebuilds in
    # place so growth is reflected on each maintenance pass.
    num_partitions = max(1, min(256, int(math.sqrt(rows))))
    try:
        table.create_index(
            metric="l2",
            num_partitions=num_partitions,
            num_sub_vectors=96,
            index_type="IVF_PQ",
            replace=True,
        )
        print(
            f"knowitall.maint indexed rows={rows} "
            f"num_partitions={num_partitions}",
            file=sys.stderr, flush=True,
        )
    except Exception as exc:  # pragma: no cover - defensive
        print(f"knowitall.maint create_index failed: {exc}",
              file=sys.stderr, flush=True)


class EmbedError(RuntimeError):
    """An embedding call failed; the message names the endpoint and the cause.

    `status` is the HTTP status when the server answered; `connect` is set when
    the connection was refused or timed out.
    """

    def __init__(self, message: str, *, status: int | None = None, connect: bool = False):
        super().__init__(message)
        self.status = status
        self.connect = connect


# Retry 5xx and transport errors (timeouts included): ollama answers slowly or
# 500s while it evicts/reloads the embed model to make room for a big LLM on the
# shared GPU. A 4xx (e.g. unknown model) is a config error and fails at once.
_RETRYABLE_STATUS = frozenset({500, 502, 503, 504})

_CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)

# Once the primary Ollama is unusable, go straight to the fallback for this long.
# Off-network the primary may be unroutable, and paying its connect timeout on
# every embed would make each write several seconds slower.
_PRIMARY_COOLDOWN_S = 300.0
_primary_down_until = 0.0


async def _embed_retrying(
    http: httpx.AsyncClient, text: str, *, fail_fast: bool = False
) -> list[float]:
    """One embedding, retried with backoff until `embed_budget_s` runs out.

    fail_fast raises a connection refusal/timeout at once instead of retrying,
    so a caller with a fallback can fail over without waiting out the budget.
    """
    s = config.settings
    payload = {"model": s.ollama_model, "input": text}
    # From the client: this serves the fallback too.
    url = str(http.base_url).rstrip("/")
    loop = asyncio.get_running_loop()
    start = loop.time()
    delay = 0.5
    attempt = 0
    while True:
        attempt += 1
        status: int | None = None
        connect = False
        try:
            r = await http.post("/api/embed", json=payload)
            if r.status_code < 400:
                data = r.json()
                vec = (data.get("embeddings") or [data.get("embedding")])[0]
                if vec is None:
                    raise EmbedError(
                        f"embedding failed: ollama at {url} returned "
                        f"no embedding for model {s.ollama_model}: {data}"
                    )
                return vec
            status = r.status_code
            cause = f"HTTP {r.status_code}: {r.text[:300]}"
            retryable = r.status_code in _RETRYABLE_STATUS
        except httpx.TransportError as exc:
            # str() of an httpx timeout is often empty; the class name is the cause.
            cause = f"{type(exc).__name__}: {exc}".rstrip(": ")
            connect = isinstance(exc, _CONNECT_ERRORS)
            if fail_fast and connect:
                raise EmbedError(
                    f"embedding failed: ollama at {url}, model "
                    f"{s.ollama_model}: {cause}",
                    connect=True,
                ) from exc
            retryable = True
        elapsed = loop.time() - start
        if not retryable or elapsed + delay >= s.embed_budget_s:
            hint = (
                " (ollama may be loading the model while another one holds the GPU)"
                if retryable else ""
            )
            raise EmbedError(
                f"embedding failed after {attempt} attempt(s) in {elapsed:.1f}s: "
                f"ollama at {url}, model {s.ollama_model}: {cause}{hint}",
                status=status,
                connect=connect,
            )
        await asyncio.sleep(delay)
        delay = min(delay * 2, 8.0)


def _failover_reason(exc: EmbedError) -> str | None:
    """Why the primary can't serve this request, or None if it should propagate.

    A refused or timed-out connection, 403 (e.g. an access rule on a proxy in
    front of Ollama) and 5xx that outlasted the retry budget all mean the primary
    is not usable right now. A read timeout is deliberately excluded: it means
    the primary is up but cold-loading the model, and loading it locally as well
    is the CPU/RAM cost the remote Ollama exists to avoid. Other 4xx are
    caller/config errors; failing over would just hide them.
    """
    if exc.connect:
        return "connection failed"
    if exc.status == 403 or (exc.status is not None and exc.status >= 500):
        return f"HTTP {exc.status}"
    return None


async def embed(
    http: httpx.AsyncClient, text: str, fallback: httpx.AsyncClient | None = None
) -> list[float]:
    """Embed via the primary Ollama, failing over to `fallback` if it's unusable.

    See _failover_reason for which primary errors fail over. The primary is
    then skipped for _PRIMARY_COOLDOWN_S so each write doesn't pay for it again.
    """
    global _primary_down_until
    if fallback is None:
        return await _embed_retrying(http, text)

    if time.monotonic() < _primary_down_until:
        try:
            return await _embed_retrying(fallback, text, fail_fast=True)
        except EmbedError as exc:
            if exc.status is None and not exc.connect:
                raise  # local model is just loading; don't hammer the primary
            # Fallback is gone or rejecting this request (e.g. model not pulled
            # there). Don't keep the primary sidelined for the rest of the cooldown.
            _primary_down_until = 0.0
            print(
                f"knowitall.embed fallback Ollama failed ({exc}); retrying primary",
                file=sys.stderr, flush=True,
            )

    try:
        return await _embed_retrying(http, text, fail_fast=True)
    except EmbedError as exc:
        reason = _failover_reason(exc)
        if reason is None:
            raise
        _primary_down_until = time.monotonic() + _PRIMARY_COOLDOWN_S
        print(
            f"knowitall.embed primary Ollama unusable ({reason}); "
            f"using fallback for {_PRIMARY_COOLDOWN_S:.0f}s",
            file=sys.stderr, flush=True,
        )
        try:
            return await _embed_retrying(fallback, text, fail_fast=True)
        except EmbedError as fb_exc:
            print(
                f"knowitall.embed fallback Ollama also failed ({fb_exc})",
                file=sys.stderr, flush=True,
            )
            raise
