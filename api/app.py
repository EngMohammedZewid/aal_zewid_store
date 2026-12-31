import hmac
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from api.deps import get_db_path
from api.routers import analytics, auth, business, catalog, category_import, configuration, customers, dashboard, operations, pos, product_import, settings, supplier_import, suppliers, users
from api.security import allowed_origins, api_docs_enabled, assert_production_cookie_policy, origin_allowed
from core.auth import COOKIE_NAME, get_user_by_token, production_mode, seed_default_users
from core.backup import BackupSchedule, backup_directory
from core.db import get_connection, init_db

_shutdown_callback = None


def set_shutdown_callback(callback):
    """Register the local runtime's clean-exit hook. Tests leave this unset."""
    global _shutdown_callback
    _shutdown_callback = callback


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


class LocalOriginMiddleware(BaseHTTPMiddleware):
    """Accept only the one configured browser origin. Other hosts get no session."""

    async def dispatch(self, request: Request, call_next):
        origin = os.environ.get("STORE_LOCAL_ORIGIN", "").strip()
        if not origin:
            return await call_next(request)
        expected = urlparse(origin).netloc
        if request.headers.get("host", "") != expected:
            return JSONResponse(status_code=421, content={"detail": "هذا العنوان غير مسموح."})
        return await call_next(request)


def _frontend_response(dist: Path, full_path: str):
    root = dist.resolve()
    relative = (full_path or "").lstrip("/")
    if relative:
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            candidate = root / "index.html"
        if candidate.is_file():
            return FileResponse(candidate)
    return FileResponse(root / "index.html")


def create_app():
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        assert_production_cookie_policy()
        db_path = get_db_path()
        init_db(db_path)
        seed_default_users(db_path)
        backups = BackupSchedule(db_path).start() if backup_directory(db_path) else None
        try:
            yield
        finally:
            if backups is not None:
                backups.stop()
            if os.environ.get("STORE_RUNTIME") == "local-production":
                try:
                    connection = get_connection(db_path)
                    try:
                        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    finally:
                        connection.close()
                except sqlite3.Error:
                    pass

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
    app.add_middleware(LocalOriginMiddleware)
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
    app.include_router(settings.router)
    app.include_router(product_import.router)
    app.include_router(supplier_import.router)
    app.include_router(category_import.router)
    app.include_router(business.router)

    @app.get("/api/health", include_in_schema=False)
    def health():
        if os.environ.get("STORE_RUNTIME") != "local-production":
            return {"ok": True}
        frontend = os.environ.get("STORE_FRONTEND_DIST", "").strip()
        frontend_ready = bool(frontend) and (Path(frontend) / "index.html").is_file()
        try:
            connection = get_connection(get_db_path())
            try:
                row = connection.execute("SELECT 1").fetchone()
            finally:
                connection.close()
            if row is None:
                raise sqlite3.Error("empty health probe")
        except sqlite3.Error:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "database": "unavailable", "frontend": frontend_ready},
            )
        if not frontend_ready:
            return JSONResponse(status_code=503, content={"ok": False, "database": "ok", "frontend": False})
        return {"ok": True, "database": "ok", "frontend": True}

    token = os.environ.get("STORE_SHUTDOWN_TOKEN", "")
    if token:
        @app.post("/api/runtime/shutdown", include_in_schema=False)
        def shutdown(request: Request):
            supplied = request.headers.get("x-store-shutdown", "")
            client_host = request.client.host if request.client else ""
            if client_host not in {"127.0.0.1", "::1"} or not hmac.compare_digest(supplied, token):
                return JSONResponse(status_code=403, content={"detail": "تم رفض إيقاف التشغيل."})
            if _shutdown_callback is None:
                return JSONResponse(status_code=409, content={"detail": "إيقاف التشغيل غير متاح."})
            _shutdown_callback()
            return {"ok": True}

    frontend = os.environ.get("STORE_FRONTEND_DIST", "").strip()
    if frontend:
        dist = Path(frontend)
        @app.get("/{full_path:path}", include_in_schema=False)
        def frontend_page(full_path: str):
            blocked = full_path == "docs" or full_path.startswith("docs/") or full_path in {"redoc", "openapi.json"}
            if blocked and not api_docs_enabled():
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            return _frontend_response(dist, full_path)
        @app.get("/", include_in_schema=False)
        def frontend_index():
            return FileResponse(dist / "index.html")

    return app


app = create_app()
