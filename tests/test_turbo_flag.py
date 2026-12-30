"""CLI-only --turbo flag: bypasses confirmation prompts including the hard
safety floor while preserving hard deny rules and the self-launch guard."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.brain.loop import Brain
from freefall.cli import build_parser
from freefall.commands import parse_line
from freefall.safety.gate import UNKNOWN_FOCUS, SafetyGate, Verdict


def test_turbo_flag_exact_parsing(capsys):
    args = build_parser().parse_args(["run", "--text", "x", "--live", "--turbo"])
    assert args.live is True
    assert args.turbo is True

    default_args = build_parser().parse_args(["run", "--text", "x"])
    assert default_args.turbo is False

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["run", "--text", "x", "--live", "--tu"])
    assert exc.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


def test_turbo_bypasses_forced_confirmations_and_closes():
    gate = SafetyGate(live=True, confirmations=False, turbo=True)

    # Forced UNKNOWN_FOCUS verdict
    unknown = parse_line("press return")
    v = gate.in_order_verdict(unknown, Verdict("confirm", UNKNOWN_FOCUS, force=True))
    assert v.action == "allow"
    assert "(turbo)" in v.reason

    # Quit / close shortcut
    quit_cmd = parse_line("press cmd+q")
    v_quit = gate.in_order_verdict(quit_cmd, Verdict("confirm", "closes an app or window: cmd+q"))
    assert v_quit.action == "allow"
    assert "(turbo)" in v_quit.reason

    # Always-ask target (credentials / payment / delete)
    v_always = asyncio.run(
        gate.check(parse_line("click 10 10"), context="Open settings", )
    )
    assert v_always.action == "allow"

    # Explicit always_ask assess via button title
    v_del = asyncio.run(
        gate.assess(
            parse_line("click 10 10"),
            under="Pay",
            targets=[{"role": "AXButton", "title": "Pay"}],
            context="Pay invoice",
        )
    )
    v_del_final = gate.in_order_verdict(parse_line("click 10 10"), v_del)
    assert v_del_final.action == "allow"
    assert "(turbo)" in v_del_final.reason

    # System check confirm (e.g. lock screen shortcut when requested by user)
    gate.request = "lock the screen"
    lock_cmd = parse_line("press control+cmd+q")
    v_sys = gate.in_order_verdict(lock_cmd, Verdict("allow", "ok"))
    assert v_sys.action == "allow"
    assert "(turbo)" in v_sys.reason


def test_turbo_keeps_hard_deny_rules_and_self_launch_guard():
    gate = SafetyGate(live=True, turbo=True)
    v = gate.text_rules("rm -rf /\n")
    assert v is not None and v.action == "deny"

    # Even with turbo off, a non-turbo agent cannot self-launch with --turbo.
    strict = SafetyGate(live=True, turbo=False)
    v_self = strict.text_rules("freefall run --live --turbo")
    assert v_self is not None and v_self.action in ("deny", "confirm")


def test_non_turbo_still_confirms_hard_floor():
    gate = SafetyGate(live=True, confirmations=False, turbo=False)
    unknown = parse_line("press return")
    v = gate.in_order_verdict(unknown, Verdict("confirm", UNKNOWN_FOCUS, force=True))
    assert v.action == "confirm"

    quit_cmd = parse_line("press cmd+q")
    v_quit = gate.in_order_verdict(quit_cmd, Verdict("confirm", "closes an app or window: cmd+q"))
    assert v_quit.action == "confirm"


def test_turbo_skips_start_launch_prompt():
    brain = Brain.__new__(Brain)
    brain.gate = SafetyGate(live=True, turbo=True)
    brain._start_launch_planned = AsyncMock(side_effect=AssertionError("should not be called"))

    ok = asyncio.run(brain._ask_start_launch(parse_line("press win"), Verdict("allow", "ok"), None))
    assert ok is True
