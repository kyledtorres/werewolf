"""Turn the tracker's facts into the text the LLM reads on every decision."""

from __future__ import annotations

from agent.werewolf.tracker import GameTracker


def _p(seat: int | None) -> str:
    return "abstain" if seat is None else f"Player{seat}"


def build_brief(t: GameTracker) -> str:
    me = t.me
    lines: list[str] = []

    lines.append("## You")
    lines.append(f"You are Player{me}. Your role: {(t.role or '?').upper()}.")
    if t.role == "wolf":
        allies = ", ".join(
            f"Player{s} ({'alive' if s in t.alive else 'dead'})" for s in t.allies
        ) or "none"
        lines.append(f"Fellow wolves: {allies}.")
    if t.role == "seer":
        if t.seer_results:
            res = ", ".join(f"Player{s}={r.upper()}" for s, r in sorted(t.seer_results.items()))
            lines.append(f"Your investigation results (certain): {res}.")
        else:
            lines.append("You have not investigated anyone yet.")

    lines.append("")
    lines.append("## Table")
    lines.append(f"Day {t.day}, phase {t.sub_phase}. {len(t.alive)}/{t.table_size} alive.")
    lines.append("Alive: " + ", ".join(f"Player{s}" + (" (you)" if s == me else "") for s in t.alive))
    if t.deaths:
        lines.append("Dead (true roles):")
        for d in t.deaths:
            how = {"night_kill": "killed at night", "vote": "voted out", "resigned": "resigned"}.get(d.cause, d.cause)
            lines.append(f"- Player{d.seat}: {d.role.upper()} ({how}, day {d.day})")
    lines.append(t.danger_summary())

    if t.vote_history:
        lines.append("")
        lines.append("## Vote history")
        for v in t.vote_history:
            outcome = _p(v.eliminated) if v.eliminated is not None else "nobody"
            if v.eliminated is not None:
                outcome += f" eliminated, was {(t.role_of_dead(v.eliminated) or '?').upper()}"
            votes = ", ".join(f"Player{a}->{_p(b)}" for a, b in sorted(v.votes.items()))
            lines.append(f"Day {v.day}: {votes} => {outcome}")
        # Who voted for players later revealed as villagers / wolves.
        lines.append("Vote record vs revealed roles (votes for revealed villagers are mistakes or wolf votes):")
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
                lines.append(
                    f"- Player{seat}: voted revealed villagers {on_vill or 'none'}; voted revealed wolves {on_wolf or 'none'}"
                )

    if t.chat:
        lines.append("")
        lines.append("## Discussion (public unless marked PRIVATE)")
        days = sorted({c.day for c in t.chat.values() if c.day is not None})
        for day in days:
            lines.append(f"Day {day}:")
            for c in t.messages_for_day(day):
                who = "you" if c.sender == me else f"Player{c.sender}"
                tag = ""
                if c.recipients:
                    tag = f" [PRIVATE to {'you' if c.recipients[0] == me else 'Player' + str(c.recipients[0])}]"
                lines.append(f"- {who}{tag}: {c.content}")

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
