from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from api.deps import get_db_path
from api.routers import analytics, auth, catalog, configuration, customers, dashboard, operations, pos, suppliers, users
from api.security import allowed_origins, api_docs_enabled, assert_production_cookie_policy, origin_allowed
from core.auth import COOKIE_NAME, get_user_by_token, production_mode, seed_default_users
from core.db import init_db


class RequestGuardMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not origin_allowed(request):
            return JSONResponse(status_code=403, content={"detail": "تم رفض مصدر الطلب."})
        path = request.url.path
        docs_path = path in {"/docs", "/redoc", "/openapi.json"} or path.startswith("/docs/")
        if docs_path and production_mode() and api_docs_enabled():
            user = get_user_by_token(request.cookies.get(COOKIE_NAME), get_db_path())
            if not user:
                return JSONResponse(status_code=401, content={"detail": "يلزم تسجيل الدخول"})
            if user["role"] != "manager":
                return JSONResponse(status_code=403, content={"detail": "هذه العملية متاحة للمدير فقط"})
        return await call_next(request)


def create_app():
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        assert_production_cookie_policy()
        db_path = get_db_path()
        init_db(db_path)
        seed_default_users(db_path)
        yield

    expose_docs = api_docs_enabled()
    app = FastAPI(
        title="إدارة المتجر برو",
        lifespan=lifespan,
        docs_url="/docs" if expose_docs else None,
        redoc_url="/redoc" if expose_docs else None,
        openapi_url="/openapi.json" if expose_docs else None,
    )

    @app.exception_handler(Exception)
    async def hide_internal_error(_request, _exc):
        return JSONResponse(status_code=500, content={"detail": "حدث خطأ داخلي"})

    app.add_middleware(RequestGuardMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(auth.router)
    app.include_router(dashboard.router)
    app.include_router(catalog.router)
    app.include_router(configuration.router)
    app.include_router(customers.router)
    app.include_router(suppliers.router)
    app.include_router(operations.router)
    app.include_router(pos.router)
    app.include_router(analytics.router)
    app.include_router(users.router)
    return app


app = create_app()
