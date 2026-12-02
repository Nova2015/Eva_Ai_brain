"""Tests for the Gemini output budget (truncation fix).

Production symptom: a document question returned 143 characters that were not
an answer at all, but a mid-sentence slice of the model reasoning about its own
prompt rules —

    Source 4]`, `[Source 5]`).
        *   Table used for comparing/contrasting multiple named things? Yes

Cause: Gemini 2.5/3.x charge THINKING tokens against max_output_tokens, and
_call_gemini hardcoded 1024 while silently discarding the caller's max_tokens.
Deliberation exhausted the budget before an answer began.

Offline. A stub stands in for google.generativeai; nothing here calls a model.
"""

import sys
import types

import pytest

import model_router as mr


class _Resp:
    def __init__(self, text, finish_reason=1):
        self.text = text
        part = types.SimpleNamespace(text=text)
        content = types.SimpleNamespace(parts=[part])
        self.candidates = [types.SimpleNamespace(
            finish_reason=finish_reason, content=content)]


@pytest.fixture
def gemini(monkeypatch):
    """Capture what _call_gemini would send, and control what comes back."""
    box = {"config": None, "model": None, "reply": _Resp("a real answer" * 30)}

    class _Chat:
        def send_message(self, prompt):
            return box["reply"]

    class _Model:
        def __init__(self, model_name=None, system_instruction=None,
                     generation_config=None):
            box["model"] = model_name
            box["config"] = generation_config

        def start_chat(self, history=None):
            return _Chat()

    stub = types.ModuleType("google.generativeai")
    stub.configure = lambda **kw: None
    stub.GenerativeModel = _Model
    monkeypatch.setitem(sys.modules, "google.generativeai", stub)
    monkeypatch.setattr(mr, "GEMINI_KEY", "stub-key-not-a-secret")
    return box


def call(**kw):
    return mr._call_gemini("q", "gemini-3.5-flash", "sys", None, **kw)


# ── A: the budget ────────────────────────────────────────────────────────────
def test_the_floor_applies_when_the_caller_asks_for_less(gemini):
    call(max_tokens=1024)
    assert gemini["config"]["max_output_tokens"] == mr.GEMINI_MIN_OUTPUT_TOKENS


def test_the_floor_is_above_the_value_that_broke_production(gemini):
    """1024 was the hardcoded budget that produced the fragment."""
    assert mr.GEMINI_MIN_OUTPUT_TOKENS > 1024


def test_a_larger_caller_budget_wins(gemini):
    call(max_tokens=8192)
    assert gemini["config"]["max_output_tokens"] == 8192


@pytest.mark.parametrize("value", [0, None])
def test_a_missing_budget_falls_back_to_the_floor(gemini, value):
    call(max_tokens=value)
    assert gemini["config"]["max_output_tokens"] == mr.GEMINI_MIN_OUTPUT_TOKENS


def test_the_dispatcher_forwards_the_caller_budget(gemini, monkeypatch):
    """It used to drop it. Every other provider honoured max_tokens; Gemini
    always used its own 1024 regardless of what was asked."""
    seen = {}
    monkeypatch.setattr(mr, "_call_gemini",
                        lambda *a, **k: seen.update(args=a, kwargs=k) or "ok")
    mr._dispatch("gemini", "q", "m", "sys", None, 6000, 0.3)
    assert 6000 in seen["args"] or seen["kwargs"].get("max_tokens") == 6000


# ── B: a fragment must not reach the user ────────────────────────────────────
def test_a_truncated_fragment_raises_so_the_router_fails_over(gemini):
    gemini["reply"] = _Resp("Source 4]`, `[Source 5]`).", finish_reason=2)
    with pytest.raises(RuntimeError):
        call(max_tokens=1024)


def test_a_long_answer_that_ran_out_of_room_is_still_returned(gemini):
    """A complete-enough answer cut short is worth sending. Only a fragment of
    the model talking to itself is not."""
    long_answer = "This is a real and useful answer. " * 20
    gemini["reply"] = _Resp(long_answer, finish_reason=2)
    assert call(max_tokens=1024).startswith("This is a real")


def test_a_normal_short_answer_is_not_mistaken_for_a_fragment(gemini):
    gemini["reply"] = _Resp("Yes.", finish_reason=1)
    assert call(max_tokens=1024) == "Yes."


@pytest.mark.parametrize("reason", [2, "MAX_TOKENS", "FinishReason.MAX_TOKENS"])
def test_truncation_is_detected_however_the_sdk_spells_it(gemini, reason):
    gemini["reply"] = _Resp("frag", finish_reason=reason)
    assert mr._gemini_truncated(gemini["reply"]) is True


@pytest.mark.parametrize("reason", [1, "STOP", "FinishReason.STOP"])
def test_a_normal_stop_is_not_truncation(gemini, reason):
    gemini["reply"] = _Resp("fine", finish_reason=reason)
    assert mr._gemini_truncated(gemini["reply"]) is False


def test_a_response_without_candidates_does_not_crash(gemini):
    resp = types.SimpleNamespace(text="hello")
    assert mr._gemini_truncated(resp) is False
