import pytest

from graynet.agents.codex import PROMPT_VARIANTS, prompt_variant


def test_default_prompt_has_no_variant_text(monkeypatch):
    monkeypatch.delenv("GRAYNET_PROMPT_VARIANT", raising=False)
    assert prompt_variant() == ""


def test_multi_variant_adds_multi_fault_wording(monkeypatch):
    monkeypatch.setenv("GRAYNET_PROMPT_VARIANT", "multi")
    text = prompt_variant()
    assert text == PROMPT_VARIANTS["multi"]
    assert "more than one" in text and text.endswith(" ")


def test_unknown_variant_is_rejected(monkeypatch):
    monkeypatch.setenv("GRAYNET_PROMPT_VARIANT", "shout")
    with pytest.raises(ValueError, match="unknown GRAYNET_PROMPT_VARIANT"):
        prompt_variant()
