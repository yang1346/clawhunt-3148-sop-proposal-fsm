"""FastAPI 应用工厂（工单 3148 / S6-SOPR-013）。

启动 API（默认 SQLite；设置 ``DATABASE_URL`` 即为 PostgreSQL）::

    uvicorn app.main:app --reload --port 8000

* 交互文档：``/docs``（OpenAPI JSON 在 ``/openapi.json``）
* 健康检查：``GET /api/health``（会报告后端方言，便于确认是否真的连上了 PostgreSQL）
* 状态机定义：``GET /api/machines/sop_improvement_proposal``（与 ``fixtures/*.json`` 同源）
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, FastAPI

from app.db import build_engine, build_session_factory, database_url_from_env
from app.errors import install_error_handlers
from app.routers.sop_proposals import install_session_factory, router as sop_router

__all__ = ["app", "create_app", "KIT_VERSION"]

KIT_VERSION = "1.0.0"


def create_app(*, database_url: str | None = None, echo: bool | None = None) -> FastAPI:
    """构建一个装好会话工厂与错误信封的应用。

    Parameters
    ----------
    database_url:
        覆盖 ``DATABASE_URL`` / ``SOP_PROPOSAL_DATABASE_URL``；测试传自己的临时 SQLite 文件。
    echo:
        强制打开/关闭 SQL 回显（默认跟随 ``SQL_ECHO=1``）。

    Returns
    -------
    FastAPI
        配置完成的应用。
    """
    url = database_url or database_url_from_env()
    engine = build_engine(url, echo=echo)
    factory = build_session_factory(engine)
    install_session_factory(factory)

    application = FastAPI(
        title="会员空间平台 · 改进提案评审流转接口（S6-SOPR-013）",
        version=KIT_VERSION,
        description=(
            "改进提案的登记与评审状态流转：声明式状态机 + 每次流转一条审计事件 + "
            "权限闸门（该模板 SOP 负责人）+ 租户隔离。\n\n"
            "身份头（S2-IAM 接口桩）：X-Actor-Id / X-Org-Id / X-Roles / X-Site-Id。"
        ),
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    application.state.engine = engine
    application.state.session_factory = factory
    application.state.database_url = engine.url.render_as_string(hide_password=True)

    install_error_handlers(application)

    meta = APIRouter(prefix="/api", tags=["meta"])

    @meta.get("/health", summary="健康检查")
    def health() -> dict[str, Any]:
        """存活探针；同时报告后端方言，便于运维确认是否真的用了 PostgreSQL。"""
        return {
            "status": "ok",
            "version": KIT_VERSION,
            "dialect": engine.dialect.name,
            "is_sqlite": engine.dialect.name == "sqlite",
        }

    @meta.get("/machines/sop_improvement_proposal", summary="状态机定义（JSON）")
    def machine_json() -> dict[str, Any]:
        """返回状态机定义——与 ``fixtures/sop_proposal.json`` 同一份数据。"""
        from machines import SOP_PROPOSAL

        return SOP_PROPOSAL.to_dict()

    # 顺序很重要：``/api/{resource}`` 这类路由若先注册，会把 ``/api/health`` 抢走。
    # 这里 sop 路由的路径都是静态前缀 ``/api/sop-proposals...``，不会与 meta 冲突，
    # 但保持「先 meta 后业务」的顺序，避免将来加通配路由时踩坑（由 test_routing 固化）。
    application.include_router(meta)
    application.include_router(sop_router)
    return application


#: ``uvicorn app.main:app`` 使用的模块级应用。
app = create_app()
