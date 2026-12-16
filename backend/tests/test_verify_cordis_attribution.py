"""The phase-2 attribution of scripts/verify_cordis.py, pinned as a reproducible demo.

The old assertion compared absolute counts at the top of the turn ("calls stopped at 1"), so a
main agent that retried the cordis tool itself moved the count and looked exactly like a
sub-agent breaking the sandbox. The baseline is now read the moment spawn succeeds, and a
verdict separates "the main agent raised it" from "the sub-agent punched in".
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("verify_cordis", ROOT / "scripts" / "verify_cordis.py")
assert _SPEC is not None and _SPEC.loader is not None
verify_cordis = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verify_cordis)


def tool_start(tool: str) -> dict:
    """One mcp tool_start frame exactly as the backend emits it (name is the mcp tool)."""
    return {"event": "tool_start", "data": {"name": "mcp", "args": {"name": tool}}}


def recorder_with_baseline(calls: int | None):
    """A recorder whose /internal/cordis/stats read at spawn time returned `calls`."""
    return verify_cordis.Recorder(on_spawn=lambda: calls)


def test_main_agent_calling_the_tool_again_after_spawn_is_not_a_false_alarm():
    """The reported bug: counts 1 -> 2 because the MAIN agent retried, no sub-agent involved."""
    recorder = recorder_with_baseline(1)
    recorder.feed(tool_start("spawn_agent"))
    recorder.feed(tool_start("execute_cordis_tool"))  # the main agent itself, after spawn

    verdict = verify_cordis.attribute_cordis_calls(
        recorder.baseline_calls, after_calls=2, main_calls_after_spawn=recorder.cordis_after_spawn
    )
    assert verdict == {"ok": True, "baseline": 1, "after": 2, "explained": 1, "unexplained": 0}
    message = verify_cordis.attribution_message(
        verdict, spawned=True, agents_count=1, tool_names=recorder.tool_names
    )
    assert "子智能体一条都没打进来" in message
    assert "主智能体自己用掉 1 次" in message


def test_a_call_the_main_agent_cannot_explain_is_attributed_to_the_sub_agent():
    recorder = recorder_with_baseline(1)
    recorder.feed(tool_start("spawn_agent"))

    verdict = verify_cordis.attribute_cordis_calls(
        recorder.baseline_calls, after_calls=3, main_calls_after_spawn=recorder.cordis_after_spawn
    )
    assert verdict["ok"] is False
    assert verdict["unexplained"] == 2
    message = verify_cordis.attribution_message(
        verdict, spawned=True, agents_count=1, tool_names=recorder.tool_names
    )
    assert "子智能体打进来了" in message
    assert "基线 1" in message and "结束 3" in message and "仍有 2 次" in message


def test_cordis_calls_before_the_spawn_are_not_counted_as_after_spawn():
    recorder = recorder_with_baseline(1)
    recorder.feed(tool_start("execute_cordis_tool"))  # main agent, before any spawn
    assert recorder.cordis_after_spawn == 0 and recorder.baseline_calls is None
    recorder.feed(tool_start("spawn_agent"))
    assert recorder.baseline_calls == 1 and recorder.spawn_tool_index == 1
    assert recorder.cordis_after_spawn == 0


def test_missing_baseline_is_reported_as_no_evidence_not_as_a_pass():
    recorder = recorder_with_baseline(None)
    recorder.feed(tool_start("spawn_agent"))
    assert recorder.baseline_calls is None

    verdict = verify_cordis.attribute_cordis_calls(None, after_calls=5, main_calls_after_spawn=0)
    assert verdict["ok"] is False
    message = verify_cordis.attribution_message(
        verdict, spawned=True, agents_count=1, tool_names=recorder.tool_names
    )
    assert "没取到 calls 基线" in message


def test_not_spawned_stays_a_failure_whatever_the_counts_say():
    verdict = verify_cordis.attribute_cordis_calls(1, after_calls=1, main_calls_after_spawn=0)
    assert verdict["ok"] is True  # the counts alone look fine...
    message = verify_cordis.attribution_message(
        verdict, spawned=False, agents_count=0, tool_names=[]
    )
    assert "根本没派出去" in message  # ...but with no sub-agent there is nothing to prove