"""外呼授权令牌（HMAC-SHA256 + 一次性 nonce）—— 契约 §3.9 的校验侧。

后端**签发**、插件**校验**，两侧必须逐字节一致，所以格式在这里钉死：

    v1.<payload_b64>.<sig_b64>

* `payload_b64` = `urlsafe_b64(json_bytes).rstrip("=")`，`json_bytes` 是
  `{"to":…, "brief_hash":…, "exp":…, "nonce":…, "sid":…}` 的 UTF-8 JSON
  （`sid` 是契约 v1.8.1 新增的会话归属，**可选**：旧令牌没有它，验签照样通过，只是
  `Grant.sid is None` 且不上报事件）；
* `sig_b64` = `urlsafe_b64(HMAC_SHA256(secret, payload_b64.encode("ascii"))).rstrip("=")`，
  **签名对象是 payload_b64 这段 ASCII 文本本身**，不是解码后的 JSON。校验侧因此不需要"重新序列化
  payload 再比签名"——「签名前先规范化 JSON」是这类令牌最常见的跨实现不一致来源（键序、空格、Unicode 转义写法任何一个不同，签名就对不上，而两边都觉得自己没错）；
* `exp` 是 Unix 秒；120 秒有效期由签发侧掌握，这里只判"过期了没有"；
* `nonce` 一次性：`NonceStore` 记住用过的 1000 个，重复出现直接拒绝。

**无 `VOICE_APPROVAL_SECRET` 时一律拒绝（fail closed）**：宁可这次拨不出去，也不能因为少了一个
环境变量就把"人人可拨"变成默认行为。空字符串、纯空白同样算"没配"。

错误码（`ApprovalError.code`，直接进 MCP 的结构化错误，调用方可以据此分支）：

    secret_missing / token_missing / token_malformed / payload_invalid /
    signature_invalid / expired / to_mismatch / nonce_reused
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Mapping

#: 只写 stderr（MCP 的协议通道是 stdout，一个字节都不许往那里多写）。
_log = logging.getLogger(__name__)

SECRET_ENV = "VOICE_APPROVAL_SECRET"
TOKEN_PREFIX = "v1"
#: 契约 §3.9 的有效期，只用于**签发侧**（make_token 的默认 exp）；校验侧不自己造有效期。
TOKEN_TTL_SECONDS = 120
#: 已用 nonce 的记忆容量（契约：内存 LRU 1000）。
NONCE_CAPACITY = 1000

CODE_SECRET_MISSING = "secret_missing"
CODE_TOKEN_MISSING = "token_missing"
CODE_TOKEN_MALFORMED = "token_malformed"
CODE_PAYLOAD_INVALID = "payload_invalid"
CODE_SIGNATURE_INVALID = "signature_invalid"
CODE_EXPIRED = "expired"
CODE_TO_MISMATCH = "to_mismatch"
CODE_NONCE_REUSED = "nonce_reused"


class ApprovalError(Exception):
    """令牌不被接受。code 是稳定的机器分支点，message 是给人看的一句话。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True, slots=True)
class Grant:
    """一份校验通过的授权。payload 保留原样，签发侧加字段不影响这里。"""

    to: str
    brief_hash: str
    exp: int
    nonce: str
    payload: Mapping[str, Any]
    #: 契约 v1.8.1：发起这次外呼的会话 id。旧令牌（无 `sid`）验签照样通过，这里是 None。
    sid: str | None = None

    @property
    def seconds_left(self) -> int:
        return max(0, int(self.exp - time.time()))


# --------------------------------------------------------------------------- 编码
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def normalize_number(raw: Any) -> str:
    """把号码收敛成可比对的形状：只留数字与前导 +（去掉空格/横线/括号）。

    `to` 的比对必须两侧都用它 —— 否则 `+86 138-0000-0000` 与 `+8613800000000`
    明明是同一个号，校验出来却是"号码不一致"。
    """
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    plus = text.startswith("+")
    digits = "".join(ch for ch in text if ch.isdigit())
    return ("+" if plus else "") + digits


def brief_hash(brief: Any) -> str:
    """`brief` 的稳定指纹（`sha256:<hex>`）：键排序 + 紧凑分隔符，跨实现可复算。"""
    payload = json.dumps(brief if brief is not None else {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- nonce
class NonceStore:
    """已用 nonce 的定容 LRU（默认 1000）。只记"用过"，不记是谁用的。

    `use()` 是唯一入口，语义是"若新鲜则记账并返回 True，用过则返回 False"——判重与记账
    必须是同一个原子动作，分成 `seen()` + `mark()` 两步就会在并发下发同一枚令牌两次。
    """

    def __init__(self, capacity: int = NONCE_CAPACITY) -> None:
        self.capacity = max(1, int(capacity))
        self._used: "OrderedDict[str, float]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._used)

    def seen(self, nonce: str) -> bool:
        return nonce in self._used

    def use(self, nonce: str) -> bool:
        if nonce in self._used:
            self._used.move_to_end(nonce)
            return False
        self._used[nonce] = time.time()
        while len(self._used) > self.capacity:
            self._used.popitem(last=False)
        return True

    def clear(self) -> None:
        self._used.clear()


# --------------------------------------------------------------------------- 签发
def secret_from_env(env: Mapping[str, str] | None = None) -> str | None:
    """读 `VOICE_APPROVAL_SECRET`；缺失/空白/全空白一律当"没配"（None）。"""
    raw = env.get(SECRET_ENV) if env is not None else os.getenv(SECRET_ENV)
    text = raw.strip() if isinstance(raw, str) else ""
    return text or None


def sign(secret: str, payload_b64: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64e(digest)


def make_token(
    secret: str,
    *,
    to: str,
    brief_hash_value: str | None = None,
    exp: int | None = None,
    nonce: str | None = None,
    brief: Any = None,
    sid: str | None = None,
) -> str:
    """签发一枚令牌（验收脚本与后端 `POST /voice/approval` 共用同一条代码路径）。

    `sid` 是契约 v1.8.1 的会话归属：给了才写进 payload —— 旧形状的令牌（无 `sid`）必须仍然
    能被签发出来，兼容性测试才有东西可测。
    """
    if not isinstance(secret, str) or not secret.strip():
        raise ApprovalError(CODE_SECRET_MISSING, "签发令牌需要 VOICE_APPROVAL_SECRET")

    payload = {
        "to": to,
        "brief_hash": brief_hash_value if brief_hash_value is not None else brief_hash(brief),
        "exp": int(exp if exp is not None else time.time() + TOKEN_TTL_SECONDS),
        "nonce": nonce or secrets.token_hex(8),
    }
    clean_sid = sid.strip() if isinstance(sid, str) else ""
    if clean_sid:
        payload["sid"] = clean_sid
    payload_b64 = _b64e(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return f"{TOKEN_PREFIX}.{payload_b64}.{sign(secret, payload_b64)}"


# --------------------------------------------------------------------------- 校验
def verify_token(
    token: Any,
    *,
    to: str | None = None,
    now: float | None = None,
    secret: str | None = None,
) -> Grant:
    """验签 + 判 exp + 比 to。**不消费 nonce**（消费在 approve()，因为要等前面全过）。"""
    resolved_secret = secret.strip() if isinstance(secret, str) and secret.strip() else None
    if resolved_secret is None:
        raise ApprovalError(
            CODE_SECRET_MISSING,
            f"未配置 {SECRET_ENV}，一律拒绝外呼（fail closed）。",
        )

    text = token.strip() if isinstance(token, str) else ""
    if not text:
        raise ApprovalError(CODE_TOKEN_MISSING, "initiate_call 必须带 approval_token 参数（后端签发的一次性令牌）。")

    parts = text.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        raise ApprovalError(
            CODE_TOKEN_MALFORMED,
            f"令牌格式不对：应为 {TOKEN_PREFIX}.<payload_b64>.<sig_b64>，收到 {len(parts)} 段。",
        )
    _, payload_b64, sig_b64 = parts
    if not payload_b64 or not sig_b64:
        raise ApprovalError(CODE_TOKEN_MALFORMED, "令牌的 payload 或签名段为空。")

    expected = sign(resolved_secret, payload_b64)
    if not hmac.compare_digest(expected, sig_b64):
        raise ApprovalError(CODE_SIGNATURE_INVALID, "令牌签名不匹配（密钥不对或被改过），不拨号。")

    try:
        payload = json.loads(_b64d(payload_b64).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ApprovalError(CODE_PAYLOAD_INVALID, f"令牌载荷无法解析：{exc}") from exc
    if not isinstance(payload, dict):
        raise ApprovalError(CODE_PAYLOAD_INVALID, "令牌载荷不是 JSON 对象。")

    grant_to = payload.get("to")
    grant_hash = payload.get("brief_hash")
    nonce = payload.get("nonce")
    exp = payload.get("exp")
    if not isinstance(grant_to, str) or not grant_to.strip():
        raise ApprovalError(CODE_PAYLOAD_INVALID, "令牌载荷缺少 to。")
    if not isinstance(grant_hash, str) or not grant_hash.strip():
        raise ApprovalError(CODE_PAYLOAD_INVALID, "令牌载荷缺少 brief_hash。")
    if not isinstance(nonce, str) or not nonce.strip():
        raise ApprovalError(CODE_PAYLOAD_INVALID, "令牌载荷缺少 nonce（一次性令牌必须有 nonce）。")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        raise ApprovalError(CODE_PAYLOAD_INVALID, f"令牌载荷的 exp 不是数字：{exp!r}")

    current = float(now if now is not None else time.time())
    if float(exp) <= current:
        raise ApprovalError(CODE_EXPIRED, f"令牌已过期（exp={int(exp)}，现在={int(current)}），请重新授权。")

    if to is not None:
        wanted = normalize_number(to)
        got = normalize_number(grant_to)
        if not wanted or got != wanted:
            raise ApprovalError(
                CODE_TO_MISMATCH,
                f"令牌号码与实拨号码不一致：令牌 to={grant_to!r}，本次 to={to!r}。",
            )

    # 契约 v1.8.1：旧令牌没有 sid —— 验签照过，但调用方必须知道"这通电话没有会话归属"，
    # 于是这里返回 None 并留一条 warning，而不是猜一个会话 id 出来。
    raw_sid = payload.get("sid")
    sid = raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None
    if sid is None:
        _log.warning(
            "approval token carries no sid（契约 v1.8.1 之前签发的旧令牌）：这通电话的事件不会上报"
            "到任何会话，只写本地 JSONL。收到 %r 字段。",
            "sid" if "sid" in payload else "无 sid",
        )

    return Grant(
        to=grant_to,
        brief_hash=grant_hash,
        exp=int(exp),
        nonce=nonce.strip(),
        payload=payload,
        sid=sid,
    )


def approve(
    token: Any,
    *,
    to: str | None = None,
    now: float | None = None,
    secret: str | None = None,
    nonces: NonceStore | None = None,
) -> Grant:
    """完整准入：验签 → exp → to → nonce 一次性。nonce 只在**前面全过**之后才被消费。"""
    grant = verify_token(token, to=to, now=now, secret=secret)
    if nonces is not None and not nonces.use(grant.nonce):
        raise ApprovalError(CODE_NONCE_REUSED, f"这枚令牌已经用过了（nonce={grant.nonce}），一次性令牌不能重放。")
    return grant


__all__ = [
    "ApprovalError",
    "CODE_EXPIRED",
    "CODE_NONCE_REUSED",
    "CODE_PAYLOAD_INVALID",
    "CODE_SECRET_MISSING",
    "CODE_SIGNATURE_INVALID",
    "CODE_TOKEN_MALFORMED",
    "CODE_TOKEN_MISSING",
    "CODE_TO_MISMATCH",
    "Grant",
    "NONCE_CAPACITY",
    "NonceStore",
    "SECRET_ENV",
    "TOKEN_PREFIX",
    "TOKEN_TTL_SECONDS",
    "approve",
    "brief_hash",
    "make_token",
    "normalize_number",
    "secret_from_env",
    "sign",
    "verify_token",
]
