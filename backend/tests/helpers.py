from __future__ import annotations

import json
from typing import Any


def parse_sse(raw: str) -> list[dict[str, Any]]:
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    events: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        name: str | None = None
        data: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data.append(line[len("data:") :].lstrip())
        if name is None:
            continue
        body = "".join(data)
        events.append({"event": name, "data": json.loads(body) if body else None})
    return events


def terminal_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for event in events if event["event"] in ("done", "error")]


class FakeEvent:
    """Stand-in for super_sdk.Event."""

    def __init__(self, kind: str, **payload: Any) -> None:
        self._data = {"type": kind, **payload}

    @property
    def type(self) -> str:
        return self._data.get("type", "")

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]
