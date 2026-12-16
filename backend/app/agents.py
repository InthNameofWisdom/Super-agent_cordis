"""Sub-agent roster: one backend-hosted SDK child session per agent (contract 3.5).

The kernel's own subagents are unreachable from a Python embedder (docs/sdk-notes 13.1), so
the backend hosts them: every agent is an independent SDK session whose tool set is read-only
*and* carries no agent tool, which is what makes recursion impossible by construction.

Three invariants this module exists to keep:

1. **No agent is ever stuck in 'running'** - timeout, exception, cancel and "the parent turn
   ended" all land in 'failed' with a non-empty 'error' (contract 3.5).
2. **Nothing blocks the event loop** - a child runs inside one asyncio.Task, and 'wait' is a
   long poll on an asyncio.Event, never a sleep loop.
3. **The concurrency limit rejects instead of queuing** - the refusal text carries the live
   roster so the parent model can correct itself in the same turn.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from . import sdk_bridge

log = logging.getLogger("app.agents")

STATE_SPAWNED = "spawned"
STATE_RUNNING = "running"
STATE_FINISHED = "finished"
STATE_FAILED = "failed"
TERMINAL_STATES = frozenset({STATE_FINISHED, STATE_FAILED})

DEFAULT_LIMIT = 8
DEFAULT_TIMEOUT = 120.0
DEFAULT_RESULT_CHARS = 300
DEFAULT_MAX_AGENTS = 64
DEFAULT_WAIT = 60.0
MAX_WAIT = 300.0

# The child cannot reach any agent tool, so it cannot fan out again; it also has no write tool.
CHILD_SYSTEM_PROMPT = (
    "你是主智能体派出的子智能体。你只有只读工具（read/ls/grep/find），没有写文件和派发子智能体的能力。"
    "只完成分配给你的任务，最后用不超过 300 字给出可直接使用的结果：结论先行，不要寒暄，不要复述任务。"
)

# How long the losing side of "prompt returned / stream settled" may take to finish.
SETTLE_GRACE = 5.0

TOKEN_KEYS = ("input", "output", "cache_read", "cache_write", "total")

SessionFactory = Callable[[], Awaitable[Any]]


class AgentLimitReached(RuntimeError):
    """Concurrency gate: never queues, always rejects with the live roster in the text."""


class AgentBusy(RuntimeError):
    """The target name is already running, or is not running when a message needs it."""


class AgentNotFound(LookupError):
    """No agent carries that id or name."""


def new_agent_id() -> str:
    return f"sub-{secrets.token_hex(4)}"


def _clip(text: str, limit: int) -> str:
    collapsed = " ".join(text.split())
    if limit > 0 and len(collapsed) > limit:
        return collapsed[: limit - 1] + "…"
    return collapsed


def _tokens(raw: Any) -> dict[str, int]:
    """Session stats token block -> flat ints (missing fields stay 0)."""
    source = raw if isinstance(raw, dict) else {}
    return {key: int(source.get(key) or 0) for key in TOKEN_KEYS}


@dataclass
class SubAgent:
    agent_id: str
    name: str
    task: str
    model: str | None = None
    state: str = STATE_SPAWNED
    result: str = ""
    error: str | None = None
    turns: int = 0
    started_at: float = field(default_factory=time.time)
    started_mono: float = field(default_factory=time.monotonic)
    duration_ms: int = 0
    session: Any = None
    runner: asyncio.Task[None] | None = None
    tools: list[str] = field(default_factory=list)
    tokens: dict[str, int] = field(default_factory=dict)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def elapsed_ms(self) -> int:
        if self.terminal:
            return self.duration_ms
        return int((time.monotonic() - self.started_mono) * 1000)

    def snapshot(self, *, running: int, limit: int) -> dict[str, Any]:
        """Contract 3.5 fields only - the SSE frame and the endpoint share this shape."""
        return {
            "id": self.agent_id,
            "name": self.name,
            "state": self.state,
            "task": self.task,
            "result": self.result,
            "error": self.error,
            "turns": self.turns,
            "duration_ms": self.elapsed_ms(),
            "model": self.model,
            "running": running,
            "limit": limit,
            "started_at": int(self.started_at),
        }

    def detail(self, *, running: int, limit: int) -> dict[str, Any]:
        """Snapshot plus our own extension fields (only ever served over GET /agents)."""
        payload = self.snapshot(running=running, limit=limit)
        payload["tools"] = list(self.tools)
        payload["tokens"] = dict(self.tokens)
        return payload


class AgentRoster:
    """Agents of exactly one parent session: limit, name lookup, wait long poll."""

    def __init__(
        self,
        session_id: str,
        *,
        factory: SessionFactory,
        on_change: Callable[[dict[str, Any]], Any] | None = None,
        limit: int = DEFAULT_LIMIT,
        timeout: float = DEFAULT_TIMEOUT,
        result_chars: int = DEFAULT_RESULT_CHARS,
        max_agents: int = DEFAULT_MAX_AGENTS,
        model: str | None = None,
        wait_default: float = DEFAULT_WAIT,
        wait_max: float = MAX_WAIT,
    ) -> None:
        self.session_id = session_id
        self.limit = max(1, int(limit))
        self.timeout = max(1.0, float(timeout))
        self.result_chars = max(1, int(result_chars))
        self.max_agents = max(1, int(max_agents))
        self.model = model
        self.wait_default = max(0.1, float(wait_default))
        self.wait_max = max(self.wait_default, float(wait_max))
        self._factory = factory
        self._on_change = on_change
        self._agents: dict[str, SubAgent] = {}
        self._change = asyncio.Event()

    # -- introspection -----------------------------------------------------

    def __len__(self) -> int:
        return len(self._agents)

    def agents(self) -> list[SubAgent]:
        return list(self._agents.values())

    def live(self) -> list[SubAgent]:
        return [agent for agent in self._agents.values() if not agent.terminal]

    def running_count(self) -> int:
        return len(self.live())

    def snapshot(self) -> dict[str, Any]:
        running = self.running_count()
        return {
            "session_id": self.session_id,
            "limit": self.limit,
            "running": running,
            "tokens_included": True,
            "tokens": self._sum_tokens(),
            "agents": [agent.detail(running=running, limit=self.limit) for agent in self._agents.values()],
        }

    def filtered(self, names: list[str] | None) -> dict[str, Any]:
        """Snapshot limited to the requested names/ids (check_agents(names?))."""
        payload = self.snapshot()
        if not names:
            return payload
        ids = {agent.agent_id for agent in self._targets(names)}
        payload["agents"] = [item for item in payload["agents"] if item["id"] in ids]
        return payload

    def stats(self) -> dict[str, Any]:
        """Contract 3.5: /stats must say whether child usage is part of the numbers."""
        return {
            "count": len(self._agents),
            "running": self.running_count(),
            "limit": self.limit,
            "tokens_included": True,
            "tokens": self._sum_tokens(),
        }

    def detail(self, agent: SubAgent) -> dict[str, Any]:
        return agent.detail(running=self.running_count(), limit=self.limit)

    def _sum_tokens(self) -> dict[str, int]:
        total = {key: 0 for key in TOKEN_KEYS}
        for agent in self._agents.values():
            for key, value in agent.tokens.items():
                if key in total:
                    total[key] += value
        return total

    def _resolve(self, name_or_id: str) -> SubAgent:
        key = (name_or_id or "").strip()
        if not key:
            raise AgentNotFound("")
        direct = self._agents.get(key)
        if direct is not None:
            return direct
        matched = [agent for agent in self._agents.values() if agent.name == key]
        if not matched:
            raise AgentNotFound(key)
        live = [agent for agent in matched if not agent.terminal]
        return (live or matched)[-1]

    def _targets(self, names: list[str] | None) -> list[SubAgent]:
        if names:
            targets: list[SubAgent] = []
            for name in names:
                agent = self._resolve(name)
                if agent not in targets:
                    targets.append(agent)
            return targets
        return self.live()

    # -- lifecycle ---------------------------------------------------------

    async def spawn(self, name: str, task: str, *, timeout: float | None = None) -> SubAgent:
        """Reject (never queue) when full, then host one child session and drive it."""
        running = self.live()
        if len(running) >= self.limit:
            names = ", ".join(agent.name for agent in running)
            raise AgentLimitReached(
                f"sub-agent limit reached (limit={self.limit}, running: {names})."
                " Use wait_agents or reduce the fan-out."
            )
        busy = next((agent for agent in running if agent.name == name), None)
        if busy is not None:
            raise AgentBusy(
                f"sub-agent '{name}' is still running (id={busy.agent_id}, state={busy.state})."
                " Use check_agents/wait_agents for it, or pick another name."
            )
        turn_timeout = self.timeout if timeout is None else max(1.0, min(float(timeout), 600.0))
        agent = SubAgent(agent_id=new_agent_id(), name=name, task=task, model=self.model)
        while agent.agent_id in self._agents:
            agent.agent_id = new_agent_id()
        self._agents[agent.agent_id] = agent
        self._prune()
        self._publish(agent)
        try:
            agent.session = await self._factory()
            agent.tools = await self._tools(agent.session)
        except Exception as exc:  # noqa: BLE001 - a child that cannot start is a failed child
            log.exception("sub-agent spawn failed parent=%s name=%s", self.session_id, name)
            self._fail(agent, f"spawn failed: {type(exc).__name__}: {exc}")
            await self._close_child(agent)
            return agent
        agent.runner = asyncio.get_running_loop().create_task(
            self._run(agent, turn_timeout), name=f"agent-{agent.agent_id}"
        )
        log.info(
            "sub-agent spawned parent=%s id=%s name=%s tools=%s",
            self.session_id,
            agent.agent_id,
            name,
            agent.tools,
        )
        return agent

    async def wait(self, names: list[str] | None = None, timeout: float | None = None) -> dict[str, Any]:
        """Long poll: return as soon as every target is terminal, or on timeout (3.5)."""
        if timeout is None:
            seconds = self.wait_default
        else:
            try:
                seconds = float(timeout)
            except (TypeError, ValueError):
                seconds = self.wait_default
        seconds = max(0.1, min(seconds, self.wait_max))
        targets = self._targets(names)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        status = "finished"
        while True:
            change = self._change
            if all(agent.terminal for agent in targets):
                status = "finished"
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                status = "timeout"
                break
            try:
                await asyncio.wait_for(change.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                # Re-check once: the wake-up and the deadline can land in the same tick.
                status = "finished" if all(agent.terminal for agent in targets) else "timeout"
                break
        payload = self.snapshot()
        payload["status"] = status
        payload["waited"] = [agent.agent_id for agent in targets]
        return payload

    def message(self, name: str, message: str) -> SubAgent:
        """Steer one running child (contract 3.5 send_message)."""
        agent = self._resolve(name)
        if agent.terminal:
            raise AgentBusy(
                f"sub-agent '{agent.name}' is not running (state={agent.state});"
                " read its result with check_agents."
            )
        if agent.session is None:
            raise AgentBusy(f"sub-agent '{agent.name}' is still starting; try again in a moment.")
        agent.session.steer(message)
        log.info("sub-agent steer parent=%s id=%s chars=%d", self.session_id, agent.agent_id, len(message))
        return agent

    def fail_unfinished(self, reason: str) -> int:
        """Parent turn over: anything still running becomes failed with a stated reason."""
        victims = self.live()
        for agent in victims:
            self._fail(agent, reason)
            runner = agent.runner
            if runner is not None and not runner.done():
                runner.cancel()
        if victims:
            log.info(
                "parent turn ended, failed %d unfinished sub-agent(s) parent=%s",
                len(victims),
                self.session_id,
            )
        return len(victims)

    async def aclose(self) -> None:
        for agent in self.live():
            self._fail(agent, "backend shutting down")
            if agent.runner is not None and not agent.runner.done():
                agent.runner.cancel()
        runners = [agent.runner for agent in self._agents.values() if agent.runner is not None]
        if runners:
            await asyncio.gather(*runners, return_exceptions=True)
        for agent in self._agents.values():
            await self._close_child(agent)

    # -- internal ----------------------------------------------------------

    async def _run(self, agent: SubAgent, timeout: float) -> None:
        self._transition(agent, STATE_RUNNING)
        try:
            await asyncio.wait_for(self._turn(agent), timeout=timeout)
        except asyncio.TimeoutError:
            self._fail(agent, f"timeout after {timeout:.0f}s")
        except asyncio.CancelledError:
            self._fail(agent, "cancelled")
            log.info("sub-agent cancelled parent=%s id=%s", self.session_id, agent.agent_id)
        except Exception as exc:  # noqa: BLE001 - a child failure must never escape the task
            log.exception("sub-agent failed parent=%s id=%s", self.session_id, agent.agent_id)
            self._fail(agent, f"exception: {type(exc).__name__}: {exc}")
        finally:
            if not agent.tokens:  # timeout/cancel still reports real usage
                await self._capture_tokens(agent)
            await self._close_child(agent)

    async def _turn(self, agent: SubAgent) -> None:
        session = agent.session
        pieces: list[str] = []

        async def consume() -> None:
            async for event in session.events():
                kind = sdk_bridge.event_type(event)
                if kind == "message_update":
                    piece = sdk_bridge.text_delta(event)
                    if piece:
                        pieces.append(piece)
                elif kind == "message_end":
                    agent.turns += 1
                elif kind == "agent_settled":
                    return

        consumer = asyncio.create_task(consume(), name=f"consume-{agent.agent_id}")
        prompt_task = asyncio.create_task(session.prompt(agent.task), name=f"prompt-{agent.agent_id}")
        try:
            done, pending = await asyncio.wait({consumer, prompt_task}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                error = task.exception()
                if error is not None:
                    raise error
            if pending:
                await asyncio.wait(pending, timeout=SETTLE_GRACE)
        finally:
            for task in (consumer, prompt_task):
                task.cancel()
            await asyncio.gather(consumer, prompt_task, return_exceptions=True)
        result = _clip("".join(pieces), self.result_chars)
        if not result:
            self._fail(agent, "child returned no text")
            return
        await self._capture_tokens(agent)
        agent.result = result
        self._finish(agent)

    async def _tools(self, session: Any) -> list[str]:
        getter = getattr(session, "tools", None)
        if getter is None:
            return []
        try:
            raw = getter()
            if asyncio.iscoroutine(raw):
                raw = await raw
        except Exception:
            log.debug("child tools() unavailable", exc_info=True)
            return []
        if isinstance(raw, (list, tuple)):
            return [str(item) for item in raw]
        return []

    async def _capture_tokens(self, agent: SubAgent) -> None:
        session = agent.session
        if session is None:
            return
        try:
            stats = await session.stats()
        except Exception:
            log.debug("child stats failed id=%s", agent.agent_id, exc_info=True)
            return
        agent.tokens = _tokens(stats.get("tokens") if isinstance(stats, dict) else None)

    async def _close_child(self, agent: SubAgent) -> None:
        session, agent.session = agent.session, None
        if session is None:
            return
        try:
            await session.aclose()
        except Exception:
            log.debug("child session close failed id=%s", agent.agent_id, exc_info=True)

    def _finish(self, agent: SubAgent) -> None:
        if agent.terminal:
            return
        agent.duration_ms = int((time.monotonic() - agent.started_mono) * 1000)
        agent.turns = agent.turns or 1
        self._transition(agent, STATE_FINISHED)

    def _fail(self, agent: SubAgent, reason: str) -> None:
        if agent.terminal:
            return
        agent.duration_ms = int((time.monotonic() - agent.started_mono) * 1000)
        agent.error = (reason or "failed").strip() or "failed"
        agent.turns = agent.turns or 0
        self._transition(agent, STATE_FAILED)

    def _transition(self, agent: SubAgent, state: str) -> None:
        agent.state = state
        self._publish(agent)

    def _publish(self, agent: SubAgent) -> None:
        """Broadcast the full snapshot (contract 3.5: snapshots, never increments)."""
        self._notify_change()
        if self._on_change is None:
            return
        payload = agent.snapshot(running=self.running_count(), limit=self.limit)
        try:
            self._on_change(payload)
        except Exception:
            log.debug("sub-agent broadcast failed id=%s", agent.agent_id, exc_info=True)

    def _notify_change(self) -> None:
        """Wake every waiter: swap the Event so the next wait cannot miss this transition."""
        change, self._change = self._change, asyncio.Event()
        change.set()

    def _prune(self) -> None:
        while len(self._agents) > self.max_agents:
            victim = next((agent for agent in self._agents.values() if agent.terminal), None)
            if victim is None:
                break
            self._agents.pop(victim.agent_id, None)


class AgentsManager:
    """One roster per parent session id, plus the shared child-session factory."""

    def __init__(
        self,
        factory: SessionFactory,
        *,
        broadcast: Callable[[dict[str, Any]], Any] | None = None,
        limit: int = DEFAULT_LIMIT,
        timeout: float = DEFAULT_TIMEOUT,
        result_chars: int = DEFAULT_RESULT_CHARS,
        max_agents: int = DEFAULT_MAX_AGENTS,
        model: str | None = None,
        wait_default: float = DEFAULT_WAIT,
        wait_max: float = MAX_WAIT,
    ) -> None:
        self._factory = factory
        self._broadcast = broadcast
        self.limit = max(1, int(limit))
        self.timeout = max(1.0, float(timeout))
        self.result_chars = max(1, int(result_chars))
        self.max_agents = max(1, int(max_agents))
        self.model = model
        self.wait_default = max(0.1, float(wait_default))
        self.wait_max = max(self.wait_default, float(wait_max))
        self._rosters: dict[str, AgentRoster] = {}

    def peek(self, session_id: str) -> AgentRoster | None:
        return self._rosters.get(session_id)

    def roster(self, session_id: str) -> AgentRoster:
        roster = self._rosters.get(session_id)
        if roster is None:
            roster = AgentRoster(
                session_id,
                factory=self._factory,
                on_change=self._broadcast,
                limit=self.limit,
                timeout=self.timeout,
                result_chars=self.result_chars,
                max_agents=self.max_agents,
                model=self.model,
                wait_default=self.wait_default,
                wait_max=self.wait_max,
            )
            self._rosters[session_id] = roster
        return roster

    def session_ids(self) -> list[str]:
        return list(self._rosters)

    async def spawn(self, session_id: str, name: str, task: str, *, timeout: float | None = None) -> SubAgent:
        return await self.roster(session_id).spawn(name, task, timeout=timeout)

    def snapshot(self, session_id: str) -> dict[str, Any]:
        return self.roster(session_id).snapshot()

    def stats(self, session_id: str) -> dict[str, Any]:
        roster = self._rosters.get(session_id)
        if roster is None:
            return {
                "count": 0,
                "running": 0,
                "limit": self.limit,
                "tokens_included": True,
                "tokens": {key: 0 for key in TOKEN_KEYS},
            }
        return roster.stats()

    def detail(self, session_id: str, agent: SubAgent) -> dict[str, Any]:
        return self.roster(session_id).detail(agent)

    async def wait(
        self, session_id: str, names: list[str] | None = None, timeout: float | None = None
    ) -> dict[str, Any]:
        return await self.roster(session_id).wait(names, timeout)

    def message(self, session_id: str, name: str, message: str) -> SubAgent:
        return self.roster(session_id).message(name, message)

    def fail_unfinished(self, session_id: str, reason: str) -> int:
        roster = self._rosters.get(session_id)
        return roster.fail_unfinished(reason) if roster is not None else 0

    async def forget(self, session_id: str) -> bool:
        roster = self._rosters.pop(session_id, None)
        if roster is None:
            return False
        await roster.aclose()
        return True

    async def aclose(self) -> None:
        rosters = list(self._rosters.values())
        self._rosters.clear()
        for roster in rosters:
            await roster.aclose()
