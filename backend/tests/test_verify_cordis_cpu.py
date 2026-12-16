"""`scripts/verify_cordis.py` 的 CPU 真值探测：平台分支 + 拿不到就跳过（不判红）。

原来的实现只认 Windows 的 `Get-CimInstance`：Ubuntu 上没有 pwsh、也没有 /proc 之外的来源，
于是 `truth["cpu_count"]` 只剩 os.cpu_count 甚至为空，断言会假红。探测被抽成纯函数
`detect_cpu_count(platform=...)`，这两条分别模拟 win32 / linux 两个分支。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("verify_cordis", ROOT / "scripts" / "verify_cordis.py")
assert _SPEC is not None and _SPEC.loader is not None
verify_cordis = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verify_cordis)


def _forbid(name: str):
    def fail() -> int | None:
        raise AssertionError(f"{name} must not be called on this platform")

    return fail


def test_win32_branch_uses_the_cim_witness_and_never_touches_proc_cpuinfo(monkeypatch):
    monkeypatch.setattr(verify_cordis, "_os_cpu_count", lambda: 8)
    monkeypatch.setattr(verify_cordis, "_windows_cpu_count", lambda: 8)
    monkeypatch.setattr(verify_cordis, "_linux_cpu_count", _forbid("_linux_cpu_count"))

    assert verify_cordis.detect_cpu_count("win32") == {8}


def test_linux_branch_uses_proc_cpuinfo_and_keeps_both_witnesses(monkeypatch):
    # 容器里 os.cpu_count() 与 /proc/cpuinfo 的核数可以不同：两个都是真值，全部保留。
    monkeypatch.setattr(verify_cordis, "_os_cpu_count", lambda: 4)
    monkeypatch.setattr(verify_cordis, "_windows_cpu_count", _forbid("_windows_cpu_count"))
    monkeypatch.setattr(verify_cordis, "_linux_cpu_count", lambda: 16)

    assert verify_cordis.detect_cpu_count("linux") == {4, 16}


def test_no_witness_means_skip_not_fail(monkeypatch, capsys):
    monkeypatch.setattr(verify_cordis, "_os_cpu_count", lambda: None)
    monkeypatch.setattr(verify_cordis, "_windows_cpu_count", lambda: None)
    monkeypatch.setattr(verify_cordis, "_linux_cpu_count", lambda: None)
    assert verify_cordis.detect_cpu_count("win32") == set()

    checker = verify_cordis.Checker()
    truth = {
        "node": "v22.0.0",
        "platform": "linux",
        "cpu_count": verify_cordis.detect_cpu_count("linux"),
        "hostname": "box",
    }
    verify_cordis.evaluate_system_info(
        {
            "node": "v22.0.0",
            "platform": "linux",
            "cpu_count": 999,  # 与"真值"无关：真值取不到时这条断言必须被跳过
            "hostname": "box",
            "cwd": str(verify_cordis.ROOT),
            "pid": 4321,
        },
        truth,
        checker,
    )
    assert checker.failures == []
    assert "skip: 无法取得本机 CPU 核数（不影响其它断言）" in capsys.readouterr().out
