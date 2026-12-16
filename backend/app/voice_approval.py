"""外呼授权令牌（契约 v1.8 §3.9）：HMAC-SHA256，无共享状态。

为什么不是一张服务端"授权表"：令牌必须能被**插件进程**独立校验 —— 打电话的是 MCP 子进程，
它跟后端不共享内存，只共享一个环境变量里的密钥。于是令牌自带全部事实
（`to` / `brief_hash` / `exp` / `nonce` / `sid`），签名保住完整性，`exp` 保住时效，
`nonce` 由插件侧记住"用过"来保一次性，`sid`（契约 v1.8.1）保住"这通电话属于哪个会话"——
插件靠它把通话事件回报到该会话的 SSE 流，而不是广播给所有人。

本模块**不 import FastAPI**：路由层拿它签发，P1 的 voice server 可以原样复制这段校验逻辑
（校验规则见 `VoiceApprover.verify`，逐条对应契约里的"签名 / exp / to 一致 / nonce 未用过"，
任一失败都不许拨号）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Callable, Mapping

TOKEN_VERSION = "v1"
# 契约写死的有效期：前端点"拨"之后 120 秒内必须真的拨出去。
TTL_SECONDS = 120.0
# 允许的时钟偏移（毫秒级误差 + 网络往返，不给人留试探空间）。
CLOCK_SKEW_SECONDS = 5.0

ERROR_SIGNATURE = "bad_signature"
ERROR_MALFORMED = "malformed_token"
ERROR_EXPIRED = "expired"
ERROR_TOO_LONG = "ttl_too_long"
ERROR_TO_MISMATCH = "to_mismatch"
ERROR_NONCE_REUSED = "nonce_reused"
ERROR_NO_SECRET = "no_secret"


class VoiceApprovalError(RuntimeError):
    """结构化失败：`code` 给调用方判断，`message` 给人看。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def normalize_number(value: object) -> str:
    """白名单比对用的号码形状：去掉空格/横线/括号，保留前导 `+`（`+86 138-0000-0000` → `+8613800000000`）。"""
    text = str(value or "").strip()
    plus = text.startswith("+")
    digits = "".join(char for char in text if char.isdigit())
    return ("+" + digits) if plus else digits


def brief_hash(brief: Mapping[str, Any] | None) -> str:
    """简报的稳定指纹：键排序 + 紧凑分隔符，同一个 brief 永远同一个哈希。"""
    canonical = json.dumps(dict(brief or {}), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class VoiceApprover:
    """签发 + 校验。一个进程一个实例；`used` 只存在内存里，够用（令牌本来只有 120 秒寿命）。"""

    def __init__(
        self,
        secret: str | None,
        *,
        ttl: float = TTL_SECONDS,
        clock: Callable[[], float] = time.time,
        allowed_numbers: tuple[str, ...] = (),
    ) -> None:
        self.secret = (secret or "").strip() or None
        self.ttl = float(ttl)
        self.clock = clock
        self.allowed_numbers = tuple(allowed_numbers)
        self._used: dict[str, float] = {}

    # -- 白名单 --------------------------------------------------------
    def number_allowed(self, to: object) -> bool:
        """空白名单 = 全部拒绝（契约：宁可打不出去，也不要悄悄放开）。"""
        wanted = normalize_number(to)
        return bool(wanted) and wanted in {normalize_number(item) for item in self.allowed_numbers}

    # -- 签发 ----------------------------------------------------------
    def issue(self, session_id: str, to: str, brief: Mapping[str, Any] | None) -> dict[str, Any]:
        """Mint one token for ONE dialing session.

        `sid` (契约 v1.8.1) is what makes a call belong to a session: the plugin reads it back out
        of the token and reports every call event to `POST /internal/call-events` with it, so the
        frames land in that one session's SSE stream instead of being broadcast. A token without a
        session would leave the plugin with nowhere honest to report to, hence it is required here.
        """
        if not self.secret:
            raise VoiceApprovalError(ERROR_NO_SECRET, "VOICE_APPROVAL_SECRET is not configured")
        sid = str(session_id or "").strip()
        if not sid:
            raise VoiceApprovalError(ERROR_MALFORMED, "session_id is required to issue a token")
        number = str(to or "").strip()
        if not normalize_number(number):
            raise VoiceApprovalError(ERROR_MALFORMED, "to must be a phone number")
        now = int(self.clock())
        payload = {
            "to": number,
            "brief_hash": brief_hash(brief),
            "exp": now + int(self.ttl),
            "nonce": secrets.token_hex(8),
            "sid": sid,
        }
        segment = _b64e(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        signature = _b64e(hmac.new(self.secret.encode("utf-8"), segment.encode("ascii"), hashlib.sha256).digest())
        return {
            "token": f"{TOKEN_VERSION}.{segment}.{signature}",
            "expires_at": payload["exp"],
            "to": number,
            "brief_hash": payload["brief_hash"],
        }

    # -- 校验 ----------------------------------------------------------
    def _sign(self, segment: str) -> str:
        return _b64e(hmac.new(self.secret.encode("utf-8"), segment.encode("ascii"), hashlib.sha256).digest())

    def _decode(self, token: str) -> tuple[dict[str, Any], str]:
        parts = str(token or "").split(".")
        if len(parts) != 3 or parts[0] != TOKEN_VERSION:
            raise VoiceApprovalError(ERROR_MALFORMED, "token is not a v1 approval token")
        _, segment, signature = parts
        if not self.secret:
            raise VoiceApprovalError(ERROR_NO_SECRET, "VOICE_APPROVAL_SECRET is not configured")
        if not hmac.compare_digest(self._sign(segment), signature):
            raise VoiceApprovalError(ERROR_SIGNATURE, "signature mismatch")
        try:
            payload = json.loads(_b64d(segment).decode("utf-8"))
        except (ValueError, TypeError) as exc:
            raise VoiceApprovalError(ERROR_MALFORMED, f"payload is not JSON: {exc}") from exc
        if not isinstance(payload, dict) or not {"to", "brief_hash", "exp", "nonce"} <= set(payload):
            raise VoiceApprovalError(ERROR_MALFORMED, "payload is missing required fields")
        return payload, segment

    def verify(
        self,
        token: str,
        *,
        to: str | None = None,
        brief: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """校验签名 / 时效 / 号码 / 简报 / 一次性；成功返回令牌自带的载荷（并记下 nonce）。"""
        payload, _ = self._decode(token)
        moment = self.clock() if now is None else float(now)
        exp = float(payload.get("exp") or 0)
        if exp <= moment:
            raise VoiceApprovalError(ERROR_EXPIRED, f"token expired at {int(exp)}")
        if exp > moment + self.ttl + CLOCK_SKEW_SECONDS:
            raise VoiceApprovalError(ERROR_TOO_LONG, "token lifetime exceeds the allowed TTL")
        if to is not None and normalize_number(to) != normalize_number(payload["to"]):
            raise VoiceApprovalError(ERROR_TO_MISMATCH, "token is bound to a different number")
        if brief is not None and brief_hash(brief) != payload["brief_hash"]:
            raise VoiceApprovalError(ERROR_SIGNATURE, "brief does not match the signed hash")
        nonce = str(payload["nonce"])
        self._prune(moment)
        if nonce in self._used:
            raise VoiceApprovalError(ERROR_NONCE_REUSED, "token has already been used")
        self._used[nonce] = exp
        sid = payload.get("sid")
        return {
            "to": str(payload["to"]),
            "brief_hash": str(payload["brief_hash"]),
            "exp": int(exp),
            "nonce": nonce,
            # Old (v1.8) tokens carry no sid; they still verify, and the caller sees None rather
            # than a fabricated session id.
            "sid": sid.strip() if isinstance(sid, str) and sid.strip() else None,
        }

    def _prune(self, moment: float) -> None:
        for nonce in [key for key, exp in self._used.items() if exp <= moment]:
            self._used.pop(nonce, None)
