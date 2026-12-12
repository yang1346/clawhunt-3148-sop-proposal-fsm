"""sop_improvement_proposal / sop_proposal_event / sop_template_owner

Revision ID: 0001_sop_proposal
Revises:
Create Date: 2026-12-12

本单只创建三张表（验收标准 #4：``alembic upgrade head`` 与 ``downgrade -1`` 均成功）：

* ``sop_improvement_proposal`` —— 改进提案主表（S6-SOPR-013）
* ``sop_proposal_event``       —— 审计表（每次流转恰好一条，验收标准 #3）
* ``sop_template_owner``       —— 模板 → SOP 负责人（S3-SOP 接口桩）

跨库说明
--------
下面的 DDL 用可移植类型写，SQLite（测试）与 PostgreSQL 16（生产）都能原样跑：

* ``app.types.UUIDType`` → PostgreSQL 原生 ``UUID``，SQLite ``VARCHAR(36)``。
  （不用 ``sa.Uuid(native_uuid=False)``——它两边都渲染成 ``CHAR(32)``，会截断 36 位
  规范 UUID。见 ``app/types.py`` 的说明。）
* ``app.types.JSONBDoc`` → PostgreSQL ``JSONB``，SQLite ``JSON``。
* 金额 ``BIGINT``（分）：SQLite 不校验范围，PostgreSQL 校验；Python 层先用
  ``money.require_cents`` 兜住，行为一致。
* 时间 ``DateTime(timezone=True)``：PostgreSQL 保留偏移，SQLite 存 naive 串，
  读回时由 ``app.models.as_utc`` 补 UTC。

回滚（``downgrade``）按先子后父的顺序删除；SQLite 上 ``env.py`` 开启了
``render_as_batch``，因此即便将来需要重建表也能回滚。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.types import JSONBDoc, UUIDType

revision: str = "0001_sop_proposal"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _base_columns() -> list[sa.Column]:
    """统一技术约定要求的公共列。"""
    return [
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("org_id", sa.String(36), nullable=False),
        sa.Column("site_id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    """建表、建索引。"""
    # ---- 改进提案主表 ---------------------------------------------------------------
    op.create_table(
        "sop_improvement_proposal",
        *_base_columns(),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("template_id", sa.String(36), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text, nullable=False, server_default=""),
        sa.Column("priority", sa.String(16), nullable=False, server_default="medium"),
        sa.Column("estimate_fen", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("submitter_id", sa.String(64), nullable=False),
        sa.Column("reviewer_id", sa.String(64), nullable=True),
        sa.Column("decision_note", sa.Text, nullable=True),
        sa.Column("target_version_no", sa.Integer, nullable=True),
        sa.Column("payload", JSONBDoc, nullable=False),
    )
    op.create_index("ix_sop_improvement_proposal_org_id", "sop_improvement_proposal", ["org_id"])
    op.create_index("ix_sop_improvement_proposal_site_id", "sop_improvement_proposal", ["site_id"])
    op.create_index("ix_sop_improvement_proposal_status", "sop_improvement_proposal", ["status"])
    op.create_index(
        "ix_sop_improvement_proposal_template_id", "sop_improvement_proposal", ["template_id"]
    )
    op.create_index(
        "ix_sop_proposal_org_status", "sop_improvement_proposal", ["org_id", "status"]
    )
    op.create_index(
        "ix_sop_proposal_org_site", "sop_improvement_proposal", ["org_id", "site_id"]
    )
    op.create_index(
        "ix_sop_proposal_org_priority", "sop_improvement_proposal", ["org_id", "priority"]
    )

    # ---- 审计表 ---------------------------------------------------------------------
    op.create_table(
        "sop_proposal_event",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("org_id", sa.String(36), nullable=False),
        sa.Column(
            "proposal_id",
            UUIDType,
            sa.ForeignKey("sop_improvement_proposal.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("from_status", sa.String(32), nullable=False),
        sa.Column("to_status", sa.String(32), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("note", sa.Text, nullable=True),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("request_fingerprint", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("proposal_id", "seq", name="uq_sop_proposal_event_proposal_seq"),
        sa.UniqueConstraint("proposal_id", "idempotency_key", name="uq_sop_proposal_event_idem"),
    )
    op.create_index("ix_sop_proposal_event_proposal", "sop_proposal_event", ["proposal_id"])
    op.create_index("ix_sop_proposal_event_org_id", "sop_proposal_event", ["org_id"])
    op.create_index(
        "ix_sop_proposal_event_org_created", "sop_proposal_event", ["org_id", "created_at"]
    )

    # ---- S3-SOP 接口桩：模板负责人 --------------------------------------------------
    op.create_table(
        "sop_template_owner",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("org_id", sa.String(36), nullable=False),
        sa.Column("site_id", sa.String(36), nullable=True),
        sa.Column("template_id", sa.String(36), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("role", sa.String(32), nullable=False, server_default="sop_owner"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "org_id", "template_id", "actor_id", name="uq_sop_template_owner_org_tpl_actor"
        ),
    )
    op.create_index("ix_sop_template_owner_org_id", "sop_template_owner", ["org_id"])
    op.create_index("ix_sop_template_owner_template_id", "sop_template_owner", ["template_id"])
    op.create_index(
        "ix_sop_template_owner_org_template", "sop_template_owner", ["org_id", "template_id"]
    )


def downgrade() -> None:
    """按先子后父的顺序删除 :func:`upgrade` 建的一切。"""
    op.drop_index("ix_sop_template_owner_org_template", table_name="sop_template_owner")
    op.drop_index("ix_sop_template_owner_template_id", table_name="sop_template_owner")
    op.drop_index("ix_sop_template_owner_org_id", table_name="sop_template_owner")
    op.drop_table("sop_template_owner")

    op.drop_index("ix_sop_proposal_event_org_created", table_name="sop_proposal_event")
    op.drop_index("ix_sop_proposal_event_org_id", table_name="sop_proposal_event")
    op.drop_index("ix_sop_proposal_event_proposal", table_name="sop_proposal_event")
    op.drop_table("sop_proposal_event")

    op.drop_index("ix_sop_proposal_org_priority", table_name="sop_improvement_proposal")
    op.drop_index("ix_sop_proposal_org_site", table_name="sop_improvement_proposal")
    op.drop_index("ix_sop_proposal_org_status", table_name="sop_improvement_proposal")
    op.drop_index(
        "ix_sop_improvement_proposal_template_id", table_name="sop_improvement_proposal"
    )
    op.drop_index("ix_sop_improvement_proposal_status", table_name="sop_improvement_proposal")
    op.drop_index("ix_sop_improvement_proposal_site_id", table_name="sop_improvement_proposal")
    op.drop_index("ix_sop_improvement_proposal_org_id", table_name="sop_improvement_proposal")
    op.drop_table("sop_improvement_proposal")
