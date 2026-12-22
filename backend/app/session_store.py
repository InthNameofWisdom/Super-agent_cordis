"""Session index on disk: which conversations exist, what they are called (contract §3.7).

The SDK owns the transcript (`<SESSION_DIR>/<encoded-cwd>/<ts>_<id>.jsonl`); this module
owns the small `<SESSION_DIR>/index.json` ledger the UI lists. Two rules matter:

* writes are atomic (temp file + `os.replace`), so a killed process never leaves a half-written
  index behind;
* a corrupted index is quarantined to `index.json.bak` and rebuilt from scratch -- a bad
  ledger must never turn into a 500 on `GET /sessions`.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from . import modes
from .config import ROOT_DIR

log = logging.getLogger("app.session_store")

INDEX_NAME = "index.json"
BACKUP_NAME = "index.json.bak"
ELLIPSIS = "…"
FALLBACK_TITLE = "未命名会话"
DEFAULT_TITLE_MAX = 40
# Contract §3.7 (v1.8.2): a row written before modes existed has no `mode` key. It is reported as
# "work" -- the historical default, not a guess at "chat".
LEGACY_MODE = modes.DEFAULT_MODE
# Contract §3.9 (v1.8.3): a row written before permissions existed has no `permission` key. It is
# reported as **read** -- those sessions never had a write or a shell tool, so "read" is the truth
# about them, and guessing "write"/"full" would hand a historical conversation a capability it was
# never granted. `full` (the third tier) needs no special case here: coerce_permission accepts any
# value modes.PERMISSIONS lists, so an existing row is reported verbatim.
LEGACY_PERMISSION = modes.DEFAULT_PERMISSION
# 工作目录（docs/plan-ui.md §7.5.2）：会话级属性，会话内固定。旧行没有 `workspace` 键时回落到
# 仓库根 —— 那些会话本来就是以仓库根为工作目录建立的，所以这是它们的真实值，不是猜测。
DEFAULT_WORKSPACE = str(ROOT_DIR)
# Contract §3.8: 30 days on by default, 0 disables automatic pruning.
DEFAULT_RETENTION_DAYS = 30.0
DAY_SECONDS = 86400.0


def coerce_mode(value: Any) -> str:
    """A legal mode passes through; anything else (missing/unknown) -> `work`."""
    return value if value in modes.MODES else LEGACY_MODE


def entry_mode(entry: dict[str, Any]) -> str:
    """The mode a ledger row was created with; a legacy row (no key) -> `work`."""
    return coerce_mode(entry.get("mode"))


def coerce_permission(value: Any) -> str:
    """A legal permission passes through; anything else (missing/unknown) -> `read`."""
    return value if value in modes.PERMISSIONS else LEGACY_PERMISSION


def entry_permission(entry: dict[str, Any]) -> str:
    """The permission a ledger row was created with; a legacy row (no key) -> `read`."""
    return coerce_permission(entry.get("permission"))


def coerce_workspace(value: Any) -> str:
    """A stored workspace passes through; anything else (missing/blank) -> the repo root.

    Read side only: a ledger row is reported **as written**, never resolved again, so a row that
    names a directory which has since been deleted is still reported faithfully.
    """
    if isinstance(value, str) and value.strip():
        return value.strip()
    return DEFAULT_WORKSPACE


def entry_workspace(entry: dict[str, Any]) -> str:
    """The workspace a ledger row was created with; a legacy row (no key) -> the repo root."""
    return coerce_workspace(entry.get("workspace"))


def normalize_workspace(value: Any = None) -> str:
    """A request/db value -> the canonical workspace string: `Path(...).resolve()`, or the default.

    Omitted/blank means the repo root. Everything else is resolved once here so the value that is
    compared (session fixed-ness), rendered into `.mcp.json` and reported by the API is one string.
    """
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        return DEFAULT_WORKSPACE
    return str(Path(text).resolve())


def make_title(text: str, max_chars: int = DEFAULT_TITLE_MAX) -> str:
    """First user message -> one-line title: newlines collapsed, trimmed, over-long truncated."""
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return FALLBACK_TITLE
    if max_chars <= 0 or len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars] + ELLIPSIS


def clean_title(text: str) -> str:
    """A user-supplied title: trimmed and single-lined, never truncated (the human decides)."""
    return " ".join(str(text or "").split())


def transcript_alive(entry: dict[str, Any]) -> bool:
    """Does this ledger row still point at a transcript file on disk?

    A row outliving its jsonl is a normal state (manual cleanup, a pruned file that would not
    unlink, a copy that only carried index.json): the UI needs to say "记录已被清理" instead of
    showing a conversation that cannot be opened.
    """
    path = entry.get("session_file")
    return bool(path) and Path(str(path)).is_file()


def find_transcript(directory: str | Path, session_id: str) -> Path | None:
    """Locate `<directory>/*/<stamp>_<session_id>.jsonl` for an id the ledger no longer knows.

    Deliberately bounded: the session dir itself plus exactly one level of sub-directories (the
    SDK writes `<SESSION_DIR>/<encoded-cwd>/<ts>_<id>.jsonl`), never a full-disk walk. Matching is
    a file-name *suffix* comparison, so a hostile id cannot turn into a glob or a path traversal.
    Several matches (an id that ran in two modes)? The most recently written one wins.
    """
    suffix = f"_{session_id}.jsonl"
    if not session_id or os.sep in session_id or "/" in session_id:
        return None
    base = Path(directory)
    if not base.is_dir():
        return None
    candidates: list[Path] = []
    try:
        candidates.extend(path for path in base.iterdir() if path.is_file())
        candidates.extend(
            path for sub in base.iterdir() if sub.is_dir() for path in sub.iterdir() if path.is_file()
        )
    except OSError:
        log.warning("could not scan %s for session %s", base, session_id, exc_info=True)
        return None
    matches = [path for path in candidates if path.name.endswith(suffix)]
    if not matches:
        return None
    try:
        return max(matches, key=lambda path: path.stat().st_mtime)
    except OSError:
        return matches[0]


class SessionStore:
    """The `index.json` ledger. Disabled -> every method is a no-op (pure memory mode)."""

    def __init__(
        self,
        directory: str | Path,
        *,
        enabled: bool = True,
        title_max: int = DEFAULT_TITLE_MAX,
    ) -> None:
        self.directory = Path(directory)
        self.enabled = bool(enabled)
        self.title_max = title_max if title_max > 0 else DEFAULT_TITLE_MAX
        self._lock = threading.Lock()

    # -- paths ---------------------------------------------------------
    @property
    def path(self) -> Path:
        return self.directory / INDEX_NAME

    @property
    def backup_path(self) -> Path:
        return self.directory / BACKUP_NAME

    def dir_exists(self) -> bool:
        return self.directory.is_dir()

    # -- raw io --------------------------------------------------------
    def _read(self) -> list[dict[str, Any]]:
        """Parse the ledger; a corrupt file is quarantined and treated as empty."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError:
            log.warning("session index unreadable at %s", self.path, exc_info=True)
            return []
        try:
            data = json.loads(raw)
            entries = data.get("sessions") if isinstance(data, dict) else data
            if not isinstance(entries, list):
                raise ValueError("index is not a list of sessions")
        except (ValueError, TypeError) as exc:
            log.warning("session index corrupt at %s (%s): backing up and rebuilding", self.path, exc)
            self._quarantine()
            return []
        return [item for item in entries if isinstance(item, dict) and isinstance(item.get("session_id"), str)]

    def _quarantine(self) -> None:
        try:
            os.replace(self.path, self.backup_path)
        except OSError:
            log.warning("could not move the corrupt index to %s", self.backup_path, exc_info=True)

    def _write(self, entries: list[dict[str, Any]]) -> None:
        """Atomic: a full temp file is fsynced and renamed over the ledger in one step."""
        self.directory.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"version": 1, "sessions": entries}, ensure_ascii=False, indent=1)
        handle_fd, tmp_name = tempfile.mkstemp(prefix=".index-", suffix=".tmp", dir=str(self.directory))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        except BaseException:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise

    # -- queries -------------------------------------------------------
    def all(self) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        with self._lock:
            return self._read()

    def get(self, session_id: str) -> dict[str, Any] | None:
        for entry in self.all():
            if entry.get("session_id") == session_id:
                return entry
        return None

    def visible(self) -> list[dict[str, Any]]:
        """Entries whose transcript still exists, newest first (contract §3.7 ordering)."""
        alive = [
            entry
            for entry in self.all()
            if entry.get("session_file") and Path(str(entry["session_file"])).is_file()
        ]
        alive.sort(
            key=lambda entry: (
                _int(entry.get("updated_at")),
                _int(entry.get("created_at")),
                str(entry.get("session_id")),
            ),
            reverse=True,
        )
        return alive

    def listed(self) -> list[dict[str, Any]]:
        """Every ledger row, newest first -- including rows whose transcript is gone.

        `visible()` answers "what can be reopened"; the listing answers "what does the user
        remember having". A row with a dead `session_file` stays in it so the UI can show
        "记录已被清理" (and `/messages` can still fall back to the disk copy).
        """
        if not self.enabled:
            return []
        rows = [dict(entry) for entry in self.all()]
        rows.sort(
            key=lambda entry: (
                _int(entry.get("updated_at")),
                _int(entry.get("created_at")),
                str(entry.get("session_id")),
            ),
            reverse=True,
        )
        return rows

    def total_bytes(self) -> int:
        """Summed transcript size of everything the ledger points at (contract §3.8)."""
        total = 0
        for entry in self.all():
            path = entry.get("session_file")
            if not path:
                continue
            try:
                total += Path(str(path)).stat().st_size
            except OSError:
                continue
        return total

    def jsonl_files(self) -> list[Path]:
        """Every transcript on disk, ledger row or not (orphan detection, contract §3.8)."""
        if not self.directory.is_dir():
            return []
        try:
            return sorted(path for path in self.directory.rglob("*.jsonl") if path.is_file())
        except OSError:
            log.warning("could not scan %s for transcripts", self.directory, exc_info=True)
            return []

    # -- mutations -----------------------------------------------------
    def record(
        self,
        session_id: str,
        *,
        title: str | None = None,
        session_file: str | None = None,
        message_count: int | None = None,
        mode: str | None = None,
        permission: str | None = None,
        workspace: str | None = None,
    ) -> dict[str, Any] | None:
        """Upsert one session: title only when it has none yet, timestamps on every turn.

        `mode`, `permission` and `workspace` are written **only when the row is created**
        (contract §3.7 v1.8.2 / §3.9 / docs/plan-ui.md §7.5.2: all three are fixed for a session's
        lifetime), so a later turn can never move an existing row to another mode, permission or
        working directory -- renaming or streaming leaves the stored values alone.
        """
        if not self.enabled or not session_id:
            return None
        now = int(time.time())
        with self._lock:
            entries = self._read()
            found = next((item for item in entries if item.get("session_id") == session_id), None)
            if found is None:
                found = {
                    "session_id": session_id,
                    "title": "",
                    "created_at": now,
                    "updated_at": now,
                    "message_count": 0,
                    "session_file": None,
                    "mode": coerce_mode(mode),
                    "permission": coerce_permission(permission),
                    "workspace": coerce_workspace(workspace),
                }
                entries.append(found)
            if title and not str(found.get("title") or "").strip():
                found["title"] = title
            if not str(found.get("title") or "").strip():
                found["title"] = FALLBACK_TITLE
            if session_file:
                found["session_file"] = str(session_file)
            if message_count is not None:
                found["message_count"] = max(0, int(message_count))
            found["updated_at"] = now
            try:
                self._write(entries)
            except OSError:
                log.warning("could not persist the session index at %s", self.path, exc_info=True)
                return dict(found)
            return dict(found)

    def set_title(self, session_id: str, title: str) -> dict[str, Any] | None:
        """Rename one known session; None means "no such id" (the caller answers 404)."""
        if not self.enabled or not session_id:
            return None
        now = int(time.time())
        with self._lock:
            entries = self._read()
            found = next((item for item in entries if item.get("session_id") == session_id), None)
            if found is None:
                return None
            found["title"] = title
            found["updated_at"] = now
            try:
                self._write(entries)
            except OSError:
                log.warning("could not persist the renamed index at %s", self.path, exc_info=True)
            return dict(found)

    def remove_many(self, session_ids: Iterable[str]) -> list[dict[str, Any]]:
        """Drop several rows in ONE atomic write; returns only the rows that really went away."""
        wanted = {str(item) for item in session_ids}
        if not self.enabled or not wanted:
            return []
        with self._lock:
            entries = self._read()
            kept: list[dict[str, Any]] = []
            removed: list[dict[str, Any]] = []
            for item in entries:
                (removed if item.get("session_id") in wanted else kept).append(item)
            if not removed:
                return []
            try:
                self._write(kept)
            except OSError:
                log.warning("could not persist the pruned index at %s", self.path, exc_info=True)
                return []
            return [dict(item) for item in removed]

    def remove(self, session_id: str) -> bool:
        if not self.enabled or not session_id:
            return False
        with self._lock:
            entries = self._read()
            kept = [item for item in entries if item.get("session_id") != session_id]
            if len(kept) == len(entries):
                return False
            try:
                self._write(kept)
            except OSError:
                log.warning("could not persist the pruned index at %s", self.path, exc_info=True)
            return True


# -- deletion + retention (contract 3.8) ------------------------------------

def delete_file(path: str | Path) -> str | None:
    """Best-effort unlink of one transcript: None when it is gone, the reason when it is not."""
    target = Path(str(path))
    try:
        target.unlink()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"{target}: {exc}"
    return None


def _norm(path: Any) -> str:
    """Case/separator-stable key so a ledger path matches the same file found by rglob."""
    try:
        return os.path.normcase(os.path.abspath(str(path)))
    except (OSError, ValueError):
        return str(path)


def prune_sessions(
    store: "SessionStore",
    *,
    older_than_days: float,
    skip_ids: Iterable[str] = (),
    now: float | None = None,
) -> dict[str, Any]:
    """Prune expired ledger rows plus orphan transcripts (contract 3.8).

    Two hard rules: a session that is streaming right now is never touched (it is reported in
    `skipped_active` instead of vanishing), and a transcript that will not come off the disk is
    a warning, never an exception.
    """
    days = float(older_than_days)
    if days <= 0:
        raise ValueError("older_than_days must be greater than 0")
    moment = time.time() if now is None else float(now)
    cutoff = int(moment - days * DAY_SECONDS)
    skip = {str(item) for item in skip_ids}

    removed: list[dict[str, Any]] = []
    skipped_active: list[str] = []
    warnings: list[str] = []
    drop_ids: list[str] = []
    drop_files: list[str] = []
    for entry in store.all():
        session_id = str(entry.get("session_id"))
        if session_id in skip:
            skipped_active.append(session_id)
            continue
        updated = _int(entry.get("updated_at"))
        if updated >= cutoff:
            continue
        drop_ids.append(session_id)
        if entry.get("session_file"):
            drop_files.append(str(entry["session_file"]))
        removed.append(
            {
                "session_id": session_id,
                "title": entry.get("title") or "",
                "updated_at": entry.get("updated_at"),
            }
        )

    # Rows first (one atomic write), then the files they own: a crash in between leaves an orphan
    # transcript, which the very next sweep collects -- never a dangling ledger row.
    removed_files = 0
    gone_ids = {str(item.get("session_id")) for item in store.remove_many(drop_ids)}
    for row in removed:
        session_id = str(row["session_id"])
        if session_id not in gone_ids:
            continue
        age_days = (moment - _int(row.get("updated_at"))) / DAY_SECONDS
        log.info("session pruned id=%s age_days=%.1f", session_id, age_days)

    indexed = {_norm(entry.get("session_file")) for entry in store.all() if entry.get("session_file")}
    for path in drop_files:
        if _norm(path) in indexed:  # still referenced elsewhere: keep the transcript
            continue
        failure = delete_file(path)
        if failure is None:
            removed_files += 1
        else:
            warnings.append(failure)

    for path in store.jsonl_files():
        if _norm(path) in indexed:
            continue
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        if modified >= cutoff:
            continue
        failure = delete_file(path)
        if failure is None:
            log.info("orphan transcript removed path=%s", path)
            removed_files += 1
        else:
            warnings.append(failure)

    result: dict[str, Any] = {
        "removed": removed,
        "removed_files": removed_files,
        "skipped_active": skipped_active,
        "retention_days": days,
        "cutoff": cutoff,
    }
    if warnings:
        result["warnings"] = warnings
    return result


def _int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)
