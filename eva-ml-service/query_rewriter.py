import re
from typing import List

from bm25_retriever import tokenize


QUESTION_PREFIXES = (
    "can you",
    "could you",
    "please",
    "tell me",
    "explain",
    "what is",
    "what are",
    "how do i",
    "how to",
)

SYNONYMS = {
    "price": ["cost", "pricing", "fee"],
    "cost": ["price", "pricing", "fee"],
    "error": ["issue", "failure", "exception"],
    "bug": ["issue", "defect", "failure"],
    "invoice": ["bill", "billing", "payment"],
    "security": ["policy", "risk", "compliance"],
    "rag": ["retrieval", "knowledge base", "documents"],
    "document": ["file", "source", "knowledge"],
    "summary": ["overview", "key points", "highlights"],
}


# Update 57b: meta-references to the corpus itself ("according to the
# documents, ...") are retrieval noise — they drag both channels toward
# chunks that merely contain the word "document" and, in FTS, demand terms
# the right chunks don't contain. Strip them before retrieval.
DOC_REFERENCE_PREFIXES = (
    "according to the documents",
    "according to my documents",
    "according to the document",
    "based on the documents",
    "based on my documents",
    "from the documents",
    "from my documents",
    "in the documents",
    "in my documents",
)


def rewrite_query(query: str) -> str:
    text = re.sub(r"\s+", " ", (query or "").strip())
    # Iterate: "According to the documents, what is X" needs two passes
    # (doc-reference prefix, then question prefix).
    for _ in range(3):
        lowered = text.lower()
        stripped = False
        for prefix in DOC_REFERENCE_PREFIXES + QUESTION_PREFIXES:
            if lowered.startswith(prefix + " ") or lowered.startswith(prefix + ","):
                text = text[len(prefix):].strip(" ,?")
                stripped = True
                break
        if not stripped:
            break
    return text or (query or "").strip()


def keyword_query(query: str) -> str:
    tokens = tokenize(query)
    stop = {
        "what", "when", "where", "which", "with", "from", "that", "this", "these",
        "those", "about", "please", "show", "give", "tell", "does", "have",
    }
    return " ".join(token for token in tokens if token not in stop) or query


def expand_query(query: str, max_expansions: int = 4) -> List[str]:
    base = rewrite_query(query)
    candidates = [query, base, keyword_query(base)]
    tokens = tokenize(base)
    expansions = []
    for token in tokens:
        for synonym in SYNONYMS.get(token, []):
            expansions.append(f"{base} {synonym}")
    for item in expansions:
        if item not in candidates:
            candidates.append(item)
        if len(candidates) >= max_expansions:
            break
    return [item for item in candidates if item][:max_expansions]
