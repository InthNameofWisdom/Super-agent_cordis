"""P1：cordis 的 search 插件从"单引擎一次 GET"变成"多引擎并发聚合"的离线验收。

测试怎么做到**不联网**：真的把 `backend/cordis/sidecar.mjs` 跑起来（走真实的 NDJSON 协议，
不是 import 内部函数），但用 `node -e` 在同一次启动里先替换 `globalThis.fetch` 再动态 import
sidecar。于是被测的是线上同一条代码路径，而"上游怎么回"完全由 fixture 决定：
html / 指定状态码 / 永不返回（模拟 TCP 层被拦的引擎）/ 连接失败。
（不写临时文件：本沙箱里 pytest 的 tmp_path 落在被拒的临时目录，见 §0.13。）

覆盖六条（对应 docs/plan-subagents.md §0.13 的 P1 验收）：
1. 同域名最多 2 条（可注册域名口径：news.qq.com 与 www.qq.com 是同一个来源）；
2. 跨引擎同名 url 合并成一条，且"被多个引擎命中"排在前面；
3. 单引擎超时/失败不影响整体 ok:true（进 skipped，带 code/reason）；
4. 全部引擎失败才 ok:false，且错误码与 governance 的口径逐字一致（不硬编码字符串）；
5. skipped 的结构固定为 {engine, code, reason}；
6. 引擎列表为空 -> search_not_configured（fail closed，不是空结果）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

BACKEND = Path(__file__).resolve().parents[1]
SIDECAR = BACKEND / "cordis" / "sidecar.mjs"
sys.path.insert(0, str(BACKEND))

from app.tools.search import governance  # noqa: E402

node_required = pytest.mark.skipif(
    not shutil.which("node"), reason="sidecar 需要 Node.js（Windows 上 pycordis 起不来）"
)

# 假 fetch：按 hostname 分发 fixture（fixture 从环境变量传进来，不落盘）。
# 四个 mode 覆盖"正常回页 / 指定状态码 / 永不返回 / 连接失败"。
MOCK_SOURCE = """
const spec = JSON.parse(process.env.CORDIS_TEST_FETCH || "{}");
globalThis.fetch = async (input) => {
  const url = new URL(typeof input === "string" ? input : input.url);
  const rule = spec[url.hostname] || { mode: "fail", detail: "no fixture for " + url.hostname };
  if (rule.mode === "hang") return new Promise(() => {});
  if (rule.mode === "html") return new Response(rule.body, { status: 200 });
  if (rule.mode === "status") return new Response(rule.body || "err", { status: rule.status });
  throw new TypeError("fetch failed: " + (rule.detail || "unreachable"));
};
await import(process.env.CORDIS_TEST_SIDECAR);
"""

HOSTS = {"so_html": "www.so.com", "bing_html": "cn.bing.com", "ddg_html": "html.duckduckgo.com"}


# -- fixture 结果页（结构照抄真实页面，不含网络）-------------------------------

def so_page(*items: tuple[str, str]) -> str:
    """items = [(真实地址, 标题)]；360 的真地址在 data-mdurl 上，href 是站内跳转。"""
    blocks = "".join(
        '<li class="res-list"><h3 class="res-title"><a href="https://www.so.com/link?m=abc" '
        f'data-mdurl="{url}">{title}</a></h3>'
        '<span class="res-list-summary" data-result-summary>summary</span></li>'
        for url, title in items
    )
    return f'<html><body><ul class="result">{blocks}</ul></body></html>'


def bing_page(*items: tuple[str, str]) -> str:
    blocks = "".join(
        f'<li class="b_algo"><h2><a href="{url}">{title}</a></h2><p>snippet</p></li>'
        for url, title in items
    )
    return f"<html><body><ol>{blocks}</ol></body></html>"


def ddg_page(*items: tuple[str, str]) -> str:
    blocks = "".join(
        '<div class="result results_links"><a class="result__a" href="//duckduckgo.com/l/?uddg='
        f'{quote(url, safe="")}">{title}</a><a class="result__snippet">snippet</a></div>'
        for url, title in items
    )
    return f"<html><body>{blocks}</body></html>"


# -- 跑一次真实的 sidecar 调用 -------------------------------------------------

def call_sidecar(
    *,
    engines: str,
    fixtures: dict[str, dict[str, Any]],
    query: str = "turing award 2024",
    max_results: int = 5,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("CORDIS_SEARCH")}
    clean.update(
        {
            "CORDIS_SEARCH_ENGINES": engines,
            "CORDIS_SEARCH_TIMEOUT_MS": "4000",
            "CORDIS_SEARCH_ENGINE_TIMEOUT_MS": "3000",
            "CORDIS_SEARCH_GRACE_MS": "1500",
            "CORDIS_TEST_FETCH": json.dumps(fixtures, ensure_ascii=False),
            "CORDIS_TEST_SIDECAR": SIDECAR.as_uri(),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    clean.update(env or {})

    payload = json.dumps(
        {"id": 1, "tool": "search", "arguments": {"query": query, "max_results": max_results}},
        ensure_ascii=False,
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", MOCK_SOURCE],
        input=(payload + "\n").encode("utf-8"),
        capture_output=True,
        env=clean,
        timeout=90,
    )
    lines = [line for line in proc.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    assert lines, f"sidecar 没有任何协议输出；stderr={proc.stderr.decode('utf-8', 'replace')[:400]}"
    reply = json.loads(lines[-1])
    assert reply.get("ok") is True, f"插件层不该抛错：{reply}"
    return reply["result"]


# -- 1. 去重 ---------------------------------------------------------------

@node_required
def test_same_domain_keeps_at_most_two():
    fixtures = {
        HOSTS["bing_html"]: {
            "mode": "html",
            "body": bing_page(
                ("https://a.example.com/one", "One"),
                ("https://a.example.com/two", "Two"),
                ("https://a.example.com/three", "Three"),
            ),
        }
    }
    result = call_sidecar(engines="bing_html", fixtures=fixtures)

    assert result["ok"] is True
    assert [item["url"] for item in result["results"]] == [
        "https://a.example.com/one",
        "https://a.example.com/two",
    ], "同一域名最多留 2 条：第三条必须被域名上限挡掉"
    assert {item["domain"] for item in result["results"]} == {"example.com"}


@node_required
def test_registrable_domain_groups_subdomains():
    fixtures = {
        HOSTS["bing_html"]: {
            "mode": "html",
            "body": bing_page(
                ("https://news.qq.com/a", "News"),
                ("https://www.qq.com/b", "Portal"),
                ("https://m.qq.com/c", "Mobile"),
            ),
        }
    }
    result = call_sidecar(engines="bing_html", fixtures=fixtures)

    assert len(result["results"]) == 2, "news.qq.com / www.qq.com / m.qq.com 是同一个来源"
    assert {item["domain"] for item in result["results"]} == {"qq.com"}


# -- 2. 跨引擎合并与排序 ----------------------------------------------------

@node_required
def test_cross_engine_url_merges_and_ranks_first():
    fixtures = {
        HOSTS["so_html"]: {
            "mode": "html",
            "body": so_page(
                ("https://alpha.example.org/a", "Alpha A"),
                ("https://shared.example.com/story", "Shared Story"),
            ),
        },
        HOSTS["bing_html"]: {
            "mode": "html",
            "body": bing_page(
                ("https://beta.example.net/b", "Beta B"),
                ("https://shared.example.com/story", "Shared Story"),
            ),
        },
    }
    result = call_sidecar(engines="so_html,bing_html", fixtures=fixtures)

    assert [item["url"] for item in result["results"]] == [
        "https://shared.example.com/story",
        "https://alpha.example.org/a",
        "https://beta.example.net/b",
    ], "跨引擎命中次数是第一排序关键字：被两个引擎同时命中的那条必须排第一"
    top = result["results"][0]
    assert top["cross_engine_hits"] == 2
    assert top["engines"] == ["so_html", "bing_html"], "两个引擎都要如实记在一条结果上"
    assert top["engine"] == "so_html", "正文取优先级更高的引擎那一份"
    assert result["engines"] == ["so_html", "bing_html"]
    assert result["count"] == 3


@node_required
def test_engine_priority_breaks_ties():
    fixtures = {
        HOSTS["so_html"]: {"mode": "html", "body": so_page(("https://so.example.org/1", "So"))},
        HOSTS["bing_html"]: {"mode": "html", "body": bing_page(("https://bing.example.net/1", "Bing"))},
    }
    result = call_sidecar(engines="so_html,bing_html", fixtures=fixtures)

    assert [item["engine"] for item in result["results"]] == ["so_html", "bing_html"], (
        "同分时按引擎优先级（配置顺序）排"
    )


@node_required
def test_ddg_redirect_urls_are_unwrapped():
    fixtures = {
        HOSTS["ddg_html"]: {
            "mode": "html",
            "body": ddg_page(("https://wiki.example.org/os", "Operating System")),
        }
    }
    result = call_sidecar(engines="ddg_html", fixtures=fixtures)

    assert result["results"][0]["url"] == "https://wiki.example.org/os", (
        "uddg= 里的真地址必须解出来，否则同一条结果跨引擎无法合并"
    )


# -- 3. 单引擎失败/超时不影响整体 ------------------------------------------

@node_required
def test_slow_engine_is_skipped_and_ok_stays_true():
    fixtures = {
        HOSTS["so_html"]: {"mode": "html", "body": so_page(("https://so.example.org/1", "So"))},
        HOSTS["ddg_html"]: {"mode": "hang"},  # 本机实测 DuckDuckGo 就是这种 TCP 层常挂
    }
    result = call_sidecar(
        engines="so_html,ddg_html",
        fixtures=fixtures,
        env={"CORDIS_SEARCH_GRACE_MS": "150", "CORDIS_SEARCH_ENGINE_TIMEOUT_MS": "1500"},
    )

    assert result["ok"] is True, "一个引擎挂了不许把整条路判死"
    assert result["engines"] == ["so_html"]
    assert len(result["results"]) == 1
    assert [item["engine"] for item in result["skipped"]] == ["ddg_html"]
    skipped = result["skipped"][0]
    assert skipped["code"] == governance.TIMEOUT
    assert "DuckDuckGo" in skipped["reason"]
    assert result["attempts"] == [{"engine": "ddg_html", "code": governance.TIMEOUT}]
    assert result["latency_ms"] < 1500, "宽限期用完就走，不许白等满单引擎上限"


@node_required
def test_one_failing_engine_does_not_fail_the_channel():
    fixtures = {
        HOSTS["so_html"]: {"mode": "html", "body": so_page(("https://so.example.org/1", "So"))},
        HOSTS["bing_html"]: {"mode": "fail", "detail": "ECONNREFUSED"},
    }
    result = call_sidecar(engines="so_html,bing_html", fixtures=fixtures)

    assert result["ok"] is True
    assert [item["engine"] for item in result["skipped"]] == ["bing_html"]
    assert result["skipped"][0]["code"] == governance.UNREACHABLE
    assert "ECONNREFUSED" in result["skipped"][0]["reason"], "跳过的原因要能看懂，不是空字符串"


# -- 4. 全失败才 ok:false，错误码与 governance 一致 -------------------------

@node_required
@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        ({"mode": "status", "status": 403}, governance.AUTH_FAILED),
        ({"mode": "status", "status": 429}, governance.RATE_LIMITED),
        # governance 只导出四类可降级码；其余（http_error 等）在 providers.py 上是字面量。
        ({"mode": "status", "status": 500}, "search_http_error"),
        ({"mode": "fail", "detail": "getaddrinfo ENOTFOUND"}, governance.UNREACHABLE),
    ],
)
def test_all_engines_failing_is_ok_false_with_governance_codes(rule, expected):
    fixtures = {HOSTS["so_html"]: rule, HOSTS["bing_html"]: rule}
    result = call_sidecar(engines="so_html,bing_html", fixtures=fixtures)

    assert result["ok"] is False
    assert result["error"]["code"] == expected, "错误码必须是 governance.py 那一套"
    assert result["results"] == [], "fail closed：失败时不许有任何结果"
    assert result["engines"] == []
    assert [item["engine"] for item in result["skipped"]] == ["so_html", "bing_html"]
    assert {item["code"] for item in result["skipped"]} == {expected}
    assert "本次检索没有成功" in result["error"]["message"]


@node_required
def test_all_engines_timing_out_is_ok_false_timeout():
    fixtures = {HOSTS["so_html"]: {"mode": "hang"}}
    result = call_sidecar(
        engines="so_html",
        fixtures=fixtures,
        env={"CORDIS_SEARCH_ENGINE_TIMEOUT_MS": "200", "CORDIS_SEARCH_TIMEOUT_MS": "1000"},
    )

    assert result["ok"] is False
    assert result["error"]["code"] == governance.TIMEOUT
    assert result["results"] == []


@node_required
def test_ok_true_payload_shape():
    fixtures = {
        HOSTS["so_html"]: {"mode": "html", "body": so_page(("https://so.example.org/1", "So"))},
        HOSTS["bing_html"]: {"mode": "fail"},
    }
    result = call_sidecar(engines="so_html,bing_html", fixtures=fixtures)

    assert set(result) >= {"ok", "engines", "results", "skipped", "latency_ms"}
    item = result["results"][0]
    assert set(item) >= {"title", "url", "snippet", "engine"}
    assert item["engine"] == "so_html"
    assert isinstance(item["snippet"], str) and item["snippet"]


# -- 5. skipped 结构 -------------------------------------------------------

@node_required
def test_skipped_entries_have_engine_code_reason():
    fixtures = {
        HOSTS["so_html"]: {"mode": "status", "status": 429},
        HOSTS["ddg_html"]: {"mode": "hang"},
        HOSTS["bing_html"]: {"mode": "html", "body": bing_page(("https://b.example.net/1", "B"))},
    }
    result = call_sidecar(
        engines="so_html,ddg_html,bing_html",
        fixtures=fixtures,
        env={"CORDIS_SEARCH_GRACE_MS": "100", "CORDIS_SEARCH_ENGINE_TIMEOUT_MS": "800"},
    )

    assert result["ok"] is True
    assert [item["engine"] for item in result["skipped"]] == ["so_html", "ddg_html"]
    for entry in result["skipped"]:
        assert set(entry) == {"engine", "code", "reason"}
        assert entry["code"].startswith("search_")
        assert entry["reason"].strip()
    assert {item["code"] for item in result["skipped"]} == {governance.RATE_LIMITED, governance.TIMEOUT}


# -- 6. 没有引擎 = fail closed --------------------------------------------

@node_required
def test_no_engine_configured_is_not_configured():
    result = call_sidecar(engines="no_such_engine", fixtures={})

    assert result["ok"] is False
    assert result["error"]["code"] == "search_not_configured"
    assert result["results"] == []


@node_required
def test_hanging_engine_never_stalls_the_protocol():
    """挂死引擎 + 另一个立刻有结果：整次调用必须在宽限期内收口，协议照常应答。"""
    fixtures = {
        HOSTS["bing_html"]: {"mode": "hang"},
        HOSTS["so_html"]: {"mode": "html", "body": so_page(("https://so.example.org/1", "So"))},
    }
    result = call_sidecar(
        engines="bing_html,so_html",
        fixtures=fixtures,
        env={"CORDIS_SEARCH_GRACE_MS": "100", "CORDIS_SEARCH_ENGINE_TIMEOUT_MS": "5000"},
    )

    assert result["ok"] is True and result["count"] == 1
    assert result["skipped"][0]["code"] == governance.TIMEOUT
    assert result["latency_ms"] < 1000


@node_required
def test_empty_query_is_a_parameter_error():
    clean = {k: v for k, v in os.environ.items() if not k.startswith("CORDIS_SEARCH")}
    clean.update({"CORDIS_TEST_FETCH": "{}", "CORDIS_TEST_SIDECAR": SIDECAR.as_uri()})
    payload = json.dumps({"id": 7, "tool": "search", "arguments": {"query": "   "}})
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", MOCK_SOURCE],
        input=(payload + "\n").encode("utf-8"),
        capture_output=True,
        env=clean,
        timeout=60,
    )
    reply = json.loads(proc.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    assert reply["ok"] is False and reply["id"] == 7
    assert "query" in reply["error"]
