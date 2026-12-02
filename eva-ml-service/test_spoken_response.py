"""Tests for `spoken` — the flag that shapes a RAG answer for the ear.

The chain this closes: the frontend sets voice_response, the Render backend
forwards it as `spoken`, and until now this service dropped it on the floor
because ChatRequest had no such field. A dictated question came back with
fenced code and bullet lists for a speech engine to read out as "backtick,
backtick, backtick".

Three properties, and most of this file exists to hold them:

  1. **spoken=False changes nothing.** The prompt must stay byte-identical to
     what shipped, or every typed answer in production silently changes.
  2. **spoken changes form, not language and not scope.** A Hindi voice
     question still gets Hindi.
  3. **Chart mode wins.** There, a fenced block IS the answer.

Everything here is offline. No provider is called; the assertions are on the
system prompt that WOULD be sent, captured by replacing route_and_call.
"""

import inspect

import pytest

from model_router import spoken_directive, language_directive, EVA_SYSTEM
import hybrid_rag_v2


HEADING = "SPOKEN ANSWER"


# ── A: the directive itself ──────────────────────────────────────────────────
def test_off_is_empty():
    """Not 'a shorter directive' — empty. Anything else changes typed answers."""
    assert spoken_directive(False) == ""


def test_on_is_not_empty():
    assert HEADING in spoken_directive(True)


def test_it_forbids_what_reads_badly_aloud():
    d = spoken_directive(True).lower()
    assert "markdown" in d
    assert "fenced code" in d or "no fenced" in d
    assert "url" in d


def test_it_does_not_touch_the_reply_language():
    """A directive that said 'answer in English' would break Hindi voice."""
    d = spoken_directive(True)
    assert "response language exactly as" in d.lower()


def test_it_does_not_narrow_the_question():
    """'Be brief' must not become 'answer less of what was asked'."""
    assert "do not narrow what the question asked for" in spoken_directive(True).lower()


# ── B: prompt assembly inside answer() ───────────────────────────────────────
@pytest.fixture
def captured(monkeypatch):
    """Run answer() far enough to build the prompt, and capture it."""
    box = {}

    def fake_route_and_call(query=None, context=None, memory=None, history=None,
                            intent=None, system=None, **kw):
        box["system"] = system
        return {"answer": "stub", "provider": "stub", "model": "stub",
                "confidence": 0.9, "fallback": False}

    monkeypatch.setattr(hybrid_rag_v2, "route_and_call", fake_route_and_call)
    # Retrieval needs a live index; the prompt is built either way. Empty
    # results take the NO_DOCUMENTS_FOUND branch, which is a real code path,
    # not a special case invented for the test.
    monkeypatch.setattr(hybrid_rag_v2, "hybrid_search", lambda *a, **k: {"results": []})
    return box


def run(captured, query="what is a vector database", **kw):
    hybrid_rag_v2.answer(query=query, user_id="t", **kw)
    assert "system" in captured, "route_and_call was never reached"
    return captured["system"]


def test_spoken_reaches_the_system_prompt(captured):
    assert HEADING in run(captured, spoken=True)


def test_typed_is_unchanged(captured):
    assert HEADING not in run(captured, spoken=False)


def test_the_default_is_typed(captured):
    """Every existing caller omits it. None of them meant 'spoken'."""
    assert HEADING not in run(captured)
    assert inspect.signature(hybrid_rag_v2.answer).parameters["spoken"].default is False


def test_the_english_prompt_is_byte_identical_when_not_spoken(captured):
    """The regression this guards is silent: a stray newline appended to every
    English prompt would never fail a test that only checks for a heading."""
    assert run(captured, spoken=False) == EVA_SYSTEM


def test_spoken_extends_rather_than_replaces(captured):
    typed = run(captured, spoken=False)
    captured.clear()
    spoken = run(captured, spoken=True)
    # The anchor is load-bearing. `s.startswith("")` is true for every s, so
    # without it a mutation that ASSIGNS the directive instead of appending it
    # passes: the typed path collapses to "" and the check proves nothing.
    assert typed.startswith(EVA_SYSTEM), "the base prompt vanished from the typed path"
    assert spoken.startswith(typed), "spoken must extend the typed prompt, not replace it"
    assert len(spoken) > len(typed)


# ── C: it composes with language, and in the right order ─────────────────────
def test_language_and_spoken_both_apply(captured):
    p = run(captured, spoken=True, language="hi")
    assert "RESPONSE LANGUAGE" in p
    assert HEADING in p


def test_spoken_comes_after_language(captured):
    """RESPONSE LANGUAGE says markdown structure is unchanged. That was written
    for a reply that gets displayed. Ordering is what makes the spoken rule
    supersede it rather than contradict it."""
    p = run(captured, spoken=True, language="hi")
    assert p.index("RESPONSE LANGUAGE") < p.index(HEADING)


def test_language_alone_is_unaffected(captured):
    p = run(captured, spoken=False, language="hi")
    assert p == EVA_SYSTEM + language_directive("hi")


# ── D: chart mode wins ───────────────────────────────────────────────────────
CHART_Q = "make a pie chart of sales by region"


def test_chart_mode_suppresses_the_spoken_directive(captured):
    """CHART MODE RULES ends with 'output the chart block(s) and nothing else'.
    A rule forbidding fences would break the block the frontend renders."""
    assert hybrid_rag_v2.is_chart_request(CHART_Q), "fixture is not a chart request"
    p = run(captured, query=CHART_Q, spoken=True)
    assert "CHART MODE RULES" in p
    assert HEADING not in p


def test_chart_mode_still_honours_language(captured):
    p = run(captured, query=CHART_Q, spoken=True, language="hi")
    assert "RESPONSE LANGUAGE" in p


# ── E: the request model carries it ──────────────────────────────────────────
def test_chat_request_accepts_spoken():
    from rag_routes_v2 import ChatRequest
    assert ChatRequest(message="hi").spoken is False
    assert ChatRequest(message="hi", spoken=True).spoken is True


def test_the_endpoint_forwards_spoken():
    """The field existing is not the same as it being passed on — that is the
    exact bug this update fixes one layer up."""
    import ast
    with open(inspect.getsourcefile(__import__("rag_routes_v2")), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "rag_chat")
    call = next(n for n in ast.walk(fn)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "answer")
    kw = next((k for k in call.keywords if k.arg == "spoken"), None)
    assert kw is not None, "rag_chat drops spoken"
    assert "req.spoken" in ast.unparse(kw.value)
