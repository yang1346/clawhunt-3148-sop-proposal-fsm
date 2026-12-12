"""Pydantic v2 请求 / 响应模型（工单 3148）。

工单的 422 契约是 *按 JSON Schema 校验不通过 → 422*。本模块实现**结构层**校验，
``machines.validate_schedule`` 实现**语义层**校验，两层失败都返回同一种 422 信封：

    {"error": {"code": "SCHEMA_VALIDATION_ERROR" | "FSM_INVALID_PAYLOAD",
               "message": "...", "details": {"errors": [...]}}}

金额（``estimate_fen``）声明为 strict ``int``：JSON 浮点 ``120.5`` 不会在边缘被悄悄
取整，而是直接 422——「金额一律以分存整数」由 schema 本身兜住。

``payload`` 字段按 S6-SOPR-012 的 JSON Schema 校验。该 Schema 原文由兄弟工单提供；
本单实现它**确定**的部分（允许的键集合、各键类型、标签数量上限），并在
``README.md``「对接点」里写清替换位置——真实 Schema 到位后只需换掉
:func:`validate_payload_document` 一个函数，错误信封不用改。
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

from money import MAX_CENTS, require_cents

__all__ = [
    "Cents",
    "TransitionRequest",
    "TransitionResponse",
    "AuditEventOut",
    "SopProposalCreate",
    "SopProposalPatch",
    "SopProposalOut",
    "PageEnvelope",
    "PRIORITIES",
    "validate_payload_document",
    "PAYLOAD_ALLOWED_KEYS",
]

#: 整数分，strict：浮点或数字字符串一律 422。
Cents = Annotated[int, Field(strict=True, ge=-MAX_CENTS, le=MAX_CENTS)]

#: 提案优先级枚举（列表接口的 ``priority`` 过滤参数只接受这四个值）。
PRIORITIES: tuple[str, ...] = ("low", "medium", "high", "urgent")

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]

#: S6-SOPR-012 允许的 payload 键（其余键视为 Schema 违规 → 422）。
PAYLOAD_ALLOWED_KEYS: tuple[str, ...] = (
    "problem",
    "root_cause",
    "proposal",
    "expected_benefit",
    "tags",
    "affected_steps",
)

_STRING_PAYLOAD_KEYS = ("problem", "root_cause", "proposal", "expected_benefit")
_LIST_PAYLOAD_KEYS = ("tags", "affected_steps")


def validate_payload_document(value: Any) -> dict[str, Any]:
    """校验 ``payload`` 子文档（S6-SOPR-012 JSON Schema 的确定部分）。

    规则
    ----
    * 必须是对象；允许的键见 :data:`PAYLOAD_ALLOWED_KEYS`；
    * ``problem`` / ``root_cause`` / ``proposal`` / ``expected_benefit`` 必须是字符串；
    * ``tags`` / ``affected_steps`` 必须是字符串数组（长度 ≤ 20，单元素 ≤ 64 字符）；
    * ``problem`` 为必填（工单要求提案必须描述「问题」）。

    Raises
    ------
    ValueError
        任意一条不满足；消息直接进 422 信封，便于前端定位字段。
    """
    if not isinstance(value, dict):
        raise ValueError("payload 必须是 JSON 对象")
    unknown = sorted(set(value) - set(PAYLOAD_ALLOWED_KEYS))
    if unknown:
        raise ValueError(f"payload 包含未定义字段：{unknown}")
    if "problem" not in value:
        raise ValueError("payload.problem 为必填字段")
    for key in _STRING_PAYLOAD_KEYS:
        if key in value and not isinstance(value[key], str):
            raise ValueError(f"payload.{key} 必须为字符串")
        if key in value and len(str(value[key])) > 4000:
            raise ValueError(f"payload.{key} 超过 4000 字符")
    for key in _LIST_PAYLOAD_KEYS:
        if key in value:
            items = value[key]
            if not isinstance(items, list) or any(not isinstance(i, str) for i in items):
                raise ValueError(f"payload.{key} 必须为字符串数组")
            if len(items) > 20:
                raise ValueError(f"payload.{key} 最多 20 项")
            if any(len(i) > 64 for i in items):
                raise ValueError(f"payload.{key} 单元素不得超过 64 字符")
    return dict(value)


class _Strict(BaseModel):
    """基类：拒绝未声明字段（拼写错误不会静默变成 no-op）。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# --------------------------------------------------------------------------------------
# 流转
# --------------------------------------------------------------------------------------
class TransitionRequest(_Strict):
    """``POST /api/sop-proposals/{id}/transitions`` 的请求体：``{action, note}``。

    ``target_version_no`` 是 ``accepted → scheduled`` 的绑定目标版本号，工单要求
    「scheduled（绑定目标版本号）」，因此该动作必须带它（缺失 → 422）。
    """

    action: Key
    note: ShortText | None = None
    target_version_no: int | None = Field(default=None, strict=True, ge=1)

    def machine_payload(self) -> dict[str, Any]:
        """交给状态机校验器 / 守卫的映射。"""
        return self.model_dump(exclude_none=True)


class AuditEventOut(BaseModel):
    """一条审计事件（字段与工单的 ``sop_proposal_event`` 一致）。"""

    model_config = ConfigDict(from_attributes=True)

    seq: int
    from_status: str
    to_status: str
    action: str
    actor_id: str
    note: str | None = None
    created_at: datetime

    @field_validator("created_at", mode="before")
    @classmethod
    def _tz(cls, value: Any) -> Any:
        """给 SQLite 的 naive 时间补上 UTC。"""
        from app.models import as_utc

        return as_utc(value)


class TransitionResponse(BaseModel):
    """一次流转的响应。

    ``replayed`` 为 ``true`` 表示 ``Idempotency-Key`` 命中了此前的相同请求：没有新增
    审计行，``event`` 回放的是原来那条。
    """

    id: str
    status: str
    action: str
    from_status: str
    to_status: str
    replayed: bool = False
    event: AuditEventOut | None = None
    reasons: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------------------
# 提案
# --------------------------------------------------------------------------------------
class SopProposalCreate(_Strict):
    """``POST /api/sop-proposals`` 的请求体。

    ``submitter_id`` 由客户端声明「这是谁提的」；服务端会校验它必须等于调用人
    （提交人只能创建自己的提案），管理员代建时除外。``org_id`` 不在模型里——
    它只来自身份头，写进请求体直接 422。
    """

    title: NonEmpty
    template_id: Key
    body: ShortText = ""
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
    estimate_fen: Cents = 0
    submitter_id: Key
    site_id: Key
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("estimate_fen")
    @classmethod
    def _cents(cls, value: int) -> int:
        """在 schema 里再断言一次整数分契约。"""
        return require_cents(value, field="estimate_fen")

    @field_validator("payload")
    @classmethod
    def _payload(cls, value: dict[str, Any]) -> dict[str, Any]:
        """按 S6-SOPR-012 的 JSON Schema 校验 payload 子文档。"""
        return validate_payload_document(value)


class SopProposalPatch(_Strict):
    """``PATCH /api/sop-proposals/{id}`` 的请求体：只能改状态表允许的字段。"""

    title: NonEmpty | None = None
    body: ShortText | None = None
    priority: Literal["low", "medium", "high", "urgent"] | None = None
    estimate_fen: Cents | None = None
    template_id: Key | None = None
    payload: dict[str, Any] | None = None

    @field_validator("estimate_fen")
    @classmethod
    def _cents(cls, value: int | None) -> int | None:
        """在 schema 里再断言一次整数分契约。"""
        return None if value is None else require_cents(value, field="estimate_fen")

    @field_validator("payload")
    @classmethod
    def _payload(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        """按 S6-SOPR-012 的 JSON Schema 校验 payload 子文档。"""
        return None if value is None else validate_payload_document(value)


class SopProposalOut(BaseModel):
    """提案的序列化形态（金额永远是 ``*_fen`` 整数）。"""

    model_config = ConfigDict(from_attributes=True)

    id: str
    org_id: str
    site_id: str
    status: str
    title: str
    template_id: str
    body: str
    priority: str
    estimate_fen: int
    submitter_id: str
    reviewer_id: str | None = None
    decision_note: str | None = None
    target_version_no: int | None = None
    payload: dict[str, Any]
    created_at: datetime
    created_by: str
    updated_at: datetime
    deleted_at: datetime | None = None


# --------------------------------------------------------------------------------------
# 分页
# --------------------------------------------------------------------------------------
class PageEnvelope(BaseModel):
    """``GET /api/sop-proposals`` 的分页信封。"""

    items: list[Any]
    total: int
    page: int
    page_size: int
    has_next: bool
