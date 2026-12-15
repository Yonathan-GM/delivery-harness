"""Checks that a call really came from Sim Hours and is fresh.

Sim Hours signs with Standard Webhooks (https://www.standardwebhooks.com):
  webhook-id:        unique message id (repeats of one message keep it)
  webhook-timestamp: unix seconds
  webhook-signature: space-separated "v1,<base64 HMAC-SHA256>" entries; any match is enough
The signed content is "<webhook-id>.<webhook-timestamp>.<raw body>". The key is the
base64-decoded rest of a "whsec_..." secret, or the raw secret bytes otherwise.
An Authorization: Bearer header is optional; if sent it must equal the secret.

Fallback, used only when no webhook-* headers are sent (the brief's scheme):
  Authorization: Bearer <secret>   (required)
  X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">
"""
import base64
import binascii
import hashlib
import hmac
import time


class AuthError(Exception):
    pass


# ---- Standard Webhooks ------------------------------------------------------
def signing_key(secret: str) -> bytes:
    if secret.startswith("whsec_"):
        try:
            return base64.b64decode(secret[len("whsec_"):], validate=True)
        except (binascii.Error, ValueError) as e:
            raise AuthError("signing secret is not valid base64 after whsec_") from e
    return secret.encode()


def sign_webhook(secret: str, msg_id: str, timestamp: int, raw_body: bytes) -> str:
    """The "v1,<base64>" signature entry for one message."""
    content = f"{msg_id}.{timestamp}.".encode() + raw_body
    digest = hmac.new(signing_key(secret), content, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def verify_webhook(secret: str, msg_id: str | None, timestamp: str | None,
                   signature: str | None, raw_body: bytes, max_age: int,
                   now: float | None = None) -> None:
    if not msg_id or not timestamp or not signature:
        raise AuthError("missing webhook-id, webhook-timestamp or webhook-signature")
    try:
        ts = int(timestamp)
    except ValueError as e:
        raise AuthError("malformed webhook-timestamp") from e
    now = time.time() if now is None else now
    if abs(now - ts) > max_age:
        raise AuthError("webhook-timestamp too far from now")
    expected = sign_webhook(secret, msg_id, ts, raw_body).encode()
    for entry in signature.split():
        if entry.partition(",")[0] == "v1" and hmac.compare_digest(entry.encode(), expected):
            return
    raise AuthError("signature mismatch")


# ---- legacy X-SimHours-Signature -------------------------------------------
def parse_signature(header: str) -> tuple[int, str]:
    parts = dict(p.strip().split("=", 1) for p in header.split(",") if "=" in p)
    try:
        return int(parts["t"]), parts["v1"]
    except (KeyError, ValueError) as e:
        raise AuthError("malformed signature header") from e


def sign(secret: str, t: int, raw_body: bytes) -> str:
    msg = f"{t}.".encode() + raw_body
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify_legacy(secret: str, authorization: str | None, signature: str | None,
                  raw_body: bytes, max_age: int, now: float | None = None) -> None:
    if not authorization or not hmac.compare_digest(authorization, f"Bearer {secret}"):
        raise AuthError("bad bearer token")
    if not signature:
        raise AuthError("missing signature")
    t, v1 = parse_signature(signature)
    now = time.time() if now is None else now
    if abs(now - t) > max_age:
        raise AuthError("stale signature")
    if not hmac.compare_digest(sign(secret, t, raw_body), v1):
        raise AuthError("signature mismatch")


# ---- entry point ------------------------------------------------------------
WEBHOOK_HEADERS = ("webhook-id", "webhook-timestamp", "webhook-signature")


def verify_request(secret: str, headers, raw_body: bytes, max_age: int,
                   now: float | None = None) -> None:
    """headers: a case-insensitive mapping (Starlette's request.headers)."""
    if not secret:
        return  # dev mode: no secret configured yet
    if any(headers.get(h) for h in WEBHOOK_HEADERS):
        authorization = headers.get("authorization")
        if authorization is not None and not hmac.compare_digest(
                authorization.encode(), f"Bearer {secret}".encode()):
            raise AuthError("bad bearer token")
        verify_webhook(secret, headers.get("webhook-id"), headers.get("webhook-timestamp"),
                       headers.get("webhook-signature"), raw_body, max_age, now)
        return
    verify_legacy(secret, headers.get("authorization"), headers.get("x-simhours-signature"),
                  raw_body, max_age, now)

