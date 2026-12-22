"""Query terms and passage scoring shared by archive search and expansion."""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Sequence


WORDS = re.compile(r'"(?:[^"]|"")*"|[^\W_][\w./:-]*', re.UNICODE)
_BACKUP_PHRASE_RE = re.compile(r"\bback(?:ing|ed)?\s+up\b", re.I)
_QUESTION_PREFIX_RE = re.compile(r"\s*(?:why|how|what|when|where|which|who)\b", re.I)
_SEARCH_HEADER_RE = re.compile(r"\[(?:all-signal|nearby|broad|explicit) (?:claude|codex|pi|muse|kimi|antigravity)/")
_CLI_ECHO_RE = re.compile(r"agent-archive\s+(?:search|reasoning)\b")
_HIT_ID_LINE_RE = re.compile(r"(?:^|\n)[irl]:(?:claude|codex|pi|muse|kimi|antigravity):\d+\s")
_WORD_PARTS_RE = re.compile(r"[^\W_]+")
_ALNUM_WORD_RE = re.compile(r"\w+")
_NON_WORD_RUN_RE = re.compile(r"\W+")
_TERM_PATTERN_CACHE: Dict[str, Optional[re.Pattern]] = {}
STOPWORDS = set("""
a an and are as at be been before being but by can could did do does doing each
every for from had has have how i if in into is it its latest me more most my of
on or our please previous previously prior should show some stable than that the
their them there these they this those through to up us versus vs was we were
what when where which who why will with would you your
""".split())


def terms(query: str) -> List[str]:
    if '"' not in query:
        query = re.sub(r"\bback(?:ing|ed)?\s+up\b", "backup", query, flags=re.I)
    found = [word.rstrip(".:/") for word in WORDS.findall(query)]
    signal = [word for word in found if word.casefold() not in STOPWORDS]
    return list(dict.fromkeys(signal or found))


def stem(term: str) -> str:
    word = term.casefold()
    if not word.isalpha():
        return word
    # Small, predictable inflection expansion. Identifiers and quoted phrases
    # remain exact; there are no domain-specific aliases or model calls.
    for suffix in ("ing", "ed", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[:-len(suffix)]
    return word


def atom(term: str) -> str:
    if term.startswith('"'):
        return term
    variants = forms(term)
    atoms = ['"' + word.replace('"', '""') + '"' for word in variants]
    return "(" + " OR ".join(atoms) + ")" if len(atoms) > 1 else atoms[0]


def forms(term: str) -> List[str]:
    word = term.casefold()
    if not word.isalpha() or len(word) < 4:
        return [word]
    base = stem(word)
    # Whole-word forms avoid prefix mistakes such as backing -> backlog or
    # stops -> stopwatch. Keep the user's exact spelling in every expansion.
    return list(dict.fromkeys([word, base, base + "s", base + "ed", base + "ing"]))


def _compiled_term_pattern(term: str) -> Optional[re.Pattern]:
    if term in _TERM_PATTERN_CACHE:
        return _TERM_PATTERN_CACHE[term]
    variants = [term.strip('"').casefold()] if term.startswith('"') else forms(term)
    parts: List[str] = []
    for word in variants:
        pattern = r"[\W_]+".join(re.escape(piece) for piece in _WORD_PARTS_RE.findall(word))
        if pattern:
            parts.append(pattern)
    if parts:
        # Longest-first alternation in one regex scan replaces 4-5 separate scans per term.
        parts.sort(key=len, reverse=True)
        body = parts[0] if len(parts) == 1 else "(?:" + "|".join(parts) + ")"
        compiled: Optional[re.Pattern] = re.compile(r"\b" + body + r"\b")
    else:
        compiled = None
    if len(_TERM_PATTERN_CACHE) > 2048:
        _TERM_PATTERN_CACHE.clear()
    _TERM_PATTERN_CACHE[term] = compiled
    return compiled


def passage_quality(item: Dict[str, Any], query_terms: Sequence[str], query: str = "") -> float:
    """Score the returned passage, not terms scattered across a huge block."""
    passage = str(item.get("excerpt") or "").casefold()
    plain = passage.replace("[", "").replace("]", "")
    matched = 0
    positions = []
    for term in query_terms:
        # FTS tokenizes punctuation in paths and identifiers. Match those same
        # components in the snippet, while keeping phrase order intact.
        regex = _compiled_term_pattern(term)
        if regex is None:
            continue
        spans = [match.start() for match in regex.finditer(plain)]
        if spans:
            matched += 1
            positions.extend((position, term) for position in spans)
    coverage = matched / max(1, len(query_terms))
    item["match_coverage"] = round(coverage, 3)
    prefix = str(item.get("_prefix") or "").casefold()
    evidence = (prefix + " " + plain).replace("\\", "")
    penalty = 0.0
    if len(query_terms) >= 3 and _QUESTION_PREFIX_RE.match(query):
        # Repeated questions in old searches are not answer evidence. Keep
        # them retrievable, but do not let the echo suppress broader recall.
        question = " ".join(_ALNUM_WORD_RE.findall(query.casefold()))
        if question and question in " ".join(_ALNUM_WORD_RE.findall(evidence)):
            penalty += 0.75
    if ("[" in evidence and _SEARCH_HEADER_RE.search(evidence)) or (
        '"hit_id"' in evidence and '"excerpt"' in evidence
    ):
        penalty += 0.65  # A prior search response is a route to evidence.
    if "agent-archive" in evidence and _CLI_ECHO_RE.search(evidence):
        penalty += 0.30
    if "| query | hits |" in evidence or "bm25_score" in evidence:
        penalty += 0.35
    if "expected_hit_ids" in evidence or "approx_tokens_char4" in evidence or '"answer_rank"' in evidence:
        penalty += 0.65
    if "indexed_context" in evidence or (":" in evidence and _HIT_ID_LINE_RE.search(evidence)):
        penalty += 0.65
    if "# agents.md" in prefix or "<instructions>" in prefix or "<recommended_plugins>" in prefix:
        penalty += 0.35
    size = int(item.get("_chars") or len(plain))
    penalty += min(0.65, 0.08 * math.log2(max(1, size / 4000)))
    kind = str(item.get("kind") or "")
    role = str(item.get("role") or "")
    native_answer = kind in {"output_text", "agent_message"} or (kind in {"text", "message"} and role == "assistant")
    direct_change = str(item.get("tool_name") or "").casefold() in {
        "edit", "write", "apply_patch", "edit_file", "write_file",
        "write_to_file", "replace_file_content", "multi_replace_file_content",
    }
    # The actual change is at least as useful as an assistant describing it.
    bonus = 0.12 if native_answer or direct_change else 0.0
    nearby = max((len({term for other, term in positions if position <= other <= position + 120})
                  for position, _ in positions), default=0)
    bonus += 0.3 * nearby / max(1, len(query_terms))
    if '"root_cause"' in evidence and '"fix"' in evidence:
        bonus += 0.12
    if size < 80:
        penalty += 0.12
    if item.get("source") == "summary":
        penalty += 0.20
    # Rank is local to an index; raw BM25 values from different corpora are not
    # comparable. Rank only breaks close passage-quality ties.
    bonus += 0.08 / (1 + int(item.get("_rank") or 0) / 10)
    return coverage + bonus - penalty


def ranked_results(results: Sequence[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    if limit <= 0:
        return []
    ordered = sorted(results, key=lambda row: (-float(row.get("_quality", 0)),
                     int(row.get("match_tier", 0)), int(row.get("_rank", 0))))
    unique = []
    hashes, excerpts, coordinates = set(), set(), set()
    for item in ordered:
        digest = item.get("text_sha256")
        excerpt = _NON_WORD_RUN_RE.sub(" ", str(item.get("excerpt") or "").casefold()).strip()
        coordinate = item.get("hit_id") or (
            item.get("harness"), item.get("source"), item.get("session_id"), item.get("path"))
        if coordinate in coordinates or (digest and digest in hashes) or (excerpt and excerpt in excerpts):
            continue
        coordinates.add(coordinate)
        if digest:
            hashes.add(digest)
        if excerpt:
            excerpts.add(excerpt)
        unique.append(item)
        if len(unique) >= limit:
            break
    # Different passages from one investigation may be the best evidence.
    # Deduplicate the evidence itself; neither sessions nor harnesses get a quota.
    return unique
