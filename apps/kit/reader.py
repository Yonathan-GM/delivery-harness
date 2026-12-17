"""The model chain, for any product and for the factory: OpenAI-compatible chat
completions over urllib, tried provider by provider, answers validated by code.

- providers_from_env(): READER_CHAIN (`endpoint[:model],...`) or the older vars;
  endpoints simhours (sandbox), gateway (the order's model gateway), primary
  (alias groq), fallback (alias gemini). Entries without a key are skipped.
- ModelChain.ask(messages, validate): each provider in turn, inside a time
  budget; a 429 that fits is waited out once, a 5xx/connection error retried
  once, an invalid answer / timeout / 4xx moves on. validate() turns the parsed
  JSON into the caller's value or raises InvalidAnswer. Every call is recorded
  (provider, model, tokens, latency, outcome) and kept in .calls for the ledger.
A model never decides an amount or an action: callers validate its JSON and code
decides.
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

log = logging.getLogger("kit.reader")

DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "openai/gpt-oss-120b"
DEFAULT_SECOND_MODEL = "openai/gpt-oss-20b"      # same Groq key, separate rate limits
DEFAULT_FALLBACK_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_FALLBACK_MODEL = "gemini-3.5-flash"
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_FALLBACK_TIMEOUT_S = 60.0                # Gemini is slow (21-90 s seen live)
DEFAULT_DELIVER_DEADLINE_S = 120.0
DEFAULT_WORLD_RESERVE_S = 30.0                   # kept for the world calls after reading
MIN_CALL_S = 1.0                                 # no call is started with less time left
DEFAULT_MAX_RETRY_WAIT_S = 5.0                   # longest 429 wait while another model is left


def _env_float(env, name: str, default: float) -> float:
    try:
        return float(env.get(name) or default)
    except ValueError:
        return default


def reading_window(env=None) -> float:
    """Seconds of a delivery the reader may use: the deliver deadline minus the
    time kept for world calls (120 - 30 = 90 by default)."""
    env = os.environ if env is None else env
    return max(MIN_CALL_S, _env_float(env, "DELIVER_DEADLINE", DEFAULT_DELIVER_DEADLINE_S)
               - _env_float(env, "READER_WORLD_RESERVE_S", DEFAULT_WORLD_RESERVE_S))

@dataclass(frozen=True)
class Provider:
    name: str                       # endpoint: simhours | gateway | primary | fallback
    base_url: str
    api_key: str = field(repr=False)
    model: str = ""
    timeout: float | None = None    # per-call timeout; None -> the reader's default
    reasoning_effort: str | None = None

    @property
    def label(self) -> str:
        return f"{self.name}:{self.model}"


ENDPOINT_ALIASES = {"groq": "primary", "gemini": "fallback", "sandbox": "simhours"}


def _endpoint(kind: str, env) -> tuple[str, str, float] | None:
    """(base_url, api_key, timeout) for one endpoint kind, or None without a key."""
    if kind == "simhours":
        url, key = env.get("SIMHOURS_MODEL_OPENAI_BASE_URL"), env.get("SIMHOURS_MODEL_API_KEY")
        return (url, key, _env_float(env, "READER_TIMEOUT_S", DEFAULT_TIMEOUT_S)) \
            if url and key else None
    if kind == "gateway":
        url, key = env.get("READER_GATEWAY_BASE_URL"), env.get("READER_GATEWAY_API_KEY")
        return (url, key, _env_float(env, "READER_TIMEOUT_S", DEFAULT_TIMEOUT_S)) \
            if url and key else None
    if kind == "primary":
        key = env.get("READER_API_KEY")
        return (env.get("READER_BASE_URL") or DEFAULT_BASE_URL, key,
                _env_float(env, "READER_TIMEOUT_S", DEFAULT_TIMEOUT_S)) if key else None
    if kind == "fallback":
        key = env.get("READER_FALLBACK_API_KEY")
        return (env.get("READER_FALLBACK_BASE_URL") or DEFAULT_FALLBACK_BASE_URL, key,
                _env_float(env, "READER_FALLBACK_TIMEOUT_S", DEFAULT_FALLBACK_TIMEOUT_S)) \
            if key else None
    raise ValueError(f"unknown reader endpoint {kind!r}")


def _default_model(kind: str, env) -> str:
    if kind == "fallback":
        return env.get("READER_FALLBACK_MODEL") or DEFAULT_FALLBACK_MODEL
    if kind in ("simhours", "gateway"):
        return env.get("READER_GATEWAY_MODEL") or env.get("READER_MODEL") or DEFAULT_MODEL
    return env.get("READER_MODEL") or DEFAULT_MODEL


def providers_from_env(env=None) -> list[Provider]:
    """The model chain, tried in order; KeywordReader always comes after it.

    READER_CHAIN, when set: comma-separated `endpoint[:model]` entries, e.g.
    `groq:openai/gpt-oss-120b,groq:openai/gpt-oss-20b,gemini:gemini-3.5-flash`.
    Endpoints: simhours (sandbox), gateway (the order's model gateway), primary
    (alias groq: READER_BASE_URL/READER_API_KEY), fallback (alias gemini:
    READER_FALLBACK_*). Otherwise built from the existing vars: sandbox,
    gateway, READER_MODEL, READER_SECOND_MODEL (empty to drop), fallback.
    Entries without a key are skipped. gpt-oss models get reasoning_effort
    READER_REASONING_EFFORT (default low); the fallback endpoint gets
    READER_FALLBACK_REASONING_EFFORT (default low: Gemini's default thinking
    took 67 s live)."""
    env = os.environ if env is None else env
    chain = env.get("READER_CHAIN", "").strip()
    if chain:
        entries = []
        for item in (x.strip() for x in chain.split(",")):
            if not item:
                continue
            kind, _, model = item.partition(":")
            kind = ENDPOINT_ALIASES.get(kind.strip().lower(), kind.strip().lower())
            entries.append((kind, model.strip() or _default_model(kind, env)))
    else:
        entries = [("simhours", _default_model("simhours", env)),
                   ("gateway", _default_model("gateway", env)),
                   ("primary", _default_model("primary", env)),
                   ("primary", env.get("READER_SECOND_MODEL", DEFAULT_SECOND_MODEL)),
                   ("fallback", _default_model("fallback", env))]
    effort = env.get("READER_REASONING_EFFORT", "low") or None
    fallback_effort = env.get("READER_FALLBACK_REASONING_EFFORT", "low") or None
    out: list[Provider] = []
    for kind, model in entries:
        ep = _endpoint(kind, env)
        if ep is None or not model or any(p.name == kind and p.model == model for p in out):
            continue
        url, key, timeout = ep
        out.append(Provider(kind, url, key, model, timeout,
                            fallback_effort if kind == "fallback"
                            else effort if "gpt-oss" in model else None))
    return out


class InvalidAnswer(ValueError):
    pass


def parse_content(content: str):
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise InvalidAnswer("answer is not JSON") from e


class HttpError(Exception):
    def __init__(self, status: int, retry_after: float | None = None):
        super().__init__(f"HTTP {status}")
        self.status, self.retry_after = status, retry_after


def retry_after(value: str | None) -> float | None:
    """Seconds from a Retry-After header (seconds or an HTTP date), else None."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None



class ModelChain:
    """Providers tried in order for one JSON answer (see the module docstring)."""

    def __init__(self, providers: list[Provider] | None = None, timeout: float = DEFAULT_TIMEOUT_S,
                 retries: int = 1, budget: float = 60.0, sleep=time.sleep,
                 max_retry_wait: float | None = None, record=None, user_agent: str = "trp2-kit/1",
                 max_tokens: int | None = None):
        self.providers = providers if providers is not None else providers_from_env()
        self.timeout, self.retries, self.budget, self.sleep = timeout, retries, budget, sleep
        self.max_retry_wait = (max_retry_wait if max_retry_wait is not None else _env_float(
            os.environ, "READER_MAX_RETRY_WAIT_S", DEFAULT_MAX_RETRY_WAIT_S))
        self.record = record            # record(provider, subject, usage, seconds, outcome)
        self.user_agent, self.max_tokens = user_agent, max_tokens
        self.calls: list[dict] = []
        # provider label -> monotonic time until which it is skipped (after a timeout or
        # a 429 we did not wait out), while another provider is left to try
        self.down_until: dict[str, float] = {}
        self.down_s = _env_float(os.environ, "READER_DOWN_S", 300.0)

    def usage(self) -> dict:
        """Totals over every call so far: tokens by model, for the ledger."""
        out = {"calls": len(self.calls), "prompt_tokens": 0, "completion_tokens": 0,
               "models": sorted({c["model"] for c in self.calls})}
        for c in self.calls:
            out["prompt_tokens"] += c.get("prompt_tokens") or 0
            out["completion_tokens"] += c.get("completion_tokens") or 0
        return out

    def ask(self, messages: list, validate, subject: str = "", deadline: float | None = None):
        """(value, provider) from the first valid answer, or (None, None)."""
        end = time.monotonic() + self.budget
        if deadline is not None:
            end = min(end, deadline)
        now = time.monotonic()
        live = [p for p in self.providers if self.down_until.get(p.label, 0) <= now]
        for index, provider in enumerate(live or self.providers):
            has_next = index + 1 < len(live or self.providers)
            attempt = 0
            while True:
                left = end - time.monotonic()
                if left < MIN_CALL_S:
                    log.warning("model time spent for %s", subject)
                    return None, None
                t0 = time.monotonic()
                usage, outcome, again, wait = {}, "ok", False, 0.0
                try:
                    data = self.chat(provider, messages,
                                     min(provider.timeout or self.timeout, left))
                    usage = data.get("usage") or {}
                    content = data["choices"][0]["message"]["content"]
                    value = validate(parse_content(content))
                    return value, provider
                except InvalidAnswer as e:
                    outcome = f"invalid: {e}"                 # next provider
                except HttpError as e:
                    outcome = f"http_{e.status}"
                    if e.status == 429:
                        # Wait only if the wait and a call still fit in the window, and,
                        # while another model is left, only a short wait (else move on).
                        fits = (e.retry_after is not None and attempt < self.retries
                                and e.retry_after + MIN_CALL_S <= end - time.monotonic()
                                and (not has_next or e.retry_after <= self.max_retry_wait))
                        again, wait = fits, (e.retry_after or 0.0) if fits else 0.0
                    else:
                        again = e.status >= 500 and attempt < self.retries
                except (TimeoutError, socket.timeout):
                    outcome = "timeout"                       # next provider
                except (urllib.error.URLError, OSError, KeyError, IndexError, TypeError,
                        ValueError) as e:
                    outcome, again = f"error: {type(e).__name__}", attempt < self.retries
                finally:
                    seconds = time.monotonic() - t0
                    self.calls.append({"provider": provider.name, "model": provider.model,
                                       "prompt_tokens": usage.get("prompt_tokens"),
                                       "completion_tokens": usage.get("completion_tokens"),
                                       "seconds": round(seconds, 3), "outcome": outcome})
                    log.info("model call provider=%s model=%s outcome=%s latency_ms=%d",
                             provider.name, provider.model, outcome, seconds * 1000)
                    if self.record:
                        self.record(provider, subject, usage, seconds, outcome)
                if not again:
                    if outcome == "timeout" or outcome == "http_429":
                        self.down_until[provider.label] = time.monotonic() + self.down_s
                    break
                attempt += 1
                if wait:
                    log.info("%s rate limited; waiting %.1fs (retry-after)", provider.label, wait)
                    self.sleep(wait)
        return None, None

    def chat(self, provider: Provider, messages: list, timeout: float) -> dict:
        payload = {"model": provider.model, "messages": messages, "temperature": 0,
                   "response_format": {"type": "json_object"}}
        if self.max_tokens:
            payload["max_tokens"] = self.max_tokens
        if provider.reasoning_effort:
            payload["reasoning_effort"] = provider.reasoning_effort
        req = urllib.request.Request(
            provider.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "User-Agent": self.user_agent,
                     "Authorization": f"Bearer {provider.api_key}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raise HttpError(e.code, retry_after(e.headers.get("Retry-After"))) from None


def data_block(tag: str, value) -> str:
    """Untrusted text as JSON inside <tag> tags; angle brackets escaped so it
    cannot close the tag."""
    data = json.dumps(value, ensure_ascii=False)
    return f"<{tag}>" + data.replace("<", "\\u003c").replace(">", "\\u003e") + f"</{tag}>"
