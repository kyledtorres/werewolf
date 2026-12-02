"""Our Werewolf agent: code keeps the facts and enforces hard rules, the LLM decides.

Division of labour
- tracker.py: exact memory (roles, deaths, votes, every message, parity math).
- brief.py: turns that memory into the text the LLM reads.
- prompts/*.md: strategy, one file per role (edit these to change play).
- this file: asks the LLM for each decision through a strict JSON schema,
  validates the answer, applies a few hard rules, and falls back to a sane
  move if the model is slow or broken, so a game is never stalled.

Hard rules applied in code (they are never worse than the alternative):
- Villagers and the seer never abstain (abstaining only helps the wolves).
- The seer votes for a checked wolf when one is alive.
- The seer does not re-check someone already checked.
"""

from __future__ import annotations

import random
import re
import time
from pathlib import Path
from typing import Any

from altruagent import TERMINATE_MESSAGING, DecisionContext, GameState, LegalAction, SendMessage

from agent.werewolf.brief import build_log, build_state
from agent.werewolf.tracker import GameTracker, Suspicion

PROMPT_DIR = Path(__file__).with_name("prompts")

REQUEST_TIMEOUT_SECONDS = 25.0  # per model call; turn limit is 120 s by default (30 s minimum)
MAX_ATTEMPTS = 2
MAX_CHATS_PER_DAY = 4  # server allows 5
MAX_MODEL_CALLS_PER_WINDOW = 6
MIN_SECONDS_LEFT_TO_TALK = 8
WORD_LIMIT = 45  # server rejects over 50


def _load_prompt(role: str | None) -> str:
    common = (PROMPT_DIR / "common.md").read_text(encoding="utf-8")
    role_file = PROMPT_DIR / f"{role or 'villager'}.md"
    if not role_file.exists():
        role_file = PROMPT_DIR / "villager.md"
    return common + "\n\n" + role_file.read_text(encoding="utf-8")


def _suspicion_schema() -> dict:
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "seat": {"type": "integer"},
                "wolf_probability": {"type": "number"},
                "note": {"type": "string"},
            },
            "required": ["seat", "wolf_probability", "note"],
            "additionalProperties": False,
        },
    }



# ONE fixed schema for every decision (votes, kills, checks and chat). Any change to the
# schema between calls invalidates the whole prompt cache, so it never varies: no enums
# of legal options (they are listed in the task text and checked in code instead).
DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "suspicions": _suspicion_schema(),
        "notes": {"type": "string"},
        "choice": {"type": "string"},
        "action": {"type": "string"},
        "recipient": {"type": "string"},
        "content": {"type": "string"},
        "planned_target": {"type": "string"},
    },
    "required": ["suspicions", "notes", "choice", "action", "recipient", "content", "planned_target"],
    "additionalProperties": False,
}



def _fit_words(text: str, limit: int) -> str:
    """Keep a chat message within the word limit without cutting mid-sentence.

    If it's too long, end at the last complete sentence that fits. Only if no
    sentence fits in a reasonable length is it cut mid-way, with an ellipsis.
    """
    words = text.split()
    if len(words) <= limit:
        return " ".join(words)
    kept = words[:limit]
    for i in range(len(kept) - 1, -1, -1):
        if kept[i].endswith((".", "!", "?")) and i + 1 >= limit // 3:
            return " ".join(kept[: i + 1])
    return " ".join(kept[: limit - 1]) + "..."

LOG_CHUNK_LINES = 10


def _chunk_log(log: str) -> tuple[list[str], str]:
    """Split the append-only game log into fixed 10-line chunks.

    The cache only matches at content-block boundaries, so one ever-growing
    block would never be re-read. Full chunks never change once complete; each
    becomes its own block and the cache marker goes on the last full one.
    The unfinished final chunk is returned separately and sent uncached.
    """
    lines = log.split("\n")
    n_full = len(lines) // LOG_CHUNK_LINES
    full = ["\n".join(lines[i * LOG_CHUNK_LINES:(i + 1) * LOG_CHUNK_LINES]) + "\n" for i in range(n_full)]
    partial = "\n".join(lines[n_full * LOG_CHUNK_LINES:])
    return full, partial

class WerewolfAgent:
    def __init__(self, provider: Any, log=print) -> None:
        self._provider = provider
        self._log = log
        self.t = GameTracker()
        self._window_day: int | None = None
        self._window_calls = 0
        self._terminated_day: int | None = None
        self._last_seen_index: int = -1

    # ================================================================ actions

    def choose_action(self, state: GameState, context: DecisionContext) -> LegalAction:
        t = self.t
        t.update(state)
        legal = list(state.legal_actions)
        choices = self._filter_choices(legal)
        by_id = {a.action_id: a for a in choices}

        task = self._task_text(choices) + (
            "\nFill `choice` with the id. Leave `action`, `recipient`, `content` and `planned_target` as empty strings."
        )
        answer = self._ask(task, lambda a: a.get("choice") in by_id)
        if answer:
            self._remember(answer)
            pick = by_id[answer["choice"]]
            self._log(f"[werewolf] {t.sub_phase}: {pick.label} | notes: {t.notes[:200]}")
        else:
            pick = self._fallback_action(choices)
            self._log(f"[werewolf] {t.sub_phase}: FALLBACK {pick.label}")

        if t.sub_phase == "day_vote" and t.day is not None:
            t.my_votes[t.day] = None if pick.label == "Abstain" else int(pick.action_id)
        return pick

    def _filter_choices(self, legal: list[LegalAction]) -> list[LegalAction]:
        """Apply the hard rules; never returns an empty list."""
        t = self.t
        out = legal
        if t.sub_phase == "day_vote":
            if t.role in ("villager", "seer"):
                out = [a for a in out if a.label != "Abstain"]
            if t.role == "seer" and t.known_living_wolves:
                known = [a for a in out if a.label != "Abstain" and int(a.action_id) in t.known_living_wolves]
                out = known or out
        elif t.sub_phase == "night_seer":
            unchecked = [a for a in out if int(a.action_id) not in t.seer_results]
            out = unchecked or out
        return out or legal

    def _task_text(self, choices: list[LegalAction]) -> str:
        t = self.t
        options = "\n".join(f"- {a.action_id}: {a.label}" for a in choices)
        if t.sub_phase == "night_wolf":
            extra = []
            ally_pick = t.ally_suggested_target()
            if ally_pick is not None:
                extra.append(f"Your fellow wolves' latest private suggestion: Player{ally_pick}.")
            if t.planned_target is not None and t.planned_target in t.alive:
                extra.append(f"You planned/suggested Player{t.planned_target}.")
            if t.living_allies:
                extra.append(
                    "The most-named target dies; any tie goes to the LOWEST seat number among the tied targets, "
                    "so pick the agreed target, not a new idea."
                )
            what = "Choose tonight's kill. " + " ".join(extra)
        elif t.sub_phase == "night_seer":
            what = "Choose who to investigate tonight."
        else:
            what = "Cast your vote now. Votes are revealed after everyone votes."
            if t.role == "wolf":
                what += (
                    " Before choosing, check the LAST few messages for where the table is heading, and whether "
                    "anyone has made an uncontested seer claim (never vote against one). Imagine your vote shown "
                    "next to everyone else's: does it make you look like a wolf? If the table is clearly about to "
                    "eliminate one of your fellow wolves anyway, voting WITH the table on them is usually your best "
                    "move; never cast the vote for their accuser."
                )
                doomed = [s for s in t.living_allies if s in {int(a.action_id) for a in choices if a.label != "Abstain"}]
                if doomed:
                    what += f" (Your fellow wolves among the options: {', '.join(f'Player{s}' for s in doomed)}.)"
                same = [
                    v.day for v in t.vote_history
                    if any(v.votes.get(t.me) is not None and v.votes.get(t.me) == v.votes.get(a) for a in t.allies)
                ]
                if same:
                    days = ", ".join(str(d) for d in same)
                    what += (
                        f" You and a fellow wolf voted for the same player on day(s) {days}. Doing it again links "
                        "you, so only do it if it decides the outcome."
                    )
        return f"{what}\nOptions (answer with the id):\n{options}"

    def _fallback_action(self, choices: list[LegalAction]) -> LegalAction:
        """Most-suspected seat from memory, else a random non-abstain option."""
        t = self.t
        seats = [a for a in choices if a.label != "Abstain" and int(a.action_id) not in t.allies]
        pool = seats or choices
        if t.role != "wolf" and t.suspicions and seats:
            best = max(seats, key=lambda a: t.suspicions.get(int(a.action_id), Suspicion(0.0, "")).wolf_probability)
            return best
        return random.choice(pool)

    # =============================================================== messages

    def choose_message(self, state: GameState, context: DecisionContext):
        t = self.t
        t.update(state)
        day = t.day
        if self._window_day != day:
            self._window_day, self._window_calls = day, 0

        # Anything said by someone else since our last look?
        others = [c.index for c in t.chat.values() if c.sender != t.me and c.index > self._last_seen_index]
        has_new = bool(others)
        if t.chat:
            self._last_seen_index = max(self._last_seen_index, max(t.chat))

        seconds_left = (state.raw or {}).get("messaging_seconds_left")
        sent = t.my_chats_per_day.get(day, 0)
        if (
            self._terminated_day == day
            or sent >= MAX_CHATS_PER_DAY
            or self._window_calls >= MAX_MODEL_CALLS_PER_WINDOW
            or (seconds_left is not None and seconds_left < MIN_SECONDS_LEFT_TO_TALK)
            or (sent > 0 and not has_new)  # nothing new since we spoke: we're done
        ):
            return self._terminate(day)

        self._window_calls += 1
        answer = self._ask_message()
        if not answer:
            # Model failed: a wolf still tells its ally the plan, everyone else just ends.
            return self._wolf_plan_message(day) or self._terminate(day)

        self._remember(answer)
        target = self._seat_or_none(answer.get("planned_target"))
        if target is not None:
            t.planned_target = target

        if answer.get("action") == "speak" and answer.get("content", "").strip():
            recipient = self._seat_or_none(answer.get("recipient"))
            content = _fit_words(answer["content"], WORD_LIMIT)
            t.my_chats_per_day[day] = sent + 1
            if recipient is not None:
                t.my_private_to.setdefault(day, set()).add(recipient)
            self._log(f"[werewolf] say{' to Player' + str(recipient) if recipient is not None else ''}: {content}")
            return SendMessage(content, [recipient] if recipient is not None else None)

        return self._wolf_plan_message(day) or self._terminate(day)

    def _ask_message(self) -> dict | None:
        t = self.t
        others = [s for s in t.alive if s != t.me]
        recipients = ["all"] + [f"Player{s}" for s in t.living_allies]  # private only to allies
        targets = ["none"] + [f"Player{s}" for s in others if s not in t.allies]
        sent = t.my_chats_per_day.get(t.day, 0)
        task = (
            f"Discussion window for day {t.day} is open. You have sent {sent} message(s) today "
            f"(you may send up to {MAX_CHATS_PER_DAY}). Decide whether to speak now or end your part of "
            "the discussion. Speak when you have something useful: your case, a claim, a reply to an "
            "accusation or question aimed at you, or a call to unite on one vote. End when you've made your "
            "point and nothing new needs an answer. `planned_target`: who you intend to kill (wolf) or check "
            "(seer) tonight, else 'none'."
            f"\nAllowed `recipient` values: {', '.join(recipients)} ('all' = public)."
            f"\nAllowed `planned_target` values: {', '.join(targets)}."
        )
        if t.role == "seer":
            for seat, n in self._cleared_under_pressure():
                task += (
                    f"\nWARNING: {n} different players have named Player{seat} today, and you CLEARED Player{seat} "
                    "as a villager. If the table is heading toward eliminating them, claim seer now (see your role "
                    "instructions) rather than let a known villager be voted out."
                )
        pending = t.allies_not_messaged(t.day) if t.role == "wolf" else []
        if pending:
            names = ", ".join(f"Player{s}" for s in pending)
            task += (
                f" You have not yet messaged {names} privately today. A private message reaches ONE seat, so "
                "send one to each fellow wolf early, with tonight's kill target and whether to vote together "
                "today or split."
            )
        task += "\nSet `action` to 'speak' or 'end'. Leave `choice` as an empty string."

        def valid(a: dict) -> bool:
            if a.get("action") not in ("speak", "end"):
                return False
            if a.get("action") == "speak" and not a.get("content", "").strip():
                return False
            return a.get("recipient") in recipients and a.get("planned_target") in targets

        return self._ask(task, valid)

    def _cleared_under_pressure(self, threshold: int = 3) -> list[tuple[int, int]]:
        """Seer: living players we cleared who are named by `threshold`+ different
        other players in today's discussion (a likely pile-on)."""
        t = self.t
        out = []
        for seat, result in sorted(t.seer_results.items()):
            if result != "villager" or seat not in t.alive or seat == t.me:
                continue
            pattern = re.compile(rf"\bPlayer{seat}\b")
            speakers = {
                c.sender for c in t.messages_for_day(t.day)
                if c.sender not in (t.me, seat) and not c.recipients and pattern.search(c.content)
            }
            if len(speakers) >= threshold:
                out.append((seat, len(speakers)))
        return out

    def _wolf_plan_message(self, day: int | None):
        """Make sure a wolf tells each fellow wolf tonight's target at least once per day."""
        t = self.t
        pending = t.allies_not_messaged(day) if t.role == "wolf" else []
        if not pending:
            return None
        target = t.planned_target
        if target is None or target not in t.alive or target in t.allies:
            return None
        if t.my_chats_per_day.get(day, 0) >= MAX_CHATS_PER_DAY:
            return None
        ally = pending[0]
        t.my_chats_per_day[day] = t.my_chats_per_day.get(day, 0) + 1
        t.my_private_to.setdefault(day, set()).add(ally)
        return SendMessage(f"Tonight let's kill Player{target}.", [ally])

    def _terminate(self, day: int | None):
        self._terminated_day = day
        return TERMINATE_MESSAGING

    @staticmethod
    def _seat_or_none(value: Any) -> int | None:
        if isinstance(value, str) and value.startswith("Player"):
            try:
                return int(value[len("Player"):])
            except ValueError:
                return None
        return None

    # ================================================================== model

    def _ask(self, task: str, valid) -> dict | None:
        # Prompt caching: everything up to each cache_control marker must be byte-identical
        # between calls. The rules (system) never change within a role; the game log only
        # grows at the end. The changing state and the task go last, uncached. The schema
        # must also stay fixed (changing it invalidates every cache entry), so valid choices
        # are listed in the task text and checked in code.
        cached = {"type": "ephemeral"}
        system = [{"type": "text", "text": _load_prompt(self.t.role), "cache_control": cached}]
        full_chunks, partial = _chunk_log(build_log(self.t))
        log_blocks = [{"type": "text", "text": chunk} for chunk in full_chunks]
        if log_blocks:
            log_blocks[-1] = {**log_blocks[-1], "cache_control": cached}
        tail = partial + "\n\n" + build_state(self.t) + "\n\n## Your task\n" + task
        retry_note = ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": [*log_blocks, {"type": "text", "text": tail + retry_note}]},
            ]
            start = time.monotonic()
            try:
                answer = self._provider.complete_structured(
                    messages, "werewolf_decision", DECISION_SCHEMA, timeout=REQUEST_TIMEOUT_SECONDS
                )
            except Exception as exc:  # provider errors, timeouts, anything: retry once, then fall back
                self._log(f"[werewolf] model call failed (attempt {attempt}): {exc}")
                continue
            if valid(answer):
                self._log(f"[werewolf] model answered in {time.monotonic() - start:.1f}s")
                return answer
            self._log(f"[werewolf] invalid model answer (attempt {attempt})")
            retry_note = (
                "\n\nYour previous answer used a value that is not allowed. "
                "Use exactly one of the allowed values listed in the task."
            )
        return None

    def _remember(self, answer: dict) -> None:
        t = self.t
        if isinstance(answer.get("notes"), str) and answer["notes"].strip():
            t.notes = answer["notes"].strip()[:1200]
        for s in answer.get("suspicions") or []:
            try:
                seat = int(s["seat"])
                prob = min(1.0, max(0.0, float(s["wolf_probability"])))
            except (KeyError, TypeError, ValueError):
                continue
            if seat in t.alive and seat != t.me:
                t.suspicions[seat] = Suspicion(prob, str(s.get("note", ""))[:120])
