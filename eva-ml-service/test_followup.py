"""Tests for the referential follow-up gate.

The bug this closes, from a real screenshot: after EVA gave a 30-day English
plan, the user asked "detail explain? all section". EVA ran corpus retrieval on
that generic phrase, matched unrelated documents, and answered with "Applied
Metal Forming" and "JavaScript for Impatient Programmers" — explaining the
*retrieved* documents' sections instead of the plan the user was looking at.

The properties that fix it:

  1. A short message that refers back to the last answer ("explain all
     sections", "day 5 in detail", "continue") is a FOLLOW-UP — grammar and
     spelling may be wrong; the reference is what matters.
  2. A new request ("create a plan with all sections"), a new question
     ("explain photosynthesis"), or anything long is NOT a follow-up.
  3. On a follow-up, answer() grounds on the PREVIOUS ANSWER and does NOT
     retrieve — so it can never pull in unrelated documents.
  4. Without a previous assistant answer, nothing is a follow-up.
"""

import pytest

import hybrid_rag_v2
from hybrid_rag_v2 import detect_followup, _last_assistant_answer
from model_router import followup_directive


HISTORY = [
    {"role": "user", "content": "my english is weak, give me a 30 day plan"},
    {"role": "assistant", "content": "Day 1: Grammar fundamentals\n"
                                     "Day 2: Articles and prepositions\n"
                                     "Day 3: Verb tenses"},
]


# ── A: the detector, grammar-tolerant and bounded ────────────────────────────
@pytest.mark.parametrize("q", [
    "detial explane? all section",         # the actual screenshot, misspelled
    "explain all sections",
    "explain all the sections in detail",
    "explain Day 5 in detail",
    "what about the above point",
    "the second point",
    "continue",
    "more details",
    "elaborate",
    "explain in detail",
    "tell me more",
    "expand on this",
    "summarize the plan",
    "go deeper",
])
def test_a_referential_followup_is_recognised(q):
    assert detect_followup(q, HISTORY) is True


@pytest.mark.parametrize("q", [
    "explain photosynthesis",                          # new topic, not a reference
    "what is the capital of France",
    "how does a car engine work",
    "create a 30 day english plan for study grammar all section 10 sentence",
    "build a presentation with all sections",          # new artifact request
    "generate a 5 day plan",
    "write a python function to sort a list",
    # long messages are new questions even if they contain a reference word
    "i was reading about this topic yesterday and i want you to teach me "
    "everything there is to know about quantum entanglement from scratch",
    "",
])
def test_a_new_request_or_question_is_not_a_followup(q):
    assert detect_followup(q, HISTORY) is False


def test_nothing_is_a_followup_without_a_previous_answer():
    assert detect_followup("explain all sections", []) is False
    assert detect_followup("continue", [{"role": "user", "content": "hi"}]) is False


def test_the_last_assistant_answer_is_the_one_used():
    hist = HISTORY + [
        {"role": "user", "content": "explain all sections"},
        {"role": "assistant", "content": "SECOND answer"},
    ]
    assert _last_assistant_answer(hist) == "SECOND answer"
    assert _last_assistant_answer([]) is None
    assert _last_assistant_answer([{"role": "user", "content": "hi"}]) is None


# ── B: the gate inside answer() — ground on the conversation, skip retrieval ──
@pytest.fixture
def gate(monkeypatch):
    """Capture what answer() sends, and spy on whether retrieval ran."""
    box = {"retrieved": False}

    def fake_route_and_call(query=None, context=None, memory=None, history=None,
                            intent=None, system=None, **kw):
        box["query"] = query
        box["context"] = context
        box["system"] = system
        box["history"] = history
        return {"answer": "stub", "provider": "stub", "model": "stub",
                "confidence": 0.9, "fallback": False}

    def spy_search(*a, **k):
        box["retrieved"] = True
        return {"results": []}

    monkeypatch.setattr(hybrid_rag_v2, "route_and_call", fake_route_and_call)
    monkeypatch.setattr(hybrid_rag_v2, "hybrid_search", spy_search)
    return box


def test_a_followup_grounds_on_the_previous_answer_and_does_not_retrieve(gate):
    out = hybrid_rag_v2.answer(query="detial explane? all section", user_id="t",
                               history=HISTORY)
    assert gate["retrieved"] is False                  # retrieval was skipped
    assert "PREVIOUS ANSWER" in gate["context"]
    assert "Day 1: Grammar fundamentals" in gate["context"]   # the plan, grounded
    assert "FOLLOW-UP" in gate["system"]               # the directive is applied
    assert out["mode"] == "followup" and out["intent"] == "followup"
    assert out["sources"] == []                        # nothing retrieved, nothing cited


def test_the_followup_context_never_contains_retrieved_source_headers(gate):
    hybrid_rag_v2.answer(query="explain all sections", user_id="t", history=HISTORY)
    assert "[Source" not in gate["context"]            # no corpus docs can leak in


def test_a_new_question_still_retrieves(gate):
    hybrid_rag_v2.answer(query="what is a vector database", user_id="t", history=HISTORY)
    assert gate["retrieved"] is True                   # the normal path is unchanged
    assert "FOLLOW-UP" not in (gate.get("system") or "")


def test_a_followup_without_history_retrieves_normally(gate):
    hybrid_rag_v2.answer(query="explain all sections", user_id="t", history=[])
    assert gate["retrieved"] is True                   # nothing to ground on → retrieve


# ── C: the directive says what it must ───────────────────────────────────────
def test_the_directive_pins_the_model_to_the_previous_answer():
    d = followup_directive()
    assert "previous answer" in d.lower()
    assert "do not introduce a new or unrelated topic" in d.lower()
    assert "intent, not the wording" in d.lower()       # grammar tolerance stated
