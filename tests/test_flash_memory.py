"""Tests for ARTEMIS Flash-inspired FlashMemory."""

from __future__ import annotations

import pytest

from freefall.brain.flash_memory import FlashMemory


def test_two_edge_transcript_compression_and_timestamps():
    mem = FlashMemory(text_edge=1, visual_edge=2, max_entries=8)
    mem.record_turn(1, 5.2, ["press win"], element_count=12, visual_delta="start opened")
    mem.record_turn(2, 12.8, ['type "Notepad"'], element_count=8, visual_delta="search filled")
    mem.record_turn(3, 65.0, ["press return"], element_count=4, visual_delta="notepad open")

    lines = mem.compressed_history()
    assert len(lines) == 3
    # Oldest turn (depth 3 > visual_edge 2) is frozen to compact one-line format without extras.
    assert lines[0] == "[T+00:05] t1: press win -> ok"
    assert "els=" not in lines[0]
    assert "start opened" not in lines[0]
    # Recent turns (depth <= 2) retain element count and visual delta.
    assert "[T+00:12] t2:" in lines[1] and "els=8" in lines[1] and "search filled" in lines[1]
    assert "[T+01:05] t3:" in lines[2] and "els=4" in lines[2] and "notepad open" in lines[2]


def test_execution_incident_counts_and_resets():
    mem = FlashMemory()
    assert not mem.incident.active
    assert mem.prompt_hints(include_history=False) == []

    mem.record_failure(1, "click 10 20", "stale_target")
    mem.record_failure(2, "click 10 20", "stale_target")
    assert mem.incident.active and mem.incident.count == 2
    hints = mem.prompt_hints(include_history=False)
    assert len(hints) == 1
    assert "2 consecutive failure(s)" in hints[0]
    assert "stale_target" in hints[0]

    mem.record_success()
    assert not mem.incident.active
    assert mem.prompt_hints(include_history=False) == []


def test_mid_run_guidance_is_drained_once():
    mem = FlashMemory()
    assert mem.inject_guidance("   ") is False
    assert mem.inject_guidance("Use the top search bar instead") is True
    assert mem.inject_guidance("Ignore popup") is True

    first = mem.prompt_hints(include_history=False)
    assert any("Live user guidance: Use the top search bar instead | Ignore popup" in h for h in first)
    assert mem.prompt_hints(include_history=False) == []


def test_invalid_edge_bounds_rejected():
    with pytest.raises(ValueError):
        FlashMemory(text_edge=3, visual_edge=1)
