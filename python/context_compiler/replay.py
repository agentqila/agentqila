"""Agent replay — rewind, replay, and debug agent executions.

Records every step of an agent run and allows:
- Replaying from any step
- Comparing different runs
- Inspecting context at any point in time
- Diffing what changed between steps
"""
from __future__ import annotations
import copy
import hashlib
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ReplayStep:
    step_number: int
    timestamp: float
    source_type: str
    source_name: str
    input_text: str
    output_text: str
    input_tokens: int
    output_tokens: int
    compression_method: str
    quality_score: float
    cumulative_context_tokens: int
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ReplaySnapshot:
    """Full context state at a point in time."""
    step_number: int
    timestamp: float
    messages: List[dict]
    total_tokens: int
    total_saved: int
    pii_detected: int
    quality_avg: float


class AgentReplayRecorder:
    """Records agent execution for replay and debugging.

    Usage:
        recorder = AgentReplayRecorder()

        # Record each step during execution
        recorder.record_step(source="tool", name="read_file", input=text, output=compressed, ...)

        # After execution, replay from any point
        snapshot = recorder.get_snapshot(step=5)
        diff = recorder.diff_steps(3, 7)
        timeline = recorder.get_timeline()
    """

    def __init__(self, span_id: str = "", agent_id: str = ""):
        self.span_id = span_id
        self.agent_id = agent_id
        self._steps: List[ReplayStep] = []
        self._snapshots: List[ReplaySnapshot] = []
        self._messages_history: List[List[dict]] = []
        self._cumulative_tokens = 0
        self._cumulative_saved = 0
        self._total_pii = 0

    def record_step(self, source_type: str, source_name: str,
                    input_text: str, output_text: str,
                    input_tokens: int, output_tokens: int,
                    compression_method: str = "", quality_score: float = 1.0,
                    messages: List[dict] = None, metadata: dict = None) -> ReplayStep:
        self._cumulative_tokens += output_tokens
        self._cumulative_saved += (input_tokens - output_tokens)

        step = ReplayStep(
            step_number=len(self._steps) + 1,
            timestamp=time.time(),
            source_type=source_type,
            source_name=source_name,
            input_text=input_text,
            output_text=output_text,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            compression_method=compression_method,
            quality_score=quality_score,
            cumulative_context_tokens=self._cumulative_tokens,
            metadata=metadata or {},
        )
        self._steps.append(step)

        if messages:
            self._messages_history.append(copy.deepcopy(messages))
            qualities = [s.quality_score for s in self._steps]
            self._snapshots.append(ReplaySnapshot(
                step_number=step.step_number,
                timestamp=step.timestamp,
                messages=copy.deepcopy(messages),
                total_tokens=self._cumulative_tokens,
                total_saved=self._cumulative_saved,
                pii_detected=self._total_pii,
                quality_avg=sum(qualities) / len(qualities),
            ))

        return step

    def get_step(self, step_number: int) -> Optional[ReplayStep]:
        if 1 <= step_number <= len(self._steps):
            return self._steps[step_number - 1]
        return None

    def get_snapshot(self, step_number: int) -> Optional[ReplaySnapshot]:
        for s in self._snapshots:
            if s.step_number == step_number:
                return s
        return None

    def diff_steps(self, step_a: int, step_b: int) -> dict:
        a = self.get_step(step_a)
        b = self.get_step(step_b)
        if not a or not b:
            return {"error": "Step not found"}
        return {
            "step_a": step_a,
            "step_b": step_b,
            "tokens_delta": b.cumulative_context_tokens - a.cumulative_context_tokens,
            "quality_delta": b.quality_score - a.quality_score,
            "steps_between": step_b - step_a,
            "sources_between": [s.source_name for s in self._steps[step_a:step_b]],
        }

    def get_timeline(self) -> List[dict]:
        return [
            {"step": s.step_number, "time": s.timestamp, "source": f"{s.source_type}/{s.source_name}",
             "in": s.input_tokens, "out": s.output_tokens,
             "saved": s.input_tokens - s.output_tokens,
             "cumulative": s.cumulative_context_tokens,
             "quality": s.quality_score, "method": s.compression_method}
            for s in self._steps
        ]

    def replay_from(self, step_number: int) -> Optional[ReplaySnapshot]:
        """Get the context state at a specific step for replay."""
        return self.get_snapshot(step_number)

    def find_quality_drops(self, threshold: float = 0.9) -> List[dict]:
        """Find steps where quality dropped below threshold."""
        drops = []
        for s in self._steps:
            if s.quality_score < threshold:
                drops.append({
                    "step": s.step_number,
                    "source": f"{s.source_type}/{s.source_name}",
                    "quality": s.quality_score,
                    "method": s.compression_method,
                })
        return drops

    def summary(self) -> dict:
        return {
            "total_steps": len(self._steps),
            "total_snapshots": len(self._snapshots),
            "cumulative_tokens": self._cumulative_tokens,
            "cumulative_saved": self._cumulative_saved,
            "savings_pct": round(self._cumulative_saved / max(self._cumulative_tokens + self._cumulative_saved, 1) * 100, 1),
            "quality_drops": len(self.find_quality_drops()),
        }
