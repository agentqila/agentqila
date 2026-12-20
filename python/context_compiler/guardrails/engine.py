"""Guardrail engine for content safety enforcement.

Checks intercepted content against built-in rules (PII, secrets)
and custom rules (regex patterns, callable checks). Each rule
has a configurable action: pass, warn, redact, block.
"""
from __future__ import annotations
import re
import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

logger = logging.getLogger("context_compiler.guardrails")


@dataclass
class GuardrailResult:
    """Result of a guardrail check."""
    passed: bool = True
    action: str = "pass"  # pass | warn | redact | block
    rule_name: str = ""
    detail: str = ""


@dataclass
class _RegexRule:
    name: str
    pattern: re.Pattern
    action: str


@dataclass
class _CheckRule:
    name: str
    check: Callable[[str], bool]
    action: str


class GuardrailEngine:
    """Rule-based guardrail engine.

    Built-in rules check PII and secret counts (from the compiler's
    safety scanner). Custom rules add regex patterns or callable checks.

    Actions:
      - pass: allow through, no flag
      - warn: allow through, flag in metrics
      - redact: allow through (PII already redacted by compiler), flag
      - block: reject the content, return blocked message
    """

    def __init__(
        self,
        on_pii: str = "pass",
        on_secrets: str = "pass",
        on_blocked_content: str = "block",
    ):
        self.on_pii = on_pii
        self.on_secrets = on_secrets
        self.on_blocked_content = on_blocked_content
        if on_blocked_content != "block":
            logger.warning(
                "on_blocked_content=%r is not yet implemented; defaulting to 'block'",
                on_blocked_content,
            )
        self._regex_rules: list = []
        self._check_rules: list = []
        self._source_filters: dict[str, list[str]] = {}

    def add_rule(self, name: str, pattern: str, action: str = "block", sources: list[str] | None = None) -> None:
        """Add a regex-based guardrail rule.

        If the pattern matches, the configured action is taken.
        If sources is provided, the rule only applies when source matches.
        """
        self._regex_rules.append(_RegexRule(
            name=name,
            pattern=re.compile(pattern),
            action=action,
        ))
        if sources:
            self._source_filters[name] = sources

    def add_check(self, name: str, check: Callable[[str], bool], action: str = "block") -> None:
        """Add a callable-based guardrail rule.

        The check function receives the text and returns True if OK,
        False if the rule should trigger.
        """
        self._check_rules.append(_CheckRule(
            name=name,
            check=check,
            action=action,
        ))

    def check(
        self,
        text: str,
        pii_count: int = 0,
        secrets_count: int = 0,
        source: str = "",
        name: str = "",
    ) -> GuardrailResult:
        """Run all guardrail checks. Returns the most severe result."""
        worst = GuardrailResult(passed=True, action="pass")

        # Built-in: PII check
        if pii_count > 0 and self.on_pii != "pass":
            candidate = GuardrailResult(
                passed=self.on_pii not in ("block",),
                action=self.on_pii,
                rule_name="pii_detected",
                detail="{} PII items detected in {}/{}".format(pii_count, source, name),
            )
            worst = self._pick_worst(worst, candidate)

        # Built-in: secrets check
        if secrets_count > 0 and self.on_secrets != "pass":
            candidate = GuardrailResult(
                passed=self.on_secrets not in ("block",),
                action=self.on_secrets,
                rule_name="secrets_detected",
                detail="{} secrets detected in {}/{}".format(secrets_count, source, name),
            )
            worst = self._pick_worst(worst, candidate)

        # Custom regex rules
        for rule in self._regex_rules:
            # Skip rule if source filter doesn't match
            if rule.name in self._source_filters:
                if source and source not in self._source_filters[rule.name]:
                    continue  # skip — rule doesn't apply to this source
            if rule.pattern.search(text):
                candidate = GuardrailResult(
                    passed=rule.action not in ("block",),
                    action=rule.action,
                    rule_name=rule.name,
                    detail="Pattern matched in {}/{}".format(source, name),
                )
                worst = self._pick_worst(worst, candidate)

        # Custom callable rules
        for rule in self._check_rules:
            try:
                ok = rule.check(text)
            except Exception:
                logger.warning("Guardrail check '{}' raised".format(rule.name), exc_info=True)
                ok = True  # fail-open on check errors
            if not ok:
                candidate = GuardrailResult(
                    passed=rule.action not in ("block",),
                    action=rule.action,
                    rule_name=rule.name,
                    detail="Check failed in {}/{}".format(source, name),
                )
                worst = self._pick_worst(worst, candidate)

        return worst

    @staticmethod
    def _pick_worst(current: GuardrailResult, candidate: GuardrailResult) -> GuardrailResult:
        """Return the more severe of two results."""
        severity = {"pass": 0, "warn": 1, "redact": 2, "block": 3}
        if severity.get(candidate.action, 0) > severity.get(current.action, 0):
            return candidate
        return current
