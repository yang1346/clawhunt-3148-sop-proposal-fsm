"""资源注册表：把「一台状态机 + 一张 ORM 表 + 一张审计表」粘成一个 API 资源。

一个 :class:`ResourceSpec` 就完整描述了一个有状态的资源：

* 表与 pydantic 模型（结构）；
* :class:`fsm.Machine`（行为）；
* 审计表的列名（工单把自由文本列叫 ``note``，列名必须与工单一致，所以映射放在这里）；
* 列表接口允许的过滤字段（工单要求 ``template_id/status/priority/site_id`` 四个）；
* 流转成功后的旁路列维护（``reviewer_id`` / ``decision_note`` / ``target_version_no``）；
* 状态机需要的库内事实（``build_context``：谁是该模板的 SOP 负责人、调用人是谁）。

``app/routers/sop_proposals.py`` 是通用路由；换一个资源只需换一份 spec。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import SopProposal, SopProposalEvent, SopTemplateOwner, as_utc
from app.schemas import SopProposalCreate, SopProposalOut, SopProposalPatch
from fsm import Machine
from machines import SOP_PROPOSAL

__all__ = [
    "ResourceSpec",
    "RESOURCES",
    "get_spec",
    "map_audit_rows",
    "next_seq",
    "template_owner_index",
    "build_sop_context",
    "sop_before_transition",
]


# --------------------------------------------------------------------------------------
# S3-SOP 接口桩：模板 → SOP 负责人
# --------------------------------------------------------------------------------------
def template_owner_index(session: Session, *, org_id: str) -> dict[str, set[str]]:
    """返回 ``{template_id: {actor_id, ...}}``，只含 ``org_id`` 范围内的归属。

    这是**唯一**一个「谁是该模板负责人」的读取点。接真实 S3-SOP 时把本函数换成一次
    远程查询即可（返回结构保持不变）；状态机守卫只消费这个映射。

    组织级的 ``role="admin"`` 收编行会展开到该组织下**所有模板**（兜底负责人）。
    """
    stmt = select(SopTemplateOwner).where(SopTemplateOwner.org_id == org_id)
    explicit: dict[str, set[str]] = {}
    org_level: set[str] = set()
    for row in session.execute(stmt).scalars():
        if row.template_id == "*":
            org_level.add(row.actor_id)
        else:
            explicit.setdefault(row.template_id, set()).add(row.actor_id)
    if org_level:
        owners = dict(explicit)
        # 通配行同样对「尚未单独配置负责人」的模板生效：调用方按需再合并。
        owners["*"] = set(org_level)
        return owners
    return explicit


# --------------------------------------------------------------------------------------
# Context / side-column hooks
# --------------------------------------------------------------------------------------
def build_sop_context(
    session: Session, row: SopProposal, principal: Any, body: Mapping[str, Any]
) -> dict[str, Any]:
    """组装状态机守卫需要的库内事实（状态机本身不做 I/O）。

    键
    --
    ``actor_id``         当前调用人
    ``is_admin``         调用人是否持有 ``admin`` 角色（提交人动作的代操作豁免）
    ``submitter_id``     提案的提交人
    ``template_id``      提案所属模板
    ``template_owners``  ``{template_id: {actor_id, ...}}``，已展开组织级兜底负责人

    注意 ``template_owners`` 里也包含**提案将要切到**的模板（``body["template_id"]``），
    因为 PATCH 允许改 ``template_id``，改完再流转时审核的必须是新模板的负责人。
    """
    owners = template_owner_index(session, org_id=row.org_id)
    fallback = owners.pop("*", set())
    merged: dict[str, set[str]] = {
        template_id: set(actor_ids) for template_id, actor_ids in owners.items()
    }
    relevant = {str(row.template_id)}
    if body.get("template_id"):
        relevant.add(str(body["template_id"]))
    for template_id in relevant:
        merged.setdefault(template_id, set()).update(fallback)
    return {
        "actor_id": principal.actor_id,
        "is_admin": "admin" in principal.roles,
        "submitter_id": row.submitter_id,
        "template_id": row.template_id,
        "template_owners": merged,
    }


def sop_before_transition(
    session: Session,
    row: SopProposal,
    action: str,
    new_status: str,
    body: Mapping[str, Any],
    now: datetime,
    actor_id: str | None = None,
) -> None:
    """流转成功后的旁路列维护（与状态更新在同一事务里）。

    * ``start_review`` / ``accept`` / ``reject`` / ``needs_revision`` /
      ``schedule`` / ``release``：记 ``reviewer_id``（即执行该动作的人）；
    * 决策类动作（``accept`` / ``reject`` / ``needs_revision``）：把请求体 ``note``
      落到 ``decision_note``；
    * ``schedule``：写入绑定的 ``target_version_no``；
    * 提交人动作（``submit`` / ``resubmit`` / ``withdraw``）不动旁路列。
    """
    if action in {"start_review", "accept", "reject", "needs_revision", "schedule", "release"}:
        if actor_id:
            row.reviewer_id = actor_id
    if action in {"accept", "reject", "needs_revision"}:
        note = body.get("note")
        if isinstance(note, str) and note.strip():
            row.decision_note = note.strip()
    if action == "schedule":
        value = body.get("target_version_no")
        if isinstance(value, int) and not isinstance(value, bool):
            row.target_version_no = value


@dataclass(frozen=True, slots=True)
class ResourceSpec:
    """通用路由暴露一个有状态资源所需的全部信息。

    Attributes
    ----------
    name:
        URL 片段，例如 ``"sop-proposals"``。
    model:
        资源主表的 ORM 模型。
    create_model / patch_model / out_model:
        pydantic 模型。
    machine:
        驱动 ``status`` 列的声明式状态机。
    audit_model:
        审计表模型。
    audit_fk_field:
        审计表指向主表的外键列名（``proposal_id``）。
    audit_note_field:
        存自由文本的列名（``note``）。
    status_field:
        ``status`` 列名。
    list_filters:
        列表接口允许的额外过滤参数 → 列名（工单的四个过滤条件）。
    build_context:
        ``(session, row, principal, body) -> {守卫需要的库内事实}``。
    before_transition:
        流转被接受后维护旁路列的钩子（``reviewer_id`` / ``decision_note`` /
        ``target_version_no``）。
    """

    name: str
    model: type
    create_model: type
    patch_model: type
    out_model: type
    machine: Machine
    audit_model: type
    audit_fk_field: str
    audit_note_field: str
    title_field: str = "title"
    status_field: str = "status"
    list_filters: Mapping[str, str] = field(default_factory=dict)
    build_context: (
        Callable[[Session, Any, Any, Mapping[str, Any]], dict[str, Any]] | None
    ) = None
    before_transition: (
        Callable[..., None] | None
    ) = None

    def site_id_for(self, body: Mapping[str, Any] | None, principal_site: str | None) -> str | None:
        """解析站点范围：创建时先看请求体，其次看主体的站点头。"""
        if body and body.get("site_id"):
            return str(body["site_id"])
        return principal_site


RESOURCES: Final[dict[str, ResourceSpec]] = {
    "sop-proposals": ResourceSpec(
        name="sop-proposals",
        model=SopProposal,
        create_model=SopProposalCreate,
        patch_model=SopProposalPatch,
        out_model=SopProposalOut,
        machine=SOP_PROPOSAL,
        audit_model=SopProposalEvent,
        audit_fk_field="proposal_id",
        audit_note_field="note",
        # 工单：GET /api/sop-proposals?template_id=&status=&priority=&site_id=&page=&page_size=
        list_filters={
            "template_id": "template_id",
            "status": "status",
            "priority": "priority",
            "site_id": "site_id",
        },
        build_context=build_sop_context,
        before_transition=sop_before_transition,
    ),
}


def get_spec(name: str) -> ResourceSpec:
    """按 URL 片段取资源定义。"""
    return RESOURCES[name]


def map_audit_rows(rows: list[Any], spec: ResourceSpec) -> list[dict[str, Any]]:
    """把审计 ORM 行投影成线上形态（列名 → 响应字段）。

    不同工单把自由文本列叫 ``note`` 或 ``comment``；API 只暴露一种字段名 ``note``，
    这段映射是唯一做翻译的地方。
    """
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append(
            {
                "seq": row.seq,
                "from_status": row.from_status,
                "to_status": row.to_status,
                "action": row.action,
                "actor_id": row.actor_id,
                "note": getattr(row, spec.audit_note_field, None),
                "created_at": as_utc(row.created_at),
            }
        )
    return out


def next_seq(session: Session, spec: ResourceSpec, resource_id: str) -> int:
    """返回该资源的下一个审计序号（``COALESCE(MAX(seq), 0) + 1``）。

    在 PostgreSQL 上，本调用必须处在守护状态更新的同一个 ``SELECT ... FOR UPDATE``
    锁里（见 ``app/services.py``）；SQLite 全局串行化写入，同样的代码在那里无需锁也安全，
    另有 ``UNIQUE(proposal_id, seq)`` 兜底。
    """
    stmt = select(func.coalesce(func.max(spec.audit_model.seq), 0)).where(
        getattr(spec.audit_model, spec.audit_fk_field) == resource_id
    )
    return int(session.execute(stmt).scalar_one()) + 1
