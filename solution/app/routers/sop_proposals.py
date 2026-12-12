"""SOP 改进提案的 FastAPI 路由（工单 3148 / S6-SOPR-013）。

路由表
======
==============================================  ======================================
方法与路径                                       行为
==============================================  ======================================
``POST /api/sop-proposals``                     建单，初始状态 ``draft``            → 201
``GET  /api/sop-proposals``                     列表（四个过滤 + 分页）             → 200
``GET  /api/sop-proposals/{id}``                详情（跨租户 404）                  → 200/404
``PATCH /api/sop-proposals/{id}``               仅 draft/needs_revision 可改        → 200/422
``POST /api/sop-proposals/{id}/transitions``    流转 ``{action, note}``             → 200
``GET  /api/sop-proposals/{id}/events``         审计轨迹                            → 200
==============================================  ======================================

工单固定的四个 HTTP 语义（本单的验收标准就是它们）
=================================================  ======================================
情形                                                 状态码
=================================================  ======================================
非法流转                                              **409**（响应体带 ``current_status``
                                                      与 ``allowed_actions``，且不写审计行）
非该模板 SOP 负责人执行 accept（越权）                **403**
按 JSON Schema 校验不通过（创建 / 修改 / 流转入参）    **422**
行不存在或跨租户                                      **404**（不是 403，避免泄露存在性）
=================================================  ======================================
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.deps import CurrentUser
from app.resources import RESOURCES, ResourceSpec
from app.schemas import (
    AuditEventOut,
    SopProposalCreate,
    SopProposalPatch,
    TransitionRequest,
    TransitionResponse,
)
from app.services import (
    Conflict,
    NotFound,
    TransitionRejected,
    apply_transition,
    create_resource,
    get_resource,
    list_events,
    list_resources,
    patch_resource,
)
from app.models import as_utc

__all__ = ["router", "get_session", "install_session_factory"]

#: 工单固定的资源片段。
RESOURCE = "sop-proposals"


# --------------------------------------------------------------------------------------
# 会话依赖
# --------------------------------------------------------------------------------------
_SESSION_FACTORY: Any = None


def install_session_factory(factory: Any) -> None:
    """安装进程级会话工厂。

    ``app/main.py`` 在导入时用 ``DATABASE_URL`` 装一次；``tests/conftest.py`` 再用测试库
    装一次，于是同一份 app 对象跑在 SQLite 上而**不需要** monkeypatch 任何路由。
    """
    global _SESSION_FACTORY
    _SESSION_FACTORY = factory


def get_session() -> Iterator[Session]:
    """产出会话：成功提交，失败回滚。

    这就是事务边界——一次流转的 ``UPDATE`` 与它的审计 ``INSERT`` 一起提交，
    所以崩溃绝不会留下「改了状态却没有事件」的行。
    """
    if _SESSION_FACTORY is None:  # pragma: no cover - main 一定会先装好
        raise RuntimeError("session factory not installed; call install_session_factory()")
    session: Session = _SESSION_FACTORY()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


SessionDep = Annotated[Session, Depends(get_session)]

router = APIRouter(prefix="/api", tags=["sop-proposals"])


# --------------------------------------------------------------------------------------
# 错误映射
# --------------------------------------------------------------------------------------
def _spec() -> ResourceSpec:
    """本单唯一资源。"""
    return RESOURCES[RESOURCE]


def _rejection_to_http(exc: TransitionRejected) -> HTTPException:
    """把类型化的状态机失败翻译成文档化的 HTTP 状态码。"""
    outcome = exc.outcome
    detail: dict[str, Any] = {
        "code": exc.code,
        "message": outcome.message,
        "current_status": exc.current_status,
    }
    if hasattr(outcome, "allowed_actions"):
        detail["allowed_actions"] = list(outcome.allowed_actions)  # type: ignore[attr-defined]
    if hasattr(outcome, "required_roles"):
        detail["required_roles"] = list(outcome.required_roles)  # type: ignore[attr-defined]
        detail["actor_roles"] = list(outcome.actor_roles)  # type: ignore[attr-defined]
    if hasattr(outcome, "errors"):
        detail["errors"] = list(outcome.errors)  # type: ignore[attr-defined]
    if hasattr(outcome, "reasons"):
        detail["reasons"] = list(outcome.reasons)  # type: ignore[attr-defined]
    if hasattr(outcome, "details") and outcome.details:  # type: ignore[attr-defined]
        detail["details"] = dict(outcome.details)  # type: ignore[attr-defined]
    return HTTPException(status_code=exc.http_status, detail=detail)


def _not_found(exc: NotFound) -> HTTPException:
    """统一的 404：从不透露行是否存在于别的租户。"""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={
            "code": "RESOURCE_NOT_FOUND",
            "message": f"{exc.resource} 不存在或不属于当前组织",
            "resource_id": exc.resource_id,
        },
    )


def _conflict(exc: Conflict) -> HTTPException:
    """409：非流转类冲突。"""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": exc.code, "message": exc.message, "details": exc.details},
    )


_DATETIME_FIELDS: tuple[str, ...] = (
    "created_at",
    "updated_at",
    "deleted_at",
)


def _to_wire(spec: ResourceSpec, row: Any) -> dict[str, Any]:
    """序列化一行，并把时间统一成带 UTC 的形式。

    SQLite 返回 naive 时间、PostgreSQL 返回 aware 时间；在这里统一后两个后端上的 JSON
    完全一致（都是 ``...+00:00``），这也是测试断言的前提。
    """
    from datetime import datetime

    data = spec.out_model.model_validate(row).model_dump()
    for key in _DATETIME_FIELDS:
        value = data.get(key)
        if isinstance(value, datetime) and value.tzinfo is None:
            data[key] = as_utc(value)
    return data


# --------------------------------------------------------------------------------------
# 路由
# --------------------------------------------------------------------------------------
@router.post(
    f"/{RESOURCE}",
    status_code=status.HTTP_201_CREATED,
    response_model=None,
    summary="登记改进提案（初始状态 draft）",
)
def create(
    principal: CurrentUser,
    session: SessionDep,
    body: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    """建单：``status`` 由状态机决定为 ``draft``；``org_id`` 只来自身份头。"""
    from app.errors import raise_validation

    spec = _spec()
    try:
        model = SopProposalCreate.model_validate(body)
    except Exception as exc:  # pydantic.ValidationError
        raise_validation(exc, source="create")
    try:
        row = create_resource(session, spec, principal, model.model_dump())
    except Conflict as exc:
        raise _conflict(exc) from exc
    except TransitionRejected as exc:
        raise _rejection_to_http(exc) from exc
    return _to_wire(spec, row)


@router.get(
    f"/{RESOURCE}",
    response_model=None,
    summary="提案列表（template_id/status/priority/site_id + 分页）",
)
def list_(
    principal: CurrentUser,
    session: SessionDep,
    template_id: Annotated[str | None, Query()] = None,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    priority: Annotated[str | None, Query()] = None,
    site_id: Annotated[str | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    """列表：四个过滤条件逐条落到 SQL；``site_id`` 只能收窄调用人的范围。"""
    spec = _spec()
    rows, total = list_resources(
        session,
        spec,
        principal,
        filters={
            "template_id": template_id,
            "status": status_filter,
            "priority": priority,
            "site_id": site_id,
        },
        page=page,
        page_size=page_size,
    )
    return {
        "items": [_to_wire(spec, r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_next": page * page_size < total,
    }


@router.get(f"/{RESOURCE}/{{proposal_id}}", response_model=None, summary="提案详情")
def get_one(
    proposal_id: str, principal: CurrentUser, session: SessionDep
) -> dict[str, Any]:
    """取一条提案（在调用人的租户范围内）。"""
    spec = _spec()
    try:
        row = get_resource(session, spec, principal, proposal_id)
    except NotFound as exc:
        raise _not_found(exc) from exc
    return _to_wire(spec, row)


@router.patch(f"/{RESOURCE}/{{proposal_id}}", response_model=None, summary="修改提案（仅 draft/needs_revision）")
def patch(
    proposal_id: str,
    principal: CurrentUser,
    session: SessionDep,
    body: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    """修改：当前状态不允许的字段 → 422；不是提交人本人 → 403。"""
    from app.errors import raise_validation

    spec = _spec()
    try:
        model = SopProposalPatch.model_validate(body)
    except Exception as exc:
        raise_validation(exc, source="patch")
    try:
        row = patch_resource(session, spec, principal, proposal_id, model.model_dump())
    except NotFound as exc:
        raise _not_found(exc) from exc
    except TransitionRejected as exc:
        raise _rejection_to_http(exc) from exc
    return _to_wire(spec, row)


@router.post(
    f"/{RESOURCE}/{{proposal_id}}/transitions",
    response_model=TransitionResponse,
    summary="流转：{action, note}",
)
def transition(
    proposal_id: str,
    body: TransitionRequest,
    principal: CurrentUser,
    session: SessionDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """触发一次状态机动作。

    状态码就是工单的验收标准：

    * ``200`` —— 接受（或幂等重放，``replayed: true``）；
    * ``403`` —— 越权：非该模板 SOP 负责人，或不是提交人本人；
    * ``409`` —— 当前状态不允许该动作（响应体带 ``current_status`` + ``allowed_actions``），
      或幂等键复用；
    * ``422`` —— 入参/语义校验失败（响应体带 ``errors`` 或 ``reasons``）；
    * ``404`` —— 未知 id 或别的租户的行。
    """
    spec = _spec()
    payload = body.machine_payload()
    try:
        return apply_transition(
            session,
            spec,
            principal,
            proposal_id,
            action=body.action,
            body=payload,
            note=body.note,
            idempotency_key=idempotency_key,
        )
    except NotFound as exc:
        raise _not_found(exc) from exc
    except TransitionRejected as exc:
        raise _rejection_to_http(exc) from exc
    except Conflict as exc:
        raise _conflict(exc) from exc


@router.get(
    f"/{RESOURCE}/{{proposal_id}}/events",
    response_model=list[AuditEventOut],
    summary="审计轨迹（sop_proposal_event）",
)
def events(
    proposal_id: str, principal: CurrentUser, session: SessionDep
) -> list[dict[str, Any]]:
    """返回一条提案的审计轨迹，按 ``seq`` 升序。"""
    spec = _spec()
    try:
        return list_events(session, spec, principal, proposal_id)
    except NotFound as exc:
        raise _not_found(exc) from exc
