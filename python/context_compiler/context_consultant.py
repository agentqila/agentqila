"""Context Consultant — actionable advice on how to compress for best LLM output.

Analyzes your content and tells you exactly:
- Which compression strategy to use for each content type
- What level (O0/O1/O2) to apply
- Which features to enable
- Expected savings and quality impact
- How to reorder for best attention
"""
from __future__ import annotations
import re
import math
from dataclasses import dataclass, field


@dataclass
class ContentProfile:
    """Profile of a content piece."""
    content_type: str         # "html", "json", "code", "natural_language", "logs", "conversation", "legal", "email"
    tokens: int
    density: float            # 0-1
    compressibility: float    # 0-1, predicted compression potential
    has_pii: bool
    has_boilerplate: bool
    has_repetition: bool
    language_formality: str   # "formal", "informal", "technical"


@dataclass
class CompressionAdvice:
    """Specific compression recommendation for a content piece."""
    strategy: str             # "html_strip", "dictionary", "hybrid", "passthrough", "summarize"
    level: str                # "O0", "O1", "O2"
    features: list[str]       # which AQ features to enable
    expected_savings: float   # 0-1
    quality_risk: str         # "none", "low", "medium", "high"
    explanation: str          # human-readable why
    placement: str            # "start", "middle", "end" — where to put in context


@dataclass
class ConsultationReport:
    """Full consultation report with all recommendations."""
    overall_strategy: str
    estimated_total_savings: float
    estimated_quality: float
    pieces: list[dict]        # per-piece advice
    feature_config: dict      # recommended ContextInterceptor config
    context_layout: list[str] # optimal ordering of content types
    warnings: list[str]
    tips: list[str]


class ContextConsultant:
    """Analyzes content and recommends optimal compression strategy."""

    # Content type detection patterns
    HTML_PATTERN = re.compile(r'<(?:html|head|body|div|nav|footer|script|style|link|meta)\b', re.IGNORECASE)
    JSON_PATTERN = re.compile(r'^\s*[\{\[]', re.MULTILINE)
    LOG_PATTERN = re.compile(r'\d{4}[-/]\d{2}[-/]\d{2}.*(?:INFO|WARN|ERROR|DEBUG)', re.MULTILINE)
    CODE_PATTERN = re.compile(r'(?:def |class |function |import |from |const |let |var |pub fn )', re.MULTILINE)
    CONV_PATTERN = re.compile(r'(?:^|\n)(?:User|Assistant|Human|AI|Bot)\s*:', re.IGNORECASE | re.MULTILINE)
    EMAIL_PATTERN = re.compile(r'(?:dear |regards|sincerely|subject:|from:|to:)', re.IGNORECASE)
    LEGAL_PATTERN = re.compile(r'(?:notwithstanding|herein|thereof|pursuant|liability|indemnif)', re.IGNORECASE)

    def detect_content_type(self, text: str) -> str:
        """Detect the content type of text."""
        if self.HTML_PATTERN.search(text[:500]):
            return "html"
        if self.JSON_PATTERN.search(text[:100]):
            return "json"
        if self.LOG_PATTERN.search(text[:500]):
            return "logs"
        if self.CODE_PATTERN.search(text[:500]):
            return "code"
        if self.CONV_PATTERN.search(text[:500]):
            return "conversation"
        if self.LEGAL_PATTERN.search(text[:500]):
            return "legal"
        if self.EMAIL_PATTERN.search(text[:500]):
            return "email"
        return "natural_language"

    def profile_content(self, text: str) -> ContentProfile:
        """Analyze content and build a profile."""
        content_type = self.detect_content_type(text)
        words = text.split()
        tokens = math.ceil(len(words) * 1.33)

        # Density: ratio of info-bearing words
        info_words = sum(1 for w in words if len(w) > 4 or re.match(r'\d', w))
        density = info_words / max(len(words), 1)

        # Compressibility estimate
        compressibility = self._estimate_compressibility(text, content_type)

        # PII check (simple)
        has_pii = bool(re.search(r'\b\d{3}-\d{2}-\d{4}\b|\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b', text))

        # Boilerplate check
        has_boilerplate = bool(re.search(
            r'(?:i hope this email|best regards|looking forward|please do not hesitate|notwithstanding)',
            text.lower()
        ))

        # Repetition check
        lines = text.split('\n')
        unique_lines = len(set(l.strip() for l in lines if l.strip()))
        has_repetition = len(lines) > 5 and unique_lines < len(lines) * 0.7

        # Formality
        if content_type in ("legal", "email"):
            formality = "formal"
        elif content_type in ("conversation", "logs"):
            formality = "informal"
        else:
            formality = "technical"

        return ContentProfile(
            content_type=content_type,
            tokens=tokens,
            density=round(density, 3),
            compressibility=compressibility,
            has_pii=has_pii,
            has_boilerplate=has_boilerplate,
            has_repetition=has_repetition,
            language_formality=formality,
        )

    def _estimate_compressibility(self, text: str, content_type: str) -> float:
        """Estimate how compressible this content is."""
        estimates = {
            "html": 0.85,           # 85% compressible (nav, footer, CSS stripped)
            "json": 0.55,           # 55% (schema dedup, key stripping)
            "logs": 0.60,           # 60% (repetitive patterns)
            "code": 0.10,           # 10% (already dense)
            "conversation": 0.25,   # 25% (dictionary compression)
            "legal": 0.40,          # 40% (heavy boilerplate phrases)
            "email": 0.35,          # 35% (filler phrases)
            "natural_language": 0.20,  # 20% (dictionary only)
        }
        base = estimates.get(content_type, 0.15)

        # Adjust for specific signals
        if re.search(r'<nav|<footer|<header|<style', text, re.IGNORECASE):
            base = max(base, 0.80)
        if len(text) > 10000:
            base = min(1.0, base + 0.1)  # longer content → more compressible

        return round(base, 2)

    def advise(self, text: str, query: str = "") -> CompressionAdvice:
        """Get compression advice for a single piece of content."""
        profile = self.profile_content(text)
        return self._advise_from_profile(profile, query)

    def _advise_from_profile(self, profile: ContentProfile, query: str = "") -> CompressionAdvice:
        """Generate advice from a content profile."""
        ct = profile.content_type

        # Strategy selection
        if ct == "html":
            return CompressionAdvice(
                strategy="html_strip",
                level="O2",
                features=["compression_dict"],
                expected_savings=0.85,
                quality_risk="none",
                explanation="HTML content has 70-90% boilerplate (nav, footer, CSS, JS). AQ's Rust HTML parser strips it all, keeping only semantic content. Zero quality loss.",
                placement="end",
            )
        elif ct == "json":
            return CompressionAdvice(
                strategy="hybrid",
                level="O2",
                features=["compression_dict"],
                expected_savings=0.55,
                quality_risk="none",
                explanation="JSON has repeated schema keys and structure overhead. compile_hybrid uses v2:fold to compact arrays and strip redundant keys. Lossless.",
                placement="start",
            )
        elif ct == "logs":
            return CompressionAdvice(
                strategy="hybrid",
                level="O2",
                features=["compression_dict", "dedup"],
                expected_savings=0.60,
                quality_risk="low",
                explanation="Logs have repetitive patterns (timestamps, levels, paths). Group identical patterns with occurrence counts. Errors/warnings preserved.",
                placement="middle",
            )
        elif ct == "code":
            return CompressionAdvice(
                strategy="passthrough",
                level="O0",
                features=[],
                expected_savings=0.05,
                quality_risk="none",
                explanation="Source code is already information-dense. Compression risks breaking structure. Pass through unchanged. Use adaptive mode to auto-skip when there's window headroom.",
                placement="start",
            )
        elif ct == "conversation":
            return CompressionAdvice(
                strategy="dictionary",
                level="O1",
                features=["compression_dict", "progressive"],
                expected_savings=0.25,
                quality_risk="low",
                explanation="Conversation has filler phrases ('I hope this helps', 'let me know') that compress well with the dictionary. Older turns can use progressive summarization for more savings.",
                placement="middle",
            )
        elif ct == "legal":
            return CompressionAdvice(
                strategy="dictionary",
                level="O1",
                features=["compression_dict", "compliance_mode"],
                expected_savings=0.40,
                quality_risk="none",
                explanation="Legal text has massive boilerplate ('notwithstanding anything to the contrary', 'including but not limited to'). Dictionary compression is lossless and reversible. Enable compliance_mode for audit trail.",
                placement="start",
            )
        elif ct == "email":
            return CompressionAdvice(
                strategy="dictionary",
                level="O1",
                features=["compression_dict"],
                expected_savings=0.35,
                quality_risk="none",
                explanation="Emails have greeting/closing filler ('I hope this email finds you well', 'Best regards'). Dictionary strips them losslessly. The LLM doesn't need them.",
                placement="middle",
            )
        else:
            return CompressionAdvice(
                strategy="dictionary",
                level="O1",
                features=["compression_dict"],
                expected_savings=0.20,
                quality_risk="none",
                explanation="Natural language text compresses 18-42% with the dictionary (2046 entries). All replacements are lossless and the LLM understands compact notation.",
                placement="end",
            )

    def consult(self, contents: list[tuple[str, str]], query: str = "") -> ConsultationReport:
        """Full consultation on a set of content pieces.

        Args:
            contents: list of (text, source_label) tuples
            query: the user's query for relevance scoring
        """
        pieces = []
        total_tokens = 0
        total_saved = 0
        all_features = set()
        warnings = []
        tips = []

        for text, label in contents:
            profile = self.profile_content(text)
            advice = self._advise_from_profile(profile, query)

            saved_tokens = int(profile.tokens * advice.expected_savings)
            total_tokens += profile.tokens
            total_saved += saved_tokens
            all_features.update(advice.features)

            pieces.append({
                "label": label,
                "content_type": profile.content_type,
                "tokens": profile.tokens,
                "density": profile.density,
                "compressibility": profile.compressibility,
                "strategy": advice.strategy,
                "level": advice.level,
                "expected_savings": f"{advice.expected_savings*100:.0f}%",
                "expected_tokens_saved": saved_tokens,
                "quality_risk": advice.quality_risk,
                "placement": advice.placement,
                "explanation": advice.explanation,
                "has_pii": profile.has_pii,
                "has_boilerplate": profile.has_boilerplate,
            })

            if profile.has_pii:
                warnings.append(f"PII detected in '{label}' — enable redact_pii=True")
            if profile.has_boilerplate:
                tips.append(f"'{label}' has boilerplate phrases — dictionary compression will help")

        # Overall strategy
        savings_pct = total_saved / max(total_tokens, 1)
        if savings_pct > 0.5:
            overall = "Aggressive compression — high HTML/JSON content"
        elif savings_pct > 0.2:
            overall = "Moderate compression — mixed content with dictionary"
        else:
            overall = "Light compression — dense content, focus on safety + observability"

        # Recommended config
        feature_config = {
            "level": "O2",
            "context_window": "max",
            "compression_dict": "english" if "compression_dict" in all_features else False,
            "dedup": "dedup" in all_features,
            "progressive": "progressive" in all_features,
            "compliance_mode": "compliance_mode" in all_features,
            "safety": True,
            "redact_pii": any(p["has_pii"] for p in pieces),
            "ab_mode": True,
        }

        # Optimal layout (sandwich: high relevance at start + end)
        sorted_pieces = sorted(pieces, key=lambda p: p["compressibility"])
        layout = []
        layout.append("system_prompt (ALWAYS FIRST)")
        for p in sorted_pieces:
            if p["placement"] == "start":
                layout.insert(1, f"{p['label']} ({p['content_type']}) — {p['placement']}")
        for p in sorted_pieces:
            if p["placement"] == "middle":
                layout.append(f"{p['label']} ({p['content_type']}) — MIDDLE (low attention ok)")
        for p in reversed(sorted_pieces):
            if p["placement"] == "end":
                layout.append(f"{p['label']} ({p['content_type']}) — {p['placement']}")
        layout.append("user_query (ALWAYS LAST)")

        # Tips
        if total_tokens > 50000:
            tips.append("Large context — enable adaptive compression (context_window='max')")
        if len(contents) > 5:
            tips.append("Multiple sources — enable dedup to catch overlapping content")
        tips.append("Enable ab_mode=True to compare compressed vs raw in the dashboard")
        tips.append("Use context_analytics to monitor CES score over time")

        return ConsultationReport(
            overall_strategy=overall,
            estimated_total_savings=round(savings_pct, 3),
            estimated_quality=0.98 if savings_pct < 0.5 else 0.95,
            pieces=pieces,
            feature_config=feature_config,
            context_layout=layout,
            warnings=warnings,
            tips=tips,
        )

    def print_report(self, report: ConsultationReport) -> str:
        """Format consultation report as readable text."""
        lines = []
        lines.append("=" * 70)
        lines.append("AGENTQILA — COMPRESSION CONSULTATION REPORT")
        lines.append("=" * 70)
        lines.append("")
        lines.append(f"Strategy: {report.overall_strategy}")
        lines.append(f"Estimated savings: {report.estimated_total_savings*100:.0f}%")
        lines.append(f"Estimated quality: {report.estimated_quality*100:.0f}%")
        lines.append("")

        lines.append("--- Per-Content Recommendations ---")
        for p in report.pieces:
            lines.append("")
            lines.append(f"  [{p['label']}] ({p['content_type']}, {p['tokens']} tokens)")
            lines.append(f"    Strategy: {p['strategy']} @ {p['level']}")
            lines.append(f"    Expected: {p['expected_savings']} savings ({p['expected_tokens_saved']} tokens)")
            lines.append(f"    Quality risk: {p['quality_risk']}")
            lines.append(f"    Placement: {p['placement']} (attention zone)")
            lines.append(f"    Why: {p['explanation']}")

        lines.append("")
        lines.append("--- Recommended Configuration ---")
        lines.append("```python")
        lines.append("cc = ContextInterceptor(")
        for k, v in report.feature_config.items():
            lines.append(f"    {k}={repr(v)},")
        lines.append(")")
        lines.append("```")

        lines.append("")
        lines.append("--- Optimal Context Layout ---")
        for i, item in enumerate(report.context_layout):
            lines.append(f"  {i+1}. {item}")

        if report.warnings:
            lines.append("")
            lines.append("--- Warnings ---")
            for w in report.warnings:
                lines.append(f"  [!] {w}")

        if report.tips:
            lines.append("")
            lines.append("--- Tips ---")
            for t in report.tips:
                lines.append(f"  * {t}")

        lines.append("")
        lines.append("=" * 70)
        return "\n".join(lines)
