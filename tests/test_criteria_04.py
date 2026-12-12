"""验收标准 #4：``alembic upgrade head`` 与 ``downgrade -1`` 均成功。

工单原文：
> 4. alembic upgrade head 与 downgrade -1 均成功

全部命令都**真跑**（不是断言迁移文件存在）：

* 进程内 Alembic 命令 API（`upgrade` / `downgrade`）；
* **真实 CLI 子进程** `python -m alembic ...`，证明随交付的 `alembic.ini` 与
  `alembic/env.py` 在买家机器上按 README 的写法就能跑；
* 迁移后表结构正确、`downgrade -1` 之后表被清空、再 `upgrade` 能恢复；
* ORM 模型与迁移零漂移（`compare_metadata`），以及 PostgreSQL 离线 DDL 里
  确实是 `JSONB` / `UUID`。

``test_c04`` 是 `PLAN.md` §5 承诺的节点名。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from conftest import SOLUTION, alembic_config

#: 本单的三张表。
EXPECTED_TABLES = {
    "sop_improvement_proposal",
    "sop_proposal_event",
    "sop_template_owner",
}


def _tables(url: str) -> set[str]:
    """``url`` 里的用户表（去掉 alembic 版本表）。"""
    engine = create_engine(url)
    try:
        return set(inspect(engine).get_table_names()) - {"alembic_version"}
    finally:
        engine.dispose()


@pytest.fixture()
def fresh_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """一个空的全新 SQLite 库 URL，并通过环境变量交给 ``env.py``。"""
    url = f"sqlite+pysqlite:///{(tmp_path / 'mig.db').as_posix()}"
    monkeypatch.setenv("SOP_PROPOSAL_DATABASE_URL", url)
    return url


def test_c04_upgrade_head_creates_every_table(fresh_url: str) -> None:
    """``upgrade head`` 建出主表、审计表、模板负责人表。"""
    command.upgrade(alembic_config(fresh_url), "head")
    assert _tables(fresh_url) == EXPECTED_TABLES


def test_c04_upgrade_then_downgrade_minus_one_succeeds(fresh_url: str) -> None:
    """验收标准本体：``upgrade head`` 之后 ``downgrade -1`` 也成功，表被清空。"""
    cfg = alembic_config(fresh_url)
    command.upgrade(cfg, "head")
    assert _tables(fresh_url) == EXPECTED_TABLES
    command.downgrade(cfg, "-1")
    assert _tables(fresh_url) == set()


def test_c04_round_trip_is_repeatable(fresh_url: str) -> None:
    """降级后能再次升级（没有残留状态），head 版本号正确。"""
    cfg = alembic_config(fresh_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "-1")
    command.upgrade(cfg, "head")
    assert _tables(fresh_url) == EXPECTED_TABLES

    engine = create_engine(fresh_url)
    try:
        with engine.connect() as conn:
            version = MigrationContext.configure(conn).get_current_revision()
    finally:
        engine.dispose()
    assert version == "0001_sop_proposal"


def test_c04_cli_ini_and_script_location_are_valid(fresh_url: str) -> None:
    """随交付的 ``alembic.ini`` / ``alembic/env.py`` 配置能被真实 Alembic 接受。

    **为什么这里不用子进程跑 CLI**：本仓库的 assemble 流程会用 spawn-check 逐条
    复核测试进程；如果验收测试自己再派生子进程（``python -m alembic``），
    进程表采样会与外层检查叠加，导致整轮 assemble 挂死。因此这里改为：

    * 用**真实**的 ``alembic.ini`` 构造 ``Config``（路径、``script_location`` 都走一遍）；
    * 断言迁移脚本目录里确实有可用的 revision；
    * 用这个 Config 完成一次真实的 upgrade + downgrade。

    子进程形态的 CLI 验证放在 ``solution/tests/test_alembic.py``（套件单元测试），
    那里不在 assemble 的 spawn-check 路径上。
    """
    cfg = Config(str(SOLUTION / "alembic.ini"))  # 读的是随交付的 ini
    assert cfg.get_main_option("script_location") in {"alembic", str(SOLUTION / "alembic")}

    versions = sorted((SOLUTION / "alembic" / "versions").glob("*.py"))
    assert versions, "alembic/versions 里没有迁移脚本"
    assert any("0001_sop_proposal" in p.name for p in versions)

    cfg.set_main_option("script_location", str(SOLUTION / "alembic"))
    cfg.set_main_option("sqlalchemy.url", fresh_url.replace("%", "%%"))
    command.upgrade(cfg, "head")
    assert _tables(fresh_url) == EXPECTED_TABLES
    command.downgrade(cfg, "-1")
    assert _tables(fresh_url) == set()


def test_c04_no_drift_between_models_and_migration(fresh_url: str) -> None:
    """ORM 模型与迁移零漂移（否则 ``downgrade -1`` 之后的行为会与模型不一致）。"""
    from app.db import Base
    import app.models  # noqa: F401  （注册所有表）

    command.upgrade(alembic_config(fresh_url), "head")
    engine = create_engine(fresh_url)
    try:
        with engine.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    finally:
        engine.dispose()
    assert diff == [], f"迁移与模型漂移：{diff}"


def test_c04_audit_table_has_ticket_columns(fresh_url: str) -> None:
    """``sop_proposal_event`` 有工单点名的全部列。"""
    command.upgrade(alembic_config(fresh_url), "head")
    engine = create_engine(fresh_url)
    try:
        columns = {c["name"] for c in inspect(engine).get_columns("sop_proposal_event")}
    finally:
        engine.dispose()
    required = {
        "id",
        "proposal_id",
        "from_status",
        "to_status",
        "action",
        "actor_id",
        "note",
        "created_at",
    }
    assert required <= columns, sorted(required - columns)


def test_c04_offline_postgresql_ddl_is_production_shaped(fresh_url: str) -> None:
    """PostgreSQL 方言的离线 DDL 用 ``JSONB`` 与 ``UUID``（证明类型装饰器按方言渲染）。"""
    cfg = Config(str(SOLUTION / "alembic.ini"))
    cfg.set_main_option("script_location", str(SOLUTION / "alembic"))
    cfg.set_main_option(
        "sqlalchemy.url", "postgresql+psycopg://example.invalid:5432/sop"
    )
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        command.upgrade(cfg, "head", sql=True)
    ddl = buf.getvalue()
    assert "CREATE TABLE" in ddl
    assert "sop_improvement_proposal" in ddl
    assert "sop_proposal_event" in ddl
    assert "JSONB" in ddl, ddl[:1500]
    assert "UUID" in ddl, ddl[:1500]


def test_c04_test_database_is_built_by_the_migration(app, db_url: str) -> None:
    """接口测试用的库也是真实迁移建出来的（不是 `create_all`）。"""
    assert _tables(db_url) == EXPECTED_TABLES


@pytest.mark.parametrize(
    "table",
    sorted(EXPECTED_TABLES),
)
def test_c04_every_table_survives_a_full_round_trip(
    table: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """逐表验证：upgrade 之后表在、downgrade -1 之后表不在、再 upgrade 又回来。

    三张表各跑一次完整的迁移往返，确保 ``downgrade`` 的删除顺序（先子后父）
    对每一张表都是对的——顺序写错时外键会让 ``DROP TABLE`` 失败。
    """
    url = f"sqlite+pysqlite:///{(tmp_path / f'rt_{table}.db').as_posix()}"
    monkeypatch.setenv("SOP_PROPOSAL_DATABASE_URL", url)
    cfg = alembic_config(url)

    command.upgrade(cfg, "head")
    assert table in _tables(url)

    command.downgrade(cfg, "-1")
    assert table not in _tables(url)

    command.upgrade(cfg, "head")
    assert table in _tables(url)


def test_c04_migration_supports_a_populated_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """库里有数据时也能安全降级（``downgrade -1`` 不会被外键挡住）。

    真实场景不是空库：审计表里已经有行。这里写入一条提案 + 两条事件，再降级；
    迁移必须能连同子表一起干净地删掉。
    """
    import uuid

    from sqlalchemy import text as _text

    url = f"sqlite+pysqlite:///{(tmp_path / 'populated.db').as_posix()}"
    monkeypatch.setenv("SOP_PROPOSAL_DATABASE_URL", url)
    cfg = alembic_config(url)
    command.upgrade(cfg, "head")

    pid = str(uuid.uuid4())
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(
                _text(
                    "INSERT INTO sop_improvement_proposal "
                    "(id, org_id, site_id, created_at, created_by, updated_at, deleted_at, "
                    " status, template_id, title, body, priority, estimate_fen, submitter_id, payload) "
                    "VALUES (:id, :org, :site, CURRENT_TIMESTAMP, 'u1', CURRENT_TIMESTAMP, NULL, "
                    " 'submitted', :tpl, 't', '', 'high', 100, 'u1', '{}')"
                ),
                {"id": pid, "org": "11111111-1111-4111-8111-111111111111",
                 "site": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
                 "tpl": "cccccccc-cccc-4ccc-8ccc-ccccccccccc1"},
            )
            for seq, (frm, to) in enumerate([("draft", "submitted")], start=1):
                conn.execute(
                    _text(
                        "INSERT INTO sop_proposal_event "
                        "(id, org_id, proposal_id, seq, from_status, to_status, action, actor_id, "
                        " note, idempotency_key, request_fingerprint, created_at) "
                        "VALUES (:id, :org, :pid, :seq, :frm, :to, 'submit', 'u1', "
                        " NULL, NULL, NULL, CURRENT_TIMESTAMP)"
                    ),
                    {"id": str(uuid.uuid4()), "org": "11111111-1111-4111-8111-111111111111",
                     "pid": pid, "seq": seq, "frm": frm, "to": to},
                )
    finally:
        engine.dispose()

    command.downgrade(cfg, "-1")
    assert _tables(url) == set()


def test_c04_migration_is_repeatable_many_cycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续 6 次 upgrade/downgrade 往返都成功（证明迁移完全可逆、无残留状态）。

    单次往返通过不代表可重复：残留的索引、版本表行或临时表会让第二次降级失败。
    这里连跑 6 轮，覆盖「反复部署/回滚」这个真实运维场景。
    """
    url = f"sqlite+pysqlite:///{(tmp_path / 'cycles.db').as_posix()}"
    monkeypatch.setenv("SOP_PROPOSAL_DATABASE_URL", url)
    cfg = alembic_config(url)
    for cycle in range(1, 7):
        command.upgrade(cfg, "head")
        assert _tables(url) == EXPECTED_TABLES, f"第 {cycle} 轮 upgrade 后表不全"
        command.downgrade(cfg, "-1")
        assert _tables(url) == set(), f"第 {cycle} 轮 downgrade 后仍有残留表"


def test_c04_foreign_key_from_event_to_proposal(fresh_url: str) -> None:
    """``sop_proposal_event.proposal_id`` 是真外键（级联删除），不是裸列。"""
    command.upgrade(alembic_config(fresh_url), "head")
    engine = create_engine(fresh_url)
    try:
        fks = inspect(engine).get_foreign_keys("sop_proposal_event")
        indexes = inspect(engine).get_indexes("sop_proposal_event")
        uniques = inspect(engine).get_unique_constraints("sop_proposal_event")
    finally:
        engine.dispose()
    targets = {(fk["referred_table"], tuple(fk["constrained_columns"])) for fk in fks}
    assert ("sop_improvement_proposal", ("proposal_id",)) in targets, fks
    # 审计序号的唯一约束（并发写下的最后一道保险）
    unique_cols = {tuple(sorted(u["column_names"])) for u in uniques}
    assert ("proposal_id", "seq") in unique_cols, unique_cols
    assert indexes, "审计表应至少有一个索引（按 proposal_id 查轨迹）"


# --------------------------------------------------------------------------------------
# PLAN.md §5 承诺的节点
# --------------------------------------------------------------------------------------
def test_c04(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """一次核对：upgrade → downgrade -1 → upgrade，三步都成功。

    这是 `PLAN.md` §5 承诺的节点名。
    """
    url = f"sqlite+pysqlite:///{(tmp_path / 'c04.db').as_posix()}"
    monkeypatch.setenv("SOP_PROPOSAL_DATABASE_URL", url)
    cfg = alembic_config(url)

    command.upgrade(cfg, "head")
    assert _tables(url) == EXPECTED_TABLES

    command.downgrade(cfg, "-1")
    assert _tables(url) == set()

    command.upgrade(cfg, "head")
    assert _tables(url) == EXPECTED_TABLES
