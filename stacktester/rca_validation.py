"""Deterministic validation of LLM-written RCA reports against the measured evidence.

The validator never edits the report: it reports contradictions and unsupported
claims so a reader (and the dashboard) can see whether the narrative can be
trusted. No extra LLM call is made; every check is rule-based over the same
structured evidence the Analyzer received (see ``stacktester.evidence``).

Outcome:
    passed                no issues
    passed_with_warnings  only warnings (e.g. a number that could not be traced
                          to the evidence, an expected fact not stated)
    failed                at least one error (a direct contradiction of the
                          measured / deterministic results, or missing sections)
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from stacktester.models import FaultType
from stacktester.resilience import ResilienceClassification

VALIDATOR_VERSION = "1.1"

PASSED = "passed"
PASSED_WITH_WARNINGS = "passed_with_warnings"
FAILED = "failed"

SERVICE_ALIASES = {"redis": r"redis", "postgres": r"postgres(?:ql)?"}
MAX_REPORTED_NUMERIC = 10


@dataclass
class Issue:
    check: str
    severity: str          # "error" | "warning"
    message: str
    excerpt: str | None = None


# ── Text helpers ─────────────────────────────────────────────

_HEADING = re.compile(r"^##\s*(\d+)\.\s*([^\n]*)$", re.MULTILINE)
# Sentence end: . ! ? optionally followed by closing quotes/brackets ("…NON_RESILIENT." The…).
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])[\"'”’)\]]*\s+(?=[A-Z*_(\"'`\-])|\n+")
_NEGATION = re.compile(
    r"\b(not|no|never|without|neither|nor|unaffected|remained|remain|stayed|continued|"
    r"didn't|did not|wasn't|weren't|isn't|aren't|cannot|can't|unlikely|rather than|instead of)\b",
    re.IGNORECASE)
_HEDGE = re.compile(
    r"\b(threshold|would|could|if|below|above|band|range|requires?|between|at least|"
    r"instead of|rather than|unless|otherwise|would have|needed|minimum|maximum|>=|≥|<|>)\b|[<>≥≤]",
    re.IGNORECASE)


def split_sections(markdown: str) -> dict[str, str]:
    """{section number: body} for '## N. Title' headings."""
    out: dict[str, str] = {}
    matches = list(_HEADING.finditer(markdown))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(markdown)
        out[m.group(1)] = markdown[m.end():end]
    return out


def narrative_text(llm_markdown: str) -> str:
    """The LLM's own claims: everything except its section 3 (replaced by Python)."""
    sections = list(_HEADING.finditer(llm_markdown))
    for i, m in enumerate(sections):
        if m.group(1) == "3":
            end = sections[i + 1].start() if i + 1 < len(sections) else len(llm_markdown)
            return llm_markdown[:m.start()] + llm_markdown[end:]
    return llm_markdown


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_SPLIT.split(text) if s and s.strip()]


def _excerpt(text: str, limit: int = 220) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _close(claim: float, actual: float, approx: bool = False) -> bool:
    if approx:
        return abs(claim - actual) <= max(0.1 * abs(actual), 0.5)
    if abs(claim - actual) <= max(0.01 * abs(actual), 0.051):
        return True
    return float(claim).is_integer() and abs(claim - actual) < 0.5 + 1e-9


def _num(text: str) -> float | None:
    try:
        value = float(text.replace(",", ""))
    except ValueError:
        return None
    return value if math.isfinite(value) else None


# ── Allowed numbers (every value present in the evidence) ────

_ANY_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:,\d{3})*(?:\.\d+)?")


def _collect_numbers(value: Any, out: set[float]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        if math.isfinite(float(value)):
            out.add(float(value))
    elif isinstance(value, str):
        for m in _ANY_NUMBER.finditer(value):
            n = _num(m.group(0))
            if n is not None:
                out.add(n)
    elif isinstance(value, Mapping):
        for v in value.values():
            _collect_numbers(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _collect_numbers(v, out)


def allowed_numbers(evidence: Mapping[str, Any]) -> set[float]:
    base: set[float] = set()
    _collect_numbers(evidence, base)
    derived = set(base)
    for v in base:
        derived.update({v * 1000, v / 1000, v * 100, 100 - v, abs(v)})
    # Durations between recorded timeline events (e.g. "the fault lasted 31 s").
    stamps = []
    for event in evidence.get("timeline") or []:
        ts = event.get("timestamp") if isinstance(event, Mapping) else None
        if isinstance(ts, str):
            try:
                stamps.append(datetime.fromisoformat(ts.replace("Z", "+00:00")))
            except ValueError:
                pass
    for a in stamps:
        for b in stamps:
            if b > a:
                derived.add((b - a).total_seconds())
    return derived


# ── Individual checks ────────────────────────────────────────

_EXP_ID = re.compile(r"\bexp-[a-z0-9][a-z0-9-]*[a-z0-9]\b", re.IGNORECASE)


def check_experiment_id(text: str, ev: Mapping[str, Any]) -> list[Issue]:
    actual = str(ev.get("experiment_id") or "")
    others = sorted({m.group(0) for m in _EXP_ID.finditer(text)} - {actual})
    issues = [Issue("experiment_id", "error",
                    f"Report references a different experiment ({', '.join(others)}); "
                    f"the analysed experiment is {actual}.")] if others else []
    if actual and actual not in text:
        issues.append(Issue("experiment_id", "warning",
                            f"The report never states the experiment ID ({actual})."))
    return issues


def _service_mentions(text: str) -> set[str]:
    return {svc for svc, alias in SERVICE_ALIASES.items()
            if re.search(rf"\b{alias}\b", text, re.IGNORECASE)}


def check_target_service(sections: Mapping[str, str], ev: Mapping[str, Any]) -> list[Issue]:
    target = str(ev.get("target_service") or "")
    config = sections.get("2", "")
    alias = SERVICE_ALIASES.get(target, re.escape(target))
    issues = []
    for line in config.splitlines():
        if re.search(r"\btarget", line, re.IGNORECASE):
            mentioned = _service_mentions(line)
            if mentioned and target not in mentioned:
                issues.append(Issue("target_service", "error",
                                    f"Section 2 names {', '.join(sorted(mentioned))} as the target; "
                                    f"the experiment targeted {target}.", _excerpt(line)))
    if target and not re.search(rf"\b{alias}\b", config, re.IGNORECASE):
        issues.append(Issue("target_service", "warning",
                            f"Section 2 does not state the target service ({target})."))
    return issues


def check_fault_type(sections: Mapping[str, str], ev: Mapping[str, Any]) -> list[Issue]:
    actual = str(ev.get("fault_type") or "")
    config = sections.get("2", "")
    types = [f.value for f in FaultType]
    issues = []
    for line in config.splitlines():
        if re.search(r"fault\s*type", line, re.IGNORECASE):
            mentioned = {t for t in types if re.search(rf"\b{t}\b", line, re.IGNORECASE)}
            if mentioned and actual not in mentioned:
                issues.append(Issue("fault_type", "error",
                                    f"Section 2 states fault type {', '.join(sorted(mentioned))}; "
                                    f"the executed fault was {actual}.", _excerpt(line)))
    if actual and not re.search(rf"\b{actual}\b", config, re.IGNORECASE):
        issues.append(Issue("fault_type", "warning",
                            f"Section 2 does not state the fault type ({actual})."))
    return issues


_CLASS_TOKEN = re.compile(
    r"\b(NON[_\s-]RESILIENT|PARTIALLY[_\s-]RESILIENT|NOT[_\s-]APPLICABLE|INCONCLUSIVE|RESILIENT)\b")
_CLASS_PHRASE = re.compile(
    r"classif\w*\s+(?:as|is|was|of|:)?\s*[*_`\"']*\s*"
    r"(non[_\s-]resilient|partially[_\s-]resilient|not[_\s-]applicable|inconclusive|resilient)\b",
    re.IGNORECASE)
_RESILIENT_CLAIM = re.compile(
    r"\b(experiment|system|application|stack)\s+(?:was|is|proved|proved to be|demonstrated to be)\s+"
    r"(?:fully\s+|highly\s+|completely\s+)?resilient\b", re.IGNORECASE)


def _norm_class(token: str) -> str:
    return re.sub(r"[\s-]", "_", token.strip()).upper()


# A classification mention is explanatory (not a claim about THIS experiment) when,
# within its own clause, it is negated, hypothetical, a threshold or a comparison:
# "would have been RESILIENT", "not RESILIENT", "a score of 85 is needed for RESILIENT",
# "RESILIENT (>= 85)". A sentence's other clauses ("... but it was RESILIENT") never
# excuse a mention.
_CLAUSE_BREAK = re.compile(r"[;:—–]|\b(?:but|however|whereas|yet|although|though)\b", re.IGNORECASE)
_CUE_BEFORE = re.compile(
    r"\b(?:not(?!\s+only)|never|no|nor|neither|rather\s+than|instead\s+of|than|would|could|might|"
    r"should|if|unless|whether|to\s+(?:be|reach|achieve|attain|earn|become|qualify|count)|"
    r"(?:required|requires|require|needed|necessary|threshold|minimum|enough|sufficient)\s+(?:for|to|of)|"
    r"short\s+of|below|above|bands?|ranges?|such\s+as|e\.g\.|versus|vs)\b[^.!?]*$",
    re.IGNORECASE)
_CUE_AFTER = re.compile(
    r"^[\s*_`'\"]*(?:\(\s*(?:[<>≥≤]|>=|<=|at\s+least|score\s*[<>≥≤]|\d+(?:\.\d+)?\s*[-–])|"
    r"(?:classification\s+)?(?:threshold|band|range|requires?|would|needs?|is\s+reserved)\b)",
    re.IGNORECASE)
_WINDOW_WORDS = 5
_ENUMERATION_MIN = 3     # "RESILIENT, PARTIALLY_RESILIENT or NON_RESILIENT": listing the labels


def _clause_before(sentence: str, pos: int) -> str:
    head = sentence[:pos]
    cut = 0
    for m in _CLAUSE_BREAK.finditer(head):
        cut = m.end()
    words = head[cut:].split()
    return " ".join(words[-_WINDOW_WORDS:])


def classification_mentions(sentence: str) -> list[tuple[str, bool, re.Match[str]]]:
    """(classification, is_claim, match) for every classification label in a sentence."""
    found: list[tuple[str, re.Match[str]]] = [(_norm_class(m.group(1)), m) for m in _CLASS_TOKEN.finditer(sentence)]
    spans = [m.span(1) for _, m in found]
    for m in _CLASS_PHRASE.finditer(sentence):
        if not any(a <= m.start(1) < b for a, b in spans):
            found.append((_norm_class(m.group(1)), m))
    enumeration = len({c for c, _ in found}) >= _ENUMERATION_MIN
    out = []
    for cls, m in found:
        explanatory = (enumeration or bool(_CUE_BEFORE.search(_clause_before(sentence, m.start(1))))
                       or bool(_CUE_AFTER.search(sentence[m.end(1):])))
        out.append((cls, not explanatory, m))
    return out


def classification_claims(text: str) -> set[str]:
    """Classifications the text asserts for this experiment (explanatory mentions excluded)."""
    return {cls for s in sentences(text) for cls, claim, _ in classification_mentions(s) if claim}


def check_classification(text: str, ev: Mapping[str, Any]) -> list[Issue]:
    ra = ev.get("resilience_assessment") or {}
    actual = ra.get("classification")
    if not actual:
        return []
    issues: list[Issue] = []
    quoted = False
    for s in sentences(text):
        mentions = classification_mentions(s)
        if any(cls == actual for cls, _, _ in mentions):
            quoted = True
        wrong = sorted({cls for cls, claim, _ in mentions if claim and cls != actual})
        if wrong:
            issues.append(Issue("classification", "error",
                                f"Report states classification {', '.join(wrong)}; "
                                f"the deterministic classification is {actual}.", _excerpt(s)))
        elif actual != ResilienceClassification.RESILIENT.value and not _health_inference(s):
            m = _RESILIENT_CLAIM.search(s)
            if m and not _NEGATION.search(s[:m.end()]) and not re.search(
                    r"partially|non[_\s-]", s[max(0, m.start() - 20):m.end()], re.IGNORECASE):
                issues.append(Issue("classification", "warning",
                                    f"Report calls the system resilient although the "
                                    f"classification is {actual}.", _excerpt(s)))
    if not quoted:
        issues.append(Issue("classification", "warning",
                            f"The narrative never quotes the classification ({actual})."))
    return issues


# "The final health check was healthy / the service recovered, so the experiment was resilient."
_HEALTH_OR_RECOVERY = re.compile(
    r"health[\s-]*check|\bhealthy\b|\bHTTP\s*200\b|\bstatus\s*(?:=|:|of|was)?\s*['\"`]?ok\b|"
    r"\brecover(?:ed|s|y|ing)?\b|\bback\s+to\s+normal\b", re.IGNORECASE)
_RESILIENT_ADJ_CLAIM = re.compile(
    r"\b(?:experiment|system|application|app|stack|service|api|it|deployment)\b"
    r"(?:\s+\w+){0,3}?\s+(?:was|is|were|remained|remains|proved(?:\s+to\s+be)?|"
    r"(?:can\s+be\s+)?(?:considered|deemed|classified\s+as|rated(?:\s+as)?))\s+"
    r"(?:therefore\s+|thus\s+|overall\s+|fully\s+|highly\s+|completely\s+|entirely\s+)*"
    r"resilient\b(?!\s+to\b)", re.IGNORECASE)
_INFERENCE = re.compile(
    r"\b(?:so|therefore|thus|hence|because|since|as\s+a\s+result|consequently|means?|meaning|"
    r"implies|implying|confirms?|confirming|proves?|proving|demonstrates?|demonstrating|shows?|"
    r"showing|indicates?|indicating)\b", re.IGNORECASE)


def _health_inference(sentence: str) -> bool:
    """True when the sentence infers overall resilience from health or recovery."""
    if not _HEALTH_OR_RECOVERY.search(sentence) or not _INFERENCE.search(sentence):
        return False
    for m in _RESILIENT_ADJ_CLAIM.finditer(sentence):
        before = _clause_before(sentence, m.end())
        if re.search(r"partially|non[_\s-]", sentence[max(0, m.end() - 30):m.end()], re.IGNORECASE):
            continue
        if _CUE_BEFORE.search(before) or re.search(r"\bnot\b|\bnever\b|\bno\b", before, re.IGNORECASE):
            continue
        return True
    return any(cls == ResilienceClassification.RESILIENT.value and claim
               for cls, claim, _ in classification_mentions(sentence))


def check_health_inference(text: str, ev: Mapping[str, Any]) -> list[Issue]:
    """A healthy final health check or a successful recovery is not overall resilience."""
    actual = (ev.get("resilience_assessment") or {}).get("classification")
    if not actual:
        return []
    issues: list[Issue] = []
    for s in sentences(text):
        if not _health_inference(s):
            continue
        if actual != ResilienceClassification.RESILIENT.value:
            issues.append(Issue(
                "health_inference", "error",
                f"Report infers that the experiment is resilient from a healthy health check or "
                f"successful recovery; the deterministic classification is {actual}. Recovery and "
                "health are reported separately from the resilience classification.", _excerpt(s)))
        else:
            issues.append(Issue(
                "health_inference", "warning",
                "Report derives the RESILIENT classification from the health check or recovery; "
                "it comes from the deterministic resilience assessment.", _excerpt(s)))
    return issues


def check_classification_consistency(markdown: str, ev: Mapping[str, Any]) -> list[Issue]:
    """Executive summary (1) and Resilience Assessment (11) must state the same, correct class."""
    actual = (ev.get("resilience_assessment") or {}).get("classification")
    if not actual:
        return []
    sections = split_sections(markdown)
    summary, assessment = sections.get("1"), sections.get("11")
    issues: list[Issue] = []
    claims = {n: classification_claims(body) for n, body in (("1", summary), ("11", assessment)) if body}
    if "1" in claims and "11" in claims and claims["1"] and claims["11"] and claims["1"] != claims["11"]:
        issues.append(Issue(
            "classification_consistency", "error",
            f"The Executive Summary states {', '.join(sorted(claims['1']))} but the Resilience "
            f"Assessment states {', '.join(sorted(claims['11']))}; the deterministic classification "
            f"is {actual}."))
    if assessment is not None and actual not in classification_claims(assessment):
        issues.append(Issue("classification_consistency", "warning",
                            f"The Resilience Assessment section does not state the deterministic "
                            f"classification ({actual})."))
    return issues


_OUT_OF_100 = re.compile(r"\(?\s*out of 100\s*\)?|\s*/\s*100\b", re.IGNORECASE)
_OVERALL_SCORE = re.compile(
    r"overall(?:\s+resilience)?\s+score[^0-9\n.]{0,25}?(\d+(?:\.\d+)?)", re.IGNORECASE)
_DIM_SCORE = re.compile(
    r"\b(availability|performance|recovery|(?:fault\s+)?containment)\s+(?:dimension\s+)?score"
    r"[^0-9\n.]{0,25}?(\d+(?:\.\d+)?)", re.IGNORECASE)
_SLASH_100 = re.compile(r"(\d+(?:\.\d+)?)\s*/\s*100\b")


def check_scores(text: str, ev: Mapping[str, Any]) -> list[Issue]:
    ra = ev.get("resilience_assessment") or {}
    if not ra:
        return []
    issues: list[Issue] = []
    overall = ra.get("overall_score")
    known = [v for v in (overall, ra.get("availability_score"), ra.get("performance_score"),
                         ra.get("recovery_score"), ra.get("containment_score"))
             if isinstance(v, (int, float))]
    for m in _SLASH_100.finditer(text):
        claim = float(m.group(1))
        if not any(_close(claim, v) for v in known):
            issues.append(Issue("overall_score", "error",
                                f"Score {m.group(0)} does not match any deterministic score.",
                                _excerpt(text[max(0, m.start() - 80):m.end() + 40])))
    cleaned = _OUT_OF_100.sub(" ", text)
    for m in _OVERALL_SCORE.finditer(cleaned):
        claim = float(m.group(1))
        if overall is None:
            issues.append(Issue("overall_score", "error",
                                f"Report states an overall score ({m.group(1)}) but no overall "
                                "score was calculated.", _excerpt(m.group(0))))
        elif not _close(claim, float(overall)):
            issues.append(Issue("overall_score", "error",
                                f"Report states overall score {m.group(1)}; the deterministic "
                                f"overall score is {overall}.", _excerpt(m.group(0))))
    for m in _DIM_SCORE.finditer(cleaned):
        dim = "containment" if "containment" in m.group(1).lower() else m.group(1).lower()
        actual = ra.get(f"{dim}_score")
        claim = float(m.group(2))
        if actual is None:
            issues.append(Issue("dimension_score", "error",
                                f"Report gives a {dim} score ({m.group(2)}) but that dimension "
                                "was not assessed.", _excerpt(m.group(0))))
        elif not _close(claim, float(actual)):
            issues.append(Issue("dimension_score", "error",
                                f"Report states {dim} score {m.group(2)}; the deterministic "
                                f"{dim} score is {actual}.", _excerpt(m.group(0))))
    return issues


_STATUS_TOKEN = re.compile(r"\b(not_recovered|recovery_timeout|not_applicable)\b")
_STATUS_PHRASE = re.compile(
    r"recovery[_\s]status[^.\n]{0,30}?\b(not[_\s]recovered|recovery[_\s]timeout|undetermined|"
    r"not[_\s]applicable|recovered)\b", re.IGNORECASE)
_RECOVERED_CLAIM = re.compile(
    r"\b(fully|successfully|completely)\s+recovered\b|\brecovered\s+(successfully|fully|completely)\b|"
    r"\brecovery\s+was\s+(successful|confirmed|complete)\b|\bsuccessful(?:ly)?\s+recover(?:y|ed)\b",
    re.IGNORECASE)
_NOT_RECOVERED_CLAIM = re.compile(
    r"\b(did not|didn't|failed to|never)\s+recover\b|\bno recovery\b", re.IGNORECASE)


def check_recovery(text: str, ev: Mapping[str, Any]) -> list[Issue]:
    comparison = (ev.get("metrics") or {}).get("comparison") or {}
    actual = comparison.get("recovery_status")
    if not actual:
        return []
    issues = []
    for s in sentences(text):
        stated = {m.group(1).lower() for m in _STATUS_TOKEN.finditer(s)}
        stated |= {re.sub(r"\s", "_", m.group(1).lower()) for m in _STATUS_PHRASE.finditer(s)}
        if "not_applicable" in stated and not re.search(r"recovery", s, re.IGNORECASE):
            stated.discard("not_applicable")
        wrong = stated - {actual}
        if wrong:
            issues.append(Issue("recovery_status", "error",
                                f"Report states recovery status {', '.join(sorted(wrong))}; the "
                                f"recorded recovery status is {actual}.", _excerpt(s)))
            continue
        if actual != "recovered":
            m = _RECOVERED_CLAIM.search(s)
            if m and not _NEGATION.search(s[:m.start()]):
                issues.append(Issue("recovery_status", "error",
                                    f"Report describes a successful recovery; the recorded "
                                    f"recovery status is {actual}.", _excerpt(s)))
        else:
            m = _NOT_RECOVERED_CLAIM.search(s)
            if m and not re.search(r"\b(until|before|initially|at first|immediately)\b", s,
                                   re.IGNORECASE):
                issues.append(Issue("recovery_status", "error",
                                    "Report says the system did not recover; the recorded "
                                    "recovery status is recovered.", _excerpt(s)))
    return issues


_RATE = re.compile(
    r"\b(success rate|error rate|failure rate|availability)\b([^%\n]{0,40}?)(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE)
_RATE_REVERSED = re.compile(
    r"(\d+(?:\.\d+)?)\s*%\s+(success rate|error rate|failure rate|availability)\b", re.IGNORECASE)
_STAGE_WORDS = {
    "during_fault": re.compile(r"\b(during|fault|outage|partition|while|injected|active)\b", re.I),
    "baseline": re.compile(r"\b(baseline|before|pre-fault|normal conditions)\b", re.I),
    "recovery": re.compile(r"\b(recovery|after|post-fault|once the fault|restored)\b", re.I),
}


def check_rates(text: str, ev: Mapping[str, Any]) -> list[Issue]:
    metrics = ev.get("metrics") or {}
    issues = []
    for s in sentences(text):
        if s.lstrip().startswith("|"):          # table rows (e.g. score weights) are not rate claims
            continue
        claims: list[tuple[str, str, bool]] = []   # (kind, number, may be stage-specific)
        reversed_spans = []
        for m in _RATE_REVERSED.finditer(s):    # "0.0% success rate" binds tighter
            claims.append((m.group(2), m.group(1), True))
            reversed_spans.append(m.span(1))
        for m in _RATE.finditer(s):
            if any(a <= m.start(3) < b for a, b in reversed_spans):
                continue                        # the number belongs to a later "N% <rate>"
            if "score" in m.group(2).lower() or _RATE_KIND.search(m.group(2)):
                continue
            change = _CHANGE_TO.match(s, m.end())
            if change and re.search(r"\bfrom\b", m.group(2), re.IGNORECASE):
                # "dropped from 100% to 0%": two values from different stages
                claims += [(m.group(1), m.group(3), False), (m.group(1), change.group(1), False)]
            else:
                claims.append((m.group(1), m.group(3), True))
        fields = [_rate_field(kind) for kind, _, _ in claims]
        stages = [st for st, rx in _STAGE_WORDS.items() if rx.search(s)]
        for (kind, number, may_specify), field in zip(claims, fields):
            claim = float(number)
            values = {st: (metrics.get(st) or {}).get(field)
                      for st in ("baseline", "during_fault", "recovery")}
            # Compare with one stage only when the sentence is unambiguous about it.
            specific = may_specify and len(stages) == 1 and fields.count(field) == 1
            candidates = [values[stages[0]]] if specific else list(values.values())
            candidates = [v for v in candidates if isinstance(v, (int, float))]
            if not candidates:
                issues.append(Issue("rates", "warning",
                                    f"Report states {kind} {number}% but no measured {field} is "
                                    "available for that stage.", _excerpt(s)))
            elif not any(_close(claim, float(v)) for v in candidates):
                where = stages[0].replace("_", "-") if specific else "any stage"
                measured = ", ".join(f"{v}%" for v in candidates)
                issues.append(Issue("rates", "error",
                                    f"Report states {kind} {number}%; measured {field} for "
                                    f"{where} is {measured}.", _excerpt(s)))
    return issues


_CHANGE_TO = re.compile(r"\s*to\s+(\d+(?:\.\d+)?)\s*%")
_RATE_KIND = re.compile(r"success rate|error rate|failure rate|availability", re.IGNORECASE)


def _rate_field(kind: str) -> str:
    return "error_rate" if kind.lower() in ("error rate", "failure rate") else "success_rate"


_UNIT_NUMBER = re.compile(
    r"(?P<approx>~|≈|\b(?:approximately|approx\.?|about|around|roughly|nearly|almost|over|under|"
    r"more than|less than|up to)\s+)?(?<![\w.])(?P<num>\d+(?:,\d{3})*(?:\.\d+)?)\s*"
    r"(?P<unit>ms\b|milliseconds?\b|%|s\b|secs?\b|seconds?\b|kb/s|kbps\b|kb\b|bytes\b)",
    re.IGNORECASE)


def check_numeric_claims(text: str, ev: Mapping[str, Any]) -> list[Issue]:
    allowed = allowed_numbers(ev)
    unsupported: list[tuple[str, str]] = []
    for m in _UNIT_NUMBER.finditer(text):
        claim = _num(m.group("num"))
        if claim is None:
            continue
        approx = bool(m.group("approx"))
        if any(_close(claim, v, approx) for v in allowed):
            continue
        context = text[max(0, m.start() - 60):m.end() + 20]
        unsupported.append((m.group(0).strip(), _excerpt(context, 120)))
    issues = [Issue("unsupported_numeric", "warning",
                    f"Value {value} does not appear in, and cannot be derived from, the "
                    "experiment evidence.", ctx) for value, ctx in unsupported[:MAX_REPORTED_NUMERIC]]
    if len(unsupported) > MAX_REPORTED_NUMERIC:
        issues.append(Issue("unsupported_numeric", "warning",
                            f"{len(unsupported) - MAX_REPORTED_NUMERIC} further unsupported "
                            "numeric values were found."))
    return issues


_FAILURE_WORDS = re.compile(
    r"\b(failed|failure|failures|unavailable|went down|was down|is down|outage|crashed|"
    r"unreachable|became unresponsive|stopped responding|connection errors?)\b", re.IGNORECASE)


def _service_has_failure_evidence(svc: str, ev: Mapping[str, Any]) -> bool:
    if ev.get("target_service") == svc and (ev.get("execution") or {}).get("inject_ok") is not False:
        return True
    alias = re.compile(rf"\b{SERVICE_ALIASES[svc]}\b", re.IGNORECASE)
    health = ev.get("health_checks") or {}
    for snap in ((health.get("pre_flight") or {}).get("checks"),
                 ((health.get("post_fault") or {}).get("body") or {}).get("checks")):
        if isinstance(snap, Mapping):
            check = snap.get(svc)
            if check is not None and check != "ok":
                return True
            breaker = snap.get(f"cb_{svc}")
            if isinstance(breaker, Mapping) and breaker.get("state") not in (None, "closed"):
                return True
    for groups in (ev.get("probe_errors") or {}).values():
        for g in groups or []:
            if alias.search(str(g.get("error") or "")) or g.get("target_service") == svc:
                return True
    for t in ev.get("circuit_breaker_transitions") or []:
        if t.get("breaker") == svc and (t.get("to") == "OPEN" or t.get("state") == "open"):
            return True
    services = ((ev.get("service_logs") or {}).get("services")) or {}
    for name, info in services.items():
        for entry in (info or {}).get("entries") or []:
            if "[info]" in entry or "[recovery]" in entry:
                continue
            if name == svc or (name == f"toxiproxy-{'db' if svc == 'postgres' else svc}") \
                    or alias.search(entry):
                return True
    return False


def check_service_failure_claims(text: str, ev: Mapping[str, Any]) -> list[Issue]:
    issues = []
    evidence_cache: dict[str, bool] = {}
    for s in sentences(text):
        for fm in _FAILURE_WORDS.finditer(s):
            window = s[max(0, fm.start() - 60):fm.start()]
            subjects = [(m.end(), svc) for svc, alias in SERVICE_ALIASES.items()
                        for m in re.finditer(rf"\b{alias}\b", window, re.IGNORECASE)]
            if not subjects:
                continue
            end, svc = max(subjects)
            between = window[end:]
            prefix = window[max(0, end - 40):end]
            if _NEGATION.search(between) or _NEGATION.search(prefix):
                continue
            if svc not in evidence_cache:
                evidence_cache[svc] = _service_has_failure_evidence(svc, ev)
            if not evidence_cache[svc]:
                issues.append(Issue("service_failure_claim", "error",
                                    f"Report claims {svc} failed or was unavailable, but its health "
                                    "checks, probes, breaker state and logs show no failure.",
                                    _excerpt(s)))
                break
    return issues


_OUTAGE = re.compile(
    r"\b(outage|became unavailable|was unavailable|went down|requests failed|failed requests|"
    r"downtime)\b", re.IGNORECASE)


def check_outage_without_errors(text: str, ev: Mapping[str, Any]) -> list[Issue]:
    during = (ev.get("metrics") or {}).get("during_fault") or {}
    if during.get("error_rate") != 0:
        return []
    return [Issue("outage_claim", "warning",
                  "Report describes an outage or failed requests, but the during-fault error "
                  "rate was 0%.", _excerpt(s))
            for s in sentences(text)
            if (m := _OUTAGE.search(s)) and not _NEGATION.search(s[:m.end()])][:3]


_BREAKER_CLAIM = re.compile(
    r"circuit[\s-]?breaker[^.\n]{0,40}?\b(opened|tripped|activated|was open|went open|transitioned to open)\b",
    re.IGNORECASE)


def check_breaker_claims(text: str, ev: Mapping[str, Any]) -> list[Issue]:
    opened = any(
        t.get("to") == "OPEN" or t.get("state") in ("open", "half_open")
        or "fast-fail" in str(t.get("state") or "")
        for t in ev.get("circuit_breaker_transitions") or [])
    if opened:
        return []
    return [Issue("circuit_breaker_claim", "warning",
                  "Report says a circuit breaker opened, but no health check, log line or probe "
                  "error shows an open breaker.", _excerpt(s))
            for s in sentences(text)
            if (m := _BREAKER_CLAIM.search(s)) and not _NEGATION.search(s[:m.start()])][:3]


# ── Entry point ──────────────────────────────────────────────

def validate_rca(llm_markdown: str, final_markdown: str, evidence: Mapping[str, Any],
                 required_sections: Iterable[str]) -> dict[str, Any]:
    """Validate the LLM narrative against the evidence. Never modifies the report."""
    text = narrative_text(llm_markdown or "")
    sections = split_sections(text)
    checks: list[tuple[str, list[Issue]]] = [
        ("experiment_id", check_experiment_id(text, evidence)),
        ("target_service", check_target_service(sections, evidence)),
        ("fault_type", check_fault_type(sections, evidence)),
        ("classification", check_classification(text, evidence)),
        ("classification_consistency", check_classification_consistency(text, evidence)),
        ("health_inference", check_health_inference(text, evidence)),
        ("scores", check_scores(text, evidence)),
        ("recovery_status", check_recovery(text, evidence)),
        ("success_error_rates", check_rates(text, evidence)),
        ("numeric_claims", check_numeric_claims(text, evidence)),
        ("service_failure_claims", check_service_failure_claims(text, evidence)),
        ("outage_claims", check_outage_without_errors(text, evidence)),
        ("circuit_breaker_claims", check_breaker_claims(text, evidence)),
    ]
    missing = [title for title in required_sections
               if not re.search(rf"^##\s*{re.escape(title)}", final_markdown or "",
                                re.MULTILINE | re.IGNORECASE)]
    checks.append(("required_sections", [
        Issue("required_sections", "error", f"Required section missing: {title}")
        for title in missing]))
    issues = [i for _, found in checks for i in found]
    errors = [asdict(i) for i in issues if i.severity == "error"]
    warnings = [asdict(i) for i in issues if i.severity == "warning"]
    status = FAILED if errors else PASSED_WITH_WARNINGS if warnings else PASSED
    return {
        "status": status,
        "validator_version": VALIDATOR_VERSION,
        "validated_at": datetime.now(timezone.utc).isoformat(),
        "checks": [{"name": name,
                    "status": ("failed" if any(i.severity == "error" for i in found)
                               else "warning" if found else "passed")}
                   for name, found in checks],
        "errors": errors,
        "warnings": warnings,
    }


# ── Consolidated (multi-experiment) report validation ────────

# Upper-case classification labels only (the prompt requires the exact labels), so
# ordinary prose such as "remained resilient to latency" is never treated as a claim.
_CONS_CLASS_TOKEN = re.compile(
    r"\b(NON[_ -]RESILIENT|PARTIALLY[_ -]RESILIENT|RESILIENT|NOT[_ ]APPLICABLE)\b")
_CONS_SCORE_OF_100 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d+)?)\s*/\s*100\b")
_CONS_AGGREGATE_SCORE = re.compile(
    r"\b(overall|combined|aggregate|average|mean|composite|consolidated)\s+(resilience\s+)?score\b"
    r"[^.\n]{0,40}?(?<![\w.])\d+(?:\.\d+)?", re.IGNORECASE)
_CONS_COMMON_CAUSE = re.compile(
    r"\b(common|shared|same|single)\s+(underlying\s+)?root[- ]cause\b", re.IGNORECASE)
_CONS_CAUSE_HEDGE = re.compile(
    r"\b(may|might|possibly|potential(ly)?|hypothes\w*|could|unclear|not|no|cannot|unverified|"
    r"verify|further|suggests?)\b", re.IGNORECASE)


def _normalise_class(token: str) -> str:
    return re.sub(r"[ -]", "_", token.upper())


def validate_consolidated(llm_markdown: str, final_markdown: str,
                          experiments: Iterable[Mapping[str, Any]],
                          required_sections: Iterable[str]) -> dict[str, Any]:
    """Rule-based checks of a consolidated report against the individual, deterministic results.

    ``experiments`` items need ``experiment_id``, ``overall_score`` and ``classification``.
    Checks only the LLM's own text for claims; never modifies the report.
    """
    exps = [dict(e) for e in experiments]
    text = llm_markdown or ""
    ids = [e["experiment_id"] for e in exps if e.get("experiment_id")]
    scores = [float(e["overall_score"]) for e in exps if isinstance(e.get("overall_score"), (int, float))]
    issues: list[Issue] = []

    for eid in ids:
        if eid not in text:
            issues.append(Issue("experiment_coverage", "warning",
                                f"Experiment {eid} is not mentioned in the narrative."))

    for sentence in sentences(text):
        named = [e for e in exps if e.get("experiment_id") and e["experiment_id"] in sentence]
        tokens = {_normalise_class(m.group(1)) for m in _CONS_CLASS_TOKEN.finditer(sentence)}
        if len(named) == 1 and len(tokens) == 1 and not _NEGATION.search(sentence):
            claimed, actual = next(iter(tokens)), (named[0].get("classification") or "").upper()
            if actual and claimed != actual:
                issues.append(Issue("classification", "error",
                                    f"{named[0]['experiment_id']} is described as {claimed}, but its "
                                    f"deterministic classification is {actual}.", _excerpt(sentence)))
        for m in _CONS_SCORE_OF_100.finditer(sentence):
            value = _num(m.group(1))
            if value is not None and not any(_close(value, s) for s in scores):
                issues.append(Issue("scores", "error",
                                    f"Score {m.group(1)}/100 does not match any individual "
                                    "experiment's deterministic score.", _excerpt(sentence)))
        if _CONS_AGGREGATE_SCORE.search(sentence):
            issues.append(Issue("aggregate_score", "error",
                                "The narrative states an aggregate numerical score; no combined score "
                                "is defined, only the individual deterministic scores.", _excerpt(sentence)))
        if _CONS_COMMON_CAUSE.search(sentence) and not _CONS_CAUSE_HEDGE.search(sentence):
            issues.append(Issue("common_root_cause", "warning",
                                "A common root cause is asserted without qualification; confirm that "
                                "more than one individual report supports it.", _excerpt(sentence)))

    missing = [title for title in required_sections
               if not re.search(rf"^##\s*{re.escape(title)}", final_markdown or "",
                                re.MULTILINE | re.IGNORECASE)]
    issues += [Issue("required_sections", "error", f"Required section missing: {title}")
               for title in missing]

    names = ["experiment_coverage", "classification", "scores", "aggregate_score",
             "common_root_cause", "required_sections"]
    errors = [asdict(i) for i in issues if i.severity == "error"]
    warnings = [asdict(i) for i in issues if i.severity == "warning"]
    status = FAILED if errors else PASSED_WITH_WARNINGS if warnings else PASSED
    return {
        "status": status,
        "validator_version": VALIDATOR_VERSION,
        "validated_at": datetime.now(timezone.utc).isoformat(),
        "checks": [{"name": n,
                    "status": ("failed" if any(i.check == n and i.severity == "error" for i in issues)
                               else "warning" if any(i.check == n for i in issues) else "passed")}
                   for n in names],
        "errors": errors,
        "warnings": warnings,
    }
