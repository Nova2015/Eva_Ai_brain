"""Regression tests for the conversation/follow-up grounding bug — JARVIS 3.

The live failure: mid-conversation, a short follow-up that carried no referential
keyword ("is english learning") slipped past detect_followup, retrieved
unrelated JavaScript docs on an incidental word-match, and answered FROM them —
overriding the active conversation.

The fix: rerank_score is max-normalised per query, so an unrelated top hit still
scores high; the RAW cosine (vector_score) is the honest relevance signal. When
there is a recent assistant answer AND nothing clears a real semantic-similarity
bar, the retrieved context is dropped so the reply grounds on the conversation.

These tests isolate that gate: hybrid_search, route_and_call, the two earlier
gates and the audit writer are all faked, so no retrieval, no LLM, no DB.
"""

import pytest

import hybrid_rag_v2 as hr


PREV = [
    {"role": "user", "content": "make a 30 day english learning plan"},
    {"role": "assistant", "content": "Day 1: grammar basics. Day 2: common vocabulary."},
]


def _context_sent_to_llm(monkeypatch, query, results, history):
    """Run answer() with everything but the retrieval gate faked; return the
    context string that reached route_and_call."""
    monkeypatch.setattr(hr, "hybrid_search", lambda *a, **k: {"results": list(results)})
    monkeypatch.setattr(hr, "detect_conversational", lambda q: None)
    monkeypatch.setattr(hr, "detect_followup", lambda q, h=None: False)
    monkeypatch.setattr(hr, "write_audit", lambda *a, **k: {"audit_id": None, "chat_id": None})
    seen = {}

    def fake_route_and_call(query, context, memory, history, intent, system, **kw):
        seen["context"] = context
        return {"answer": "ok", "provider": "groq", "model": "m", "fallback": False}

    monkeypatch.setattr(hr, "route_and_call", fake_route_and_call)
    hr.answer(query, history=history)
    return seen["context"]


# The unrelated JS docs from the screenshot: they match "learning" lexically but
# are NOT semantically about the query, so their raw cosine is low.
_UNRELATED = [
    {"text": "JavaScript closures capture variables by reference.",
     "vector_score": 0.18, "rerank_score": 0.71, "source": "js_impatient.pdf",
     "retrieval_channels": ["bm25"]},
]
# A genuinely on-topic doc: high raw cosine.
_ON_TOPIC = [
    {"text": "Termination clause: either party may end with 30 days notice.",
     "vector_score": 0.52, "rerank_score": 0.80, "source": "contract.pdf",
     "retrieval_channels": ["vector", "bm25"]},
]


def test_weak_retrieval_does_not_override_an_active_conversation(monkeypatch):
    ctx = _context_sent_to_llm(monkeypatch, "is english learning", _UNRELATED, PREV)
    assert "NO_DOCUMENTS_FOUND" in ctx        # weak docs dropped
    assert "JavaScript" not in ctx            # the unrelated content never reaches the LLM


def test_strong_retrieval_still_grounds_even_in_a_conversation(monkeypatch):
    ctx = _context_sent_to_llm(monkeypatch, "what does it say about termination",
                               _ON_TOPIC, PREV)
    assert "NO_DOCUMENTS_FOUND" not in ctx    # a real match still wins
    assert "Termination clause" in ctx


def test_first_turn_weak_retrieval_is_unaffected(monkeypatch):
    # No previous assistant answer -> there is no conversation to protect, so the
    # gate does not apply and retrieval behaves exactly as before.
    weak_first = [{"text": "An intro about learning styles.", "vector_score": 0.2,
                   "rerank_score": 0.6, "source": "d.pdf", "retrieval_channels": ["bm25"]}]
    ctx = _context_sent_to_llm(monkeypatch, "tell me about learning", weak_first, [])
    assert "NO_DOCUMENTS_FOUND" not in ctx
    assert "learning styles" in ctx


def test_the_gate_keys_on_raw_cosine_not_the_normalised_rerank(monkeypatch):
    # The whole point: a high rerank_score must NOT save an unrelated doc when
    # its raw cosine is low. rerank here is 0.95, cosine 0.10 -> still dropped.
    tricky = [{"text": "Deep dive on WeakSet internals.", "vector_score": 0.10,
               "rerank_score": 0.95, "source": "weakset.pdf", "retrieval_channels": ["bm25"]}]
    ctx = _context_sent_to_llm(monkeypatch, "is english learning", tricky, PREV)
    assert "NO_DOCUMENTS_FOUND" in ctx
    assert "WeakSet" not in ctx
