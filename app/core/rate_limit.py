"""
轻量级内存限流中间件（无第三方依赖，无 Redis）。

设计要点：
1. 固定窗口计数（fixed window）：
   每个 key（= 规则前缀 + 身份）在 window_seconds 内最多 limit 次，
   超限返回 HTTP 429 且响应体走统一信封格式（code=429, success=false）。
2. 身份识别：
   优先用 JWT 里的 sub（邮箱，解码失败/无 token 回退到客户端 IP），
   这样同一局域网多用户不会互相影响；登录/注册这类无 token 接口按 IP 限制。
3. 只对「高危接口」限流（规则见 DEFAULT_RULES），其它接口默认放行，
   避免误伤正常业务。
4. 线程安全：FastAPI 同步中间件会跨线程调用，用 threading.Lock 保护计数表。
5. 内存回收：计数表过期项在每次写入时顺手清理，防止长跑内存泄漏。
6. 多 worker 部署时每个进程独立计数（限流值 * worker 数 = 实际总上限），
   生产建议前置 Nginx/网关再做一层全局限流。

路由规则支持三种匹配方式：
  - 精确匹配：  "/auth/login"
  - 前缀匹配：  "/auth/"（以 / 结尾表示该前缀下所有接口）
  - 方法限定：  规则前加 "POST " / "GET " 等（如 "POST /auth/login"）
"""

import threading
import time
from typing import Dict, List, Optional, Tuple

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

try:  # 延迟引用，避免循环依赖（security 里导入了 fastapi 与 database）
    from app.core.security import decode_access_token
except Exception:  # pragma: no cover
    decode_access_token = None  # type: ignore


# (规则, 窗口秒数, 窗口内最大次数)
DEFAULT_RULES: List[Tuple[str, int, int]] = [
    # 登录 / 注册 / 改密：防暴力破解与撞库
    ("POST /auth/login", 60, 10),            # 每分钟 10 次
    ("POST /auth/register", 60, 5),          # 每分钟 5 次
    ("POST /auth/change-password", 60, 5),   # 每分钟 5 次
    ("POST /auth/token", 60, 10),            # Swagger OAuth2 登录同一限制
    # 导出：重资源（全表查询 + openpyxl 生成 Excel），防重复打爆
    ("/inventory/export/", 60, 3),           # 每分钟 3 次（前缀匹配）
    # 导入 / 刷新：重资源，防重复触发
    ("/inventory/import", 60, 3),
    ("/inventory/owner-map/refresh", 60, 3),
    # 兜底：普通接口按身份/IP 每分钟 120 次
    ("/", 60, 120),
]


def _client_ip(request: Request) -> str:
    """取客户端 IP：优先 X-Forwarded-For 首段（反向代理场景），否则 remote_addr"""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _identity(request: Request) -> str:
    """限流身份：优先 JWT 里的 sub（邮箱），解析失败回退 IP"""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer ") and decode_access_token:
        token = auth[7:].strip()
        if token:
            try:
                payload = decode_access_token(token)
                sub = payload.get("sub")
                if sub:
                    return f"user:{sub}"
            except Exception:
                # token 无效/过期：直接回退 IP，不在这里拦截（让鉴权层处理 401）
                pass
    return f"ip:{_client_ip(request)}"


def _match_rule(method: str, path: str, rule: str) -> bool:
    """判断请求是否命中规则：支持 'METHOD /path'、'METHOD /prefix/'、'/path'"""
    parts = rule.split(" ", 1)
    if len(parts) == 2:
        rule_method, rule_path = parts
        if method.upper() != rule_method.upper():
            return False
    else:
        rule_path = rule

    if rule_path.endswith("/"):
        return path.startswith(rule_path)
    # 精确匹配（允许带尾斜杠的等价写法）
    if path == rule_path or path == rule_path.rstrip("/"):
        return True
    # 无尾斜杠时也兼容前缀匹配（如 /inventory/import 命中 /inventory/import-all）
    return path.startswith(rule_path)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """基于内存固定窗口的限流中间件。

    用法（在 app/main.py）：
        app.add_middleware(RateLimitMiddleware)
        # 可自定义规则：
        # app.add_middleware(RateLimitMiddleware, rules=[...])
    """

    def __init__(
        self,
        app: ASGIApp,
        rules: Optional[List[Tuple[str, int, int]]] = None,
        enabled: bool = True,
    ) -> None:
        super().__init__(app)
        self.rules = rules if rules is not None else DEFAULT_RULES
        self.enabled = enabled
        # key: (rule_identity, window_start) -> 现成计数
        self._buckets: Dict[str, Tuple[int, int]] = {}
        self._lock = threading.Lock()
        self._last_gc = 0.0

    def _gc(self, now: int) -> None:
        """清理已过期窗口，避免内存无限增长"""
        if now - self._last_gc < 60:  # 最多每 60 秒清一次
            return
        self._last_gc = now
        expired = [k for k, (_, start) in self._buckets.items() if now - start > 3600]
        for k in expired:
            self._buckets.pop(k, None)

    def _hit(self, key: str, window: int, limit: int) -> Tuple[bool, int]:
        """计数 +1，返回 (是否允许, 剩余次数)。"""
        now = int(time.time())
        window_start = now - (now % window)
        with self._lock:
            self._gc(now)
            bucket_key = f"{key}@{window_start}"
            _, count = self._buckets.get(bucket_key, (window_start, 0))
            if count >= limit:
                return False, 0
            self._buckets[bucket_key] = (window_start, count + 1)
            return True, max(0, limit - count - 1)

    async def dispatch(self, request: Request, call_next):
        if not self.enabled:
            return await call_next(request)

        path = request.url.path
        method = request.method

        # 找到第一条命中的规则（规则顺序 = 优先级）
        matched: Optional[Tuple[str, int, int]] = None
        for rule, window, limit in self.rules:
            if _match_rule(method, path, rule):
                matched = (rule, window, limit)
                break
        if matched is None:
            return await call_next(request)

        rule, window, limit = matched
        ident = _identity(request)
        key = f"{rule}|{ident}"
        allowed, remaining = self._hit(key, window, limit)

        if not allowed:
            return JSONResponse(
                status_code=429,
                content={
                    "code": 429,
                    "success": False,
                    "message": "请求过于频繁，请稍后再试",
                },
                headers={
                    "Retry-After": str(window),
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": "0",
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response
