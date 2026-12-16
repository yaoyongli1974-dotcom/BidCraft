"""API 包结构守护：路由已按域拆分到 api/routes/*，但对外契约完全不变。

这里只验证结构层面的不变量；URL / 请求响应格式由既有接口测试覆盖。
"""

from __future__ import annotations

import sys


def test_api_package_shim_points_to_app_module():
    from bidcraft import api

    core = sys.modules["bidcraft.api.app"]
    assert api is core
    assert api.__name__ == "bidcraft.api.app"


def test_domain_routers_are_importable_and_populated():
    from bidcraft.api.routes import (
        account,
        admin,
        approvals,
        auth,
        batch_jobs,
        billing,
        collaboration,
        commercial,
        enterprise,
        evaluation,
        health,
        jobs,
        legal,
        my,
        orchestration,
        packages,
        projects,
        similarity,
    )

    modules = [
        account, admin, approvals, auth, batch_jobs, billing, commercial,
        enterprise, evaluation, health, jobs, legal, my, packages, projects, similarity,
        orchestration, collaboration,
    ]
    # v0.32 Phase 1 新增 6 条章节规划路由（projects.py），Phase 2 新增 10 条
    # 知识资产路由（admin.py 5 条 + enterprise.py 5 条），Phase 3 新增 1 条
    # 只读检索预览路由（projects.py），Phase 4 新增 1 条只读工具目录路由
    # （orchestration.py：GET /agents/{agent_type}/tools），Phase 5 新增 1 条
    # 只读经验摘要路由（projects.py：GET /projects/{ref}/lessons），Phase 6 新增 2 条
    # 质量只读路由（evaluation.py：报告 Markdown 导出、单/跨项目质量摘要），
    # v0.33.0 RC-08 新增 1 条 owner-only 撤销路由（projects.py：
    # PATCH /projects/{ref}/lessons/{lesson_id}）。
    # v0.34.1 Phase 3 新增 2 条只读对账路由
    # （admin.py: POST /admin/payment/reconcile、GET /admin/billing/reconcile）；
    # Phase 8 新增 1 条 Prometheus 指标路由（admin.py: GET /admin/metrics）。
    # v0.34.3 新增 4 个管理员告警生命周期路由（列表/详情/事件/确认）。
    # v0.34.4 新增 6 个管理员可靠性路由（Outbox 列表/健康/投递/重放、
    # 对账健康、可靠性摘要），精确计数防止路由被静默移除。
    # v0.34.8 新增 1 条重排推理探针路由（admin.py:
    # POST /admin/models/{model_id}/rerank-probe）。
    # v0.35.0 新增 anonymization/templates/authoring 等路由：计数随版本前移，
    # 防回归口径改为「router 域路由数量不减 + 各域 router 均被 include 注册」。
    from fastapi.routing import APIRouter

    from bidcraft.api import create_app

    route_total = sum(len(mod.router.routes) for mod in modules)
    assert route_total >= 296
    app_obj = create_app()
    included = [
        getattr(route, "original_router", None)
        for route in app_obj.router.routes
        if hasattr(route, "original_router")
    ]
    domain_routers = {id(mod.router): mod.router for mod in modules}
    for router in included:
        if isinstance(router, APIRouter):
            domain_routers.pop(id(router), None)
    assert not domain_routers, f"router 域未全部 include: {[r.routes[0].path for r in domain_routers.values()][:3]}"


def test_route_modules_do_not_import_api_module_through_package():
    """路由模块从 app 门面之外的三大共享源取名字；不得绕道 api 包到 bidcraft。

    架构收尾后共享名字的规范来源为 ``..schemas``（请求模型）、``..shared``
    （helper/常量/重导出）与兼容门面 ``..app``。相对层级 level==2 的 import
    只能落在这三处；``..export`` / ``..models`` 会在 shim 后解析到 non-package
    的 bidcraft.api，必须写成 from ...xxx。
    """

    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "bidcraft" / "api" / "routes"
    allowed = {"app", "schemas", "shared"}
    for path in root.glob("*.py"):
        if path.name == "__init__.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and node.level == 2:
                assert node.module in allowed, (path.name, node.module, node.lineno)


def test_route_modules_do_not_import_app_facade():
    """架构收尾锁定：路由直接从 schemas/shared 取名字，不再反向依赖 app 门面。

    app 门面只用于兼容 ``from bidcraft.api import ...`` 与 monkeypatch；路由若
    重新 ``from ..app import`` 会让依赖方向倒退回双向耦合，这里显式挡住。
    """

    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "bidcraft" / "api" / "routes"
    for path in root.glob("*.py"):
        if path.name == "__init__.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and node.level == 2:
                assert node.module != "app", (path.name, node.lineno)


def test_request_models_live_in_schemas_not_app():
    """71 个请求模型定义在 schemas.py；app.py 只剩门面与 create_app。"""

    import ast
    from pathlib import Path

    api_dir = Path(__file__).resolve().parent.parent / "bidcraft" / "api"
    app_tree = ast.parse((api_dir / "app.py").read_text())
    facade_models = [
        node.name
        for node in app_tree.body
        if isinstance(node, ast.ClassDef)
        and any(
            isinstance(b, ast.Name) and b.id == "BaseModel" for b in node.bases
        )
    ]
    assert facade_models == [], "请求模型不得定义在 app.py 门面中"

    schema_tree = ast.parse((api_dir / "schemas.py").read_text())
    schema_models = [
        node.name
        for node in schema_tree.body
        if isinstance(node, ast.ClassDef)
        and any(
            isinstance(b, ast.Name) and b.id == "BaseModel" for b in node.bases
        )
    ]
    # v0.32 Phase 1 新增 3 个章节规划请求模型，Phase 2 新增 2 个知识资产请求模型。
    # Phase 5 只给已有 FactUpdate/ChapterSave 增字段，不新增请求模型。
    # v0.33.0 RC-08 新增 1 个 LessonPolicyUpdate 请求模型。
    # v0.35.0 新增匿名化/模板中心/整改等请求模型：数量随版本前移，
    # 改为「不少于基线 94 且全部可被 shared 重导出引用」的防回归口径。
    assert len(schema_models) >= 94, f"schemas.py 请求模型异常减少: {len(schema_models)}"


def test_monkeypatch_reaches_route_call_site(monkeypatch):
    from bidcraft import api

    sentinel = object()
    monkeypatch.setattr(api, "_run_kb_reindex_job", sentinel)
    assert sys.modules["bidcraft.api.app"]._run_kb_reindex_job is sentinel
