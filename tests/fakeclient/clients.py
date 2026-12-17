"""Test adapters around FakeClientWorld."""
from apps.kit.reader import Provider


class FactoryClient:
    """FactoryWorld's interface (view, ask_person, call, ...) over a FakeClientWorld."""

    def __init__(self, world):
        self.world = world

    def list_tools(self):
        return self.world.tools_list("factory")

    def view(self):
        return self.world.call("view")

    def ask_person(self, persona_id, question):
        return self.world.call("ask_person", {"persona_id": persona_id, "question": question})

    def call(self, tool, args=None):
        return self.world.call(tool, args or {})

    def mark_build_complete(self, order_id, release):
        return self.world.call("mark_build_complete", {"order_id": order_id, "release": release})

    def report_change_live(self, order_id, version, commit_sha):
        return self.world.call("report_change_live", {"order_id": order_id, "version": version,
                                                      "commit_sha": commit_sha})


class FakeChain:
    """ModelChain's interface with canned answers per subject (no network)."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.providers = [Provider("fake", "http://fake", "k", "fake-model")]
        self.calls = []

    def ask(self, messages, validate, subject="", deadline=None):
        self.calls.append({"provider": "fake", "model": "fake-model", "prompt_tokens": 100,
                           "completion_tokens": 50, "seconds": 0.0, "outcome": "ok",
                           "subject": subject})
        if subject not in self.answers:
            return None, None
        value = self.answers[subject]
        value = value(messages) if callable(value) else value
        return validate(value), self.providers[0]

    def usage(self):
        return {"calls": len(self.calls), "prompt_tokens": 100 * len(self.calls),
                "completion_tokens": 50 * len(self.calls), "models": ["fake-model"]}
