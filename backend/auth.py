"""Per-user access tokens: every user-scoped route must prove it owns the user_id.

POST /user returns {user_id, token}; the browser sends `Authorization: Bearer <token>`.
The token is HMAC-SHA256(secret, user_id): no token table, nothing to leak from the
DB, and it can't be forged without the server secret.

Secret: FORKCAST_SECRET env var, else a random one generated once into
backend/.auth_secret (gitignored). Rotating it signs every user out.

Tokens last TTL_DAYS and every authenticated response carries a fresh one in
X-Forkcast-Token, so active users stay signed in and idle sessions die. Signing back in after
expiry is only possible from the server's own machine (see app._swiggy_key).
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path

from fastapi.responses import JSONResponse

_SECRET_FILE = Path(__file__).parent / ".auth_secret"

# Routes anyone may call: the health/mode probe, creating a user, the onboarding quiz.
# shortcut: /mcp/addresses uses the server's single Swiggy login, so it stays open for
# onboarding (street lines redacted); per-user Swiggy OAuth removes this in production.
PUBLIC = {("POST", "/user"), ("GET", "/mode"), ("GET", "/daily/quiz"), ("GET", "/mcp/addresses"),
          ("GET", "/push/vapid-public-key"), ("GET", "/docs"), ("GET", "/openapi.json"), ("GET", "/ping")}
# Server-wide Swiggy state. The OAuth callback is localhost:8765 on this machine, so only
# its owner can finish a login; /mcp/tools and /im/search would be open proxies on the shared token.
LOOPBACK_ONLY = {("POST", "/daily/nightly"), ("POST", "/auth/swiggy/logout"), ("POST", "/auth/swiggy/start"),
                 ("GET", "/auth/swiggy/status"), ("GET", "/mcp/tools"), ("GET", "/im/search")}
MAX_BODY = 8 * 1024 * 1024   # the 5 MB diet-plan upload, base64-encoded, plus JSON
_TOKEN = re.compile(r"(\d{1,12})\.(\d{1,12})\.([0-9a-f]{64})", re.ASCII)
_USER_PATH = re.compile(r"^/(?:daily|wallet)/(\d+)(?:/|$)")
_PLAN_PATH = re.compile(r"^/plan/(\d+)(?:/|$)")
_SLOT_PATH = re.compile(r"^/slot/(\d+)(?:/|$)")


def _secret():
    s = os.environ.get("FORKCAST_SECRET")
    if s:
        return s.encode()
    try:   # owner-only, created atomically so two workers can't race
        fd = os.open(_SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    s = _SECRET_FILE.read_text().strip()
    if len(s) < 32:   # an empty key (crash mid-write) would let anyone forge tokens: fail closed
        raise RuntimeError(f"{_SECRET_FILE} is empty or too short: delete it or set FORKCAST_SECRET")
    return s.encode()


TTL_DAYS = 30


def token_for(user_id, exp=""):
    return hmac.new(_secret(), f"{int(user_id)}.{exp}".rstrip(".").encode(), hashlib.sha256).hexdigest()


def user_from(header, now=None):
    """'Bearer <uid>.<exp>.<sig>' -> uid, or None if missing, forged or expired."""
    if not header or not header.startswith("Bearer "):
        return None
    # strict ASCII shape: a non-ASCII signature made compare_digest raise (an unauthenticated 500)
    if not (m := _TOKEN.fullmatch(header[7:].strip())):
        return None
    uid, exp, sig = m.groups()
    if int(exp) < (time.time() if now is None else now):
        return None
    if not hmac.compare_digest(sig, token_for(uid, exp)):
        return None
    return int(uid)


def bearer(user_id, now=None):
    exp = int((time.time() if now is None else now) + TTL_DAYS * 86400)
    return f"{int(user_id)}.{exp}.{token_for(user_id, exp)}"


def owner_of(conn, path):
    """user_id that owns the plan/slot in the path; None if the path has none."""
    if m := _PLAN_PATH.match(path):
        r = conn.execute("SELECT user_id FROM plans WHERE id = ?", (int(m[1]),)).fetchone()
        return r[0] if r else -1
    if m := _SLOT_PATH.match(path):
        r = conn.execute("SELECT p.user_id FROM meal_slots s JOIN plans p ON s.plan_id = p.id WHERE s.id = ?",
                         (int(m[1]),)).fetchone()
        return r[0] if r else -1
    return None


def is_local(request):
    """True only for a caller on the server itself. Behind the reverse proxy every
    request comes from 127.0.0.1, so anything the proxy forwarded is NOT local."""
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1") and not any(
        h in request.headers for h in ("x-forwarded-for", "x-real-ip", "forwarded", "via"))


def _deny(code, msg):
    return JSONResponse({"detail": msg}, status_code=code)


def middleware(get_conn):
    async def check(request, call_next):
        path = request.scope["path"]   # not request.url: that is built from the Host header, which a client sets
        key = (request.method, path)
        # every route reads its whole body into memory (POST /user is public): cap it up front;
        # a chunked body has no length to check, and browsers never send one
        size = request.headers.get("content-length")
        if (size is None and "transfer-encoding" in request.headers) or (
                size is not None and (not size.isdigit() or int(size) > MAX_BODY)):
            return _deny(413, "Request too large")
        if request.method == "OPTIONS" or key in PUBLIC:
            return await call_next(request)
        if key in LOOPBACK_ONLY:
            return await call_next(request) if is_local(request) else _deny(403, "local only")
        uid = user_from(request.headers.get("authorization"))
        if uid is None:
            return _deny(403, "Sign in again: missing or invalid session")
        if (m := _USER_PATH.match(path)) and int(m[1]) != uid:
            return _deny(403, "Not your account")
        conn = get_conn()
        try:
            # a deleted account's token is dead even before it expires
            alive = conn.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone()
            owner = owner_of(conn, path)
        finally:
            conn.close()
        if not alive:
            return _deny(403, "Sign in again: missing or invalid session")
        if owner is not None and owner != uid:
            return _deny(403 if owner != -1 else 404, "Not your plan" if owner != -1 else "Not found")
        # any user_id the request carries (query or body, whatever the content-type) must be the caller's
        claimed = [request.query_params.get("user_id")]
        body = await request.body()   # starlette caches it for the route
        if body:
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):   # deeply nested JSON; the route answers 400/422
                data = None
            if isinstance(data, dict):
                claimed.append(data.get("user_id"))
        if any(c is not None and str(c) != str(uid) for c in claimed):
            return _deny(403, "Not your account")
        response = await call_next(request)
        if response.status_code < 400 and not (request.method == "DELETE" and _USER_PATH.match(path)):
            response.headers["X-Forkcast-Token"] = bearer(uid)   # sliding renewal
            response.headers["Cache-Control"] = "no-store, private"   # a token must never sit in a cache
            response.headers["Vary"] = "Authorization"
        return response
    return check
