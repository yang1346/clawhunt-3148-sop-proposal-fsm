"""服务层：状态机外面那一层事务边界。

按重要性排序的职责：

1. **加锁 → 判定 → 落库 → 写审计，原子完成**。``apply_transition`` 先按租户取行
   （PostgreSQL 上带 ``SELECT ... FOR UPDATE``），再问状态机，然后在**同一个事务**里
   更新状态、维护旁路列、插入**恰好一条**审计行。任何一步失败整体回滚，
   所以不可能出现「状态改了但没有审计」。
2. **权限的顺序**：状态机先判角色（403），再判 payload（422），最后判守卫（提交人 /
   模板负责人，403）；非法流转（409）在角色检查之前——因为「这个动作在当前状态下
   存不存在」与调用人是谁无关。
3. **租户隔离**：每个查询都从 ``org_id`` 开始（可再按 ``site_id`` 收窄），
   没有任何一条按主键裸取行的路径。
4. **列表过滤**：工单要求的 ``template_id / status / priority / site_id`` 四个过滤条件
   由 :class:`app.resources.ResourceSpec.list_filters` 声明，这里统一落到 SQL。

审计写入时机由本模块决定；事件本身由 :mod:`audit` 定义结构。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from app.deps import Principal
from app.models import as_utc
from app.resources import ResourceSpec, map_audit_rows, next_seq
from audit import verify_chain
from fsm import (
    Forbidden,
    IllegalTransition,
    InvalidPayload,
    Ok,
    Prerequisite,
    compute_idempotency_fingerprint,
    utcnow,
)
from machines import role_gate_precedes_state
from money import require_cents

__all__ = [
    "NotFound",
    "Conflict",
    "TransitionRejected",
    "apply_transition",
    "create_resource",
    "patch_resource",
    "list_resources",
    "get_resource",
    "soft_delete",
    "list_events",
    "verify_resource_chain",
    "count_events",
]


class NotFound(Exception):
    """行不存在**或**属于别的租户 → 404。

    刻意不区分两者：对别的 org 的行返回 403 会泄露 id 是否存在。
    """

    def __init__(self, resource: str, resource_id: str) -> None:
        self.resource = resource
        self.resource_id = resource_id
        super().__init__(f"{resource} {resource_id} not found")


class Conflict(Exception):
    """非流转类冲突（唯一约束、幂等键复用） → 409。"""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


class TransitionRejected(Exception):
    """把 :mod:`fsm` 的类型化失败带到服务层外面。

    路由直接映射 ``outcome.http_status``，所以 409 / 403 / 422 从不靠猜。
    """

    def __init__(
        self,
        outcome: IllegalTransition | Forbidden | InvalidPayload | Prerequisite,
        *,
        current_status: str,
    ) -> None:
        self.outcome = outcome
        self.current_status = current_status
        self.http_status = outcome.http_status
        self.code = outcome.code
        super().__init__(outcome.message)


# --------------------------------------------------------------------------------------
# 查询助手（每一个都带租户范围）
# --------------------------------------------------------------------------------------
def _base_filter(spec: ResourceSpec, principal: Principal, *, include_deleted: bool = False):
    """返回强制租户、站点与软删除范围的 SQLAlchemy 条件。"""
    model = spec.model
    criteria = [model.org_id == principal.org_id]
    if principal.site_id:
        criteria.append(model.site_id == principal.site_id)
    if not include_deleted:
        criteria.append(model.deleted_at.is_(None))
    return criteria


def _fetch(
    session: Session,
    spec: ResourceSpec,
    principal: Principal,
    resource_id: str,
    *,
    for_update: bool = False,
    include_deleted: bool = False,
) -> Any:
    """在调用人的租户范围内取一行，必要时加锁。

    ``with_for_update()`` 在 SQLite 上是 no-op（已如实记录在 README）；在 PostgreSQL 上
    它把并发的两次 ``accept`` 串行化，后到的那次读到**新**状态后就会得到 409，
    而不是重复采纳。
    """
    stmt = (
        select(spec.model)
        .where(spec.model.id == resource_id)
        .where(*_base_filter(spec, principal, include_deleted=include_deleted))
    )
    if for_update and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    try:
        row = session.execute(stmt).scalar_one_or_none()
    except (ValueError, StatementError) as exc:
        # ``UUIDType`` 在 bind 时校验，所以 ``/api/x/not-a-uuid`` 在这里抛错。
        # 格式错误的 id 属于「不存在」，不是 500，也不能暗示换一种格式就能取到。
        raise NotFound(spec.name, resource_id) from exc
    if row is None:
        raise NotFound(spec.name, resource_id)
    return row


def get_resource(
    session: Session, spec: ResourceSpec, principal: Principal, resource_id: str
) -> Any:
    """取一行（不在本租户内则 404）。"""
    return _fetch(session, spec, principal, resource_id)


# --------------------------------------------------------------------------------------
# CRUD
# --------------------------------------------------------------------------------------
def create_resource(
    session: Session,
    spec: ResourceSpec,
    principal: Principal,
    body: Mapping[str, Any],
) -> Any:
    """在 ``spec.machine.initial_state`` 里插入一行。

    ``org_id`` 只来自主体，绝不来自请求体（pydantic 的 ``extra="forbid"`` 会把请求体里的
    ``org_id`` 变成 422）。提交人只能创建自己的提案：``submitter_id`` 必须等于调用人，
    管理员除外（代建）。
    """
    data = dict(body)
    site_id = spec.site_id_for(data, principal.site_id)
    if not site_id:
        raise Conflict(
            "TENANT_SITE_REQUIRED",
            "site_id 必须由请求体或 X-Site-Id 头提供",
            {"field": "site_id"},
        )
    submitter_id = data.get("submitter_id")
    if "admin" not in principal.roles and str(submitter_id) != principal.actor_id:
        raise TransitionRejected(
            Forbidden(
                action="create",
                actor_roles=tuple(sorted(principal.roles)),
                required_roles=("submitter",),
                detail=(
                    f"提交人只能创建自己的提案：submitter_id={submitter_id!r}，"
                    f"当前调用人 {principal.actor_id!r}"
                ),
            ),
            current_status=spec.machine.initial_state,
        )
    data.pop("site_id", None)
    _assert_no_float_values(data)

    model = spec.model
    row = model(
        org_id=principal.org_id,
        site_id=site_id,
        created_by=principal.actor_id,
        **data,
    )
    setattr(row, spec.status_field, spec.machine.initial_state)
    session.add(row)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise Conflict(
            "UNIQUE_CONSTRAINT",
            "违反唯一约束",
            {"error": str(exc.orig).splitlines()[0]},
        ) from exc
    return row


def patch_resource(
    session: Session,
    spec: ResourceSpec,
    principal: Principal,
    resource_id: str,
    body: Mapping[str, Any],
) -> Any:
    """只允许改**当前状态**下状态表声明的可编辑字段。

    可编辑集合不是写死在这里的：它是 ``machine.editable_fields(status)``，来自
    状态表上各条出边声明的 ``editable_fields``。工单那句「仅 draft 与 needs_revision 可改」
    就是这样表达成数据的。别人不能改你的提案（403）。
    """
    row = _fetch(session, spec, principal, resource_id, for_update=True)
    status = getattr(row, spec.status_field)
    _assert_submitter_or_admin(spec, principal, row, action="patch")
    editable = spec.machine.editable_fields(status)
    data = {k: v for k, v in body.items() if v is not None}
    if not data:
        return row
    blocked = sorted(set(data) - set(editable))
    if blocked:
        raise TransitionRejected(
            InvalidPayload(
                action="patch",
                errors=tuple(f"状态 {status} 下字段 {f} 不可修改" for f in blocked),
            ),
            current_status=status,
        )
    _assert_no_float_values(data)
    for key, value in data.items():
        setattr(row, key, value)
    row.updated_at = utcnow()
    session.flush()
    return row


def soft_delete(
    session: Session, spec: ResourceSpec, principal: Principal, resource_id: str
) -> Any:
    """软删除（只写 ``deleted_at``，从不 ``DELETE``），带租户范围。"""
    row = _fetch(session, spec, principal, resource_id, for_update=True)
    if row.deleted_at is None:
        row.deleted_at = utcnow()
        row.updated_at = utcnow()
        session.flush()
    return row


def list_resources(
    session: Session,
    spec: ResourceSpec,
    principal: Principal,
    *,
    filters: Mapping[str, str] | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[Any], int]:
    """分页、带租户范围、排除软删除行的列表。

    ``filters`` 的键必须出现在 ``spec.list_filters`` 里（调用方已经用 FastAPI 的
    ``Query`` 声明过，未知参数进不来）。``site_id`` 过滤只能**收窄**调用人的范围：
    限定站点 A 的人查站点 B 只会得到空页，绝不会拿到 B 的数据。
    """
    criteria = list(_base_filter(spec, principal))
    for name, value in (filters or {}).items():
        if value in (None, ""):
            continue
        column = getattr(spec.model, spec.list_filters[name])
        criteria.append(column == value)

    total = session.execute(
        select(func.count()).select_from(spec.model).where(*criteria)
    ).scalar_one()
    rows = list(
        session.execute(
            select(spec.model)
            .where(*criteria)
            .order_by(spec.model.created_at.desc(), spec.model.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).scalars()
    )
    return rows, int(total)


# --------------------------------------------------------------------------------------
# 审计读取
# --------------------------------------------------------------------------------------
def list_events(
    session: Session, spec: ResourceSpec, principal: Principal, resource_id: str
) -> list[dict[str, Any]]:
    """返回一条资源的审计轨迹（按 seq 升序），先验证租户。"""
    _fetch(session, spec, principal, resource_id)  # 别人的 id 在这里变 404
    rows = list(
        session.execute(
            select(spec.audit_model)
            .where(getattr(spec.audit_model, spec.audit_fk_field) == resource_id)
            .order_by(spec.audit_model.seq)
        ).scalars()
    )
    return map_audit_rows(rows, spec)


def count_events(session: Session, spec: ResourceSpec, resource_id: str) -> int:
    """某条资源的审计行数（测试与 ``verify_chain`` 用）。"""
    return int(
        session.execute(
            select(func.count())
            .select_from(spec.audit_model)
            .where(getattr(spec.audit_model, spec.audit_fk_field) == resource_id)
        ).scalar_one()
    )


def verify_resource_chain(
    session: Session, spec: ResourceSpec, principal: Principal, resource_id: str
) -> list[str]:
    """对一条资源跑 :func:`audit.verify_chain`：状态必须能被事件流解释。

    Raises
    ------
    audit.AuditChainError
        行的状态与它的事件不一致（被篡改）。
    """
    row = _fetch(session, spec, principal, resource_id)
    events = session.execute(
        select(spec.audit_model)
        .where(getattr(spec.audit_model, spec.audit_fk_field) == resource_id)
        .order_by(spec.audit_model.seq)
    ).scalars()
    payload = []
    for ev in events:
        payload.append(
            {
                "resource_id": str(getattr(ev, spec.audit_fk_field)),
                "seq": ev.seq,
                "action": ev.action,
                "from_status": ev.from_status,
                "to_status": ev.to_status,
                "actor_id": ev.actor_id,
                "note": getattr(ev, spec.audit_note_field, None),
                # SQLite 读回的 ``created_at`` 是 naive 的（列定义是 timestamptz，
                # 但 SQLite 没有时区类型）；不补 UTC 的话 verify_chain 会以
                # 「naive timestamp」为由拒绝整条链——那是存储层的表达差异，不是数据错。
                "created_at": as_utc(ev.created_at),
            }
        )
    return verify_chain(
        payload,
        resource_id=str(resource_id),
        initial_status=spec.machine.initial_state,
        current_status=getattr(row, spec.status_field),
    )


# --------------------------------------------------------------------------------------
# 流转本体
# --------------------------------------------------------------------------------------
def apply_transition(
    session: Session,
    spec: ResourceSpec,
    principal: Principal,
    resource_id: str,
    *,
    action: str,
    body: Mapping[str, Any] | None = None,
    note: str | None = None,
    idempotency_key: str | None = None,
    internal: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """执行一次流转，并写**恰好一条**审计事件。

    Parameters
    ----------
    session:
        调用方持有的事务；本函数只 flush、**不 commit**，由路由统一提交，
        从而状态与事件同生共死。
    spec:
        被改动的资源。
    principal:
        已认证的调用人（角色决定 403）。
    resource_id:
        行 id，在调用人的租户范围内查找。
    action:
        状态机动作名。
    body:
        状态机 payload（pydantic 已经校验过结构）。
    note:
        审计备注；缺省取 ``body["note"]``。
    idempotency_key:
        ``Idempotency-Key`` 头。缺省表示「不幂等」——调用方可能重复执行，
        这是标准且已记录的行为。
    internal:
        ``True`` 表示进程内任务允许触发 ``internal_only`` 动作（本单没有这种动作）。
    now:
        可注入的时钟。

    Returns
    -------
    dict
        可直接下发的响应体：``id``、``status``、``action``、``from_status``、
        ``to_status``、``replayed``、``event``、``reasons``。
    """
    body = dict(body or {})
    now = now or utcnow()
    hooks = {k: v for k, v in body.items() if k.startswith("_")}
    clean = {k: v for k, v in body.items() if not k.startswith("_")}
    fingerprint = compute_idempotency_fingerprint(action, clean)

    row = _fetch(session, spec, principal, resource_id, for_update=True)

    # -- 幂等重放 -------------------------------------------------------------------
    if idempotency_key:
        prior = session.execute(
            select(spec.audit_model)
            .where(getattr(spec.audit_model, spec.audit_fk_field) == resource_id)
            .where(spec.audit_model.idempotency_key == idempotency_key)
        ).scalar_one_or_none()
        if prior is not None:
            prior_fp = getattr(prior, "request_fingerprint", None)
            if prior_fp and prior_fp != fingerprint:
                raise Conflict(
                    "IDEMPOTENCY_KEY_REUSED",
                    "同一幂等键被用于不同的请求体",
                    {"idempotency_key": idempotency_key, "action": action},
                )
            if prior.action != action:
                raise Conflict(
                    "IDEMPOTENCY_KEY_REUSED",
                    "同一幂等键被用于不同的动作",
                    {
                        "idempotency_key": idempotency_key,
                        "original_action": prior.action,
                        "action": action,
                    },
                )
            return {
                "id": str(row.id),
                "status": getattr(row, spec.status_field),
                "action": prior.action,
                "from_status": prior.from_status,
                "to_status": prior.to_status,
                "replayed": True,
                "event": map_audit_rows([prior], spec)[0],
                "reasons": [],
            }

    current = getattr(row, spec.status_field)

    # 「越权」优先于「非法流转」：工单验收标准 #2 要求**非 SOP 负责人执行 accept 返回
    # 403**。一个普通提交人在 submitted 状态调 accept，若先判流转合法性会得到 409，
    # 验收标准 #2 就永远测不出来。这里对受限动作先按角色拒绝（403），
    # 再进入状态机的完整判定（有权限者做非法流转仍是 409）。
    required_roles = role_gate_precedes_state(current, action, frozenset(principal.roles))
    if required_roles is not None:
        raise TransitionRejected(
            Forbidden(
                action=action,
                actor_roles=tuple(sorted(principal.roles)),
                required_roles=tuple(sorted(required_roles)),
                detail=(
                    f"无权执行动作 {action!r}：需要角色 {sorted(required_roles)}，"
                    f"当前角色 {sorted(principal.roles) or '无'}"
                ),
            ),
            current_status=current,
        )

    payload = dict(clean)
    context: dict[str, Any] = {"today": date.today(), "now": now}
    if spec.build_context is not None:
        context.update(
            {
                k: v
                for k, v in spec.build_context(session, row, principal, clean).items()
                if v is not None
            }
        )
    context.update({k: v for k, v in hooks.items() if k in {"_now", "_today", "_target_state"}})

    _assert_no_float_values(payload)

    outcome = spec.machine.attempt(
        current,
        action,
        principal.roles,
        payload,
        context,
        note=note if note is not None else clean.get("note"),
        actor_id=principal.actor_id,
        idempotency_key=idempotency_key,
        internal=internal,
        now=now,
    )

    if not isinstance(outcome, Ok):
        raise TransitionRejected(outcome, current_status=current)

    # -- 落状态 + 旁路列 -------------------------------------------------------------
    new_status = outcome.new_state
    setattr(row, spec.status_field, new_status)
    row.updated_at = now
    if spec.before_transition is not None:
        spec.before_transition(
            session, row, action, new_status, clean, now, principal.actor_id
        )

    # -- 落恰好一条审计事件 ----------------------------------------------------------
    seq = next_seq(session, spec, str(resource_id))
    event_kwargs: dict[str, Any] = {
        spec.audit_fk_field: str(resource_id),
        "seq": seq,
        "from_status": outcome.event.from_status,
        "to_status": outcome.event.to_status,
        "action": outcome.event.action,
        "actor_id": outcome.event.actor_id,
        spec.audit_note_field: outcome.event.note,
        "idempotency_key": idempotency_key,
        "created_at": now,
    }
    if hasattr(spec.audit_model, "org_id"):
        event_kwargs["org_id"] = row.org_id
    event = spec.audit_model(**event_kwargs)
    if hasattr(spec.audit_model, "request_fingerprint"):
        event.request_fingerprint = fingerprint
    session.add(event)
    session.flush()

    return {
        "id": str(row.id),
        "status": new_status,
        "action": outcome.event.action,
        "from_status": outcome.event.from_status,
        "to_status": outcome.event.to_status,
        "replayed": False,
        "event": map_audit_rows([event], spec)[0],
        "reasons": list(outcome.event.context.get("reasons", [])) if outcome.event.context else [],
    }


# --------------------------------------------------------------------------------------
# 守卫
# --------------------------------------------------------------------------------------
def _assert_submitter_or_admin(
    spec: ResourceSpec, principal: Principal, row: Any, *, action: str
) -> None:
    """「提交人可创建、修改、撤回自己的提案」的 PATCH 侧。

    状态机的 ``submitter`` 守卫只覆盖流转；``PATCH`` 不是流转，所以在服务层补一条：
    不是本人也不是管理员 → 403。
    """
    if "admin" in principal.roles:
        return
    if str(getattr(row, "submitter_id", "")) == principal.actor_id:
        return
    raise TransitionRejected(
        Forbidden(
            action=action,
            actor_roles=tuple(sorted(principal.roles)),
            required_roles=("submitter",),
            detail=(
                f"只有提交人 {getattr(row, 'submitter_id', '?')} 本人可以修改自己的提案；"
                f"当前调用人 {principal.actor_id}"
            ),
        ),
        current_status=getattr(row, spec.status_field),
    )


def _assert_no_float_values(data: Mapping[str, Any]) -> None:
    """金额字段绝不接受浮点。

    pydantic 模型已经把 ``*_fen`` 声明成 strict int；这是给绕过 HTTP 的内部调用方的
    第二道防线。
    """
    for key, value in data.items():
        if key.endswith("_fen"):
            require_cents(value, field=key)
