"""Game memory and bookkeeping for one Werewolf game.

Code does the parts that must be exact (who is alive, revealed roles, vote
records, the parity math, everything said in discussion) so the LLM can
spend its effort on judgment. ``GameTracker.update(state)`` is called on
every decision; it is safe to call repeatedly with the same state.

Everything here uses seat numbers (0..N-1). The server's ``game_state``
block uses display names, so names are translated through ``players``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_SEAT_RE = re.compile(r"Player(\d+)")


def default_wolf_count(table_size: int) -> int:
    """Platform default roles: 2 wolves up to 11 players, 3 for 12-15, 4 at 16."""
    if table_size >= 16:
        return 4
    if table_size >= 12:
        return 3
    return 2


@dataclass
class Death:
    seat: int
    role: str
    cause: str  # night_kill | vote | resigned
    day: int


@dataclass
class DayVote:
    day: int
    votes: dict[int, int | None]  # voter seat -> target seat, None = abstain
    eliminated: int | None


@dataclass
class ChatLine:
    index: int
    day: int | None
    sender: int
    recipients: list[int]
    content: str


@dataclass
class Suspicion:
    wolf_probability: float
    note: str


@dataclass
class GameTracker:
    me: int | None = None
    table_size: int = 0
    role: str | None = None  # wolf | seer | villager
    allies: list[int] = field(default_factory=list)  # fellow wolves (wolf only)
    seer_results: dict[int, str] = field(default_factory=dict)  # seat -> wolf/villager
    day: int | None = None
    sub_phase: str | None = None
    alive: list[int] = field(default_factory=list)
    deaths: list[Death] = field(default_factory=list)
    vote_history: list[DayVote] = field(default_factory=list)
    chat: dict[int, ChatLine] = field(default_factory=dict)  # by message index
    observation: str = ""

    # Our own memory, written by the agent / LLM.
    notes: str = ""
    suspicions: dict[int, Suspicion] = field(default_factory=dict)
    planned_target: int | None = None  # latest seat we said we'd kill (wolf) / check (seer)
    my_chats_per_day: dict[int, int] = field(default_factory=dict)
    my_private_to: dict[int, set[int]] = field(default_factory=dict)  # day -> allies we messaged privately
    my_votes: dict[int, int | None] = field(default_factory=dict)

    # ------------------------------------------------------------------ update

    def update(self, state: Any) -> None:
        raw = state.raw or {}
        players = raw.get("players") or []
        seat_of = {p.get("name"): int(p.get("position")) for p in players if p.get("name") is not None}
        if players:
            self.table_size = len(players)
        if raw.get("your_position") is not None:
            self.me = int(raw["your_position"])

        self.observation = state.observation or raw.get("observation") or ""
        self._parse_private_info(self.observation)

        gs = raw.get("game_state") or {}
        self.day = gs.get("day", self.day)
        self.sub_phase = gs.get("phase")
        if "alive" in gs:
            self.alive = sorted(seat_of[n] for n in gs["alive"] if n in seat_of)
        if "dead" in gs:
            self.deaths = [
                Death(seat_of[d["player"]], d.get("role", "?"), d.get("cause", "?"), d.get("day", 0))
                for d in gs["dead"]
                if d.get("player") in seat_of
            ]
        if "vote_history" in gs:
            history = []
            for entry in gs["vote_history"]:
                votes: dict[int, int | None] = {}
                for voter, target in (entry.get("votes") or {}).items():
                    if voter in seat_of:
                        votes[seat_of[voter]] = None if target == "abstain" else seat_of.get(target)
                elim = entry.get("eliminated")
                history.append(DayVote(entry.get("day", 0), votes, seat_of.get(elim) if elim else None))
            self.vote_history = history

        for m in getattr(state, "new_messages", None) or []:
            if m.type != "chat" or m.index in self.chat:
                continue
            self.chat[m.index] = ChatLine(m.index, self.day, m.sender, list(m.recipients or []), m.content)

    def _parse_private_info(self, obs: str) -> None:
        role = re.search(r"Your role:\s*(\w+)", obs)
        if role:
            self.role = role.group(1).lower()
        wolves = re.search(r"Your fellow wolves:\s*([^\n]*)", obs)
        if wolves:
            self.allies = sorted(int(s) for s in _SEAT_RE.findall(wolves.group(1)))
        checks = re.search(r"Your investigations:\s*([^\n]*)", obs)
        if checks:
            for seat, result in re.findall(r"Player(\d+) is (wolf|villager)", checks.group(1)):
                self.seer_results[int(seat)] = result

    # ----------------------------------------------------------- derived facts

    def role_of_dead(self, seat: int) -> str | None:
        for d in self.deaths:
            if d.seat == seat:
                return d.role
        return None

    @property
    def starting_wolves(self) -> int:
        if self.role == "wolf":
            return 1 + len(self.allies)
        return default_wolf_count(self.table_size)

    @property
    def wolves_left(self) -> int:
        return max(0, self.starting_wolves - sum(1 for d in self.deaths if d.role == "wolf"))

    @property
    def others_left(self) -> int:
        return max(0, len(self.alive) - self.wolves_left)

    @property
    def no_elimination_streak(self) -> int:
        """Consecutive completed days with no elimination (3 = wolves win).
        A day on which someone resigned resets the count."""
        resign_days = {d.day for d in self.deaths if d.cause == "resigned"}
        streak = 0
        for v in reversed(self.vote_history):
            if v.eliminated is not None or v.day in resign_days:
                break
            streak += 1
        return streak

    @property
    def living_allies(self) -> list[int]:
        return [s for s in self.allies if s in self.alive]

    def allies_not_messaged(self, day: int | None) -> list[int]:
        """Living allies we haven't sent a private message to today."""
        done = self.my_private_to.get(day, set())
        return [s for s in self.living_allies if s not in done]

    @property
    def known_living_wolves(self) -> list[int]:
        """Seer only: checked wolves still alive."""
        return [s for s, r in self.seer_results.items() if r == "wolf" and s in self.alive]

    def danger_summary(self) -> str:
        """Plain-language parity math for the next day vote."""
        w, v = self.wolves_left, self.others_left
        lines = [f"Living: {w} wolf/wolves vs {v} others (wolves win when wolves >= others)."]
        if w == 0:
            return lines[0]
        when = "today's vote"
        if (self.sub_phase or "").startswith("night") and (self.day or 0) > 1:
            v -= 1  # tonight's kill lands at dawn
            lines.append(f"After tonight's kill: {w} vs {v}.")
            when = "tomorrow's vote"
        if v <= w:
            lines.append("Wolves reach parity at dawn: the game is decided.")
        elif v - 1 <= w:
            lines.append(f"CRITICAL: if {when} removes a non-wolf, wolves win immediately.")
        elif v - 2 <= w:
            lines.append(f"CRITICAL: if {when} removes a non-wolf, wolves win at the following dawn.")
        else:
            lines.append("A wrong elimination is survivable, but each one costs the village two players (vote + night kill).")
        streak = self.no_elimination_streak
        if streak:
            lines.append(f"Days in a row with no elimination: {streak} (3 = automatic wolf win).")
        return " ".join(lines)

    def messages_for_day(self, day: int | None) -> list[ChatLine]:
        return [c for c in sorted(self.chat.values(), key=lambda c: c.index) if c.day == day]

    def last_private_from_ally(self) -> ChatLine | None:
        """The ally's most recent private message to us (from the latest discussion)."""
        msgs = [
            c for c in sorted(self.chat.values(), key=lambda c: c.index)
            if c.sender in self.allies and self.me in c.recipients
        ]
        return msgs[-1] if msgs else None

    def ally_suggested_target(self) -> int | None:
        """A living non-wolf seat named in the ally's latest private message, if exactly one."""
        msg = self.last_private_from_ally()
        if not msg:
            return None
        seats = {int(s) for s in _SEAT_RE.findall(msg.content)}
        seats = {s for s in seats if s in self.alive and s not in self.allies and s != self.me}
        return seats.pop() if len(seats) == 1 else None
