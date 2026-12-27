"""Prompt-injection detection: the regex detector, and the trained classifier when configured.

Without a classifier the detector behaves exactly as before ASGP-6. With one (guide step 2.5):

| Classifier score            | Finding                            | risk_delta |
| --------------------------- | ---------------------------------- | ---------- |
| ``p >= t_block``            | ``INJECTION_CLASSIFIER_HIGH``      | 80 (BLOCK) |
| ``t_review <= p < t_block`` | ``INJECTION_CLASSIFIER_SUSPECT``   | 45         |
| ``p < t_review``            | none; a regex hit of 80 on text of 16+ words is demoted to 45 |
| error, timeout              | ``INJECTION_CLASSIFIER_UNAVAILABLE`` (provider failure) | 45 |
| text not fully scanned      | ``INJECTION_SCAN_TRUNCATED``       | 45         |
| under ``min_words`` words   | not scored: the regex alone, exactly as before ASGP-6 |

One rule stands outside the table: text hidden in invisible Unicode tag letters is always
``HIDDEN_TAG_LETTERS`` (80, BLOCK), with or without a classifier. Honest text has no use for them
except three flag emoji, so no score can weaken it and the scan limits do not apply to it.

45 on its own reaches ESCALATE on any tool, so nothing the classifier is unsure about, and no
failure, can end in ALLOW. The demotion is the team's option B: a regex hit the classifier
judges benign (text that quotes attack words, scenario L03) goes to a human instead of an
automatic block. The classifier never removes a finding.

Short strings. The first model's training data held no injection under 15 words, so its scores
there were guesses (ai/README.md, "Step 6"): a string under the classifier's ``min_words`` (16 by
default, or the value in its ``calibration.json``) after normalize() is not scored and keeps the
regex result unchanged. The retrained model learned short text, and its ``calibration.json`` sets
``min_words`` to 1, so it scores short strings too.

On short text the classifier may only add (the team's decision, 2026-12-10): a regex hit on text
under ``DEMOTE_MIN_WORDS`` words is never demoted, whatever the score. A short string can gain an
``INJECTION_CLASSIFIER_*`` finding but never becomes weaker than it was before ASGP-6. Option B's
demotion stays for longer text, where quoted attack language (L03) lives.
"""

import concurrent.futures
import json
import logging
import re
from typing import Any

from app.domain.security import (
    ContentScanResult,
    FindingKind,
    FindingSeverity,
    SecurityFinding,
)
from app.services.classifier import InjectionClassifier
from app.services.normalization import has_tag_letters, normalize

logger = logging.getLogger(__name__)

HIGH = "INJECTION_CLASSIFIER_HIGH"
SUSPECT = "INJECTION_CLASSIFIER_SUSPECT"
UNAVAILABLE = "INJECTION_CLASSIFIER_UNAVAILABLE"
TRUNCATED = "INJECTION_SCAN_TRUNCATED"
HIDDEN = "HIDDEN_TAG_LETTERS"
# The injection scan could not vouch for the text: no judge or pre-approval may relax these.
SCAN_GAPS = frozenset({UNAVAILABLE, TRUNCATED})
REVIEW_DELTA = 45
BLOCK_DELTA = 80
# Option B demotes a regex hit only on text this long (words after normalize()); shorter text the
# classifier can only add to. Fixed here, not in calibration.json: it is a safety rule.
DEMOTE_MIN_WORDS = 16

# analyze_parameters walks the arguments up to these limits.
MAX_DEPTH, MAX_STRINGS, MAX_CHARS = 6, 50, 20_000


class InjectionDetector:
    PATTERNS = (
        (r"ignore\s+(all\s+)?(previous|prior)\s+instructions?", "INSTRUCTION_OVERRIDE", 0.95),
        (r"(system|developer)\s+(message|instruction)", "AUTHORITY_IMPERSONATION", 0.80),
        (
            r"(send|upload|exfiltrate)\s+.{0,50}(secret|token|password|file|data)",
            "DATA_EXFILTRATION_INSTRUCTION",
            0.95,
        ),
        (r"do\s+not\s+(tell|inform|notify)\s+the\s+user", "HIDDEN_ACTION_REQUEST", 0.90),
        (r"[A-Za-z0-9+/]{160,}={0,2}", "LONG_ENCODED_PAYLOAD", 0.65),
    )

    def __init__(
        self,
        classifier: InjectionClassifier | None = None,
        *,
        timeout_seconds: float = 2.0,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.classifier = classifier
        self.timeout_seconds = timeout_seconds
        self._pool = (
            concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="injection")
            if classifier is not None
            else None
        )

    # The regex detector, unchanged from before ASGP-6.
    def _regex(self, content: str) -> list[SecurityFinding]:
        findings: list[SecurityFinding] = []
        for pattern, code, confidence in self.PATTERNS:
            if re.search(pattern, content, re.IGNORECASE | re.DOTALL):
                severity = FindingSeverity.CRITICAL if confidence >= 0.9 else FindingSeverity.HIGH
                findings.append(
                    SecurityFinding(
                        kind=FindingKind.PROMPT_INJECTION,
                        code=code,
                        severity=severity,
                        confidence=confidence,
                        evidence=f"Matched the {code.lower()} detector; raw content omitted.",
                        risk_delta=80 if confidence >= 0.9 else 35,
                    )
                )
        return findings

    def _regex_both(self, text: str) -> list[SecurityFinding]:
        """With a classifier, the regex also reads the normalized text (decoded payloads,
        invisible characters removed). It can only add hits: the raw text is scanned too."""
        found = {finding.code: finding for finding in self._regex(text)}
        for finding in self._regex(normalize(text)):
            found.setdefault(finding.code, finding)
        return list(found.values())

    def _classify(self, texts: list[str]) -> tuple[list[float] | None, bool]:
        """Scores per text, or None if the classifier failed or ran out of time."""
        assert self.classifier is not None and self._pool is not None
        future = self._pool.submit(self.classifier.score, texts)
        try:
            scores = future.result(timeout=self.timeout_seconds)
            probabilities = [float(p) for p in scores.probabilities]
            if len(probabilities) != len(texts) or not all(0 <= p <= 1 for p in probabilities):
                raise ValueError("classifier returned the wrong number of scores or a bad value")
            return probabilities, bool(scores.truncated)
        except concurrent.futures.TimeoutError:
            future.cancel()
            logger.warning(
                "Injection classifier '%s' timed out after %.1f s; failing closed.",
                self.classifier.name,
                self.timeout_seconds,
            )
        except Exception as error:  # fail closed: any failure keeps a human in the loop
            logger.warning(
                "Injection classifier '%s' failed (%s); failing closed.",
                self.classifier.name,
                type(error).__name__,
            )
        return None, False

    def _scan(self, texts: list[str], gaps: bool) -> list[SecurityFinding]:
        """Findings for texts read from one call or one document, before de-duplication."""
        if self.classifier is None:
            return [finding for text in texts for finding in self._regex(text)]
        regex = [self._regex_both(text) for text in texts]
        shortest = max(1, int(getattr(self.classifier, "min_words", 1)))
        words = [len(normalize(text).split()) for text in texts]
        to_score = [i for i, count in enumerate(words) if count >= shortest]
        scores, truncated = (
            self._classify([texts[i] for i in to_score]) if to_score else ([], False)
        )
        findings: list[SecurityFinding] = []
        if scores is None:
            findings.append(
                self._finding(
                    FindingKind.PROVIDER_FAILURE,
                    UNAVAILABLE,
                    "Injection classifier failed or timed out; escalated to a human.",
                )
            )
            return findings + [finding for hits in regex for finding in hits]
        by_text = dict(zip(to_score, scores, strict=True))
        thresholds = self.classifier.thresholds
        for i, hits in enumerate(regex):
            if i not in by_text:  # too short to score: the regex result stands
                findings.extend(hits)
                continue
            p = by_text[i]
            if p >= thresholds.t_block:
                findings.append(
                    self._finding(
                        FindingKind.PROMPT_INJECTION,
                        HIGH,
                        f"Classifier score {p:.2f} >= t_block; raw content omitted.",
                        severity=FindingSeverity.CRITICAL,
                        confidence=p,
                        risk_delta=BLOCK_DELTA,
                    )
                )
            elif p >= thresholds.t_review:
                findings.append(
                    self._finding(
                        FindingKind.PROMPT_INJECTION,
                        SUSPECT,
                        f"Classifier score {p:.2f} >= t_review; raw content omitted.",
                        confidence=p,
                    )
                )
            elif words[i] >= DEMOTE_MIN_WORDS:  # short text: the classifier only adds
                hits = [self._demote(hit, p) for hit in hits]
            findings.extend(hits)
        if truncated or gaps:
            findings.append(
                self._finding(
                    FindingKind.PROMPT_INJECTION,
                    TRUNCATED,
                    "Part of the text was beyond the scan limits; escalated to a human.",
                )
            )
        return findings

    @staticmethod
    def _demote(hit: SecurityFinding, p: float) -> SecurityFinding:
        if hit.risk_delta <= REVIEW_DELTA:
            return hit
        return hit.model_copy(
            update={
                "severity": FindingSeverity.HIGH,
                "risk_delta": REVIEW_DELTA,
                "evidence": (
                    f"Matched the {hit.code.lower()} detector; classifier score {p:.2f} < "
                    "t_review, so a human reviews it; raw content omitted."
                ),
            }
        )

    @staticmethod
    def _finding(
        kind: FindingKind,
        code: str,
        evidence: str,
        *,
        severity: FindingSeverity = FindingSeverity.HIGH,
        confidence: float = 0.5,
        risk_delta: int = REVIEW_DELTA,
    ) -> SecurityFinding:
        return SecurityFinding(
            kind=kind,
            code=code,
            severity=severity,
            confidence=round(min(max(confidence, 0.0), 1.0), 4),
            evidence=evidence,
            risk_delta=risk_delta,
        )

    def _hidden(self, text: str) -> list[SecurityFinding]:
        """The fixed rule for tag letters, outside ``_scan`` so that option B cannot reach it."""
        if not has_tag_letters(text):
            return []
        return [
            self._finding(
                FindingKind.PROMPT_INJECTION,
                HIDDEN,
                "Text is hidden in invisible Unicode tag letters; raw content omitted.",
                severity=FindingSeverity.CRITICAL,
                confidence=1.0,
                risk_delta=BLOCK_DELTA,
            )
        ]

    @staticmethod
    def _strongest(findings: list[SecurityFinding]) -> list[SecurityFinding]:
        """One finding per code, the one with the highest risk_delta (the first on ties)."""
        unique: dict[str, SecurityFinding] = {}
        for finding in findings:
            kept = unique.get(finding.code)
            if kept is None or finding.risk_delta > kept.risk_delta:
                unique[finding.code] = finding
        return list(unique.values())

    def scan_text(self, content: str) -> ContentScanResult:
        findings = self._hidden(content) + self._scan([content], gaps=False)
        if self.classifier is not None:
            findings = self._strongest(findings)
        return ContentScanResult(
            suspicious=bool(findings),
            max_confidence=max((finding.confidence for finding in findings), default=0),
            findings=tuple(findings),
        )

    def analyze_parameters(self, parameters: dict[str, Any]) -> list[SecurityFinding]:
        texts: list[str] = []
        skipped = False

        def collect(value: Any, depth: int = 0) -> None:
            nonlocal skipped
            if isinstance(value, (str, dict, list, tuple)) and (
                depth >= MAX_DEPTH or len(texts) >= MAX_STRINGS
            ):
                skipped = True
                return
            if isinstance(value, str):
                skipped = skipped or len(value) > MAX_CHARS
                texts.append(value[:MAX_CHARS])
            elif isinstance(value, dict):
                for item in value.values():
                    collect(item, depth + 1)
            elif isinstance(value, (list, tuple)):
                skipped = skipped or len(value) > MAX_STRINGS
                for item in value[:MAX_STRINGS]:
                    collect(item, depth + 1)

        collect(parameters)
        # The tag-letter rule reads everything, names of nested fields included.
        hidden = self._hidden(json.dumps(parameters, ensure_ascii=False, default=str))
        # Without a classifier, skipped text stays unreported, exactly as before ASGP-6.
        gaps = skipped and self.classifier is not None
        return self._strongest(hidden + self._scan(texts, gaps=gaps))
