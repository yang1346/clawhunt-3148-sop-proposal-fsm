"""SQLAlchemy 2 ORM 模型：工单 3148（S6-SOPR-013）。

只包含本单需要的三张表：

=========================  ==========================================================
表                          说明
=========================  ==========================================================
``sop_improvement_proposal`` 改进提案主表（字段按 S6-SOPR-012 的 JSON Schema + status /
                             reviewer_id / decision_note / target_version_no）
``sop_proposal_event``       审计表（proposal_id / from_status / to_status / action /
                             actor_id / note / created_at）——每次流转恰好一条
``sop_template_owner``       模板 → SOP 负责人（S3-SOP 接口桩，见 README「对接点」）
=========================  ==========================================================

统一技术约定（工单原文）：业务表统一含 ``id(UUID)、org_id、site_id、created_at、
created_by、updated_at、deleted_at（软删除）``；金额一律以「分」存整数。

跨库可移植性（测试用 SQLite，生产用 PostgreSQL 16）
--------------------------------------------------
* **UUID**：``app.types.UUIDType`` → PostgreSQL 原生 ``UUID``，SQLite ``VARCHAR(36)``；
  不用 ``sa.Uuid(native_uuid=False)``——它在两个库上都编译成 ``CHAR(32)``，会把 36 位
  规范 UUID 截断，而 SQLite 不校验长度所以测试发现不了、只有生产才炸。
* **JSONB**：``app.types.JSONBDoc`` → PostgreSQL ``JSONB``，SQLite ``JSON``。
* **金额**：``BIGINT`` 存分；SQLite 不校验范围、PostgreSQL 校验，
  所以 Python 侧先用 ``money.require_cents`` 保证整数。
* **时间**：``DateTime(timezone=True)``；PostgreSQL 保留时区偏移，SQLite 丢弃，
  读回时由 :func:`as_utc` 重新附上 UTC。
* **行锁**：``SELECT ... FOR UPDATE`` 只在支持的后端（PostgreSQL）发出；SQLite 会忽略它，
  因此审计序号另有 ``UNIQUE(proposal_id, seq)`` 兜底。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.types import JSONBDoc, UUIDType

__all__ = [
    "as_utc",
    "TimestampMixin",
    "SoftDeleteMixin",
    "TenantMixin",
    "SopProposal",
    "SopProposalEvent",
    "SopTemplateOwner",
    "UUID_LEN",
]

#: 规范 UUID 字符串长度（``8-4-4-4-12``）。
UUID_LEN = 36


def as_utc(value: datetime | date | None) -> datetime | None:
    """把 SQLite 读回的 naive 时间重新标成 UTC。

    PostgreSQL 的 ``timestamptz`` 返回带时区的时间，SQLite 返回 naive 的；本套件所有比较
    都在 UTC 下进行，所以在这里统一。未 flush 的行可能带着裸 ``date``，按午夜 UTC 处理
    （与 SQLAlchemy ``DateTime`` 的写入行为一致）。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    raise TypeError(f"expected datetime/date, got {type(value).__name__}")


def _uuid_str() -> str:
    """主键默认值（字符串形式，跨库一致）。"""
    return str(uuid.uuid4())


class TimestampMixin:
    """``created_at`` / ``created_by`` / ``updated_at``（统一技术约定）。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class SoftDeleteMixin:
    """``deleted_at``：接口从不物理删除行。"""

    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )


class TenantMixin:
    """``org_id`` / ``site_id`` 数据范围列。

    两者**只**来自已认证主体（本套件用 ``X-Org-Id`` / ``X-Site-Id`` 头模拟 S2-IAM），
    绝不从请求体读取；所有查询都先按 ``org_id`` 收窄。
    """

    org_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)
    site_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)


# --------------------------------------------------------------------------------------
# 3148：改进提案
# --------------------------------------------------------------------------------------
class SopProposal(Base, TimestampMixin, SoftDeleteMixin, TenantMixin):
    """``sop_improvement_proposal``（工单 3148 / S6-SOPR-013）。"""

    __tablename__ = "sop_improvement_proposal"
    __table_args__ = (
        Index("ix_sop_proposal_org_status", "org_id", "status"),
        Index("ix_sop_proposal_org_site", "org_id", "site_id"),
        Index("ix_sop_proposal_org_priority", "org_id", "priority"),
    )

    id: Mapped[str] = mapped_column(UUIDType, primary_key=True, default=_uuid_str)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    template_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    #: 预计节省金额，单位**分**（整数；``money.require_cents`` 兜底）。
    estimate_fen: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    submitter_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: ``accepted → scheduled`` 时绑定的目标版本号。
    target_version_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: 按 S6-SOPR-012 的 JSON Schema 校验的自由结构字段。
    payload: Mapped[dict[str, Any]] = mapped_column(JSONBDoc, nullable=False, default=dict)

    events: Mapped[list["SopProposalEvent"]] = relationship(
        back_populates="proposal",
        cascade="all, delete-orphan",
        order_by="SopProposalEvent.seq",
        lazy="selectin",
    )


class SopProposalEvent(Base):
    """``sop_proposal_event`` 审计表（验收标准 #3：每次流转新增一条记录）。"""

    __tablename__ = "sop_proposal_event"
    __table_args__ = (
        UniqueConstraint("proposal_id", "seq", name="uq_sop_proposal_event_proposal_seq"),
        UniqueConstraint(
            "proposal_id", "idempotency_key", name="uq_sop_proposal_event_idem"
        ),
        Index("ix_sop_proposal_event_proposal", "proposal_id"),
        Index("ix_sop_proposal_event_org_created", "org_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(UUIDType, primary_key=True, default=_uuid_str)
    #: 冗余的租户列：审计查询也必须能按 ``org_id`` 收窄，而不只靠 JOIN 回主表。
    org_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)
    proposal_id: Mapped[str] = mapped_column(
        UUIDType,
        ForeignKey("sop_improvement_proposal.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    from_status: Mapped[str] = mapped_column(String(32), nullable=False)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: ``sha256(action + payload)``：同一幂等键配不同请求体时能识别为冲突而不是重放。
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    proposal: Mapped[SopProposal] = relationship(back_populates="events")


# --------------------------------------------------------------------------------------
# S3-SOP 接口桩：模板 → SOP 负责人
# --------------------------------------------------------------------------------------
class SopTemplateOwner(Base):
    """``sop_template_owner``：某个 SOP 模板由谁负责（S3-SOP 接口桩）。

    工单的权限是「只有**该模板**的 SOP 负责人可以 accept / reject / needs_revision /
    schedule」。真实系统里这个归属由 S3-SOP（SOP 引擎与工作台）与 S2-IAM 提供；
    本单按工单允许的方式用一张最小表先行：``(org_id, template_id) → actor_id``。

    **对接点**：接真实 S3-SOP 时，把 ``app.services.template_owner_index`` 换成一次
    远程查询即可，状态机与路由都不用改（守卫只消费一个
    ``{template_id: {actor_id, ...}}`` 的映射）。
    """

    __tablename__ = "sop_template_owner"
    __table_args__ = (
        UniqueConstraint(
            "org_id", "template_id", "actor_id", name="uq_sop_template_owner_org_tpl_actor"
        ),
        Index("ix_sop_template_owner_org_template", "org_id", "template_id"),
    )

    id: Mapped[str] = mapped_column(UUIDType, primary_key=True, default=_uuid_str)
    org_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)
    site_id: Mapped[str | None] = mapped_column(String(UUID_LEN), nullable=True)
    template_id: Mapped[str] = mapped_column(String(UUID_LEN), nullable=False, index=True)
    #: 负责人的 ``actor_id``（S2-IAM 里的用户 id）。
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 归属类型：``sop_owner``（默认）或 ``admin``（组织级兜底负责人）。
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="sop_owner")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
