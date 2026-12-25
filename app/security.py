"""Authentication helpers for webhooks, the call media stream and the dashboard."""
import base64
import hashlib
import hmac
import ipaddress
import logging
import secrets
import time
from typing import Dict, Optional

from fastapi import HTTPException, Request, status

from app.config.settings import settings

logger = logging.getLogger("nyra.security")

DASHBOARD_COOKIE = "nyra_session"
DASHBOARD_SESSION_SECONDS = 7 * 24 * 3600
STREAM_TOKEN_SECONDS = 120

_LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}
_PROXY_HEADERS = {"forwarded", "x-real-ip", "via", "cf-connecting-ip", "true-client-ip"}

# Signs stream tokens when no TELEPHONY_WEBHOOK_TOKEN is configured (development only).
_process_key = secrets.token_bytes(32)
# Tokens already used by this process: signature -> expiry time.
_used_stream_tokens: Dict[str, int] = {}


def safe_equals(provided: str, expected: str) -> bool:
    """Constant-time comparison that is never true for an empty expected value."""
    if not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8", "surrogatepass"), expected.encode("utf-8"))


# --- WhatsApp -----------------------------------------------------------------

def verify_whatsapp_signature(raw_body: bytes, signature_header: Optional[str]) -> bool:
    """Check Meta's X-Hub-Signature-256 header against the raw request body."""
    app_secret = settings.whatsapp_app_secret
    if not app_secret:
        if settings.allow_insecure_webhooks:
            logger.warning("WHATSAPP_APP_SECRET is not set; accepting unsigned webhook (ALLOW_INSECURE_WEBHOOKS=true).")
            return True
        logger.error("Rejected WhatsApp webhook: WHATSAPP_APP_SECRET is not set.")
        return False

    expected = "sha256=" + hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not safe_equals(signature_header or "", expected):
        logger.warning("Rejected WhatsApp webhook: missing or invalid X-Hub-Signature-256.")
        return False
    return True


# --- Call media stream ----------------------------------------------------------

def _stream_signature(call_id: str, expires: int, nonce: str) -> str:
    key = settings.telephony_webhook_token.encode("utf-8") or _process_key
    message = f"nyra-stream\n{call_id}\n{expires}\n{nonce}".encode("utf-8")
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def create_stream_token(call_id: str) -> str:
    """Create a short-lived token that allows one media stream for one call."""
    expires = int(time.time()) + STREAM_TOKEN_SECONDS
    nonce = secrets.token_urlsafe(9)
    return f"{expires}.{nonce}.{_stream_signature(call_id, expires, nonce)}"


def consume_stream_token(call_id: str, token: str) -> bool:
    """Validate a stream token and mark it as used."""
    parts = token.split(".")
    if len(parts) != 3 or not (parts[0].isascii() and parts[0].isdigit()) or len(parts[0]) > 12:
        return False

    expires, nonce, signature = int(parts[0]), parts[1], parts[2]
    if not safe_equals(signature, _stream_signature(call_id, expires, nonce)):
        return False

    now = int(time.time())
    for used, used_expires in list(_used_stream_tokens.items()):
        if used_expires < now:
            del _used_stream_tokens[used]

    if expires < now or signature in _used_stream_tokens:
        return False
    _used_stream_tokens[signature] = expires
    return True


# --- Dashboard ------------------------------------------------------------------

def is_direct_local_request(request: Request) -> bool:
    """True only for a request made on this machine, not one relayed by a tunnel or proxy."""
    for name in request.headers.keys():
        if name in _PROXY_HEADERS or name.startswith("x-forwarded-"):
            return False

    # Checking Host as well stops DNS rebinding from a web page open on this machine.
    if (request.url.hostname or "").lower() not in _LOCAL_HOSTNAMES:
        return False

    try:
        address = ipaddress.ip_address(request.client.host if request.client else "")
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_loopback


def _session_signature(expires: int) -> str:
    message = f"nyra-dashboard-session\n{expires}".encode("utf-8")
    return hmac.new(settings.dashboard_token.encode("utf-8"), message, hashlib.sha256).hexdigest()


def create_dashboard_session() -> str:
    expires = int(time.time()) + DASHBOARD_SESSION_SECONDS
    return f"{expires}.{_session_signature(expires)}"


def _is_valid_dashboard_session(cookie: str) -> bool:
    expires, _, signature = cookie.partition(".")
    if not (expires.isascii() and expires.isdigit()) or len(expires) > 12:
        return False
    return safe_equals(signature, _session_signature(int(expires))) and int(expires) >= time.time()


def has_dashboard_access(request: Request) -> bool:
    if not settings.dashboard_token:
        return is_direct_local_request(request)

    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and safe_equals(credentials.strip(), settings.dashboard_token):
        return True
    return _is_valid_dashboard_session(request.cookies.get(DASHBOARD_COOKIE, ""))


def require_dashboard_access(request: Request) -> None:
    """FastAPI dependency protecting the dashboard API."""
    if has_dashboard_access(request):
        return
    if settings.dashboard_token:
        detail = "Dashboard token required. Log in on the dashboard page or send 'Authorization: Bearer <DASHBOARD_TOKEN>'."
    else:
        detail = (
            "The dashboard is only available at http://localhost on the machine running Nyra. "
            "Set DASHBOARD_TOKEN in .env to use it from elsewhere."
        )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )
