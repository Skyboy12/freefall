"""ARTEMIS Flash-inspired compact turn memory for Freefall.

Combines three ideas from reactive Flash execution with Freefall's streaming
line dispatch:
1. Two-edge transcript compression: recent turns keep concise action details
   (depth <= `text_edge`); older turns past `visual_edge` compact to immutable
   one-line `[T+mm:ss]` entries so multi-turn prompts stay small and cache-friendly.
2. Execution incident tracking: counts consecutive failures/denials and
   surfaces the count as an explicit fact until a subsequent command succeeds.
3. Mid-run user guidance queue: lets WebUI or callers steer a running task
   without stopping and restarting it.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, field


def _mmss(t_s: float) -> str:
    total = max(0, int(t_s))
    return f"{total // 60:02d}:{total % 60:02d}"


@dataclass(frozen=True)
class TranscriptEntry:
    """An immutable record of one completed turn."""

    turn: int
    t_s: float
    commands: tuple[str, ...] = field(default_factory=tuple)
    outcome: str = "ok"
    element_count: int = 0
    visual_delta: str = ""
    failed_reason: str = ""

    def format_compact(self) -> str:
        """One-line immutable summary for entries past the visual edge."""
        stamp = f"[T+{_mmss(self.t_s)}]"
        cmds = "; ".join(self.commands[:3]) if self.commands else "no commands"
        if len(self.commands) > 3:
            cmds += f" (+{len(self.commands) - 3} more)"
        status = f"ERR({self.failed_reason})" if self.failed_reason else self.outcome
        return f"{stamp} t{self.turn}: {cmds} -> {status}"

    def format_recent(self) -> str:
        """Slightly richer summary for turns inside the active window."""
        base = self.format_compact()
        extras: list[str] = []
        if self.element_count:
            extras.append(f"els={self.element_count}")
        if self.visual_delta:
            extras.append(self.visual_delta)
        return f"{base} ({', '.join(extras)})" if extras else base


@dataclass
class ExecutionIncident:
    """Tracks consecutive failed/denied commands so the planner changes strategy."""

    count: int = 0
    last_command: str = ""
    last_reason: str = ""
    last_turn: int = 0

    @property
    def active(self) -> bool:
        return self.count > 0

    def record_failure(self, turn: int, command: str, reason: str) -> None:
        self.count += 1
        self.last_command = command[:120]
        self.last_reason = reason[:200]
        self.last_turn = turn

    def reset(self) -> None:
        self.count = 0
        self.last_command = ""
        self.last_reason = ""
        self.last_turn = 0

    def format_hint(self) -> str:
        if not self.active:
            return ""
        return (
            f"Execution incident ({self.count} consecutive failure(s)): "
            f"turn {self.last_turn} `{self.last_command}` failed ({self.last_reason}). "
            "Try a different approach instead of repeating the same command."
        )


class FlashMemory:
    """Bounded, two-edge compressed transcript + incident tracker + live guidance."""

    def __init__(
        self,
        *,
        text_edge: int = 1,
        visual_edge: int = 2,
        max_entries: int = 16,
    ) -> None:
        if text_edge < 0 or visual_edge < text_edge or max_entries < 1:
            raise ValueError("invalid FlashMemory edge bounds")
        self.text_edge = text_edge
        self.visual_edge = visual_edge
        self.max_entries = max_entries
        self._entries: deque[TranscriptEntry] = deque(maxlen=max_entries)
        self._guidance: deque[str] = deque()
        self._lock = threading.Lock()
        self.incident = ExecutionIncident()

    @property
    def entries(self) -> tuple[TranscriptEntry, ...]:
        with self._lock:
            return tuple(self._entries)

    def record_turn(
        self,
        turn: int,
        t_s: float,
        commands: list[str] | tuple[str, ...],
        *,
        outcome: str = "ok",
        element_count: int = 0,
        visual_delta: str = "",
        failed_reason: str = "",
    ) -> TranscriptEntry:
        entry = TranscriptEntry(
            turn=turn,
            t_s=t_s,
            commands=tuple(c[:100] for c in commands),
            outcome=outcome,
            element_count=element_count,
            visual_delta=visual_delta[:120],
            failed_reason=failed_reason[:160],
        )
        with self._lock:
            self._entries.append(entry)
        return entry

    def record_failure(self, turn: int, command: str, reason: str) -> None:
        with self._lock:
            self.incident.record_failure(turn, command, reason)

    def record_success(self) -> None:
        with self._lock:
            self.incident.reset()

    def inject_guidance(self, text: str) -> bool:
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        with self._lock:
            self._guidance.append(cleaned[:500])
        return True

    def drain_guidance(self) -> list[str]:
        with self._lock:
            if not self._guidance:
                return []
            out = list(self._guidance)
            self._guidance.clear()
            return out

    def compressed_history(self) -> list[str]:
        """Render committed turns using two-edge compression.

        Newest `visual_edge` turns keep recent detail; older entries are frozen
        as one-line `[T+mm:ss]` summaries.
        """
        with self._lock:
            items = list(self._entries)
        total = len(items)
        lines: list[str] = []
        for idx, entry in enumerate(items):
            depth = total - idx  # 1 = newest
            if depth <= self.visual_edge:
                lines.append(entry.format_recent())
            else:
                lines.append(entry.format_compact())
        return lines

    def prompt_hints(self, *, include_history: bool = True) -> list[str]:
        """Ephemeral per-turn hints for Brain._turn()."""
        hints: list[str] = []
        guidance = self.drain_guidance()
        if guidance:
            hints.append("Live user guidance: " + " | ".join(guidance))
        with self._lock:
            incident_hint = self.incident.format_hint()
        if incident_hint:
            hints.append(incident_hint)
        if include_history:
            history = self.compressed_history()
            if history:
                hints.append("Turn history: " + " ; ".join(history))
        return hints
