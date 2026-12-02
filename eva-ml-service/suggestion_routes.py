"""
EVA Intelligent Suggestion Engine
=================================
POST /chat/suggestions — decide-then-generate follow-up suggestion chips.

Deliberately SEPARATE from /chat so it can be tuned independently and is meant
to be called ASYNC, after the main answer is already shown (never blocks it).

Design:
  - A single lightweight LLM call (existing Groq path via model_router — NO new
    provider) does TWO things: (1) decide whether suggestions genuinely add
    value, and (2) only if yes, generate 0–4 of them.
  - Default is ZERO suggestions. Empty is a valid, common, expected outcome.
  - Output is parsed safely as a JSON array of {text, type}. On ANY parse error
    or LLM failure we return [] — there is NO hardcoded fallback text anywhere.
"""

import os
import re
import json
import logging
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel

logger = logging.getLogger(__name__)
router = APIRouter()
security = HTTPBearer(auto_error=False)

# Lightweight + fast; reuse the existing Groq model used elsewhere in the router.
SUGGESTION_MODEL = os.getenv("SUGGESTION_MODEL", "openai/gpt-oss-120b")
VALID_TYPES = {"Action", "Improve", "Learn", "Create"}

SUGGESTION_SYSTEM_PROMPT = """You decide whether to show follow-up suggestion chips after an AI assistant's reply, and only if worthwhile, you generate them.

SUGGESTIONS ARE THE EXCEPTION, NOT THE DEFAULT. Most turns must return an EMPTY array. Returning [] is a success, not a failure. LLMs tend to over-suggest — resist that.

Output STRICT JSON only: an array of 0 to 4 objects, each exactly {"text": "<imperative, <= 8 words>", "type": "Action" | "Improve" | "Learn" | "Create"}. No prose, no markdown, no code fences.

Return [] (empty array) when:
- The user message is casual/social. Examples: "thanks" -> []  ;  "hi" -> []  ;  "ok" / "cool" / "got it" -> [].
- A simple factual question was fully answered. Examples: user "what is the capital of France" + reply "Paris" -> []  ;  user "what is 2+2" + reply "4" -> [].
- The reply already completely resolves the user's need and no meaningful next step exists.
- You are even slightly unsure that a suggestion adds real value -> prefer [].

Return 1–4 suggestions ONLY when clear, valuable next steps genuinely exist, for example:
- A deep, multi-part, or open-ended request that opens concrete follow-ups -> 2–3 suggestions.
- The user is mid-task or a skill is active and an obvious next action follows.

Type meanings:
- Action: perform a concrete next step ("Run the test suite").
- Improve: refine or harden what was produced ("Add error handling").
- Learn: deepen understanding ("Explain the trade-offs").
- Create: produce a new related artifact ("Draft the README").

Hard rules:
- Quality over quantity — one excellent suggestion beats four filler ones. Never pad to reach a number.
- Every suggestion must be specific to THIS conversation. No generic filler ("Continue", "Tell me more", "Give an example").
- Do NOT repeat or near-duplicate anything in the "Recently shown suggestions" list.
- When nothing is genuinely useful, return []."""


class SuggestionRequest(BaseModel):
    message: str = ""                                   # latest user message
    answer: str = ""                                    # the assistant reply just shown
    history: Optional[List[Dict[str, Any]]] = []        # prior turns: [{role, content}]
    task_context: Optional[str] = ""                    # active task context, if any
    active_skill: Optional[str] = ""                    # active skill name/desc, if attached
    recent_suggestions: Optional[List[str]] = []        # last few shown (anti-repetition)


# ── Optional auth (same pattern as the other routers; user_id not required) ────
def get_user_id(creds: Optional[HTTPAuthorizationCredentials] = Depends(security)) -> str:
    if not creds:
        return "anonymous"
    try:
        from jose import jwt as jose_jwt
        # No fallback secret. The old default "eva-secret" accepted any token
        # signed with that literal; with the key absent this validates nothing
        # and the caller is anonymous — least privilege, not a forged identity.
        # SECRET_KEY must match the backend's for real tokens to verify, so it
        # has to be set in this service's environment too.
        secret = (os.getenv("SECRET_KEY") or "").strip()
        if not secret:
            return "anonymous"
        payload = jose_jwt.decode(creds.credentials, secret, algorithms=["HS256"])
        return payload.get("sub") or payload.get("email") or "user"
    except Exception:
        return "anonymous"


def _build_user_payload(req: "SuggestionRequest") -> str:
    parts: List[str] = []
    if req.task_context and req.task_context.strip():
        parts.append(f"[Active task]\n{req.task_context.strip()[:500]}")
    if req.active_skill and req.active_skill.strip():
        parts.append(f"[Active skill]\n{req.active_skill.strip()[:300]}")
    if req.history:
        lines = []
        for h in req.history[-6:]:
            role = h.get("role", "user")
            content = (h.get("content") or h.get("text") or "")
            content = content if isinstance(content, str) else str(content)
            if content.strip():
                lines.append(f"{role}: {content.strip()[:400]}")
        if lines:
            parts.append("[Recent conversation]\n" + "\n".join(lines))
    parts.append(f"[Latest user message]\n{(req.message or '').strip()[:1000]}")
    parts.append(f"[Assistant reply just shown]\n{(req.answer or '').strip()[:2500]}")
    if req.recent_suggestions:
        recent = "\n".join(f"- {s}" for s in req.recent_suggestions[:8] if str(s).strip())
        if recent:
            parts.append("[Recently shown suggestions — do NOT repeat or near-duplicate]\n" + recent)
    parts.append('Decide now. Return the JSON array ([] if no genuinely useful follow-up exists).')
    return "\n\n".join(parts)


def _safe_parse(text: str) -> List[Dict[str, str]]:
    """Parse the LLM output into [{text,type}]. Any problem -> [] (never fabricate)."""
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    m = re.search(r"\[.*\]", raw, re.DOTALL)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    out: List[Dict[str, str]] = []
    seen = set()
    for item in data[:4]:
        if not isinstance(item, dict):
            continue
        t = str(item.get("text", "")).strip()
        if not t:
            continue
        key = t.lower()
        if key in seen:
            continue
        seen.add(key)
        typ = str(item.get("type", "")).strip().capitalize()
        if typ not in VALID_TYPES:
            typ = "Action"
        out.append({"text": t[:80], "type": typ})
    return out


@router.post("/suggestions")
async def chat_suggestions(req: SuggestionRequest, user_id: str = Depends(get_user_id)):
    """Return {"suggestions": [{text,type}, ...]} — usually []. Never blocks /chat."""
    # Nothing to reason about → nothing to suggest.
    if not (req.message or "").strip() and not (req.answer or "").strip():
        return {"suggestions": []}

    try:
        from model_router import _call_groq
        text = _call_groq(
            prompt=_build_user_payload(req),
            model=SUGGESTION_MODEL,
            system=SUGGESTION_SYSTEM_PROMPT,
            history=None,
            max_tokens=300,
            temperature=0.3,
        )
    except Exception as e:
        # LLM/key/network failure → show NOTHING (no hardcoded fallback).
        logger.warning(f"/chat/suggestions generation failed (returning none): {e}")
        return {"suggestions": []}

    return {"suggestions": _safe_parse(text)}
