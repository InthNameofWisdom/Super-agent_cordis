"""声明式外呼话术（本地外呼演练 P1 · 话术层）。

话术是**数据**，不是代码：一份 `CallScript` 描述"说哪几句、在哪一句之后等按键、按了哪个键跳到哪里、
没人按键怎么办"，`RehearsalRunner` 只负责跑它。这样做的理由：

* 话术可以在本地反复演练（本模块 + `channel.SimulatedChannel`），不需要电话账号；
* 换成 Twilio / SIP 时，改的是 channel 实现，话术一个字都不用动；
* 校验是纯函数，跑一通电话之前就能把"指向不存在的 step"这类错误全部报出来。

校验失败一律抛 CallScriptError，消息里必须带**具体位置**（第几个 step、哪个字段、指向哪个不存在的
id），因为"校验失败"这句话本身没有任何可操作性。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

WAIT_FOR_NONE = "none"
WAIT_FOR_DTMF = "dtmf"
WAIT_FOR_VALUES = (WAIT_FOR_NONE, WAIT_FOR_DTMF)

DEFAULT_TIMEOUT_MS = 5000

#: 显式终止：on_dtmf / on_timeout / on_retry_exhausted / next 指向 "end" 就结束通话。
#: 没有它就做不到"两个分支各自收尾"——不写终止的分支步骤会按声明顺序串成一条链。
END_STEP = "end"


class CallScriptError(ValueError):
    """话术不合法。message 自带位置，step_id / field / target 便于程序化定位。"""

    def __init__(
        self,
        message: str,
        *,
        step_id: str | None = None,
        field_name: str | None = None,
        target: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.step_id = step_id
        self.field = field_name
        self.target = target


@dataclass(frozen=True, slots=True)
class CallStep:
    """一句话术步骤。

    * wait_for="none" —— 说完就走下一句（或结束通话）；
    * wait_for="dtmf" —— 说完等按键：命中 on_dtmf 就跳过去；未匹配的按键 / 静音 / 超时则重放
      retry 次，耗尽后走 on_retry_exhausted（未配置时退 on_timeout，都没配就挂机）；
    * next —— 说完之后去哪。None 表示按声明顺序走下一步（最后一步即结束通话），
      END_STEP（"end"）表示立即结束，其它值是跳转目标。**分支步骤要各自收尾时必须显式写
      next="end"**，否则它会顺着声明顺序继续往下串。
    """

    id: str
    text: str
    wait_for: str = WAIT_FOR_NONE
    timeout_ms: int = DEFAULT_TIMEOUT_MS
    retry: int = 0
    on_dtmf: Mapping[str, str] = field(default_factory=dict)
    on_timeout: str | None = None
    on_retry_exhausted: str | None = None
    #: 说完之后去哪：None = 按声明顺序走下一步（最后一步即结束），"end" = 立即结束，其它 = 跳到该 id。
    next: str | None = None

    def __post_init__(self) -> None:
        # 冻结的 dataclass 也要拿到自己的一份 dict：调用方事后改原对象不能影响已建好的话术。
        object.__setattr__(self, "on_dtmf", dict(self.on_dtmf))


@dataclass(frozen=True, slots=True)
class CallScript:
    """一整套话术：id + 步骤表 + 入口 step id。validate() 通过才算可用。"""

    id: str
    steps: tuple[CallStep, ...]
    start_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "steps", tuple(self.steps))

    # ---- 查询 ---------------------------------------------------------
    def by_id(self) -> dict[str, CallStep]:
        return {step.id: step for step in self.steps}

    def step(self, step_id: str) -> CallStep:
        for step in self.steps:
            if step.id == step_id:
                return step
        raise CallScriptError(
            f"话术 {self.id!r} 里没有 step id={step_id!r}（可用：{sorted(self.by_id())}）",
            field_name="step_id",
            target=step_id,
        )

    # ---- 校验 ---------------------------------------------------------
    def validate(self) -> "CallScript":
        """返回自身，便于 CallScript(...).validate()。第一条不满足的规则就抛错。"""
        if not str(self.id or "").strip():
            raise CallScriptError("CallScript.id 不能为空", field_name="id")
        if not self.steps:
            raise CallScriptError(f"话术 {self.id!r} 没有任何 step", field_name="steps")

        seen: dict[str, int] = {}
        for index, step in enumerate(self.steps):
            where = f"steps[{index}]"
            if not str(step.id or "").strip():
                raise CallScriptError(f"{where}.id 不能为空", field_name="id")
            if step.id in seen:
                raise CallScriptError(
                    f"{where}.id={step.id!r} 与 steps[{seen[step.id]}] 重复（step id 必须唯一）",
                    step_id=step.id,
                    field_name="id",
                    target=step.id,
                )
            seen[step.id] = index

        ids = set(seen)
        for index, step in enumerate(self.steps):
            where = where_of(index, step)
            if not str(step.text or "").strip():
                raise CallScriptError(
                    f"{where}.text 不能为空（每一步都要说点什么）",
                    step_id=step.id,
                    field_name="text",
                )
            if step.wait_for not in WAIT_FOR_VALUES:
                raise CallScriptError(
                    f"{where}.wait_for={step.wait_for!r} 非法，只能是 {list(WAIT_FOR_VALUES)}",
                    step_id=step.id,
                    field_name="wait_for",
                )
            if int(step.timeout_ms) <= 0:
                raise CallScriptError(
                    f"{where}.timeout_ms={step.timeout_ms!r} 必须 > 0",
                    step_id=step.id,
                    field_name="timeout_ms",
                )
            if int(step.retry) < 0:
                raise CallScriptError(
                    f"{where}.retry={step.retry!r} 不能为负",
                    step_id=step.id,
                    field_name="retry",
                )
            for key, target in step.on_dtmf.items():
                if not isinstance(key, str) or len(key) != 1:
                    raise CallScriptError(
                        f"{where}.on_dtmf key={key!r} 必须是单个字符",
                        step_id=step.id,
                        field_name="on_dtmf",
                        target=str(key),
                    )
                if target not in ids:
                    raise CallScriptError(
                        f"{where}.on_dtmf[{key!r}] -> {target!r} 指向不存在的 step id（可用：{sorted(ids)}）",
                        step_id=step.id,
                        field_name="on_dtmf",
                        target=target,
                    )
            for field_name in ("on_timeout", "on_retry_exhausted", "next"):
                target = getattr(step, field_name)
                if target is not None and target not in ids and target != END_STEP:
                    raise CallScriptError(
                        f"{where}.{field_name}={target!r} 指向不存在的 step id（可用：{sorted(ids)}）",
                        step_id=step.id,
                        field_name=field_name,
                        target=target,
                    )

        if self.start_id not in ids:
            raise CallScriptError(
                f"start_id={self.start_id!r} 不存在于 steps（可用：{sorted(ids)}）",
                field_name="start_id",
                target=self.start_id,
            )
        return self

    # ---- 构造 ---------------------------------------------------------
    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CallScript":
        """从 JSON 形状的 dict 建话术（校验通过才返回实例）。"""
        steps = tuple(
            CallStep(
                id=item["id"],
                text=item["text"],
                wait_for=item.get("wait_for", WAIT_FOR_NONE),
                timeout_ms=int(item.get("timeout_ms", DEFAULT_TIMEOUT_MS)),
                retry=int(item.get("retry", 0)),
                on_dtmf=dict(item.get("on_dtmf") or {}),
                on_timeout=item.get("on_timeout"),
                on_retry_exhausted=item.get("on_retry_exhausted"),
                next=item.get("next"),
            )
            for item in data["steps"]
        )
        return cls(id=data["id"], steps=steps, start_id=data["start_id"]).validate()

    def describe(self) -> dict[str, Any]:
        """给人看的形状（verify 脚本打印用）。"""
        return {
            "id": self.id,
            "start_id": self.start_id,
            "steps": [
                {
                    "id": step.id,
                    "wait_for": step.wait_for,
                    "timeout_ms": step.timeout_ms,
                    "retry": step.retry,
                    "on_dtmf": dict(step.on_dtmf),
                    "on_timeout": step.on_timeout,
                    "on_retry_exhausted": step.on_retry_exhausted,
                    "next": step.next,
                }
                for step in self.steps
            ],
        }


def where_of(index: int, step: CallStep) -> str:
    """错误消息里的定位前缀：steps[1](id='menu')。"""
    return f"steps[{index}](id={step.id!r})"


def build_script(script_id: str, start_id: str, steps: Iterable[CallStep]) -> CallScript:
    return CallScript(id=script_id, steps=tuple(steps), start_id=start_id).validate()


__all__ = [
    "CallScript",
    "CallScriptError",
    "CallStep",
    "DEFAULT_TIMEOUT_MS",
    "END_STEP",
    "WAIT_FOR_DTMF",
    "WAIT_FOR_NONE",
    "WAIT_FOR_VALUES",
    "build_script",
    "where_of",
]
