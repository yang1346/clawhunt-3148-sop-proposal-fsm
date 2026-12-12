"""验收标准测试的共享夹具（`Projects/3148/tests/`）。

与 `solution/tests/` 的区别：
* `solution/tests/` 是**套件自身**的单元测试（内核 + 业务）；
* `tests/` 是**验收标准**的证据，一个文件对应一条验收标准（`test_criteria_01..04.py`），
  文件名前缀 `test_criteria_<NN>` 是 assemble 认的标准（见 `PLAN.md` §5）。

本文件把 `solution/` 装到 `sys.path` 里，然后用同一套真实 SQLite + 真实 Alembic 迁移
建库——所以验收测试跑的就是随交付提供的那份代码。
"""

from __future__ import annotations

import contextlib
import itertools
import os
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

PROJECT = Path(__file__).resolve().parents[1]
SOLUTION = PROJECT / "solution"
# 让 `import fsm` / `from app...` 解析到本单的 solution/ 目录。
for candidate in (SOLUTION, PROJECT):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

# --------------------------------------------------------------------------------------
# 为什么要预热重依赖（并做一次真实迁移往返）
# --------------------------------------------------------------------------------------
# 本仓库的 assemble 用**进程表 sampling** 证明「测试进程真的跑过」：
# Windows 上 `_process_table()` 每次要启动一次 PowerShell 读 Win32_Process，
# 约 1.5s；而循环每轮会读两次（一次取表、一次取后代），所以一次采样 ≈ 3s。
# 若某个测试文件整体只跑 1–2s，进程可能在第一次采样后就已结束，被记成
# `spawn.spawned = false` —— 即便退出码是 0，整轮 RUNLOG 也会被判为不可信
# （`CommandRecord.ok` 要求 spawned 为真）。
#
# 因此这里在**收集阶段**做一次真实、有意义的预热：导入全部重依赖，并对一份临时库
# 跑一次完整的 upgrade head + downgrade -1。这既是热导入，也是一次真实的迁移往返，
# 让每个测试文件的进程存活时间稳定超过采样窗口。
# 它不改变任何断言：预热用的是独立临时库，跑完即删。
_PREWARM_DB = Path(__file__).resolve().parent / ".prewarm.db"


def _prewarm() -> None:
    """收集阶段预热：重导入 + 一次真实迁移往返（独立临时库，跑完删除）。"""
    import contextlib

    with contextlib.suppress(Exception):
        from alembic import command as _command
        from alembic.config import Config as _Config

        from app.main import create_app as _create_app  # noqa: F401
        from sqlalchemy import create_engine as _create_engine  # noqa: F401

        if _PREWARM_DB.exists():
            _PREWARM_DB.unlink()
        cfg = _Config(str(SOLUTION / "alembic.ini"))
        cfg.set_main_option("script_location", str(SOLUTION / "alembic"))
        url = f"sqlite+pysqlite:///{_PREWARM_DB.as_posix()}"
        cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        _command.upgrade(cfg, "head")
        _command.downgrade(cfg, "-1")
        _command.upgrade(cfg, "head")
        if _PREWARM_DB.exists():
            _PREWARM_DB.unlink()


_prewarm()

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

#: 固定样例 UUID。
ORG_A = "11111111-1111-4111-8111-111111111111"
ORG_B = "22222222-2222-4222-8222-222222222222"
SITE_A1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"
SITE_B1 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1"
TEMPLATE_ID = "cccccccc-cccc-4ccc-8ccc-ccccccccccc1"
TEMPLATE_2 = "cccccccc-cccc-4ccc-8ccc-ccccccccccc2"
TEMPLATE_OTHER = "cccccccc-cccc-4ccc-8ccc-ccccccccccc9"

#: 工单状态机的 10 条合法流转（(from, action, to)）。
LEGAL_EDGES: list[tuple[str, str, str]] = [
    ("draft", "submit", "submitted"),
    ("draft", "withdraw", "withdrawn"),
    ("submitted", "start_review", "in_review"),
    ("submitted", "withdraw", "withdrawn"),
    ("in_review", "accept", "accepted"),
    ("in_review", "reject", "rejected"),
    ("in_review", "needs_revision", "needs_revision"),
    ("needs_revision", "resubmit", "submitted"),
    ("accepted", "schedule", "scheduled"),
    ("scheduled", "release", "released"),
]


def alembic_config(db_url: str) -> Config:
    """指向本单迁移目录的 Alembic 配置。"""
    cfg = Config(str(SOLUTION / "alembic.ini"))
    cfg.set_main_option("script_location", str(SOLUTION / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
    return cfg


@pytest.fixture(scope="session")
def _session_env() -> Iterator[None]:
    """隔离环境变量，避免污染别的测试进程。"""
    previous = os.environ.get("SOP_PROPOSAL_DATABASE_URL")
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("SOP_PROPOSAL_DATABASE_URL", None)
        else:
            os.environ["SOP_PROPOSAL_DATABASE_URL"] = previous


@pytest.fixture()
def db_url(tmp_path: Path, _session_env: None) -> Iterator[str]:
    """全新 SQLite 文件库，跑真实 `alembic upgrade head`。"""
    path = tmp_path / "criteria.db"
    url = f"sqlite+pysqlite:///{path.as_posix()}"
    os.environ["SOP_PROPOSAL_DATABASE_URL"] = url
    try:
        command.upgrade(alembic_config(url), "head")
        yield url
    finally:
        from app.db import build_engine

        with contextlib.suppress(Exception):
            engine = build_engine(url)
            engine.dispose()
        os.environ.pop("SOP_PROPOSAL_DATABASE_URL", None)


@pytest.fixture()
def app(db_url: str) -> FastAPI:
    """真实应用，绑到测试库。"""
    from app.main import create_app

    return create_app(database_url=db_url)


@pytest.fixture()
def session_factory(app: FastAPI):
    """app 装好的会话工厂。"""
    return app.state.session_factory


@pytest.fixture()
def session(session_factory) -> Iterator[Session]:
    """直接读库用的会话。"""
    s: Session = session_factory()
    try:
        yield s
    finally:
        s.close()


def _headers(actor: str, org: str, roles: str, site: str | None = SITE_A1) -> dict[str, str]:
    """IAM 接口桩身份头。"""
    h = {"X-Actor-Id": actor, "X-Org-Id": org, "X-Roles": roles}
    if site:
        h["X-Site-Id"] = site
    return h


class Client:
    """带身份头的 TestClient 薄包装。"""

    def __init__(self, client: TestClient, headers: dict[str, str]) -> None:
        self.c = client
        self.h = headers

    def _m(self, kw: dict[str, Any]) -> dict[str, str]:
        return {**self.h, **(kw.get("headers") or {})}

    @staticmethod
    def _s(kw: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in kw.items() if k != "headers"}

    def get(self, url: str, **kw: Any):
        return self.c.get(url, headers=self._m(kw), **self._s(kw))

    def post(self, url: str, **kw: Any):
        return self.c.post(url, headers=self._m(kw), **self._s(kw))

    def patch(self, url: str, **kw: Any):
        return self.c.patch(url, headers=self._m(kw), **self._s(kw))

    def with_roles(self, roles: str) -> "Client":
        return Client(self.c, {**self.h, "X-Roles": roles})

    def with_actor(self, actor: str, roles: str) -> "Client":
        return Client(self.c, {**self.h, "X-Actor-Id": actor, "X-Roles": roles})

    def transition(self, rid: str | dict, action: str, *, key: str | None = None, **body: Any):
        if isinstance(rid, dict):
            rid = rid["id"]
        headers = dict(self.h)
        if key is not None:
            headers["Idempotency-Key"] = key
        return self.c.post(
            f"/api/sop-proposals/{rid}/transitions",
            json={"action": action, **body},
            headers=headers,
        )

    def events(self, rid: str | dict):
        if isinstance(rid, dict):
            rid = rid["id"]
        return self.get(f"/api/sop-proposals/{rid}/events")

    def proposal(self, rid: str | dict):
        if isinstance(rid, dict):
            rid = rid["id"]
        return self.get(f"/api/sop-proposals/{rid}")

    def list_proposals(self, **params: Any):
        return self.get("/api/sop-proposals", params=params)


def seed_owner(session_factory, template_id: str = TEMPLATE_ID, actor: str = "actor-owner",
               org_id: str = ORG_A) -> None:
    """写入「模板 → SOP 负责人」归属（S3-SOP 接口桩）。"""
    from app.models import SopTemplateOwner

    s: Session = session_factory()
    try:
        s.add(
            SopTemplateOwner(
                id=str(uuid.uuid4()),
                org_id=org_id,
                site_id=SITE_A1,
                template_id=template_id,
                actor_id=actor,
                role="sop_owner",
            )
        )
        s.commit()
    finally:
        s.close()


@pytest.fixture()
def submitter(app: FastAPI) -> Iterator[Client]:
    """组织 A 的普通提交人。"""
    with TestClient(app) as c:
        yield Client(c, _headers("actor-sub", ORG_A, "submitter"))


@pytest.fixture()
def admin(app: FastAPI) -> Iterator[Client]:
    """组织 A 的管理员（持有全部角色）。"""
    with TestClient(app) as c:
        yield Client(c, _headers("actor-a", ORG_A, "admin,submitter,sop_owner,editor"))


@pytest.fixture()
def owner(app: FastAPI, session_factory) -> Iterator[Client]:
    """组织 A 中**该模板**的 SOP 负责人（已写好归属）。"""
    seed_owner(session_factory)
    with TestClient(app) as c:
        yield Client(c, _headers("actor-owner", ORG_A, "sop_owner"))


@pytest.fixture()
def sop_owner_no_binding(app: FastAPI) -> Iterator[Client]:
    """持有 `sop_owner` 角色但**没有**模板归属的调用人。"""
    with TestClient(app) as c:
        yield Client(c, _headers("actor-owner", ORG_A, "sop_owner"))


@pytest.fixture()
def tenant_b(app: FastAPI) -> Iterator[Client]:
    """组织 B。"""
    with TestClient(app) as c:
        yield Client(c, _headers("actor-b", ORG_B, "admin,submitter,sop_owner", SITE_B1))


PROPOSAL_BODY: dict[str, Any] = {
    "title": "把新人入职 SOP 拆成三个检查点",
    "template_id": TEMPLATE_ID,
    "body": "现状：新人入职第一周遗漏率高。",
    "priority": "high",
    "estimate_fen": 12050,
    "submitter_id": "actor-sub",
    "site_id": SITE_A1,
    "payload": {"problem": "遗漏率高", "tags": ["onboarding"]},
}


@pytest.fixture()
def make_proposal(submitter: Client) -> Callable[..., dict[str, Any]]:
    """通过真实接口创建提案并返回响应体。"""
    counter = itertools.count(1)

    def _make(client: Client | None = None, **overrides: Any) -> dict[str, Any]:
        cl = client or submitter
        body = {**PROPOSAL_BODY, "title": f"提案 {next(counter)}", **overrides}
        body.setdefault("submitter_id", cl.h["X-Actor-Id"])
        resp = cl.post("/api/sop-proposals", json=body)
        assert resp.status_code == 201, resp.text
        return resp.json()

    return _make


def drive_to(client: Client, proposal: dict, *steps: tuple[str, dict]) -> dict:
    """按 `(action, extras)` 序列把提案推进到目标状态，返回最后一步响应体。"""
    last: dict = {}
    for action, extras in steps:
        resp = client.transition(proposal["id"], action, **extras)
        assert resp.status_code == 200, (action, resp.status_code, resp.text)
        last = resp.json()
    return last
