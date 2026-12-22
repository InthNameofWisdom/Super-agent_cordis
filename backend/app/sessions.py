"""Session registry: one SDK session per session id, single-flight per turn, TTL reaping."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from . import modes
from .sdk_bridge import compaction_detail
from .session_store import DEFAULT_WORKSPACE, normalize_workspace

log = logging.getLogger("app.sessions")

# factory(session_id, *, title=None, resume_file=None) -> a session. resume_file is the
# on-disk transcript to reopen ("open:<file>", contract §3.7); None means "start fresh".
SessionFactory = Callable[..., Awaitable[Any]]
# lookup_file(session_id) -> transcript path, or None when this id has no history yet.
ResumeLookup = Callable[[str], "str | None"]


class SessionBusy(RuntimeError):
    """Raised when a turn is already streaming on the same session id."""


class SessionModeConflict(RuntimeError):
    """Same session id asked for another mode (contract §3.9: switching mode = a new session)."""

    def __init__(self, session_id: str, current: str, wanted: str) -> None:
        super().__init__(
            f"session {session_id} is already in mode {current!r}; {wanted!r} needs a new session"
        )
        self.session_id = session_id
        self.current = current
        self.wanted = wanted


class SessionPermissionConflict(RuntimeError):
    """Same session id asked for another permission (contract §3.9 v1.8.3: a new session needed).

    Separate from `SessionModeConflict` only because the wire answer is a different message: 写权限
    是能落盘的，换权限必须开新会话，不能让一个已建立的 turn 历史悄悄升级成可写。
    """

    def __init__(self, session_id: str, current: str, wanted: str) -> None:
        super().__init__(
            f"session {session_id} is already in permission {current!r}; {wanted!r} needs a new session"
        )
        self.session_id = session_id
        self.current = current
        self.wanted = wanted


class SessionWorkspaceConflict(RuntimeError):
    """Same session id asked for another working directory (docs/plan-ui.md §7.5.2).

    Same nature as mode/permission: the fs/shell roots of a session are pinned when it is created,
    and a transcript reopened from disk cannot silently start writing somewhere else.
    """

    def __init__(self, session_id: str, current: str, wanted: str) -> None:
        super().__init__(
            f"session {session_id} is already in workspace {current!r}; {wanted!r} needs a new session"
        )
        self.session_id = session_id
        self.current = current
        self.wanted = wanted


def new_session_id() -> str:
    return f"s-{secrets.token_hex(4)}"


def _dict_like(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        return dataclasses.asdict(value)
    except TypeError:
        return {}


def _int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def _float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _context(raw: dict[str, Any]) -> dict[str, Any]:
    """Contract §3.2 context block: unknown numbers stay None instead of pretending 0."""
    usage = raw.get("contextUsage")
    if not isinstance(usage, dict):
        return {"used": None, "window": None, "percent": None}
    used = _opt_int(usage.get("tokens"))
    window = _opt_int(usage.get("contextWindow"))
    percent = round(used / window * 100, 1) if used is not None and window else None
    return {"used": used, "window": window, "percent": percent}


def _model_field(model: Any, key: str) -> Any:
    """SDK ModelData is camelCase (id/name/provider/baseUrl/contextWindow/maxTokens); objects are tolerated."""
    if isinstance(model, dict):
        return model.get(key)
    return getattr(model, key, None)


def _state_field(snapshot: Any, key: str) -> Any:
    if isinstance(snapshot, dict):
        return snapshot.get(key)
    value = getattr(snapshot, key, None)
    return _dict_like(snapshot).get(key) if value is None else value


COMPACT_EVENT_TIMEOUT = 5.0


class StreamHub:
    """Registry-level broadcast hook: one queue per live `event_stream`, fed from outside.

    `event_stream` registers its queue for the duration of one turn, so the set of
    registered queues *is* the set of currently streaming sessions (used both to fan a
    `question` frame out to every stream and to answer "is any turn running?").
    """

    def __init__(self) -> None:
        self._queues: dict[str, list[asyncio.Queue[Any]]] = {}

    def __len__(self) -> int:
        return sum(len(item) for item in self._queues.values())

    def session_ids(self) -> list[str]:
        return list(self._queues)

    def register(self, session_id: str, queue: asyncio.Queue[Any]) -> None:
        self._queues.setdefault(session_id, []).append(queue)

    def unregister(self, session_id: str, queue: asyncio.Queue[Any]) -> None:
        queues = self._queues.get(session_id)
        if not queues:
            return
        if queue in queues:
            queues.remove(queue)
        if not queues:
            self._queues.pop(session_id, None)

    def subscribers(self, session_id: str) -> int:
        """How many live streams this session currently has (0 = nobody is watching)."""
        return len(self._queues.get(session_id, ()))

    def publish(self, session_id: str, item: Any) -> int:
        """Push one already-wrapped item into ONE session's live streams; returns how many it reached.

        Why this exists next to `broadcast`: contract §3.9.3 (v1.8.1) says a call event belongs to
        the session that dialed — fanning it out to every stream would show one user's phone call in
        another user's conversation. Unknown session = 0, never a quiet global broadcast.
        """
        delivered = 0
        for queue in list(self._queues.get(session_id, ())):
            try:
                queue.put_nowait(item)
                delivered += 1
            except Exception:
                log.debug("publish to a dead stream queue failed session=%s", session_id, exc_info=True)
        return delivered

    def broadcast(self, item: Any) -> int:
        """Push one already-wrapped item into every live stream; returns how many it reached."""
        delivered = 0
        log.debug(
            "broadcast sessions=%s",
            {sid: [f"{id(queue):#x}" for queue in queues] for sid, queues in self._queues.items()},
        )
        for queues in list(self._queues.values()):
            for queue in list(queues):
                try:
                    queue.put_nowait(item)
                    delivered += 1
                except Exception:
                    log.debug("broadcast to a dead stream queue failed", exc_info=True)
        return delivered


class AgentSession:
    """Uniform async surface over a real super_sdk.Session."""

    def __init__(self, sdk: Any, *, compaction_event_timeout: float = COMPACT_EVENT_TIMEOUT) -> None:
        self._sdk = sdk
        self.compaction_event_timeout = max(0.0, compaction_event_timeout)

    def events(self) -> Any:
        return self._sdk.events()

    async def prompt(self, text: str) -> None:
        await self._sdk.prompt(text)

    async def abort(self) -> None:
        try:
            await self._sdk.execute({"type": "abort"})
        except Exception:
            log.debug("execute(abort) failed, falling back to abort()", exc_info=True)
            self._sdk.abort()

    def steer(self, text: str) -> None:
        """Queue a message the agent picks up after the current turn's tool calls."""
        self._sdk.steer(text)

    async def state(self) -> dict[str, Any]:
        snapshot = await self._sdk.state()
        if isinstance(snapshot, dict):
            return snapshot
        try:
            return dataclasses.asdict(snapshot)
        except TypeError:
            return {"repr": repr(snapshot)}

    async def messages(self) -> list[Any]:
        """Raw SDK transcript (contract §3.7); normalization happens in sdk_bridge."""
        raw = await self._sdk.messages()
        return list(raw) if isinstance(raw, (list, tuple)) else []

    async def set_session_name(self, name: str) -> None:
        await self._sdk.set_session_name(name)

    async def tools(self) -> list[str]:
        """The session's real tool set (children are asserted against their read-only set)."""
        raw = await self._sdk.tools()
        return [str(item) for item in raw] if isinstance(raw, (list, tuple)) else []

    async def available_models(self) -> list[dict[str, Any]]:
        models = await self._sdk.available_models()
        return [
            {key: _model_field(model, key) for key in ("id", "name", "provider", "baseUrl", "contextWindow", "maxTokens")}
            for model in models
        ]

    async def stats(self) -> dict[str, Any]:
        """SDK session_stats() camelCase -> contract §3.2 snake_case, tolerant of missing fields."""
        raw = _dict_like(await self._sdk.session_stats())
        tokens = raw.get("tokens")
        tokens = tokens if isinstance(tokens, dict) else {}
        return {
            "session_id": raw.get("sessionId"),
            "tokens": {
                "input": _int(tokens.get("input")),
                "output": _int(tokens.get("output")),
                "cache_read": _int(tokens.get("cacheRead")),
                "cache_write": _int(tokens.get("cacheWrite")),
                "total": _int(tokens.get("total")),
            },
            "context": _context(raw),
            "messages": {
                "user": _int(raw.get("userMessages")),
                "assistant": _int(raw.get("assistantMessages")),
                "total": _int(raw.get("totalMessages")),
            },
            "tools": {"calls": _int(raw.get("toolCalls")), "results": _int(raw.get("toolResults"))},
            "cost": _float(raw.get("cost")),
            "auto_compaction": await self.auto_compaction(),
        }

    async def auto_compaction(self) -> bool:
        try:
            snapshot = await self._sdk.state()
        except Exception:
            log.debug("state() unavailable for auto_compaction", exc_info=True)
            return True
        value = _state_field(snapshot, "auto_compaction_enabled")
        return True if value is None else bool(value)

    async def set_auto_compaction(self, enabled: bool) -> bool:
        await self._sdk.set_auto_compaction(bool(enabled))
        return await self.auto_compaction()

    async def compact(self, instructions: str | None = None) -> dict[str, Any]:
        """Compact and report before/after plus the SDK's own refusal reason for this call."""
        before = (await self.stats())["context"]
        reason = await self._compact_with_reason(instructions)
        after = (await self.stats())["context"]
        used_before, used_after = before["used"], after["used"]
        return {
            "before": before,
            "after": after,
            "compacted": used_before is not None and used_after is not None and used_after < used_before,
            "reason": reason,
        }

    async def _compact_with_reason(self, instructions: str | None) -> str | None:
        seen: dict[str, Any] = {"reason": None, "started": False, "running": True}
        finished = asyncio.Event()

        async def capture() -> None:
            try:
                async for event in self._sdk.events():
                    detail = compaction_detail(event)
                    if not detail:
                        continue
                    if detail["phase"] == "start":
                        seen["started"] = True
                        continue
                    if seen["started"] or seen["running"]:
                        seen["reason"] = detail["error"]
                        finished.set()
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("compaction event capture failed", exc_info=True)

        task = asyncio.create_task(capture(), name="compaction-capture")
        try:
            await self._sdk.compact(instructions)
            seen["running"] = False
            try:
                await asyncio.wait_for(finished.wait(), timeout=self.compaction_event_timeout)
            except asyncio.TimeoutError:
                log.debug("no compaction_end event within %.1fs", self.compaction_event_timeout)
        finally:
            seen["running"] = False
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        return seen["reason"]

    async def aclose(self) -> None:
        await self._sdk.aclose()

    def close(self) -> None:
        self._sdk.close()


@dataclass
class SessionEntry:
    session_id: str
    session: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)
    turn_started: float | None = None
    abort_requested: bool = False
    # True when this entry was rebuilt from an on-disk transcript (contract §3.7), i.e. the
    # conversation is a restored one rather than a brand-new empty session.
    resumed_from_file: bool = False
    title: str | None = None
    # Contract §3.9: the mode this session was created with (fixed for its whole lifetime) and
    # the MCP servers that were really in the config snapshot when Session.create ran.
    mode: str = modes.DEFAULT_MODE
    # Contract §3.9 v1.8.3: the work permission, equally fixed (read vs write == 能不能落盘).
    permission: str = modes.DEFAULT_PERMISSION
    # docs/plan-ui.md §7.5.2: the session's working directory (absolute). It is the fs/shell root
    # and the SDK session's cwd; fixed for the session's lifetime like mode and permission.
    workspace: str = DEFAULT_WORKSPACE
    mcp_servers: tuple[str, ...] = ()


class SessionRegistry:
    def __init__(
        self,
        factory: SessionFactory,
        *,
        ttl: float = 1800.0,
        sweep_interval: float = 60.0,
        stale_grace: float = 30.0,
        on_close: Callable[[str], Awaitable[None]] | None = None,
        lookup_file: ResumeLookup | None = None,
        sweep_hook: Callable[[], Awaitable[None]] | None = None,
        prepare_mcp: Callable[[modes.ModeSpec, str], Any] | None = None,
    ) -> None:
        self._factory = factory
        # Runs inside the create lock, right before the factory: it renders the mode's
        # `.mcp.json`, which Session.create snapshots (docs/sdk-notes §24). Keeping the write
        # and the create in one critical section is what makes two concurrent modes safe.
        self._prepare_mcp = prepare_mcp
        # Answers "does this id have a transcript on disk?" so get_or_create can RESUME
        # instead of silently starting an empty conversation (contract §3.7).
        self._lookup_file = lookup_file
        # Lets the runtime drop per-session state (the sub-agent roster) on close/reap.
        self._on_close = on_close
        # One extra pass per sweep tick (contract 3.8: on-disk retention rides this loop).
        self._sweep_hook = sweep_hook
        self.ttl = ttl
        self.sweep_interval = max(1.0, sweep_interval)
        self.stale_grace = stale_grace
        self._entries: dict[str, SessionEntry] = {}
        self.streams = StreamHub()
        self._create_lock = asyncio.Lock()
        self._reaper: asyncio.Task[None] | None = None

    def __len__(self) -> int:
        return len(self._entries)

    def peek(self, session_id: str) -> SessionEntry | None:
        return self._entries.get(session_id)

    def entries(self) -> list[SessionEntry]:
        return list(self._entries.values())

    def touch(self, entry: SessionEntry) -> None:
        entry.last_used = time.monotonic()

    def _resume_file(self, session_id: str) -> str | None:
        if self._lookup_file is None:
            return None
        try:
            return self._lookup_file(session_id)
        except Exception:  # noqa: BLE001 - a broken ledger must not block the turn
            log.warning("resume lookup failed id=%s", session_id, exc_info=True)
            return None

    def _same_spec(self, entry: SessionEntry, spec: modes.ModeSpec, workspace: str) -> SessionEntry:
        """Mode, then permission, then workspace: all three are fixed for a session's lifetime.

        Mode/permission come from contract §3.9; the workspace is the same rule (docs/plan-ui.md
        §7.5.2) because it is what the `.mcp.json` snapshot pinned the fs and shell roots to.
        """
        if entry.mode != spec.name:
            raise SessionModeConflict(entry.session_id, entry.mode, spec.name)
        if entry.permission != spec.permission:
            raise SessionPermissionConflict(entry.session_id, entry.permission, spec.permission)
        if entry.workspace != workspace:
            raise SessionWorkspaceConflict(entry.session_id, entry.workspace, workspace)
        return entry

    async def get_or_create(
        self,
        session_id: str | None,
        *,
        title: str | None = None,
        mode: str | None = None,
        permission: str | None = None,
        workspace: str | None = None,
    ) -> tuple[SessionEntry, bool]:
        """Memory first; otherwise reopen the transcript the ledger names; last resort a new session.

        The create lock covers exactly "render this mode's `.mcp.json` + Session.create + publish
        the entry" -- the two steps the SDK makes atomic by reading the file once at create time
        (docs/sdk-notes §24). Looking up an existing session stays **outside** the lock, so a
        stream on a live session never queues behind somebody else's slow creation.
        """
        spec = modes.spec_for(mode, permission)
        ws = normalize_workspace(workspace)
        if session_id is not None:
            existing = self._entries.get(session_id)
            if existing is not None:
                return self._same_spec(existing, spec, ws), False
        async with self._create_lock:
            if session_id is not None:
                existing = self._entries.get(session_id)
                if existing is not None:
                    return self._same_spec(existing, spec, ws), False
            sid = session_id or new_session_id()
            resume_file = self._resume_file(sid) if session_id else None
            if self._prepare_mcp is not None:
                # File write, deliberately inside the lock: the session we are about to create
                # reads this exact content, and nobody else may overwrite it in between.
                self._prepare_mcp(spec, ws)
            session = await self._factory(
                sid, title=title, resume_file=resume_file, mode=spec, workspace=ws
            )
            entry = SessionEntry(
                session_id=sid,
                session=session,
                resumed_from_file=resume_file is not None,
                title=title,
                mode=spec.name,
                permission=spec.permission,
                workspace=ws,
                mcp_servers=tuple(spec.mcp_servers),
            )
            self._entries[sid] = entry
            log.debug(
                "session created id=%s mode=%s permission=%s workspace=%s servers=%s resumed=%s"
                " title=%r total=%d",
                sid,
                entry.mode,
                entry.permission,
                entry.workspace,
                list(entry.mcp_servers),
                entry.resumed_from_file,
                title,
                len(self._entries),
            )
            return entry, True

    async def begin_turn(self, entry: SessionEntry) -> None:
        if entry.lock.locked() and entry.turn_started is not None:
            elapsed = time.monotonic() - entry.turn_started
            if elapsed > self.stale_grace + self.ttl:
                log.warning("releasing stale session lock id=%s elapsed=%.1fs", entry.session_id, elapsed)
                entry.lock.release()
        if entry.lock.locked():
            raise SessionBusy(entry.session_id)
        await entry.lock.acquire()
        entry.turn_started = time.monotonic()
        entry.abort_requested = False

    def end_turn(self, entry: SessionEntry) -> None:
        entry.turn_started = None
        entry.abort_requested = False
        self.touch(entry)
        if entry.lock.locked():
            entry.lock.release()

    async def close(self, session_id: str) -> bool:
        entry = self._entries.pop(session_id, None)
        if entry is None:
            return False
        try:
            await entry.session.aclose()
        except Exception:
            log.debug("session close failed id=%s", session_id, exc_info=True)
        if self._on_close is not None:
            try:
                await self._on_close(session_id)
            except Exception:
                log.debug("on_close hook failed id=%s", session_id, exc_info=True)
        return True

    async def reap_once(self) -> list[str]:
        now = time.monotonic()
        victims = [
            sid
            for sid, entry in self._entries.items()
            if entry.lock.locked() is False and (now - entry.last_used) > self.ttl
        ]
        for sid in victims:
            await self.close(sid)
        if victims:
            log.debug("reaped idle sessions %s", victims)
        return victims

    async def sweep_once(self) -> list[str]:
        """One periodic pass: reap idle sessions, then whatever the owner asked to sweep too.

        Split out of the loop so a test can drive it directly (no sleeping on a timer).
        """
        victims = await self.reap_once()
        if self._sweep_hook is not None:
            try:
                await self._sweep_hook()
            except Exception:  # noqa: BLE001 - one bad sweep must not kill the loop
                log.debug("sweep hook failed", exc_info=True)
        return victims

    async def start(self) -> None:
        if self._reaper is None:
            self._reaper = asyncio.create_task(self._reap_forever(), name="session-reaper")

    async def _reap_forever(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.sweep_interval)
                try:
                    await self.sweep_once()
                except Exception:
                    log.debug("reap pass failed", exc_info=True)
        except asyncio.CancelledError:
            raise

    async def stop(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
            try:
                await self._reaper
            except (asyncio.CancelledError, Exception):
                pass
            self._reaper = None
        for sid in list(self._entries):
            await self.close(sid)
