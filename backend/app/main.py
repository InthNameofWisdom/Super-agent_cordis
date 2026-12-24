"""FastAPI surface: contract-frozen SSE endpoints over the super-agent-sdk."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sse_starlette.sse import EventSourceResponse

from . import agents as agents_mod
from . import cordis_bridge
from . import mcp_config
from . import modes
from . import sdk_bridge
from . import voice_approval
from .agents import AgentBusy, AgentLimitReached, AgentNotFound, AgentsManager
from .config import ROOT_DIR, Settings
from .mock_llm import MockLLMServer
from .questions import AlreadyAnswered, NoActiveTurn, QuestionNotFound, QuestionRegistry
from .session_store import (
    SessionStore,
    clean_title,
    coerce_mode,
    coerce_permission,
    coerce_workspace,
    delete_file,
    entry_mode,
    entry_permission,
    entry_workspace,
    find_transcript,
    make_title,
    normalize_workspace,
    prune_sessions as prune_expired,
    transcript_alive,
)
from .sessions import (
    AgentSession,
    SessionBusy,
    SessionModeConflict,
    SessionEntry,
    SessionPermissionConflict,
    SessionRegistry,
    SessionWorkspaceConflict,
)
from .tools.search import governance as search_governance
from .tools.search import providers as search_providers

log = logging.getLogger("app.main")


class StreamRequest(BaseModel):
    session_id: str | None = None
    prompt: str = Field(min_length=1)
    # Contract §3.9: omitted = "work"; an unknown value is answered 422 by the endpoint (the
    # legal set lives in app.modes, so this stays a plain str instead of a second copy).
    mode: str | None = None
    # Contract §3.9 v1.8.3: work permission, omitted = "read" (write is never the default).
    permission: str | None = None
    # docs/plan-ui.md §7.5.2: the session's working directory (absolute path); omitted = repo root.
    # Fixed for the session's lifetime like mode/permission (a different value on a live session
    # is a 409, not a move).
    workspace: str | None = None


class VoiceApprovalRequest(BaseModel):
    """Contract §3.9 body of POST /agent/{sid}/voice/approval (only after the user pressed 拨)."""

    to: str = Field(min_length=1)
    brief: dict[str, Any] = Field(default_factory=dict)


class SteerRequest(BaseModel):
    message: str = Field(min_length=1)


class CompactRequest(BaseModel):
    instructions: str | None = None


class AutoCompactionRequest(BaseModel):
    enabled: bool


class TitleRequest(BaseModel):
    """Contract §3.7 body of PATCH /sessions/{session_id}."""

    title: str = ""


class PruneRequest(BaseModel):
    """Contract §3.8 body of POST /sessions/prune; omitted means SESSION_RETENTION_DAYS."""

    older_than_days: float | None = None


class QuestionOption(BaseModel):
    label: str = Field(min_length=1)
    description: str | None = None


class GrantRequest(BaseModel):
    """The `grant` block of QuestionRequest: what a 允许 answer would unlock (kind + path)."""

    kind: str = Field(min_length=1)
    path: str = Field(min_length=1)


class QuestionRequest(BaseModel):
    """Contract §3.3 body of POST /internal/questions (MCP process only)."""

    question: str = Field(min_length=1)
    header: str | None = None
    options: list[QuestionOption] = Field(default_factory=list)
    multi_select: bool = False
    allow_custom: bool = True
    timeout_seconds: float | None = None
    # docs/plan-ui.md §7.5.3: "answering 允许 on THIS question also grants THIS access". Only the
    # fs/shell children send it, and only for a path outside the session workspace.
    grant: GrantRequest | None = None


class AgentActionRequest(BaseModel):
    """Contract 3.5 body of POST /internal/agents (MCP process only)."""

    action: str = Field(min_length=1)  # spawn | list | wait | message
    session_id: str | None = None
    name: str | None = None
    task: str | None = None
    names: list[str] | None = None
    message: str | None = None
    timeout_seconds: float | None = None


class CordisRequest(BaseModel):
    """Contract 3.6 body of POST /internal/cordis (MCP process only)."""

    tool: str = Field(min_length=1)
    arguments: dict[str, Any] | None = None


class SearchEventRequest(BaseModel):
    """Body of POST /internal/search-events (MCP search child only): one search heartbeat.

    extra="forbid" **is** the whitelist, and it is deliberately loud: a heartbeat that grows a
    `query` / `results` / `api_key` field is refused 422 instead of having the extra silently
    dropped. Silent dropping would make this channel a data-leak back door that nobody notices
    until a query string shows up in a log; refusing keeps every sender honest forever.
    """

    model_config = ConfigDict(extra="forbid")

    ok: bool
    provider: str = Field(min_length=1)
    code: str | None = None
    latency_ms: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def failure_must_carry_a_code(self) -> "SearchEventRequest":
        if not self.ok and not (self.code or "").strip():
            raise ValueError("code is required when ok is false")
        return self


class AnswerRequest(BaseModel):
    question_id: str = Field(min_length=1)
    labels: list[str] = Field(default_factory=list)
    custom: str | None = None

    def resolved(self) -> dict[str, Any]:
        if not [item for item in self.labels if item.strip()] and not (self.custom or "").strip():
            raise ValueError("labels and custom cannot both be empty")
        return {"labels": self.labels, "custom": self.custom}


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"})

# docs/plan-ui.md §7.5.3: the ONE grant kind we know -- "this session may touch this path outside
# its workspace". The label is the wire contract with the fs/shell children: only an answer whose
# labels contain it counts as 允许 (a custom answer or a timeout never grants anything).
GRANT_OUTSIDE_PATH = "outside_path"
GRANT_ALLOW_LABEL = "允许"


def workspace_from_request(raw: Any) -> str:
    """`POST /agent/stream` workspace -> canonical absolute directory (422 on anything unusable).

    Omitted/blank = the repo root (session_store.normalize_workspace). Anything else must be an
    **absolute path to an existing directory**: a relative one would be relative to the server
    process's own cwd (a value nobody asked for and nobody can predict), and a missing path would
    only surface later as a confusing tool error instead of one honest 422.
    """
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return normalize_workspace(None)
    candidate = Path(text)
    if not candidate.is_absolute():
        raise ValueError(f"workspace must be an absolute path, got {text!r}")
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise ValueError(f"workspace could not be resolved: {text!r} ({exc})") from None
    if not resolved.exists():
        raise ValueError(f"workspace does not exist: {resolved}")
    if not resolved.is_dir():
        raise ValueError(f"workspace is not a directory: {resolved}")
    return str(resolved)


def is_loopback(request: Request) -> bool:
    """The internal endpoint is local-only: anything off the loopback interface is refused."""
    client = request.client
    host = (getattr(client, "host", "") or "").strip().lower()
    if not host:
        return False
    return host in LOOPBACK_HOSTS or host.startswith("127.")


# -- contract §3.9.3 (v1.8.1): the voice child reports call events in -----------------
CALL_EVENT_FIELDS = (
    "session_id",
    "call_id",
    "event",
    "role",
    "text",
    "at_ms",
    "audio_path",
    "outcome",
    "duration_ms",
    "transcript_path",
)
"""The ONLY fields `POST /internal/call-events` accepts (contract §3.9.3, v1.8.1).

A whitelist rather than "drop what you do not recognise": audio bytes, a key or a whole transcript
smuggled in under an unknown field name must be refused **loudly** (422), because a silently dropped
extra field turns this channel into a data-leak back door that nobody notices until it shows up in a
log. Same rule as `POST /internal/search-events`, and the same hand-written 422 (never the framework
default, which echoes the offending **value** back in `detail.input`).
"""
CALL_EVENT_KINDS = frozenset({"call_start", "call_turn", "call_end"})
CALL_EVENT_ROLES = frozenset({"assistant", "merchant"})
#: The plugin mints `c-` + 8 hex (`calls.CALL_ID_RE`); 6..16 keeps one id width change from
#: silently 400-ing every audio request while still refusing anything that is not an id.
CALL_ID_PATTERN = re.compile(r"^c-[0-9a-f]{6,16}$")
#: Contract §3.9.4's filename shape: safe stem + the two served extensions, nothing else.
AUDIO_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+\.(mp3|wav)$")
AUDIO_MEDIA_TYPES = {".mp3": "audio/mpeg", ".wav": "audio/wav"}
#: docs/plan-subagents.md §0.22: ComfyUI 产物的 Content-Type（`GET /media/{sid}/{path}`）。
#: 未知扩展名一律 `application/octet-stream`（宁可让它下载，也不要谎报成 image/png 让浏览器瞎猜）。
MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}
#: 产物目录名：`<workspace>/comfy_out`（与 `mcp_config.COMFY_OUT_DIRNAME` 同一个常量，
#: 一个给 comfy 子进程写、一个给这里读 —— 两处必须逐字一致）。
COMFY_OUT_DIRNAME = mcp_config.COMFY_OUT_DIRNAME
#: Same variable the plugin reads (`calls.EVIDENCE_ENV`) so both processes agree on one directory.
VOICE_EVIDENCE_ENV = "VOICE_EVIDENCE_DIR"
#: What a traversal attempt may never contain: separators, the parent dir, escapes, NUL.
FORBIDDEN_PATH_PIECES = ("..", "/", "\\", "%", "\x00")


def voice_evidence_root() -> Path:
    """`.evidence/call` as both processes resolve it: `VOICE_EVIDENCE_DIR`, else <repo>/.evidence/call.

    Resolved per request (not cached at import) so a relocated evidence dir or a test override needs
    no restart. Resolved again on the target path `resolve()` so a symlink cannot walk it back out.
    """
    raw = (os.getenv(VOICE_EVIDENCE_ENV) or "").strip()
    base = Path(raw) if raw else Path(__file__).resolve().parents[2] / ".evidence" / "call"
    return base.resolve()


def _configure_logging() -> None:
    """Make app.* logs visible (uvicorn only configures its own loggers)."""
    logger = logging.getLogger("app")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger.addHandler(handler)
    logger.setLevel((os.getenv("APP_LOG_LEVEL") or "INFO").upper())


def _is_ask_call(data: dict[str, Any]) -> bool:
    """True for the MCP tool call that is supposed to become an /internal/questions request."""
    if data.get("name") != "mcp":
        return False
    args = data.get("args")
    if not isinstance(args, dict):
        return False
    if args.get("name") == "ask_user":
        return True
    try:
        return "ask_user" in json.dumps(args, ensure_ascii=False)
    except (TypeError, ValueError):
        return False


class Runtime:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.mock: MockLLMServer | None = None
        self.models_file: Any = None
        self.run_dir: Any = None
        # On-disk history (contract §3.7): the ledger the UI lists plus the lookup that turns a
        # remembered session_id back into "open:<file>" instead of an empty conversation.
        self.store = SessionStore(
            settings.session_dir,
            enabled=settings.session_persist,
            title_max=settings.session_title_max,
        )
        # Contract §3.8: retention rides the existing registry sweep, so there is one timer.
        self.retention_days = max(0.0, float(settings.session_retention_days))
        self.registry = SessionRegistry(
            self._create_session,
            ttl=settings.session_ttl,
            sweep_interval=settings.sweep_interval,
            stale_grace=settings.heartbeat + 30.0,
            on_close=self._on_session_closed,
            lookup_file=self._lookup_session_file,
            sweep_hook=self._auto_prune,
            prepare_mcp=self._prepare_mcp,
        )
        # Contract §3.9 approval tokens: sealed with VOICE_APPROVAL_SECRET, verified by the voice
        # plugin (a separate process), so nothing but the secret is shared.
        self.voice = voice_approval.VoiceApprover(
            settings.voice_approval_secret if settings.voice_enabled else None,
            allowed_numbers=settings.voice_allowed_numbers,
        )
        self.questions = QuestionRegistry(
            broadcast=self._broadcast_question,
            has_active_turn=self._has_active_turn,
            default_timeout=settings.question_timeout,
            max_timeout=settings.question_max_timeout,
        )
        # The Cordis plugin bridge (contract 3.6) lives for the app's lifetime and is only
        # started when CORDIS_ENABLED=1; None means "not enabled", not "broken".
        self.cordis: cordis_bridge.CordisBridge | None = None
        self.agents = AgentsManager(
            self._create_child_session,
            broadcast=self._broadcast_agent,
            limit=settings.subagent_limit,
            timeout=settings.subagent_timeout,
            result_chars=settings.subagent_result_chars,
            max_agents=settings.subagent_max_agents,
            model=settings.model,
            wait_default=settings.subagent_wait_default,
            wait_max=settings.subagent_wait_max,
        )
        # Last mcp tool starts (session id + args), used to attribute an /internal/agents call to
        # its parent when more than one session is streaming at the same time.
        self._mcp_calls: list[tuple[str, dict[str, Any]]] = []
        # docs/plan-ui.md §7.5.3: per-session "you may touch this path outside the workspace"
        # grants. **Memory only, one session, gone when the session closes** -- a permanent grant
        # would be a back door left propped open. `_question_grants` remembers which question
        # carried a grant so /answer can turn a 允许 into a record (the question table itself is
        # contract §3.3 and knows nothing about grants).
        self.grants: dict[str, list[str]] = {}
        self._question_grants: dict[str, str] = {}

    # -- outside-workspace grants (docs/plan-ui.md §7.5.3) ----------------
    def note_question_grant(self, question_id: str, path: str) -> None:
        """Remember that answering `question_id` with 允许 grants `path` to the answering session."""
        self._question_grants[question_id] = path
        while len(self._question_grants) > 256:  # bounded: unanswered questions must not pile up
            self._question_grants.pop(next(iter(self._question_grants)))

    def take_question_grant(self, question_id: str) -> str | None:
        """The path this question would grant (popped: one question grants at most once)."""
        return self._question_grants.pop(question_id, None)

    def record_grant(self, session_id: str, path: str) -> str:
        """Add one path to this session's grant list; returns the canonical string stored."""
        canonical = str(Path(path).resolve())
        paths = self.grants.setdefault(session_id, [])
        if canonical not in paths:
            paths.append(canonical)
        return canonical

    def grants_for(self, session_id: str | None) -> list[str]:
        if not session_id:
            return []
        return list(self.grants.get(session_id, ()))

    def active_session_id(self) -> str | None:
        """The session a session-less MCP child belongs to; None when that is not answerable.

        Same "the active turn" attribution `/internal/questions` uses (`registry.streams`), but
        stricter on purpose: grants are a **per-session** capability, so with two turns streaming
        there is no honest answer -- guessing (or taking the union) would hand session B what the
        human allowed for session A. None means "no grants", i.e. the child asks again.
        """
        streaming = self.registry.streams.session_ids()
        if len(streaming) == 1:
            return streaming[0]
        if len(streaming) > 1:
            log.warning("grants lookup ambiguous: %d sessions streaming %s", len(streaming), streaming)
        return None

    def _broadcast_question(self, event: sdk_bridge.SseEvent) -> int:
        """Fan one out-of-band frame (the `question` event) into every live event stream."""
        return self.registry.streams.broadcast(("sse", event))

    def _has_active_turn(self) -> bool:
        return len(self.registry.streams) > 0

    def _broadcast_agent(self, payload: dict[str, Any]) -> int:
        """Fan one sub-agent snapshot frame into every live event stream (same as `question`)."""
        return self.registry.streams.broadcast(("sse", sdk_bridge.agent_event(payload)))

    async def _on_session_closed(self, session_id: str) -> None:
        # Grants die with the session (docs/plan-ui.md §7.5.3): a reaped or closed session's
        # outside-workspace permissions must not be inherited by a later conversation.
        if self.grants.pop(session_id, None) is not None:
            log.info("grants dropped with the session id=%s", session_id)
        await self.agents.forget(session_id)

    def note_mcp_call(self, session_id: str, args: Any) -> None:
        """Remember the last mcp tool starts so /internal/agents can name its parent session."""
        entry = (session_id, args if isinstance(args, dict) else {})
        self._mcp_calls.append(entry)
        del self._mcp_calls[:-64]

    def resolve_parent(
        self, hint: str | None, *, name: str = "", task: str = ""
    ) -> str:
        """Which session owns this MCP call?

        The MCP server is a separate process and carries no session id, so the parent is
        resolved here: explicit hint -> the only streaming session -> the session whose mcp
        tool_start matches this name/task -> the newest streaming session (logged as a guess).
        """
        candidate = (hint or "").strip()
        if candidate and self.registry.peek(candidate) is not None:
            return candidate
        streaming = self.registry.streams.session_ids()
        if not streaming:
            raise NoActiveTurn("no active turn")
        if len(streaming) == 1:
            return streaming[0]
        for session_id, args in reversed(self._mcp_calls):
            if session_id not in streaming:
                continue
            nested = args.get("arguments")
            nested = nested if isinstance(nested, dict) else {}
            if name and (nested.get("name") == name or args.get("name") == name):
                if not task or nested.get("task") == task:
                    return session_id
        log.warning(
            "sub-agent parent guessed: %d sessions streaming %s", len(streaming), streaming
        )
        return streaming[-1]

    async def start(self) -> None:
        self._pin_working_directory()
        self._write_mcp_config()
        if self.settings.mode == "mock":
            self.mock = MockLLMServer(
                tool_name=self.settings.mock_tool_name,
                tool_path=self.settings.mock_tool_path,
                chunk_delay=self.settings.mock_chunk_delay,
            )
            self.mock.start()
            self.run_dir = self.settings.runtime_dir / f"mock-{int(time.time() * 1000)}"
            self.models_file = self.mock.write_models_json(
                self.run_dir,
                provider=self.settings.provider,
                model=self.settings.model,
            )
            log.info("mock provider at %s models_file=%s", self.mock.base_url, self.models_file)
        await self.registry.start()
        await self._start_cordis()

    async def _start_cordis(self) -> None:
        """CORDIS_ENABLED=0 -> nothing is spawned. A broken backend (e.g. pycordis on Windows)
        is logged and leaves /health at enabled=false instead of taking the server down."""
        if not self.settings.cordis_enabled:
            log.info("cordis bridge disabled (CORDIS_ENABLED=0): nothing started")
            return
        backend = self.settings.cordis_backend
        try:
            bridge = cordis_bridge.create_bridge(
                backend=backend, timeout=self.settings.cordis_timeout
            )
            await bridge.start()
        except Exception as exc:  # noqa: BLE001 - a missing runtime must never kill the API
            log.error("cordis bridge unavailable (CORDIS_BACKEND=%s): %s", backend, exc)
            return
        self.cordis = bridge
        log.info("cordis bridge enabled backend=%s allowlist=%s", bridge.backend_name, list(cordis_bridge.PLUGIN_ALLOWLIST))

    def cordis_state(self) -> dict[str, Any]:
        """Contract 3.6 /health section: enabled reflects a *running* bridge."""
        bridge = self.cordis
        if bridge is None:
            return {"enabled": False, "backend": None}
        return {"enabled": True, "backend": bridge.stats()["backend"]}

    async def _close_cordis(self) -> None:
        bridge, self.cordis = self.cordis, None
        if bridge is None:
            return
        try:
            await bridge.close()
        except Exception:  # noqa: BLE001 - shutdown must continue even if the sidecar misbehaves
            log.warning("cordis bridge close failed", exc_info=True)

    def _pin_working_directory(self) -> None:
        """MCP servers are spawned with the *process* cwd (measured, docs/sdk-notes §12), while
        the project .mcp.json points at the repo-root-relative `backend/mcp/ask_server.py`.
        Pinning the cwd to the repo root makes that path resolve however uvicorn was started.
        """
        try:
            if Path.cwd() != ROOT_DIR:
                os.chdir(ROOT_DIR)
                log.info("working directory pinned to %s", ROOT_DIR)
        except OSError:
            log.warning("could not pin the working directory to %s", ROOT_DIR, exc_info=True)

    def _write_mcp_config(
        self,
        spec: modes.ModeSpec | None = None,
        workspace: str | None = None,
        session_id: str | None = None,
    ) -> None:
        """The MCP servers must run under *this* interpreter (docs/sdk-notes §20): a bare
        `python` does not exist on most Ubuntu hosts, and the failure hides in SDK logs.

        `workspace` is this session's working directory; it becomes the fs/shell root inside the
        snapshot (docs/plan-ui.md §7.5.2). Omitted = the repo root (startup write).

        `session_id` (docs/plan-subagents.md §0.22) is only used for the comfy server's
        `COMFY_SESSION_ID`, which is what turns a generated file into a previewable
        `/media/<sid>/comfy_out/<file>` link.
        """
        active = spec or modes.spec_for()
        target = mcp_config.write_mcp_config(
            self.settings.mcp_config_path,
            mode=active.name,
            permission=active.permission,
            workspace=workspace,
            voice_override=self.settings.voice_mcp_script,
            session_id=session_id,
        )
        if target is None:
            log.warning(
                "could not write %s: the mcp tools (%s) will not start",
                mcp_config.MCP_FILENAME,
                ", ".join(active.mcp_servers) or "none",
            )

    def _prepare_mcp(self, spec: modes.ModeSpec, workspace: str) -> None:
        """Render this mode+workspace config right before Session.create snapshots it (contract §3.9).

        Called by the registry *inside* its create lock: two sessions created concurrently in
        different modes would otherwise race on one file and mount the wrong servers -- and the
        same race exists for two sessions with different working directories.

        **不含 session_id**（这一层拿不到它：`sessions.py` 先调 prepare_mcp 再调工厂）。真正落盘
        带 sid 的那一份由 `_create_session` 在同一个锁里重写（见那里的注释）。
        """
        self._write_mcp_config(spec, workspace)
        log.debug(
            "mcp config prepared mode=%s permission=%s workspace=%s servers=%s",
            spec.name,
            spec.permission,
            workspace,
            list(spec.mcp_servers),
        )

    @property
    def voice_enabled(self) -> bool:
        """Both switches must be on: VOICE_ENABLED and a signing secret."""
        return bool(self.settings.voice_enabled and self.settings.voice_approval_secret)

    def _system_prompt(self, spec: modes.ModeSpec) -> str | None:
        """The operator's one-liner plus this mode's suffix; either may be missing."""
        parts = [part.strip() for part in (self.settings.append_system_prompt, spec.prompt_suffix) if part and part.strip()]
        return "\n\n".join(parts) if parts else None

    async def aclose(self) -> None:
        try:
            await self.agents.aclose()
            await self.registry.stop()
            if self.mock is not None:
                self.mock.stop()
                self.mock = None
            if self.run_dir is not None:
                shutil.rmtree(self.run_dir, ignore_errors=True)
                self.run_dir = None
        finally:
            # Lifespan is the only owner of the bridge lifecycle (contract 3.6): the sidecar
            # also exits on stdin EOF, but that is only the second safety net.
            await self._close_cordis()

    # -- sessions on disk (contract §3.7) --------------------------------
    def _lookup_session_file(self, session_id: str) -> str | None:
        """The transcript this id is remembered by, or None (unknown id / file already gone)."""
        record = self.store.get(session_id)
        if record is None:
            return None
        path = record.get("session_file")
        if not path:
            return None
        if not Path(str(path)).is_file():
            log.warning("session %s has an index entry but no transcript at %s", session_id, path)
            return None
        return str(path)

    def _new_fake_path(self, session_id: str) -> str:
        stamp = time.strftime("%Y-%m-%d-%H-%M-%S")
        return str(Path(self.settings.session_dir) / "fake" / f"{stamp}_{session_id}.jsonl")

    def display_session_dir(self) -> str:
        """.sessions style path when it lives inside the repo, otherwise the absolute one."""
        directory = self.store.directory
        try:
            return str(directory.resolve().relative_to(ROOT_DIR))
        except (ValueError, OSError):
            return str(directory)

    async def remember(self, entry: SessionEntry, *, title: str | None = None) -> None:
        """Write/refresh this session's ledger row (title, transcript path, message count)."""
        if not self.store.enabled:
            return
        snapshot: dict[str, Any] = {}
        try:
            raw = await entry.session.state()
            snapshot = raw if isinstance(raw, dict) else {}
        except Exception:  # noqa: BLE001 - the ledger must never break a turn
            log.debug("state() unavailable for the ledger id=%s", entry.session_id, exc_info=True)
        session_file = snapshot.get("session_file")
        count = snapshot.get("message_count")
        self.store.record(
            entry.session_id,
            title=title,
            session_file=str(session_file) if session_file else None,
            message_count=count if isinstance(count, int) else None,
            mode=entry.mode,
            permission=entry.permission,
            workspace=entry.workspace,
        )
        if entry.title is None and title:
            entry.title = title

    def prune_sessions(self, older_than_days: float | None = None) -> dict[str, Any]:
        """Drop expired rows + orphan transcripts; whoever is streaming right now is spared."""
        days = self.retention_days if older_than_days is None else float(older_than_days)
        result = prune_expired(
            self.store,
            older_than_days=days,
            skip_ids=self.registry.streams.session_ids(),
        )
        if result["removed"] or result["removed_files"]:
            log.info(
                "session prune pass retention_days=%s rows=%d files=%d skipped_active=%s",
                days,
                len(result["removed"]),
                result["removed_files"],
                result["skipped_active"],
            )
        return result

    async def _auto_prune(self) -> None:
        """The sweep hook: SESSION_RETENTION_DAYS=0 keeps automatic pruning switched off."""
        if self.retention_days <= 0:
            return
        self.prune_sessions()

    async def read_messages_from_file(self, path: str) -> list[dict[str, Any]]:
        """Read an old transcript without materializing it in the registry (contract §3.7)."""
        session = await self._spawn_session(
            self.settings.tools,
            self.settings.append_system_prompt,
            resume_file=path,
            persist=False,
        )
        try:
            raw = await session.messages()
        finally:
            try:
                await session.aclose()
            except Exception:  # noqa: BLE001 - closing a read-only open is not an error
                log.debug("closing the read-only transcript session failed", exc_info=True)
        return sdk_bridge.normalize_messages(raw)

    async def _create_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        resume_file: str | None = None,
        mode: str | "modes.ModeSpec" | None = None,
        workspace: str | None = None,
    ) -> Any:
        """A top-level session: its tool set and prompt come from the mode, not from AGENT_TOOLS.

        `_write_mcp_config(..., session_id=…)` 在这里重写一次 `.mcp.json`：`sessions.py` 的
        create 锁里先调 `prepare_mcp(spec, ws)`（那时还没有 sid）再调本工厂，所以"带 sid 的
        那一份"只能在这里落盘 —— 仍在同一个 create 锁内（工厂就是在锁里被 await 的），
        所以 Session.create 读到的仍是这台会话自己的快照，不会与别人串（docs/plan-subagents.md §0.22）。
        """
        spec = modes.as_spec(mode)
        self._write_mcp_config(spec, normalize_workspace(workspace), session_id=session_id)
        return await self._spawn_session(
            spec.tools,
            self._system_prompt(spec),
            session_id=session_id,
            title=title,
            resume_file=resume_file,
            workspace=workspace,
        )

    async def _create_child_session(self) -> Any:
        """One sub-agent: the SDK's own read/ls/grep/find (no `mcp`) -> recursion is impossible.

        ⚠️ 已知限制（docs/plan-subagents.md §0.21.3）：子智能体**不走 fs MCP**，所以它们用的是
        SDK 内建的读工具，**不受 workspace 约束**。给子会话挂 `mcp` 会让 `agents` server 也可达，
        "递归在构造上不可能" 立刻失效——这条换来的代价就是读不受限。

        Deliberately **not** persisted: a child is a throwaway worker whose result is folded into
        the parent turn, no UI can list or resume it, and writing every child into SESSION_DIR
        would flood the session list with conversations no human ever started.
        """
        return await self._spawn_session(
            self.settings.subagent_tools, agents_mod.CHILD_SYSTEM_PROMPT, persist=False
        )

    async def _spawn_session(
        self,
        tools: tuple[str, ...],
        system_prompt: str | None,
        *,
        session_id: str | None = None,
        title: str | None = None,
        resume_file: str | None = None,
        persist: bool | None = None,
        workspace: str | None = None,
    ) -> Any:
        settings = self.settings
        keep = (
            (settings.session_persist and session_id is not None) if persist is None else persist
        )
        if settings.mode == "fake":
            from .fake_session import FakeSession

            if resume_file:
                return FakeSession.open(resume_file, step_delay=settings.fake_step_delay)
            path = self._new_fake_path(session_id) if (keep and session_id) else None
            return FakeSession(step_delay=settings.fake_step_delay, session_file=path)
        import super_sdk

        # SDK 是在 `Session.create(cwd=…)` 时读 `<cwd>/.mcp.json` 快照（docs/sdk-notes §24）。
        # 曾经把 cwd 设成会话的 workspace → 那个目录里没有 `.mcp.json` → **mcp 工具整个掉线**
        # （实测 `session.tools() == []`，而读工具已全部走 fs，于是会话连一个工具都没有）。
        # 所以：SDK 的 cwd 固定为 `.mcp.json` 所在目录；"工作目录"的语义由 fs/shell 的
        # `FS_WRITE_ROOT` / `SHELL_ROOT`（按 workspace 渲染进 .mcp.json 的 env）承担。
        config_dir = (
            str(settings.mcp_config_path.parent) if settings.mcp_config_path else str(settings.cwd)
        )
        kwargs: dict[str, Any] = {
            "cwd": config_dir,
            "tools": list(tools),
            "no_context_files": True,
            "event_capacity": settings.event_capacity,
        }
        if resume_file:
            # Reopening restores history *and* context (measured, docs/sdk-notes §16).
            kwargs["session"] = f"open:{resume_file}"
        elif keep:
            kwargs["session"] = "create"
            kwargs["session_dir"] = str(settings.session_dir)
            if title:
                kwargs["session_name"] = title
        if system_prompt:
            kwargs["append_system_prompt"] = system_prompt
        if settings.mode == "mock":
            kwargs.update(
                models_file=str(self.models_file),
                provider=settings.provider,
                model=settings.model,
                api_key="mock-key",
            )
        else:
            kwargs.update(provider=settings.provider, model=settings.model, api_key=settings.api_key)
            if settings.models_file:
                kwargs["models_file"] = settings.models_file
        return AgentSession(await super_sdk.Session.create(**kwargs))

    async def event_stream(
        self,
        entry: SessionEntry,
        prompt: str,
        created: bool,
        request: Request,
    ) -> AsyncIterator[dict[str, str]]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.turn_timeout
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        # Registering this queue is what makes the session "streaming" for the question
        # endpoint: injected frames land here next to the SDK events.
        self.registry.streams.register(entry.session_id, queue)
        settled = False
        # An ask tool call that never reaches /internal/questions would park the turn forever:
        # armed on tool_start(name="mcp", args.name="ask_user"), cleared by the question frame.
        ask_guard = self.settings.ask_guard
        ask_deadline: float | None = None
        ask_tool_id = ""

        async def pump() -> None:
            try:
                async for event in entry.session.events():
                    log.debug("sdk event session=%s type=%s", entry.session_id, sdk_bridge.event_type(event))
                    await queue.put(("event", event))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - surface as sdk_error
                await queue.put(("error", exc))
            finally:
                await queue.put(("end", None))

        async def run_turn() -> None:
            try:
                await entry.session.prompt(prompt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - surface as sdk_error
                await queue.put(("error", exc))

        pump_task = asyncio.create_task(pump(), name=f"pump-{entry.session_id}")
        turn_task = asyncio.create_task(run_turn(), name=f"turn-{entry.session_id}")
        try:
            log.debug("stream begin session=%s queue=%#x", entry.session_id, id(queue))
            yield sdk_bridge.session_event(entry.session_id, created).payload()
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    await self._abort(entry)
                    yield sdk_bridge.done_event(entry.session_id, "timeout").payload()
                    settled = True
                    break
                wait_for = min(self.settings.heartbeat, remaining)
                if ask_deadline is not None:
                    wait_for = min(wait_for, max(0.0, ask_deadline - loop.time()))
                log.debug(
                    "stream wait session=%s timeout=%.2f ask_deadline=%s",
                    entry.session_id,
                    wait_for,
                    ask_deadline,
                )
                try:
                    kind, value = await asyncio.wait_for(queue.get(), timeout=wait_for)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        await self._abort(entry)
                        return
                    if ask_deadline is not None and loop.time() >= ask_deadline:
                        log.warning(
                            "ask guard fired session=%s tool=%s after %.0fs without /internal/questions",
                            entry.session_id,
                            ask_tool_id,
                            ask_guard,
                        )
                        await self._abort(entry)
                        yield sdk_bridge.error_event(
                            "ask_unavailable",
                            f"ask_user 工具调用 {ask_tool_id} 在 {ask_guard:.0f}s 内没有把提问送到后端"
                            "（未收到 POST /internal/questions），MCP 服务可能未启动或未连上，回合已中断",
                        ).payload()
                        settled = True
                        break
                    yield sdk_bridge.heartbeat_event().payload()
                    continue
                if kind == "error":
                    yield sdk_bridge.error_event("sdk_error", str(value) or "sdk error").payload()
                    settled = True
                    break
                if kind == "end":
                    reason = "aborted" if entry.abort_requested else "settled"
                    yield sdk_bridge.done_event(entry.session_id, reason).payload()
                    settled = True
                    break
                if kind == "sse":
                    if value.event == "question":
                        ask_deadline = None
                    yield value.payload()
                    continue
                self.registry.touch(entry)
                for sse in sdk_bridge.map_event(value, session_id=entry.session_id):
                    if sse.event == "done" and entry.abort_requested:
                        sse = sdk_bridge.done_event(entry.session_id, "aborted")
                    log.debug("frame session=%s event=%s", entry.session_id, sse.event)
                    if sse.event == "tool_start" and sse.data.get("name") == "mcp":
                        self.note_mcp_call(entry.session_id, sse.data.get("args"))
                    if sse.event == "tool_start" and _is_ask_call(sse.data):
                        ask_tool_id = str(sse.data.get("id") or "")
                        if ask_guard > 0 and ask_deadline is None:
                            ask_deadline = loop.time() + ask_guard
                            log.info(
                                "session %s started an ask_user tool call id=%s guard=%.0fs",
                                entry.session_id,
                                ask_tool_id,
                                ask_guard,
                            )
                    elif sse.event == "tool_end" and ask_deadline is not None:
                        if not ask_tool_id or sse.data.get("id") == ask_tool_id:
                            ask_deadline = None
                    yield sse.payload()
                    if sse.event in sdk_bridge.TERMINAL:
                        settled = True
                if settled:
                    break
        except asyncio.CancelledError:
            await self._abort(entry)
            raise
        finally:
            self.registry.streams.unregister(entry.session_id, queue)
            pump_task.cancel()
            turn_task.cancel()
            # A child cannot outlive the turn that spawned it: still-running ones are failed
            # with a stated reason instead of being left in state=running forever.
            self.agents.fail_unfinished(entry.session_id, "parent turn ended")
            self.registry.end_turn(entry)
            # One row per turn: updated_at/message_count stay truthful across restarts.
            await self.remember(entry)
            if not settled:
                await self._abort(entry)

    async def _abort(self, entry: SessionEntry) -> None:
        entry.abort_requested = True
        try:
            await entry.session.abort()
        except Exception:
            log.debug("abort failed id=%s", entry.session_id, exc_info=True)


def create_app(settings: Settings | None = None) -> FastAPI:
    _configure_logging()
    resolved = settings or Settings.from_env()
    runtime = Runtime(resolved)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await runtime.start()
        try:
            yield
        finally:
            await runtime.aclose()

    app = FastAPI(title="super-agent backend", version="0.0.39", lifespan=lifespan)
    app.state.runtime = runtime
    app.state.settings = resolved
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(resolved.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        try:
            version = __import__("super_sdk").__version__
        except Exception:
            version = "unknown"
        return {
            "ok": True,
            "sdk_version": version,
            # 运行模式：`/health.provider` 只反映模型供应商（会被 .env 的 AGENT_PROVIDER 覆盖），
            # 单看它无法区分 fake/real —— 实测因此被误判过一次（把 fake 实例当成 real 实例）。
            "mode": resolved.mode,
            "provider": resolved.provider,
            "cordis": runtime.cordis_state(),
            # 检索治理状态：只有 provider 名/是否配好/降级链/最近结果时间，零密钥材料。
            # 两份来源合并：health_state() = "配置成什么样"，stats() = "最近跑成什么样"（由 MCP
            # 子进程的心跳 POST /internal/search-events 喂进来）。没有心跳时 last_ok_at 就是 null。
            "search": {**search_providers.health_state(), **search_governance.stats()},
        }

    def catalog_models() -> list[dict[str, Any]]:
        """Model card straight from the catalog the SDK is pointed at (real params, no guessing)."""
        path = resolved.models_file
        if not path:
            return []
        try:
            catalog = json.loads(Path(path).read_text(encoding="utf-8"))
            provider = (catalog.get("providers") or {}).get(resolved.provider) or {}
            return [
                {
                    "id": model.get("id"),
                    "name": model.get("name") or model.get("id"),
                    "provider": resolved.provider,
                    "baseUrl": provider.get("baseUrl"),
                    "contextWindow": model.get("contextWindow"),
                    "maxTokens": model.get("maxTokens"),
                }
                for model in (provider.get("models") or [])
            ]
        except Exception:
            log.debug("catalog read failed for %s", path, exc_info=True)
            return []

    def configured_provider_only(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The SDK lists every catalog provider; the panel only offers the one this process runs."""
        matched = [item for item in items if item.get("provider") in (None, resolved.provider)]
        return matched or items

    @app.get("/models")
    async def models(request: Request) -> list[dict[str, Any]]:
        try:
            for entry in runtime.registry.entries():
                return configured_provider_only(await entry.session.available_models())
            if resolved.mode == "fake":
                return [{"id": resolved.model, "name": "Fake Model", "provider": "fake"}]
            return catalog_models() or [
                {"id": resolved.model, "name": resolved.model, "provider": resolved.provider}
            ]
        except Exception:
            log.debug("models endpoint degraded to empty list", exc_info=True)
            return []

    @app.post("/agent/stream")
    async def agent_stream(payload: StreamRequest, request: Request) -> Any:
        session_id = (payload.session_id or "").strip() or None
        try:
            requested_mode = modes.normalize(payload.mode)
            requested_permission = modes.normalize_permission(payload.permission)
            # Resolving the spec up front is what turns "chat + write" into a 422 instead of a
            # session: the combination is refused by the gate table, not by a polite prompt.
            modes.spec_for(requested_mode, requested_permission)
        except (modes.UnknownMode, modes.UnknownPermission, modes.ModePermissionConflict) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        try:
            # docs/plan-ui.md §7.5.2: an unusable working directory is refused before anything is
            # created (422), never silently replaced by the repo root.
            requested_workspace = workspace_from_request(payload.workspace)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        title = make_title(payload.prompt, resolved.session_title_max)
        try:
            entry, created = await runtime.registry.get_or_create(
                session_id,
                title=title,
                mode=requested_mode,
                permission=requested_permission,
                workspace=requested_workspace,
            )
        except SessionModeConflict as exc:
            # Contract §3.9: a mode is fixed for the session's lifetime; switching needs a new one.
            log.info("mode switch refused id=%s from=%s to=%s", exc.session_id, exc.current, exc.wanted)
            return JSONResponse(
                status_code=409,
                content={"detail": "mode is fixed for this session; start a new session to switch"},
            )
        except SessionPermissionConflict as exc:
            # Contract §3.9 v1.8.3: same rule for the work permission -- no mid-session upgrade.
            log.info(
                "permission switch refused id=%s from=%s to=%s",
                exc.session_id,
                exc.current,
                exc.wanted,
            )
            return JSONResponse(
                status_code=409,
                content={
                    "detail": "permission is fixed for this session; start a new session to switch"
                },
            )
        except SessionWorkspaceConflict as exc:
            # docs/plan-ui.md §7.5.2: same rule for the working directory -- the fs/shell roots of
            # this session were pinned into the `.mcp.json` snapshot at create time.
            log.info(
                "workspace switch refused id=%s from=%s to=%s",
                exc.session_id,
                exc.current,
                exc.wanted,
            )
            return JSONResponse(
                status_code=409,
                content={
                    "detail": "workspace is fixed for this session; start a new session to switch"
                },
            )
        except Exception as exc:  # noqa: BLE001 - session bootstrap failure
            log.exception("session bootstrap failed")
            return JSONResponse(status_code=503, content={"detail": f"session_init_failed: {exc}"})
        # The ledger row is written before the turn so the session is listable even mid-turn.
        await runtime.remember(entry, title=title)
        try:
            await runtime.registry.begin_turn(entry)
        except SessionBusy:
            return JSONResponse(status_code=409, content={"detail": "session busy"})
        except Exception as exc:  # noqa: BLE001 - defensive
            log.exception("begin_turn failed")
            return JSONResponse(status_code=500, content={"detail": f"internal: {exc}"})
        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        # "created" means "this is a brand-new conversation"; a reopened transcript is not one,
        # and the event shape itself stays exactly as before (resumed_from_file lives in /state).
        return EventSourceResponse(
            runtime.event_stream(entry, payload.prompt, created and not entry.resumed_from_file, request),
            ping=resolved.heartbeat,
            sep="\n",
            headers=headers,
        )

    @app.post("/agent/{session_id}/abort")
    async def abort(session_id: str) -> dict[str, Any]:
        entry = runtime.registry.peek(session_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="session not found")
        entry.abort_requested = True
        await runtime._abort(entry)
        return {"ok": True, "session_id": session_id}

    @app.post("/agent/{session_id}/answer")
    async def answer_question(session_id: str, payload: AnswerRequest) -> dict[str, Any]:
        """Contract §3.3: resolve an AI question globally by question_id (not per session)."""
        try:
            resolved = payload.resolved()
            answer = runtime.questions.answer(
                payload.question_id, resolved["labels"], resolved["custom"]
            )
        except QuestionNotFound:
            raise HTTPException(status_code=404, detail="question not found") from None
        except AlreadyAnswered:
            raise HTTPException(status_code=409, detail="already answered") from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        # docs/plan-ui.md §7.5.3: an 允许 answer to a question that carried a `grant` becomes a
        # record in THIS session's grant list -- one session, memory only, gone when it closes.
        # 读与写都受同一把尺子（§0.21）：fs 服务器在 work/outbound 三档都挂，read 档只是没有写工具；
        # shell 仍然只在 full 档挂。所以 read 档的 grants 只解锁读。
        granted = runtime.take_question_grant(payload.question_id)
        if granted and any(str(label).strip() == GRANT_ALLOW_LABEL for label in answer["labels"]):
            recorded = runtime.record_grant(session_id, granted)
            log.info(
                "outside-workspace grant recorded session=%s path=%s question=%s",
                session_id,
                recorded,
                payload.question_id,
            )
        log.info(
            "answer id=%s session=%s labels=%s custom=%s",
            payload.question_id,
            session_id,
            answer["labels"],
            answer["custom"],
        )
        return {"ok": True, "question_id": payload.question_id, "answer": answer}

    @app.post("/internal/questions")
    async def internal_questions(payload: QuestionRequest, request: Request) -> dict[str, Any]:
        """MCP-only long poll: register a question, broadcast it, wait for the human answer."""
        client_host = getattr(request.client, "host", "") or "?"
        if not is_loopback(request):
            log.warning("ask rejected: non-loopback client=%s", client_host)
            raise HTTPException(status_code=403, detail="loopback only")
        try:
            pending = runtime.questions.create(
                question=payload.question,
                header=payload.header,
                options=[option.model_dump() for option in payload.options],
                multi_select=payload.multi_select,
                allow_custom=payload.allow_custom,
                timeout_seconds=payload.timeout_seconds,
            )
        except NoActiveTurn:
            log.warning("ask rejected: no active turn client=%s", client_host)
            raise HTTPException(status_code=409, detail="no active turn") from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        if payload.grant is not None:
            # docs/plan-ui.md §7.5.3: the question is the consent form for one outside-workspace
            # path. Only an 允许 answer turns it into a grant (see /agent/{sid}/answer).
            if payload.grant.kind == GRANT_OUTSIDE_PATH:
                runtime.note_question_grant(pending.question_id, payload.grant.path)
            else:
                log.warning(
                    "ask carries an unknown grant kind=%r question=%s: ignored",
                    payload.grant.kind,
                    pending.question_id,
                )
        log.info(
            "ask registered id=%s client=%s timeout=%.0fs streams=%s question=%r",
            pending.question_id,
            client_host,
            pending.timeout,
            runtime.registry.streams.session_ids(),
            payload.question[:80],
        )
        started = time.monotonic()
        result = await runtime.questions.wait(pending)
        log.info(
            "ask %s -> %s in %.1fs", pending.question_id, result["status"], time.monotonic() - started
        )
        return {
            "question_id": pending.question_id,
            "status": result["status"],
            "answer": result["answer"],
        }

    @app.get("/internal/grants")
    async def internal_grants(request: Request) -> dict[str, Any]:
        """MCP-only (loopback): the outside-workspace paths THIS session may already touch.

        Same "the active turn" attribution as POST /internal/questions -- the child has no session
        id. Three answers, each deliberate:
          * no active turn -> 409 `no active turn` (same as /internal/questions: loud, not empty);
          * exactly one session streaming -> that session's grants;
          * two or more streaming -> **empty list** (+ a warning). Grants are per-session; guessing
            or taking the union would hand session B what the human allowed for session A, and the
            safe outcome of "I cannot tell who is asking" is that the child asks again.
        """
        client_host = getattr(request.client, "host", "") or "?"
        if not is_loopback(request):
            log.warning("grants rejected: non-loopback client=%s", client_host)
            raise HTTPException(status_code=403, detail="loopback only")
        if not runtime.registry.streams.session_ids():
            raise HTTPException(status_code=409, detail="no active turn")
        session_id = runtime.active_session_id()
        return {"grants": runtime.grants_for(session_id), "session_id": session_id}

    @app.post("/internal/cordis")
    async def internal_cordis(payload: CordisRequest, request: Request) -> Any:
        """MCP-only (loopback): one whitelisted plugin call through the bridge (contract 3.6)."""
        client_host = getattr(request.client, "host", "") or "?"
        if not is_loopback(request):
            log.warning("cordis rejected: non-loopback client=%s", client_host)
            raise HTTPException(status_code=403, detail="loopback only")
        bridge = runtime.cordis
        if bridge is None:
            log.info("cordis call refused: bridge disabled tool=%s", payload.tool)
            raise HTTPException(status_code=409, detail="cordis disabled (CORDIS_ENABLED=0)")
        started = time.monotonic()
        try:
            result = await bridge.call(payload.tool, payload.arguments)
        except Exception as exc:  # noqa: BLE001 - plugin/transport failure is a tool error
            log.warning(
                "cordis call failed tool=%s client=%s err=%s", payload.tool, client_host, exc
            )
            return {"ok": False, "error": str(exc) or exc.__class__.__name__}
        log.info(
            "cordis call tool=%s client=%s in %.1fms calls=%s",
            payload.tool,
            client_host,
            (time.monotonic() - started) * 1000.0,
            bridge.stats()["calls"],
        )
        return {"ok": True, "result": result}

    @app.post("/internal/search-events")
    async def internal_search_events(request: Request) -> dict[str, Any]:
        """MCP-only (loopback): one search heartbeat, so /health can report a real last_ok_at.

        检索实际发生在 MCP 子进程（backend/mcp/search_server.py）里，后端进程一个字节都没发过，
        所以它的内存快照永远是 null —— 那是诚实的 null，但没用。这条通道让子进程把**结果元数据**
        报回来：ok / provider / code / latency_ms，仅此四项（白名单见 SearchEventRequest）。
        query、返回的来源、密钥一概不进这个通道。

        为什么手写校验而不是把 SearchEventRequest 放进签名：FastAPI 的自动 422 会把整个出错字段的
        **值**塞进 detail.input 回显（实测："api_key":"<真值>" 原样出现在响应体里），这个端点恰好
        是"绝不许回显载荷"的那一条，所以自己解析 + 自己拼 422（只报字段名和错因）。顺带修好顺序：
        loopback 在**读 body 之前**判定，非本机连一个字节的校验结果都拿不到。
        """
        client_host = getattr(request.client, "host", "") or "?"
        if not is_loopback(request):
            log.warning("search-event rejected: non-loopback client=%s", client_host)
            raise HTTPException(status_code=403, detail="loopback only")
        try:
            raw = await request.json()
        except Exception:
            raw = None
        if not isinstance(raw, dict):
            raise HTTPException(status_code=422, detail="body must be a JSON object")
        unknown = sorted(set(raw) - set(SearchEventRequest.model_fields))
        if unknown:
            log.warning("search-event rejected: non-whitelisted fields=%s client=%s", unknown, client_host)
            raise HTTPException(
                status_code=422,
                detail=[
                    {"type": "extra_forbidden", "field": name, "error": "not allowed on a heartbeat"}
                    for name in unknown
                ],
            )
        try:
            payload = SearchEventRequest.model_validate(raw)
        except ValidationError as exc:
            # 只搬 loc/type/msg，绝不搬 e["input"]（那正是要防的值回显）。
            raise HTTPException(
                status_code=422,
                detail=[
                    {
                        "type": str(item.get("type", "")),
                        "field": ".".join(str(part) for part in item.get("loc", ())),
                        "error": str(item.get("msg", "")),
                    }
                    for item in exc.errors()
                ],
            ) from None
        state = search_governance.record_event(
            payload.ok,
            payload.provider,
            code=payload.code,
            latency_ms=payload.latency_ms,
        )
        log.info(
            "search-event ok=%s provider=%s code=%s latency_ms=%s client=%s ok_total=%s failed_total=%s",
            payload.ok,
            payload.provider,
            payload.code,
            payload.latency_ms,
            client_host,
            state["calls_ok"],
            state["calls_failed"],
        )
        return {
            "recorded": True,
            "last_ok_at": state["last_ok_at"],
            "last_error": state["last_error"],
        }

    @app.post("/internal/call-events")
    async def internal_call_events(request: Request) -> dict[str, Any]:
        """Voice plugin only (loopback): route ONE call event into the session that dialed.

        Contract §3.9.3 (v1.8.1). Three things this endpoint refuses to do:

        1. **broadcast** — the frame goes to `session_id`'s queues only. A call shows up in the
           conversation that approved the dial, never in someone else's;
        2. **carry a payload** — the field list is a whitelist; anything else is 422 naming the field
           and nothing else (no value echo, the same hand-written refusal as /internal/search-events);
        3. **invent a session** — an unknown `session_id` is 404, not "delivered to nobody quietly".
        """
        client_host = getattr(request.client, "host", "") or "?"
        # Loopback is settled BEFORE the body is read: an off-box caller does not even learn whether
        # its JSON was well formed.
        if not is_loopback(request):
            log.warning("call-event rejected: non-loopback client=%s", client_host)
            raise HTTPException(status_code=403, detail="loopback only")
        try:
            raw = await request.json()
        except Exception:
            raw = None
        if not isinstance(raw, dict):
            raise HTTPException(
                status_code=422,
                detail=[{"type": "type_error", "field": "body", "error": "body must be a JSON object"}],
            )
        unknown = sorted(set(raw) - set(CALL_EVENT_FIELDS))
        if unknown:
            log.warning(
                "call-event rejected: non-whitelisted fields=%s client=%s", unknown, client_host
            )
            raise HTTPException(
                status_code=422,
                detail=[
                    {"type": "extra_forbidden", "field": name, "error": "not allowed on a call event"}
                    for name in unknown
                ],
            )

        problems: list[dict[str, str]] = []
        event = raw.get("event")
        if not isinstance(event, str) or event not in CALL_EVENT_KINDS:
            problems.append(
                {
                    "type": "value_error",
                    "field": "event",
                    "error": "must be one of call_start, call_turn, call_end",
                }
            )
        session_id = raw.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            problems.append(
                {"type": "value_error", "field": "session_id", "error": "a call event must name its session"}
            )
        call_id = raw.get("call_id")
        if not isinstance(call_id, str) or not CALL_ID_PATTERN.match(call_id):
            problems.append(
                {"type": "value_error", "field": "call_id", "error": "must be a call id such as c-1a2b3c4d"}
            )
        role = raw.get("role")
        if role is not None and (not isinstance(role, str) or role not in CALL_EVENT_ROLES):
            problems.append(
                {
                    "type": "value_error",
                    "field": "role",
                    "error": "must be one of assistant, merchant",
                }
            )
        for name in ("at_ms", "duration_ms"):
            if name in raw:
                value = raw[name]
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    problems.append(
                        {"type": "value_error", "field": name, "error": "must be a non-negative integer"}
                    )
        for name in ("text", "audio_path", "outcome", "transcript_path"):
            if name in raw and not isinstance(raw[name], str):
                problems.append({"type": "value_error", "field": name, "error": "must be a string"})
        if problems:
            # Only type/field/error travel back -- never the offending value.
            raise HTTPException(status_code=422, detail=problems)

        target = str(session_id).strip()
        if runtime.registry.peek(target) is None:
            log.warning("call-event rejected: unknown session=%s call=%s", target, call_id)
            raise HTTPException(status_code=404, detail="session not found")

        data = {
            name: raw[name]
            for name in CALL_EVENT_FIELDS
            if name not in ("session_id", "event") and name in raw
        }
        frame = sdk_bridge.SseEvent(str(event), data)
        subscribers = runtime.registry.streams.publish(target, ("sse", frame))
        log.info(
            "call-event session=%s call=%s event=%s subscribers=%s client=%s",
            target,
            call_id,
            event,
            subscribers,
            client_host,
        )
        # delivered = "accepted and routed into that session's stream". subscribers = how many live
        # streams took it right now (0 is honest: the user simply was not watching at this instant).
        return {"delivered": True, "subscribers": subscribers}

    @app.get("/internal/cordis/stats")
    async def cordis_stats(request: Request) -> dict[str, Any]:
        """Loopback only: the counters the acceptance script reads (calls must not move for a
        child session, and must move for the main one)."""
        if not is_loopback(request):
            raise HTTPException(status_code=403, detail="loopback only")
        bridge = runtime.cordis
        if bridge is None:
            return {
                "enabled": False,
                "backend": None,
                "calls": 0,
                "failures": 0,
                "allowlist": list(cordis_bridge.PLUGIN_ALLOWLIST),
            }
        return {"enabled": True, **bridge.stats(), "allowlist": list(cordis_bridge.PLUGIN_ALLOWLIST)}

    @app.post("/internal/agents")
    async def internal_agents(payload: AgentActionRequest, request: Request) -> dict[str, Any]:
        """MCP-only (loopback): spawn / list / wait / message over this session's sub-agents."""
        client_host = getattr(request.client, "host", "") or "?"
        if not is_loopback(request):
            log.warning("agents rejected: non-loopback client=%s", client_host)
            raise HTTPException(status_code=403, detail="loopback only")
        action = (payload.action or "").strip().lower()
        if action not in ("spawn", "list", "wait", "message"):
            raise HTTPException(status_code=422, detail=f"unknown action: {payload.action}")
        name = (payload.name or "").strip()
        task = (payload.task or "").strip()
        try:
            parent = runtime.resolve_parent(payload.session_id, name=name, task=task)
        except NoActiveTurn:
            log.warning("agents rejected: no active turn client=%s action=%s", client_host, action)
            raise HTTPException(status_code=409, detail="no active turn") from None

        if action == "spawn":
            if not name:
                raise HTTPException(status_code=422, detail="name is required")
            if not task:
                raise HTTPException(status_code=422, detail="task is required")
            try:
                agent = await runtime.agents.spawn(
                    parent, name[:64], task, timeout=payload.timeout_seconds
                )
            except AgentLimitReached as exc:
                log.info("sub-agent refused (limit) parent=%s name=%s", parent, name)
                raise HTTPException(status_code=429, detail=str(exc)) from None
            except AgentBusy as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            log.info(
                "sub-agent spawn parent=%s id=%s name=%s state=%s",
                parent,
                agent.agent_id,
                agent.name,
                agent.state,
            )
            return {"ok": True, "session_id": parent, "agent": runtime.agents.detail(parent, agent)}

        if action == "list":
            try:
                return runtime.agents.roster(parent).filtered(payload.names)
            except AgentNotFound as exc:
                raise HTTPException(status_code=404, detail=f"unknown sub-agent: {exc}") from None

        if action == "message":
            body = (payload.message or "").strip()
            if not name:
                raise HTTPException(status_code=422, detail="name is required")
            if not body:
                raise HTTPException(status_code=422, detail="message is required")
            try:
                agent = runtime.agents.message(parent, name, body)
            except AgentNotFound:
                raise HTTPException(status_code=404, detail=f"unknown sub-agent: {name}") from None
            except AgentBusy as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            log.info("sub-agent message parent=%s id=%s", parent, agent.agent_id)
            return {"ok": True, "session_id": parent, "agent": runtime.agents.detail(parent, agent)}

        started = time.monotonic()
        try:
            result = await runtime.agents.wait(parent, payload.names, payload.timeout_seconds)
        except AgentNotFound as exc:
            raise HTTPException(status_code=404, detail=f"unknown sub-agent: {exc}") from None
        log.info(
            "sub-agent wait parent=%s -> %s in %.1fs running=%s",
            parent,
            result.get("status"),
            time.monotonic() - started,
            result.get("running"),
        )
        return result

    @app.get("/agent/{session_id}/agents")
    async def agents_snapshot(session_id: str) -> dict[str, Any]:
        """Contract 3.5 read-only snapshot: the panel rebuilds from this alone."""
        if runtime.registry.peek(session_id) is None:
            raise HTTPException(status_code=404, detail="session not found")
        return runtime.agents.snapshot(session_id)

    @app.post("/agent/{session_id}/steer")
    async def steer(session_id: str, payload: SteerRequest) -> dict[str, Any]:
        entry = runtime.registry.peek(session_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="session not found")
        if not entry.lock.locked():
            raise HTTPException(status_code=409, detail="session idle")
        try:
            entry.session.steer(payload.message)
        except Exception as exc:  # noqa: BLE001 - surface to the caller
            log.exception("steer failed id=%s", session_id)
            raise HTTPException(status_code=500, detail=f"steer_failed: {exc}") from exc
        return {"ok": True, "session_id": session_id, "message": payload.message}

    @app.get("/agent/{session_id}/state")
    async def state(session_id: str) -> dict[str, Any]:
        entry = runtime.registry.peek(session_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="session not found")
        snapshot = await entry.session.state()
        payload = dict(snapshot) if isinstance(snapshot, dict) else {"state": snapshot}
        payload["session_id"] = session_id
        payload["busy"] = entry.lock.locked()
        # Contract §3.7: the ONLY place that says "this conversation came back from disk".
        payload["resumed_from_file"] = entry.resumed_from_file
        # Contract §3.9: the mode is fixed, and this is the snapshot that really got mounted.
        payload["mode"] = entry.mode
        # Contract §3.9 v1.8.3: the work permission chosen for this session (read | write | full).
        payload["permission"] = entry.permission
        # docs/plan-ui.md §7.5.2: this session's working directory (the fs/shell root).
        payload["workspace"] = entry.workspace
        payload["mcp_servers"] = list(entry.mcp_servers)
        return payload

    @app.post("/agent/{session_id}/voice/approval")
    async def voice_approval_endpoint(session_id: str, payload: VoiceApprovalRequest) -> dict[str, Any]:
        """Contract §3.9: sign {to, brief_hash, exp, nonce} so the voice plugin can dial safely.

        Called only after the human pressed 拨. Every refusal here is a *refused dial*, never a
        partially honored one: the plugin validates the token again before it touches a line.
        """
        entry = runtime.registry.peek(session_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="session not found")
        if entry.mode != modes.OUTBOUND:
            raise HTTPException(status_code=409, detail="voice is not enabled in this mode")
        if not runtime.voice_enabled:
            raise HTTPException(status_code=409, detail="voice is disabled")
        if not runtime.voice.number_allowed(payload.to):
            log.warning(
                "voice approval refused: to=%s not in VOICE_ALLOWED_NUMBERS session=%s",
                payload.to,
                session_id,
            )
            raise HTTPException(status_code=403, detail="number is not in VOICE_ALLOWED_NUMBERS")
        try:
            # The token carries the session that approved this dial (contract §3.9.3 v1.8.1): the
            # plugin reports every call event back with it, so the frames land here and nowhere else.
            approved = runtime.voice.issue(session_id, payload.to, payload.brief)
        except voice_approval.VoiceApprovalError as exc:
            raise HTTPException(status_code=409, detail=exc.message) from None
        log.info(
            "voice approval issued session=%s to=%s exp=%s nonce_brief=%s",
            session_id,
            approved["to"],
            approved["expires_at"],
            approved["brief_hash"],
        )
        return approved

    @app.get("/voice/audio/{call_id}/{name}")
    async def voice_audio(call_id: str, name: str) -> FileResponse:
        """Contract §3.9.4: serve one already-recorded line of a call, read-only.

        Path traversal is **refused, not sanitised**: a sanitiser has to be right about every encoding
        trick forever, while a whitelist only has to be right about what a legitimate name looks like.
        Three independent gates, and none of them can answer 200:

        1. no separators / ".." / "%" / NUL in either segment → 400 (a raw "/" never even reaches this
           function: the router matches exactly one segment, so that request is a 404);
        2. both segments must match the contract shape (`c-1a2b3c4d`, `play_00.wav`) → 400;
        3. the **resolved** path must still sit under the evidence root → 400 (catches symlinks the
           string checks cannot see), and a missing file is 404.
        """
        for label, value in (("call_id", call_id), ("name", name)):
            if any(piece in value for piece in FORBIDDEN_PATH_PIECES):
                raise HTTPException(
                    status_code=400,
                    detail=f"{label} must not contain path separators, '..' or escapes",
                )
        if not CALL_ID_PATTERN.match(call_id):
            raise HTTPException(status_code=400, detail="call_id must look like c-1a2b3c4d")
        if not AUDIO_NAME_PATTERN.match(name):
            raise HTTPException(status_code=400, detail="name must look like play_00.wav or play_00.mp3")

        root = voice_evidence_root()
        target = (root / call_id / name).resolve()
        if not target.is_relative_to(root):
            log.warning("voice audio refused: %s escapes %s", target, root)
            raise HTTPException(status_code=400, detail="resolved path escapes the evidence directory")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="audio file not found")
        return FileResponse(target, media_type=AUDIO_MEDIA_TYPES[target.suffix.lower()])

    @app.get("/media/{session_id}/{path:path}")
    async def media_file(session_id: str, path: str) -> FileResponse:
        """docs/plan-subagents.md §0.22: 给对话里预览 ComfyUI 产物用的只读媒体端点。

        面很窄，故意的 —— 只服务**该会话 workspace 的 `comfy_out/` 目录下的文件**：

        1. session 不认识（内存里没有、台账里也没有）→ 404，一个字节都不谈；
        2. 目标是 `(workspace / <path>).resolve()`（`<path>` 里带着 `comfy_out/...`，与
           comfy 工具返回的链接一一对应），并且必须仍落在 `workspace/comfy_out` 之内 ——
           `..` 逃逸、绝对路径、`comfy_out` 里指向外面的符号链接，`resolve()` 之后都只是
           "不在那个目录里"，一律 403（和 `/voice/audio` 同一条思路：拒掉，不去"清洗"字符串）；
        3. 只给文件（目录 404）：**不列目录**，因为 URL 的形状就是"某个产物文件"。

        `FileResponse` 自己处理 `Range`，所以视频能在 `<video>` 里拖进度条。
        """
        entry = runtime.registry.peek(session_id)
        workspace = entry.workspace if entry is not None else None
        if workspace is None:
            row = runtime.store.get(session_id)
            workspace = entry_workspace(row) if row is not None else None
        if workspace is None:
            raise HTTPException(status_code=404, detail="session not found")
        root = (Path(workspace) / COMFY_OUT_DIRNAME).resolve()
        if "\x00" in path:
            raise HTTPException(status_code=403, detail="path must not contain NUL")
        target = (Path(workspace) / path).resolve()
        if not target.is_relative_to(root):
            log.warning("media refused: %s is outside %s", target, root)
            raise HTTPException(status_code=403, detail="resolved path escapes comfy_out")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="file not found")
        return FileResponse(
            target, media_type=MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream")
        )

    @app.get("/agent/{session_id}/stats")
    async def stats(session_id: str) -> dict[str, Any]:
        entry = runtime.registry.peek(session_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="session not found")
        payload = await entry.session.stats()
        payload["session_id"] = session_id
        # Contract 3.5: child usage is ours and is aggregated, so the flag is truthful.
        payload["subagents"] = runtime.agents.stats(session_id)
        return payload

    async def acquire(session_id: str) -> SessionEntry:
        """Take the per-session turn lock: 404 unknown, 409 while a turn streams."""
        entry = runtime.registry.peek(session_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="session not found")
        try:
            await runtime.registry.begin_turn(entry)
        except SessionBusy:
            raise HTTPException(status_code=409, detail="session busy") from None
        return entry

    @app.post("/agent/{session_id}/compact")
    async def compact(session_id: str, payload: CompactRequest | None = None) -> dict[str, Any]:
        entry = await acquire(session_id)
        try:
            instructions = payload.instructions if payload is not None else None
            result = await entry.session.compact(instructions)
        finally:
            runtime.registry.end_turn(entry)
        return {"session_id": session_id, **result}

    @app.post("/agent/{session_id}/auto-compaction")
    async def auto_compaction(session_id: str, payload: AutoCompactionRequest) -> dict[str, Any]:
        entry = await acquire(session_id)
        try:
            enabled = await entry.session.set_auto_compaction(payload.enabled)
        finally:
            runtime.registry.end_turn(entry)
        return {"session_id": session_id, "auto_compaction": enabled}

    # -- multi-session history (contract §3.7) ---------------------------
    def directory_roots() -> list[dict[str, Any]]:
        """Top of the picker: existing drive letters on Windows, `/` everywhere else."""
        if os.name != "nt":
            return [{"name": "/", "path": "/", "is_dir": True}]
        return [
            {"name": f"{letter}:\\", "path": f"{letter}:\\", "is_dir": True}
            for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            if Path(f"{letter}:\\").is_dir()
        ]

    @app.get("/fs/browse")
    async def fs_browse(path: str | None = None) -> dict[str, Any]:
        """Server-side directory picker (docs/plan-ui.md §7.5.4): sub-directories of `path`.

        Not limited to any session workspace, on purpose: this endpoint exists to **choose** a
        working directory, so it has to be able to look around the machine. What it will not do is
        show file contents: entries are directories only (name + absolute path + is_dir), files are
        filtered out before they are returned. Empty `path` = the roots (drive letters / `/`).

        Errors: a relative path -> 422 (same rule as the workspace itself); a path that is missing
        or is a file -> 404; a directory we are not allowed to read -> 403.
        """
        text = (path or "").strip()
        if not text:
            return {"path": None, "parent": None, "entries": directory_roots()}
        candidate = Path(text)
        if not candidate.is_absolute():
            raise HTTPException(status_code=422, detail=f"path must be an absolute path, got {text!r}")
        try:
            target = candidate.resolve()
        except OSError as exc:
            raise HTTPException(status_code=422, detail=f"path could not be resolved: {text!r} ({exc})") from None
        if not target.is_dir():
            raise HTTPException(status_code=404, detail=f"not a directory: {target}")
        try:
            children = sorted(target.iterdir(), key=lambda item: item.name.lower())
        except OSError as exc:
            raise HTTPException(status_code=403, detail=f"cannot list {target}: {exc}") from None
        entries = [
            {"name": child.name, "path": str(child), "is_dir": True}
            for child in children
            if child.is_dir()
        ]
        parent = target.parent
        return {
            "path": str(target),
            "parent": None if parent == target else str(parent),
            "entries": entries,
        }

    @app.get("/sessions")
    async def list_sessions() -> dict[str, Any]:
        """The ledger, newest first, every row annotated with `transcript`.

        Each row carries `mode` (contract §3.7 v1.8.2), `permission` (contract §3.9 v1.8.3) and
        `workspace` (docs/plan-ui.md §7.5.2): what the session was created with, or the historical
        defaults ("work" / "read" / repo root) for a legacy row that predates the field -- the UI
        groups the sidebar by that value. `transcript` says whether the jsonl is still on disk: a row whose
        file is gone is still listed (the user remembers the conversation) but marked so the UI can
        say "记录已被清理" instead of offering a click that cannot work.
        SESSION_PERSIST=0 has no ledger at all, so the live registry is
        listed instead -- same shape, values from the entry itself.
        """
        sessions = [
            {
                "session_id": entry["session_id"],
                "title": entry.get("title") or "",
                "created_at": entry.get("created_at"),
                "updated_at": entry.get("updated_at"),
                "message_count": entry.get("message_count") or 0,
                "session_file": entry.get("session_file"),
                "active": runtime.registry.peek(entry["session_id"]) is not None,
                "mode": entry_mode(entry),
                "permission": entry_permission(entry),
                "workspace": entry_workspace(entry),
                "transcript": transcript_alive(entry),
            }
            for entry in runtime.store.listed()
        ]
        if not runtime.store.enabled:
            # Nothing was ever persisted: report the live sessions so the UI still shows what is
            # running. Timestamps are honest nulls -- there is no ledger to read them from, and
            # `transcript: false` says "no ledger row points at a file for this one".
            live = sorted(
                runtime.registry.entries(), key=lambda item: item.last_used, reverse=True
            )
            sessions = [
                {
                    "session_id": entry.session_id,
                    "title": entry.title or "",
                    "created_at": None,
                    "updated_at": None,
                    "message_count": 0,
                    "session_file": None,
                    "active": True,
                    "mode": coerce_mode(entry.mode),
                    "permission": coerce_permission(entry.permission),
                    "workspace": coerce_workspace(entry.workspace),
                    "transcript": False,
                }
                for entry in live
            ]
        return {
            "sessions": sessions,
            "session_dir": runtime.display_session_dir(),
            "dir_exists": runtime.store.dir_exists(),
            "retention_days": runtime.retention_days,
            "total_bytes": runtime.store.total_bytes(),
        }

    @app.delete("/sessions/{session_id}")
    async def delete_stored_session(session_id: str) -> dict[str, Any]:
        """Contract §3.8: drop the ledger row and best-effort delete the transcript."""
        entry = runtime.registry.peek(session_id)
        # "Streaming" is the registered stream queue plus the turn lock: the lock also covers
        # the sliver between begin_turn and the stream registering itself.
        if session_id in runtime.registry.streams.session_ids() or (
            entry is not None and entry.lock.locked()
        ):
            # Never yank a conversation out from under a running turn.
            raise HTTPException(status_code=409, detail="session busy")
        record = runtime.store.get(session_id)
        if entry is None and record is None:
            raise HTTPException(status_code=404, detail="session not found")
        active_closed = False
        if entry is not None:
            active_closed = await runtime.registry.close(session_id)
        runtime.store.remove_many([session_id])
        deleted_files: list[str] = []
        warnings: list[str] = []
        path = (record or {}).get("session_file")
        if path:
            existed = Path(str(path)).is_file()
            failure = delete_file(path)
            if failure is not None:
                # Permission/lock problems are a warning: the row is already gone, so the
                # caller still gets a 200 with an honest account of what stayed behind.
                warnings.append(failure)
            elif existed:
                deleted_files.append(str(path))
        payload: dict[str, Any] = {
            "session_id": session_id,
            "deleted_files": deleted_files,
            "active_closed": active_closed,
        }
        if warnings:
            payload["warnings"] = warnings
        log.info(
            "session deleted id=%s files=%d active_closed=%s warnings=%d",
            session_id,
            len(deleted_files),
            active_closed,
            len(warnings),
        )
        return payload

    @app.post("/sessions/prune")
    async def prune_sessions_endpoint(payload: PruneRequest | None = None) -> dict[str, Any]:
        """Contract §3.8: 0 never means "delete everything" -- it is refused with a 422."""
        requested = payload.older_than_days if payload is not None else None
        if requested is not None and requested <= 0:
            raise HTTPException(
                status_code=422,
                detail="older_than_days must be greater than 0 (0 disables automatic pruning;"
                " delete sessions one by one instead)",
            )
        days = runtime.retention_days if requested is None else float(requested)
        if days <= 0:
            raise HTTPException(
                status_code=422,
                detail="older_than_days is required while SESSION_RETENTION_DAYS=0"
                " (automatic pruning is switched off)",
            )
        result = runtime.prune_sessions(days)
        log.info(
            "session prune requested older_than_days=%s removed=%d files=%d skipped_active=%s",
            days,
            len(result["removed"]),
            result["removed_files"],
            result["skipped_active"],
        )
        return result

    @app.patch("/sessions/{session_id}")
    async def rename_session(session_id: str, payload: TitleRequest) -> dict[str, Any]:
        # Rename only. `mode` is not part of the body and is never written back here: the mode is
        # fixed at creation (contract §3.9), so a stray `"mode"` in the PATCH body is ignored.
        title = clean_title(payload.title)
        if not title:
            raise HTTPException(status_code=422, detail="title cannot be empty")
        record = runtime.store.set_title(session_id, title)
        entry = runtime.registry.peek(session_id)
        # No ledger row (SESSION_PERSIST=0, or the row was pruned) but a live session: the rename
        # still applies to the running conversation instead of pretending the id is unknown.
        if record is None and entry is None:
            raise HTTPException(status_code=404, detail="session not found")
        if entry is not None:
            entry.title = title
            setter = getattr(entry.session, "set_session_name", None)
            if callable(setter):
                try:
                    await setter(title)
                except Exception:  # noqa: BLE001 - the ledger already holds the new name
                    log.debug("set_session_name failed id=%s", session_id, exc_info=True)
        log.info("session renamed id=%s title=%r", session_id, title)
        return {"session_id": session_id, "title": title}

    @app.get("/agent/{session_id}/messages")
    async def session_messages(session_id: str) -> dict[str, Any]:
        """Read-only normalized transcript, for rebuilding a switched-to conversation."""
        entry = runtime.registry.peek(session_id)
        if entry is not None:
            try:
                raw = await entry.session.messages()
            except Exception as exc:  # noqa: BLE001 - surface, never 200 with a lie
                log.warning("messages() failed id=%s", session_id, exc_info=True)
                raise HTTPException(status_code=500, detail=f"messages_failed: {exc}") from exc
            return {"session_id": session_id, "messages": sdk_bridge.normalize_messages(raw)}
        record = runtime.store.get(session_id)
        fallback = None
        if record is None:
            # ③ The ledger forgot this id but the transcript may still be there: look for
            # `<SESSION_DIR>/*/<stamp>_<id>.jsonl` (bounded, one level) before claiming "unknown".
            fallback = find_transcript(runtime.store.directory, session_id)
            if fallback is None:
                log.info("messages lookup failed id=%s (no ledger row, no transcript)", session_id)
                # Distinct from a bad id: the conversation existed, its record is gone.
                return JSONResponse(
                    status_code=404,
                    content={"detail": "transcript missing", "reason": "session_row_and_file_missing"},
                )
            record = {"session_file": str(fallback)}
        path = record.get("session_file")
        if not path or not Path(str(path)).is_file():
            raise HTTPException(status_code=409, detail="session file missing")
        try:
            messages = await runtime.read_messages_from_file(str(path))
        except Exception as exc:  # noqa: BLE001 - unreadable transcript is not "missing"
            log.warning("reopening %s failed id=%s", path, session_id, exc_info=True)
            raise HTTPException(status_code=500, detail=f"session_open_failed: {exc}") from exc
        if fallback is not None:
            log.info("messages served from an orphan transcript id=%s path=%s", session_id, path)
        return {"session_id": session_id, "messages": messages}

    @app.delete("/agent/{session_id}")
    async def delete_session(session_id: str) -> dict[str, Any]:
        closed = await runtime.registry.close(session_id)
        if not closed:
            raise HTTPException(status_code=404, detail="session not found")
        # Contract §3.7 stays silent here; a deleted conversation should not come back in the
        # list, so the ledger row goes with it (the jsonl itself is left for manual recovery).
        runtime.store.remove(session_id)
        return {"ok": True, "session_id": session_id}

    return app


app = create_app()
