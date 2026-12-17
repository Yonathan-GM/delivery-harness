"""ModelChain skips a provider that timed out or was rate limited, for a while, so a
dead first provider (Gemini out of quota) costs one try per chain, not one per ask."""
import socket

from apps.kit.reader import HttpError, ModelChain, Provider


class Chain(ModelChain):
    def __init__(self, fail_first_with):
        super().__init__([Provider("fallback", "u", "k", "gemini"),
                          Provider("primary", "u", "k", "gpt-oss")], budget=60,
                         sleep=lambda s: None)
        self.fail, self.tried = fail_first_with, []

    def chat(self, provider, messages, timeout):
        self.tried.append(provider.model)
        if provider.model == "gemini":
            raise self.fail
        return {"choices": [{"message": {"content": '{"ok": true}'}}], "usage": {}}


def test_dead_first_provider_is_tried_once_per_chain():
    for err in (socket.timeout(), HttpError(429, None)):
        ch = Chain(err)
        for _ in range(3):
            value, provider = ch.ask([{"role": "user", "content": "x"}], lambda o: o)
            assert value == {"ok": True} and provider.model == "gpt-oss"
        assert ch.tried == ["gemini", "gpt-oss", "gpt-oss", "gpt-oss"]


def test_all_down_still_tries_everyone():
    ch = Chain(socket.timeout())
    ch.down_until = {"fallback:gemini": 1e18, "primary:gpt-oss": 1e18}
    value, _ = ch.ask([{"role": "user", "content": "x"}], lambda o: o)
    assert value == {"ok": True}


def test_examiner_chain_is_120b_then_gemini(monkeypatch):
    """gpt-oss-20b is dropped (request too large: 413); gpt-oss-120b goes first."""
    import factory.examiner as ex
    monkeypatch.delenv("EXAMINER_CHAIN", raising=False)
    monkeypatch.setattr(ex, "providers_from_env", lambda env: [
        Provider("fallback", "u", "k", "gemini-3.5-flash"),
        Provider("primary", "u", "k", "openai/gpt-oss-20b"),
        Provider("primary", "u", "k", "openai/gpt-oss-120b")])
    assert [p.model for p in ex.examiner_chain().providers] == \
        ["openai/gpt-oss-120b", "gemini-3.5-flash"]


def test_examiner_retries_once_after_no_usable_case():
    """No usable case: wait 60 s (with every provider back in), try once more."""
    import factory.examiner as ex
    mold = {"client": "c", "rules": [{"id": "R1", "text": "Refund within 3 days."}],
            "constants": {}, "facts": {}}

    class Empty(ModelChain):
        def __init__(self):
            super().__init__([Provider("primary", "u", "k", "gpt-oss-120b")], budget=60,
                             sleep=lambda s: None)
            self.asks = 0

        def ask(self, messages, validate, subject="", deadline=None):
            self.asks += 1
            return None, None
    waits, ch = [], Empty()
    ch.down_until = {"primary:gpt-oss-120b": 1e18}
    cases, info = ex.write_cases(mold, {}, ch, [], sleep=waits.append)
    assert cases == [] and waits == [60.0] and info["retried_after_empty"]
    assert ch.asks == 6 and ch.down_until == {}     # 3 asks per round, 2 rounds
