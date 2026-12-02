import hashlib
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List

from bm25_retriever import tokenize


PROMPT_INJECTION_PATTERNS = (
    re.compile(r"\bignore (all )?(previous|prior|system|developer) instructions\b", re.I),
    re.compile(r"\bdisregard (all )?(previous|prior|system|developer) instructions\b", re.I),
    re.compile(r"\breveal (the )?(system prompt|developer message|hidden prompt|api key|secret)\b", re.I),
    re.compile(r"\byou are now\b", re.I),
    re.compile(r"\bact as\b", re.I),
)


def source_id(metadata: Dict[str, Any]) -> str:
    raw_source = str(metadata.get("filename") or metadata.get("source") or "unknown")
    source = Path(raw_source).name if raw_source != "unknown" else raw_source
    page = metadata.get("page")
    chunk = metadata.get("chunk") or metadata.get("chunk_id")
    suffix = []
    if page not in (None, ""):
        suffix.append(f"p{page}")
    if chunk not in (None, ""):
        suffix.append(f"c{chunk}")
    return "#".join([source] + suffix)


def content_fingerprint(text: str) -> str:
    normalized = re.sub(r"\s+", " ", (text or "").strip().lower())
    return hashlib.sha1(normalized.encode("utf-8", errors="ignore")).hexdigest()


def sanitize_retrieved_content(text: str) -> str:
    safe_lines = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if any(pattern.search(stripped) for pattern in PROMPT_INJECTION_PATTERNS):
            continue
        safe_lines.append(line)
    return "\n".join(safe_lines).strip()


def chunk_quality_score(text: str, metadata: Dict[str, Any] | None = None) -> float:
    value = (text or "").strip()
    if not value:
        return 0.0
    metadata = metadata or {}
    length_score = min(1.0, len(value) / 900)
    token_count = len(tokenize(value))
    density = min(1.0, token_count / 120)
    unique_ratio = len(set(tokenize(value))) / max(1, token_count)
    noise_penalty = 0.2 if len(re.findall(r"[\x00-\x08\x0b-\x1f]", value)) else 0.0
    hidden_penalty = 0.4 if metadata.get("hidden") or metadata.get("private") else 0.0
    return round(max(0.0, min(1.0, 0.34 * length_score + 0.36 * density + 0.30 * unique_ratio - noise_penalty - hidden_penalty)), 3)


def citation_score(query: str, text: str, metadata: Dict[str, Any] | None = None) -> float:
    q_terms = set(tokenize(query))
    t_terms = set(tokenize(text))
    overlap = len(q_terms & t_terms) / max(1, len(q_terms))
    quality = chunk_quality_score(text, metadata)
    source_bonus = 0.08 if source_id(metadata or {}) != "unknown" else 0.0
    return round(max(0.0, min(1.0, 0.58 * overlap + 0.34 * quality + source_bonus)), 3)


# Retrieval alone does not make a citation. BM25 matches lexically, so a
# question like "What is the capital of France?" scores 0.8 against a
# metal-forming textbook whose reference list contains "Lyon, France, 2008".
# The model correctly ignores that text and answers from general knowledge —
# but the filename was still reported as a source, which is a fabricated
# citation from the reader's point of view.
#
# So a source is only reported when the ANSWER demonstrably reuses the chunk's
# distinctive vocabulary. Jaccard is used rather than answer-coverage because
# coverage does not separate the two populations: the France answer has three
# content words and one ("france") appears in the chunk, giving coverage 0.33 —
# indistinguishable from a genuinely grounded answer. Dividing by the union
# instead penalises the enormous unrelated remainder of the chunk and collapses
# that case to 0.02.
#
# Threshold calibrated on 10 live queries against the real corpus:
#   ungrounded (5 general-knowledge questions) peaked at 0.071
#   grounded   (5 document questions)         bottomed at 0.167
# 0.12 sits near the midpoint of that gap, ~1.7x above the highest false
# positive and ~1.4x below the lowest true positive. The tightest true positive
# was a deliberately short answer ("In JavaScript what keyword declares a
# block-scoped variable?"), the case most at risk of being wrongly dropped.
GROUNDING_THRESHOLD = 0.12

# Function words carry no evidence of grounding — every chunk shares them with
# every answer, so leaving them in would push all pairs toward the same score.
_GROUNDING_STOPWORDS = frozenset("""
a an the and or but if then than that this these those of in on at to for from by with without
is are was were be been being am do does did doing have has had having it its as not no nor so such
can could will would shall should may might must i you he she they we me him her them us your our their
what which who whom when where why how all any both each few more most other some only own same too very
now here there also into out up down over under again further once about between through during
use used using one two three first second new like well often typically generally etc
""".split())


# -- Devanagari (Marathi/Hindi) support for grounding ---------------------------
# Word pattern: letters, vowel signs, virama, nukta, chandrabindu. It excludes the
# danda marks (U+0964, U+0965) and Devanagari digits (U+0966-U+096F), which would
# otherwise glue neighbouring words together or count as page numbers.
_DEVANAGARI_WORD = re.compile(r"[\u0900-\u0963\u0971-\u097F]+")
_ZERO_WIDTH = {0x200C: None, 0x200D: None}   # ZWNJ / ZWJ

# Marathi inflects by attaching endings ("padgaonkar" / "padgaonkaranni"), so terms
# are compared by their first 4 code points (a plain prefix stem). Words of 4 code
# points or fewer are kept whole.
_DEVANAGARI_STEM_LEN = 4

# Marathi function words (case endings, auxiliaries, pronouns, conjunctions): like
# the English list above, they say nothing about whether an answer used a chunk.
_DEVANAGARI_STOPWORDS = frozenset(["\u0906\u0939\u0947", "\u0906\u0939\u0947\u0924", "\u0906\u0939\u0947\u0938", "\u0939\u094b\u0924\u0947", "\u0939\u094b\u0924\u093e", "\u0939\u094b\u0924\u0940", "\u0939\u0947", "\u0939\u093e", "\u0939\u0940", "\u0924\u0947", "\u0924\u094b", "\u0924\u0940", "\u092f\u093e", "\u0924\u094d\u092f\u093e", "\u0939\u094d\u092f\u093e", "\u0939\u094b", "\u0928\u093e\u0939\u0940", "\u0928\u093e\u0939\u0940\u0924", "\u0906\u0923\u093f", "\u0935", "\u0915\u093f\u0902\u0935\u093e", "\u092a\u0923", "\u092a\u0930\u0902\u0924\u0941", "\u0915\u0940", "\u0915\u093f", "\u0924\u0930", "\u092e\u094d\u0939\u0923\u091c\u0947", "\u091c\u0930", "\u0924\u0930\u0940", "\u092e\u0927\u094d\u092f\u0947", "\u092e\u0927\u0947", "\u0938\u093e\u0920\u0940", "\u0935\u0930", "\u0916\u093e\u0932\u0940", "\u092a\u093e\u0938\u0942\u0928", "\u092a\u0930\u094d\u092f\u0902\u0924", "\u0915\u0921\u0947", "\u0915\u0921\u0942\u0928", "\u0932\u093e", "\u0928\u093e", "\u0928\u0947", "\u0928\u0940", "\u091a\u093e", "\u091a\u0940", "\u091a\u0947", "\u091a\u094d\u092f\u093e", "\u090f\u0915", "\u0915\u093e\u0939\u0940", "\u0938\u0930\u094d\u0935", "\u0905\u0938\u0947", "\u0905\u0938\u093e", "\u0905\u0936\u0940", "\u0905\u0938\u0942\u0928", "\u0905\u0938\u0924\u094b", "\u0905\u0938\u0924\u0947", "\u0905\u0938\u0924\u093e\u0924", "\u0915\u0947\u0932\u0947", "\u0915\u0947\u0932\u0940", "\u0915\u0947\u0932\u093e", "\u0915\u0930\u0923\u0947", "\u0915\u0930\u0924\u094b", "\u0915\u0930\u0924\u0947", "\u0915\u0930\u0924\u093e\u0924", "\u091d\u093e\u0932\u0947", "\u091d\u093e\u0932\u0940", "\u091d\u093e\u0932\u093e", "\u0939\u094b\u0923\u0947", "\u0926\u0947\u0916\u0940\u0932", "\u0938\u0941\u0926\u094d\u0927\u093e", "\u092b\u0915\u094d\u0924", "\u092e\u0932\u093e", "\u092e\u0940", "\u0924\u0942", "\u0924\u0941\u092e\u094d\u0939\u0940", "\u0906\u092e\u094d\u0939\u0940", "\u0906\u092a\u0923", "\u0924\u094d\u092f\u093e\u0928\u0947", "\u0924\u093f\u0928\u0947", "\u092e\u094d\u0939\u0923\u0942\u0928", "\u092f\u0947\u0925\u0947", "\u0924\u0947\u0925\u0947", "\u0915\u094b\u0923", "\u0915\u093e\u092f", "\u0915\u0938\u0947", "\u0915\u0938\u093e", "\u0915\u0936\u0940", "\u0915\u094b\u0923\u0924\u0940", "\u0915\u094b\u0923\u0924\u093e", "\u0915\u094b\u0923\u0924\u0947", "\u0915\u093e", "\u091c\u094d\u092f\u093e", "\u091c\u094b", "\u091c\u0940", "\u091c\u0947", "\u092f\u093e\u0902\u0928\u0940", "\u092f\u093e\u0902\u091a\u093e", "\u092f\u093e\u0902\u091a\u0940", "\u092f\u093e\u0902\u091a\u0947", "\u092f\u093e\u0902\u0928\u093e", "\u0924\u094d\u092f\u093e\u0902\u0928\u0940", "\u0924\u094d\u092f\u093e\u0902\u091a\u093e", "\u0924\u094d\u092f\u093e\u0902\u091a\u0940", "\u0924\u094d\u092f\u093e\u0902\u091a\u0947", "\u0924\u094d\u092f\u093e\u0902\u0928\u093e", "\u092f\u093e\u0902\u091a\u094d\u092f\u093e", "\u0924\u094d\u092f\u093e\u0902\u091a\u094d\u092f\u093e", "\u0924\u0938\u0947\u091a", "\u0924\u0938\u093e", "\u0924\u0936\u0940", "\u0905\u0928\u0947\u0915"])


def _devanagari_terms(text: str) -> set:
    cleaned = (text or "").translate(_ZERO_WIDTH)
    terms = set()
    for word in _DEVANAGARI_WORD.findall(cleaned):
        if len(word) < 2 or word in _DEVANAGARI_STOPWORDS:
            continue
        terms.add(word[:_DEVANAGARI_STEM_LEN] if len(word) > _DEVANAGARI_STEM_LEN else word)
    return terms


def _grounding_terms(text: str) -> set:
    """Distinctive content words, lowercased. Bare numbers are excluded: page
    and reference numbers are ubiquitous in the corpus and match by accident."""
    terms = {
        token for token in tokenize(text)
        if token not in _GROUNDING_STOPWORDS and not token.isdigit()
    }
    # Devanagari: bm25_retriever.tokenize drops non-ASCII text, so for Marathi
    # BOTH term sets were empty and every answer scored exactly 0.0 - a grounded
    # Marathi answer was reported with no sources. English text has no Devanagari
    # characters, so for English this adds nothing and the result is unchanged.
    return terms | _devanagari_terms(text)


def answer_grounding(answer: str, text: str) -> float:
    """Measure answer-term coverage by the retrieved source chunk."""
    answer_terms = _grounding_terms(answer)
    chunk_terms = _grounding_terms(text)

    if not answer_terms or not chunk_terms:
        return 0.0

    matched = len(answer_terms & chunk_terms)
    return round(matched / len(answer_terms), 4)


def grounded_sources(
    answer: str,
    chunks: Iterable[Dict[str, Any]],
    threshold: float = GROUNDING_THRESHOLD,
) -> List[str]:
    """Source names, in rank order, for chunks the answer actually drew on.

    A source is kept when ANY of its chunks clears the threshold — a document
    split across several chunks should not be dropped because only one passage
    was used.
    """
    best: Dict[str, float] = {}
    order: List[str] = []
    for chunk in chunks:
        name = str(chunk.get("source") or "").strip()
        if not name:
            continue
        if name not in best:
            best[name] = 0.0
            order.append(name)
        best[name] = max(best[name], answer_grounding(answer, chunk.get("text", "")))
    return [name for name in order if best[name] >= threshold]


def source_confidence(result: Dict[str, Any]) -> float:
    vector = float(result.get("vector_score", 0) or 0)
    keyword = float(result.get("keyword_score", 0) or 0)
    rerank = float(result.get("rerank_score", 0) or 0)
    citation = float(result.get("citation_score", 0) or 0)
    quality = float(result.get("chunk_quality", 0) or 0)
    score = 0.24 * vector + 0.22 * keyword + 0.20 * rerank + 0.22 * citation + 0.12 * quality
    return round(max(0.0, min(1.0, score)), 3)


def remove_duplicate_chunks(chunks: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    unique = []
    for chunk in chunks:
        text = chunk.get("text", "")
        fp = chunk.get("fingerprint") or content_fingerprint(text)
        if fp in seen:
            continue
        seen.add(fp)
        unique.append({**chunk, "fingerprint": fp})
    return unique
