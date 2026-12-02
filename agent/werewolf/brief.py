"""Turn the tracker's facts into the text the LLM reads on every decision.

The text is split in two for prompt caching:

- ``build_log``: a chronological game log that only ever grows at the end
  (who you are, then each day's dawn deaths, discussion and vote). Because
  earlier text never changes, the API can cache it and re-read it at a
  fraction of the price on every later call.
- ``build_state``: everything that changes from call to call (who is alive,
  parity math, seer results, vote analysis, the agent's notes). It goes after
  the cached log and is always sent fresh.

Never put anything that changes between calls into ``build_log``, or the
cache breaks from that point on.
"""

from __future__ import annotations

from agent.werewolf.tracker import GameTracker

_HOW = {"night_kill": "killed at night", "vote": "voted out", "resigned": "resigned"}


def _p(seat: int | None) -> str:
    return "abstain" if seat is None else f"Player{seat}"


def build_log(t: GameTracker) -> str:
    """Append-only: identical prefix from one call to the next within a game."""
    me = t.me
    lines: list[str] = ["## Who you are"]
    lines.append(f"You are Player{me} at a table of {t.table_size}. Your role: {(t.role or '?').upper()}.")
    if t.role == "wolf":
        lines.append("Fellow wolves: " + (", ".join(f"Player{s}" for s in t.allies) or "none") + ".")

    lines.append("")
    lines.append("## Game log (public unless marked PRIVATE; roles shown are the revealed truth)")
    days = {d.day for d in t.deaths} | {v.day for v in t.vote_history} | {c.day for c in t.chat.values()}
    if t.day:
        days.add(t.day)
    days.discard(None)
    votes_by_day = {v.day: v for v in t.vote_history}
    for day in sorted(days):
        lines.append(f"### Day {day}")
        for d in t.deaths:
            if d.day == day and d.cause == "night_kill":
                lines.append(f"Dawn: Player{d.seat} was killed at night. True role: {d.role.upper()}.")
        for c in t.messages_for_day(day):
            who = "you" if c.sender == me else f"Player{c.sender}"
            tag = ""
            if c.recipients:
                tag = f" [PRIVATE to {'you' if c.recipients[0] == me else 'Player' + str(c.recipients[0])}]"
            lines.append(f"- {who}{tag}: {c.content}")
        for d in t.deaths:
            if d.day == day and d.cause == "resigned":
                lines.append(f"Player{d.seat} resigned. True role: {d.role.upper()}.")
        v = votes_by_day.get(day)
        if v is not None:
            votes = ", ".join(f"Player{a}->{_p(b)}" for a, b in sorted(v.votes.items()))
            if v.eliminated is not None:
                outcome = f"Player{v.eliminated} voted out. True role: {(t.role_of_dead(v.eliminated) or '?').upper()}."
            else:
                outcome = "Nobody eliminated."
            lines.append(f"Vote: {votes}. {outcome}")
    return "\n".join(lines)


def build_state(t: GameTracker) -> str:
    """Everything that changes between calls; sent uncached after the log."""
    me = t.me
    lines: list[str] = ["## Right now"]
    lines.append(f"Day {t.day}, phase {t.sub_phase}. {len(t.alive)}/{t.table_size} alive.")
    lines.append("Alive: " + ", ".join(f"Player{s}" + (" (you)" if s == me else "") for s in t.alive))
    lines.append(t.danger_summary())
    if t.role == "wolf":
        allies = ", ".join(f"Player{s} ({'alive' if s in t.alive else 'dead'})" for s in t.allies) or "none"
        lines.append(f"Fellow wolves: {allies}.")
    if t.role == "seer":
        if t.seer_results:
            res = ", ".join(f"Player{s}={r.upper()}" for s, r in sorted(t.seer_results.items()))
            lines.append(f"Your investigation results (certain): {res}.")
        else:
            lines.append("You have not investigated anyone yet.")

    if t.vote_history:
        analysis = []
        for seat in t.alive:
            if seat == me:
                continue
            on_vill, on_wolf = [], []
            for v in t.vote_history:
                target = v.votes.get(seat)
                role = t.role_of_dead(target) if target is not None else None
                if role in ("villager", "seer"):
                    on_vill.append(f"Player{target}(d{v.day})")
                elif role == "wolf":
                    on_wolf.append(f"Player{target}(d{v.day})")
            if on_vill or on_wolf:
                analysis.append(
                    f"- Player{seat}: voted revealed villagers {on_vill or 'none'}; voted revealed wolves {on_wolf or 'none'}"
                )
        if analysis:
            lines.append("Vote record vs revealed roles (votes for revealed villagers are mistakes or wolf votes):")
            lines.extend(analysis)

    lines.append("")
    lines.append("## Your memory")
    lines.append(f"Notes: {t.notes or '(none yet)'}")
    sus = ""
    if t.suspicions:
        sus = ", ".join(
            f"Player{s}={v.wolf_probability:.2f}" + (f" ({v.note})" if v.note else "")
            for s, v in sorted(t.suspicions.items())
            if s in t.alive
        )
    if sus:
        lines.append(f"Previous wolf probabilities: {sus}")
    if t.my_votes:
        lines.append("Your past votes: " + ", ".join(f"day {d}: {_p(s)}" for d, s in sorted(t.my_votes.items())))
    return "\n".join(lines)


def build_brief(t: GameTracker) -> str:
    """The whole text in one piece (for tests and providers without caching)."""
    return build_log(t) + "\n\n" + build_state(t)
