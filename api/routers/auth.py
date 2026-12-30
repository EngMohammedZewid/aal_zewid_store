import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from api.deps import get_current_user, get_db_path, unwrap
from api.schemas import LoginIn, PasswordChangeIn
from api.security import cookie_secure
from core.auth import COOKIE_NAME, SESSION_HOURS, authenticate, create_session, delete_session, update_user

router = APIRouter(prefix="/api/auth", tags=["auth"])

_LOGIN_WINDOW_SECONDS = 600
_LOGIN_FAILURE_LIMIT = 8
_login_failures = {}


def reset_login_throttle():
    _login_failures.clear()


def _throttle_key(request, username):
    host = request.client.host if request.client else ""
    return f"{host}|{(username or '').strip().lower()}"


def _throttled(key):
    now = time.monotonic()
    recent = [stamp for stamp in _login_failures.get(key, []) if now - stamp < _LOGIN_WINDOW_SECONDS]
    if recent:
        _login_failures[key] = recent
    elif key in _login_failures:
        del _login_failures[key]
    return len(recent) >= _LOGIN_FAILURE_LIMIT


def _record_failure(key):
    _login_failures.setdefault(key, []).append(time.monotonic())


def _cookie_kwargs():
    return {
        "httponly": True,
        "samesite": "lax",
        "secure": cookie_secure(),
        "path": "/",
    }


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response):
    key = _throttle_key(request, body.username)
    if _throttled(key):
        raise HTTPException(status_code=429, detail="تم إيقاف محاولات الدخول مؤقتاً. حاول بعد قليل.")
    user = authenticate(body.username, body.password, get_db_path())
    if not user:
        _record_failure(key)
        raise HTTPException(status_code=401, detail="اسم المستخدم أو كلمة المرور غير صحيحة")
    _login_failures.pop(key, None)
    previous = request.cookies.get(COOKIE_NAME)
    token = create_session(user["id"], get_db_path())
    if previous and previous != token:
        delete_session(previous, get_db_path())
    response.set_cookie(key=COOKIE_NAME, value=token, max_age=SESSION_HOURS * 3600, **_cookie_kwargs())
    return user


@router.post("/logout")
def logout(request: Request, response: Response):
    delete_session(request.cookies.get(COOKIE_NAME), get_db_path())
    response.delete_cookie(COOKIE_NAME, **_cookie_kwargs())
    return {"ok": True}


@router.post("/password")
def change_password(body: PasswordChangeIn, request: Request, response: Response, user=Depends(get_current_user)):
    """Change your own password. Other devices are signed out; this one stays signed in."""
    key = _throttle_key(request, user["username"])
    if _throttled(key):
        raise HTTPException(status_code=429, detail="تم إيقاف المحاولات مؤقتاً. حاول بعد قليل.")
    if not authenticate(user["username"], body.current_password, get_db_path()):
        _record_failure(key)
        raise HTTPException(status_code=400, detail="كلمة المرور الحالية غير صحيحة.")
    if not body.new_password:
        raise HTTPException(status_code=400, detail="اكتب كلمة المرور الجديدة.")
    unwrap(update_user(user["id"], get_db_path(), password=body.new_password))
    _login_failures.pop(key, None)
    token = create_session(user["id"], get_db_path())
    response.set_cookie(key=COOKIE_NAME, value=token, max_age=SESSION_HOURS * 3600, **_cookie_kwargs())
    return {"ok": True}


@router.get("/me")
def me(user=Depends(get_current_user)):
    return user
