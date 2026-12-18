"""injury_or_safety needs harm to a person; spoiled or damaged goods alone are not safety."""
import pytest

from apps.kit.facts import keyword_facts, system_prompt


@pytest.mark.parametrize("text", [
    "The chicken was spoiled when it arrived, photo attached.",
    "Mouldy bread in my box, see photo.",
    "The box was damaged and the lasagne was burnt.",
    "Please swap the satay, I'm allergic to peanuts.",
    "Contaminated packaging, the lid was open.",
])
def test_goods_alone_are_not_safety(text):
    assert not keyword_facts("", text)["injury_or_safety"]


@pytest.mark.parametrize("text", [
    "My son had an allergic reaction to the curry.",
    "We both got food poisoning from the fish.",
    "I cut myself and was injured opening the box.",
    "The cool pack caught fire in the oven.",
    "I was sick all night after the stew.",
])
def test_harm_to_a_person_is_safety(text):
    assert keyword_facts("", text)["injury_or_safety"]


def test_model_prompt_says_goods_are_not_safety():
    p = system_prompt({"facts": {}}, {})
    assert "Spoiled, mouldy, damaged" in p and "NOT safety" in p
