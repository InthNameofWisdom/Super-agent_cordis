from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT_DIR = BACKEND_DIR.parent

load_dotenv(BACKEND_DIR / ".env")

DEFAULT_CORS = ("http://localhost:5173", "http://127.0.0.1:5173")

PROVIDER_KEY_ENV = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "anthropic-messages": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "mock": "MOCK_API_KEY",
}

MODE_DEFAULTS = {
    "mock": ("mock", "mock-1"),
    "real": ("deepseek", "deepseek-chat"),
    "fake": ("fake", "fake-1"),
}


def _env(name: str, default: str | None = None) -> str | None:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    return raw or default


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    return int(_env_float(name, float(default)))


def _env_flag(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_tuple(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = _env(name)
    if raw is None:
        return default
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    return items or default


@dataclass(frozen=True, slots=True)
class Settings:
    mode: str = "mock"
    provider: str = "mock"
    model: str = "mock-1"
    api_key: str | None = None
    models_file: str | None = None
    tools: tuple[str, ...] = ("read",)
    cwd: str = str(ROOT_DIR)
    session_ttl: float = 1800.0
    sweep_interval: float = 60.0
    turn_timeout: float = 180.0
    heartbeat: float = 15.0
    fake_step_delay: float = 0.04
    event_capacity: int = 1024
    append_system_prompt: str | None = None
    mock_tool_name: str = "read"
    mock_tool_path: str = "docs/sse-contract.md"
    mock_chunk_delay: float = 0.02
    question_timeout: float = 300.0
    question_max_timeout: float = 900.0
    ask_guard: float = 15.0
    # Sub-agents (contract 3.5): read-only child tool set with no agent tool, so recursion is
    # impossible; the limit rejects instead of queuing; each child turn is bounded.
    subagent_limit: int = 8
    subagent_timeout: float = 120.0
    subagent_tools: tuple[str, ...] = ("read", "ls", "grep", "find")
    subagent_result_chars: int = 300
    subagent_max_agents: int = 64
    subagent_wait_default: float = 60.0
    subagent_wait_max: float = 300.0
    # Cordis 插件桥（契约 3.6）：默认关闭；后端可选 sidecar（跨平台）/ pycordis（Linux 生产）。
    cordis_enabled: bool = False
    cordis_backend: str = "sidecar"
    cordis_timeout: float = 10.0
    # Multi-session history (contract §3.7). The dataclass default is the test-safe one
    # (pure memory); Settings.from_env() turns persistence ON unless SESSION_PERSIST=0.
    session_persist: bool = False
    session_dir: Path = ROOT_DIR / ".sessions"
    session_title_max: int = 40
    # Contract 3.8: transcripts older than this are swept away automatically; 0 turns the
    # sweep off (the manual POST /sessions/prune endpoint still works, one id at a time).
    session_retention_days: float = 30.0
    runtime_dir: Path = BACKEND_DIR / ".runtime"
    # Generated .mcp.json location; None = repo root. Tests point this at a scratch dir so that a
    # per-mode write never touches the checkout.
    mcp_config_path: Path | None = None
    # Voice / outbound calling (contract §3.9). Disabled and deny-all by default: dialing is
    # irreversible, so every gate has to be opened on purpose.
    voice_enabled: bool = False
    voice_approval_secret: str | None = None
    voice_allowed_numbers: tuple[str, ...] = ()
    voice_mcp_script: str | None = None
    cors_origins: tuple[str, ...] = DEFAULT_CORS

    @classmethod
    def from_env(cls) -> "Settings":
        base = cls()
        mode = (_env("AGENT_MODE", "mock") or "mock").lower()
        if mode not in MODE_DEFAULTS:
            raise ValueError(f"AGENT_MODE must be one of {sorted(MODE_DEFAULTS)}, got {mode!r}")
        provider_default, model_default = MODE_DEFAULTS[mode]
        provider = _env("AGENT_PROVIDER", provider_default) or provider_default
        model = _env("AGENT_MODEL", model_default) or model_default
        api_key = _env("AGENT_API_KEY")
        if api_key is None:
            key_env = PROVIDER_KEY_ENV.get(provider)
            if key_env:
                api_key = _env(key_env)
        config_path = _env("MCP_CONFIG_PATH")
        return cls(
            mode=mode,
            provider=provider,
            model=model,
            api_key=api_key,
            models_file=_env("AGENT_MODELS_FILE") or _env("SUPER_MODELS_FILE"),
            tools=_env_tuple("AGENT_TOOLS", base.tools),
            cwd=_env("AGENT_CWD", base.cwd) or base.cwd,
            session_ttl=_env_float("SESSION_TTL_SECONDS", base.session_ttl),
            sweep_interval=_env_float("SESSION_SWEEP_SECONDS", base.sweep_interval),
            turn_timeout=_env_float("TURN_TIMEOUT_SECONDS", base.turn_timeout),
            heartbeat=_env_float("HEARTBEAT_SECONDS", base.heartbeat),
            fake_step_delay=_env_float("FAKE_STEP_DELAY_SECONDS", base.fake_step_delay),
            event_capacity=_env_int("EVENT_CAPACITY", base.event_capacity),
            append_system_prompt=_env("AGENT_SYSTEM_PROMPT"),
            mock_tool_name=_env("MOCK_TOOL_NAME", base.mock_tool_name) or base.mock_tool_name,
            mock_tool_path=_env("MOCK_TOOL_PATH", base.mock_tool_path) or base.mock_tool_path,
            mock_chunk_delay=_env_float("MOCK_CHUNK_DELAY_SECONDS", base.mock_chunk_delay),
            question_timeout=_env_float("QUESTION_TIMEOUT_SECONDS", base.question_timeout),
            question_max_timeout=_env_float("QUESTION_MAX_TIMEOUT_SECONDS", base.question_max_timeout),
            ask_guard=_env_float("ASK_GUARD_SECONDS", base.ask_guard),
            subagent_limit=_env_int("SUBAGENT_LIMIT", base.subagent_limit),
            subagent_timeout=_env_float("SUBAGENT_TIMEOUT_SECONDS", base.subagent_timeout),
            subagent_tools=_env_tuple("SUBAGENT_TOOLS", base.subagent_tools),
            subagent_result_chars=_env_int("SUBAGENT_RESULT_CHARS", base.subagent_result_chars),
            subagent_max_agents=_env_int("SUBAGENT_MAX_AGENTS", base.subagent_max_agents),
            subagent_wait_default=_env_float("SUBAGENT_WAIT_SECONDS", base.subagent_wait_default),
            subagent_wait_max=_env_float("SUBAGENT_WAIT_MAX_SECONDS", base.subagent_wait_max),
            cordis_enabled=_env_flag("CORDIS_ENABLED", base.cordis_enabled),
            cordis_backend=_env("CORDIS_BACKEND", base.cordis_backend) or base.cordis_backend,
            cordis_timeout=_env_float("CORDIS_TIMEOUT_SECONDS", base.cordis_timeout),
            session_persist=_env_flag("SESSION_PERSIST", True),
            session_dir=Path(_env("SESSION_DIR", str(base.session_dir)) or str(base.session_dir)),
            session_title_max=_env_int("SESSION_TITLE_MAX", base.session_title_max),
            session_retention_days=max(0.0, _env_float("SESSION_RETENTION_DAYS", base.session_retention_days)),
            runtime_dir=Path(_env("RUNTIME_DIR", str(base.runtime_dir)) or str(base.runtime_dir)),
            mcp_config_path=Path(config_path) if config_path else None,
            voice_enabled=_env_flag("VOICE_ENABLED", base.voice_enabled),
            voice_approval_secret=_env("VOICE_APPROVAL_SECRET"),
            voice_allowed_numbers=_env_tuple("VOICE_ALLOWED_NUMBERS", base.voice_allowed_numbers),
            voice_mcp_script=_env("VOICE_MCP_SCRIPT"),
            cors_origins=_env_tuple("CORS_ORIGINS", DEFAULT_CORS),
        )
