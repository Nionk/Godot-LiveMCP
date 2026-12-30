from __future__ import annotations

from godot_livemcp.pause_gate import PauseGate


def test_pause_blocks_mutating_allows_readonly_and_independent_peek() -> None:
    gate = PauseGate()
    assert gate.paused is False
    assert gate.peek_active is False
    assert gate.check_mutating_allowed("godot_input") is None

    # Human can enter Camera Peek without pausing the agent.
    gate.set_peek(True)
    assert gate.peek_active is True
    assert gate.paused is False
    assert gate.check_mutating_allowed("godot_input") is None

    # Soft Pause blocks mutating control tools and keeps Peek state untouched.
    gate.pause()
    assert gate.paused is True
    assert gate.peek_active is True
    blocked = gate.check_mutating_allowed("godot_run_sequence")
    assert blocked is not None
    assert blocked["status"] == "paused_by_user"
    assert blocked["paused"] is True
    assert "godot_run_sequence" in blocked["message"]

    # Exiting Peek while paused keeps Soft Pause active.
    gate.set_peek(False)
    assert gate.peek_active is False
    assert gate.paused is True
    assert gate.check_mutating_allowed("godot_time_control") is not None

    # Resuming restores mutating tools without flipping Peek back on.
    gate.resume()
    assert gate.paused is False
    assert gate.peek_active is False
    assert gate.check_mutating_allowed("godot_call_method") is None
