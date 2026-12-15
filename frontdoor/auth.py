"""Checks that a call really came from Sim Hours and is fresh.

Sim Hours sends:
  Authorization: Bearer <registration secret>
  X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">
keyed with the same secret (RFC 2104).
"""
import hashlib
import hmac
import time


class AuthError(Exception):
    pass


def parse_signature(header: str) -> tuple[int, str]:
    parts = dict(p.strip().split("=", 1) for p in header.split(",") if "=" in p)
    try:
        return int(parts["t"]), parts["v1"]
    except (KeyError, ValueError) as e:
        raise AuthError("malformed signature header") from e


def sign(secret: str, t: int, raw_body: bytes) -> str:
    msg = f"{t}.".encode() + raw_body
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify(secret: str, authorization: str | None, signature: str | None,
           raw_body: bytes, max_age: int, now: float | None = None) -> None:
    if not secret:
        return  # dev mode: no secret configured yet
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
