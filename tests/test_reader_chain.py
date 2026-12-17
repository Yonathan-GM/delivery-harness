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
