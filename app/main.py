from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.database import engine, Base, SessionLocal
from app.routers import users, sellfox, inventory, auth, rbac
from app.core.response import UnifiedResponseMiddleware, register_exception_handlers

# 导入模型确保建表
from app.models import (
    user,
    inventory as inventory_models,
    rbac as rbac_models,
    user_log as user_log_models,
    export_log as export_log_models,
)

# 自动创建表结构（如果表已存在则会跳过）
Base.metadata.create_all(bind=engine)
from app.core.sellfox_client import sellfox_token_manager

# ---------- 初始化默认角色和权限 ----------
def init_default_data():
    """首次启动时创建默认 admin 角色和基础权限"""
    db = SessionLocal()
    try:
        # 创建 admin 角色（如果不存在）
        from app.models.rbac import Role, Permission
        admin = db.query(Role).filter(Role.code == "admin").first()
        if not admin:
            admin = Role(name="管理员", code="admin", description="系统管理员，拥有所有权限")
            db.add(admin)
            db.commit()
            db.refresh(admin)

        # viewer 角色不再种子：查看者可在角色管理里删除，删除后重启服务不应复活。
        # （此前每次启动都会按 code=viewer 查不到就重建，导致删了又出现）

        # 创建默认权限（如果不存在）
        # 权限树结构（前端按菜单树展示）：
        #   库存管理：页面 + 国内仓Tab/海外仓Tab + 各平台（含子权限）
        #   基础管理：账号管理(新增/重置密码/删除) + 权限管理(页面)
        from app.core.permissions_catalog import default_permissions as catalog_platform_permissions

        default_permissions = [
            # 页面权限
            {"name": "库存管理页面", "code": "page:inventory", "type": "page"},
            {"name": "国内仓Tab", "code": "tab:domestic", "type": "tab"},
            {"name": "海外仓Tab", "code": "tab:overseas", "type": "tab"},
            {"name": "转运库存Tab", "code": "tab:transit", "type": "tab"},
            {"name": "转运明细Tab", "code": "tab:transit_detail", "type": "tab"},
            # 平台权限（含子权限，全部来自权限目录 catalog）
            *catalog_platform_permissions(),
            # 导出权限（按仓独立控制：勾哪个仓的导出，才看得到/调得动该仓的导出）
            {"name": "国内仓导出", "code": "export:domestic", "type": "action"},
            {"name": "海外仓导出", "code": "export:overseas", "type": "action"},
            # 基础管理树：账号管理操作权限
            {"name": "账号管理页面", "code": "page:users", "type": "page"},
            {"name": "新增账号权限", "code": "action:users:create", "type": "action"},
            {"name": "重置密码权限", "code": "action:users:reset_password", "type": "action"},
            {"name": "删除账号权限", "code": "action:users:delete", "type": "action"},
            # 基础管理树：权限管理
            {"name": "权限管理页面", "code": "page:rbac", "type": "page"},
            # 数据权限：导出权限已按仓拆成 export:domestic / export:overseas，无接口使用 data:export，不再种子。
            # data:import 保留（/inventory/import-* 接口仍校验它，但导入只能后端手动执行，不放进权限树）。
            {"name": "导入数据权限", "code": "data:import", "type": "data"},
        ]

        for p in default_permissions:
            existing = db.query(Permission).filter(Permission.code == p["code"]).first()
            if not existing:
                db.add(Permission(
                    name=p["name"],
                    code=p["code"],
                    type=p["type"],
                    description=p.get("description"),
                ))
            elif existing.name != p["name"]:
                # 展示名变更（如 Shopee → Shopee & Lazada、派速捷 → 速派捷）同步刷新
                existing.name = p["name"]
        db.commit()

    finally:
        db.close()

init_default_data()


app = FastAPI(
    title="AllLink 后端服务",
    description="FastAPI + MySQL + RBAC 权限系统 + 多仓库库存管理",
    version="2.0.0"
)

# 注册 CORS 中间件（必须放在 UnifiedResponseMiddleware 之前，否则跨域预检请求会被拦截）
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://keen-douhua-7da648.netlify.app",  # 生产前端
        "http://localhost:3000",                     # 本地前端开发
        "http://localhost:5173",                     # Vite 本地开发
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 注册限流中间件（轻量内存固定窗口；放在 CORS 之后、统一响应封装之前）
# 规则见 app/core/rate_limit.py 的 DEFAULT_RULES：登录/改密/导出/导入等高频高危接口单独限流
from app.core.rate_limit import RateLimitMiddleware
app.add_middleware(RateLimitMiddleware)

# 注册全局统一响应中间件
app.add_middleware(UnifiedResponseMiddleware)

# 注册全局异常处理器
register_exception_handlers(app)

# 注册路由
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(rbac.router)
app.include_router(sellfox.router)
app.include_router(inventory.router)

@app.get("/")
def root():
    return {"message": "Welcome to AllLink Backend v2.0"}
