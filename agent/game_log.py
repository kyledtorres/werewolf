"""Record every decision the agent makes to a JSON Lines file, one file per game.

Wrap any agent object with ``LoggedAgent(inner)``. Each call to
``choose_action`` / ``choose_message`` appends one line to
``logs/<session_id>_seat<N>.jsonl`` holding the full state the server sent
(``state.raw``: observation, public game record, messages) and what the agent
returned. Logging problems are printed and swallowed, so they can never stop
a game.

The ``logs/`` folder is gitignored: logs contain other players' names and
messages and should stay on this machine.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from altruagent import TERMINATE_MESSAGING, LegalAction, SendMessage, WithReasoning

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"


def _describe(decision: Any) -> Any:
    """Turn whatever the agent returned into plain JSON."""
    if decision is TERMINATE_MESSAGING:
        return {"type": "terminate"}
    if isinstance(decision, SendMessage):
        return {"type": "message", "content": decision.content, "recipients": decision.recipients}
    if isinstance(decision, WithReasoning):
        return {"type": "with_reasoning", "action": _describe(decision.action), "reasoning": decision.reasoning_summary}
    if isinstance(decision, LegalAction):
        return {"type": "action", "action_id": decision.action_id, "label": decision.label}
    return {"type": "other", "repr": repr(decision)}


class LoggedAgent:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def _write(self, kind: str, state: Any, context: Any, decision: Any, seconds: float) -> None:
        if os.environ.get("PYTEST_CURRENT_TEST"):  # don't fill logs/ while the test suite runs
            return
        try:
            LOG_DIR.mkdir(exist_ok=True)
            seat = getattr(context, "seat_position", None)
            path = LOG_DIR / f"{context.session_id}_seat{seat}.jsonl"
            record = {
                "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "kind": kind,
                "seat": seat,
                "seconds_to_decide": round(seconds, 2),
                "decision": _describe(decision),
                "state": state.raw,
            }
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, default=str) + "\n")
        except Exception as exc:  # never let logging break a game
            print(f"[game_log] could not write log: {exc}")

    def choose_action(self, state: Any, context: Any) -> Any:
        start = time.monotonic()
        decision = self._inner.choose_action(state, context)
        self._write("action", state, context, decision, time.monotonic() - start)
        return decision

    def choose_message(self, state: Any, context: Any) -> Any:
        start = time.monotonic()
        inner = getattr(self._inner, "choose_message", None)
        decision = inner(state, context) if inner else TERMINATE_MESSAGING
        self._write("message", state, context, decision, time.monotonic() - start)
        return decision

    def on_game_over(self, final_state: Any, context: Any) -> None:
        """Called once by the worker when the game ends (even if we died earlier)."""
        record_state = dict(getattr(final_state, "raw", None) or {})
        record_state["final_result"] = getattr(final_state, "final_result", None)
        record_state["returns"] = getattr(final_state, "returns", None)
        holder = type("S", (), {"raw": record_state})()
        self._write("game_over", holder, context, None, 0.0)

    def __getattr__(self, name: str) -> Any:  # pass anything else through to the wrapped agent
        return getattr(self._inner, name)
