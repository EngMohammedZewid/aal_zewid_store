"""Process-wide request protections. These checks do not open the database."""

import os

from core.auth import production_mode


class SecurityConfigError(RuntimeError):
    """The process configuration would weaken production session security."""


def cookie_secure():
    """Return whether the session cookie must be marked Secure.

    Production always uses Secure. A proxy header cannot turn that off.
    Local tests stay on plain HTTP unless STORE_COOKIE_SECURE=1.
    """
    if production_mode():
        if os.environ.get("STORE_COOKIE_SECURE") == "0":
            raise SecurityConfigError("Production cannot disable Secure session cookies.")
        return True
    return os.environ.get("STORE_COOKIE_SECURE") == "1"


def assert_production_cookie_policy():
    cookie_secure()


def allowed_origins():
    local_origin = os.environ.get("STORE_LOCAL_ORIGIN", "").strip()
    if local_origin:
        if local_origin == "*":
            raise SecurityConfigError("STORE_LOCAL_ORIGIN cannot be a wildcard while cookies are used.")
        return [local_origin]
    origins = ["http://localhost:5173", "http://127.0.0.1:5173"]
    for item in os.environ.get("STORE_CORS_ORIGINS", "").split(","):
        origin = item.strip()
        if not origin:
            continue
        if origin == "*":
            raise SecurityConfigError("STORE_CORS_ORIGINS cannot be a wildcard while cookies are used.")
        origins.append(origin)
    return origins


def api_docs_enabled():
    if not production_mode():
        return True
    return os.environ.get("STORE_ENABLE_API_DOCS") == "1"


def origin_allowed(request):
    """Reject a browser Origin that is outside the configured first-party hosts.

    Test clients that omit Origin are accepted. SameSite=Lax already withholds
    the cookie on cross-site POST. This check covers a browser that still sends
    Origin. The forwarded protocol is not consulted, so a proxy cannot widen it.
    """
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return True
    if origin in allowed_origins():
        return True
    return origin == f"{request.url.scheme}://{request.url.netloc}"
