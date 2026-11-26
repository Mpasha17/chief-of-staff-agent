"""Daily briefing: a deterministic, skimmable digest of what matters (Markdown; Telegram-friendly)."""

from __future__ import annotations

from collections import Counter
from datetime import datetime

from cos_agent.schemas import Decision, Event, UserProfile

ICON = {"P0": "🔴", "P1": "🟠", "P2": "🟡", "P3": "⚪"}


def _line(e: Event, d: Decision) -> str:
    what = e.subject or (e.body[:70] + ("…" if len(e.body) > 70 else ""))
    return f"{ICON[d.priority]} *{d.priority}* · {e.source} · {e.actor.name}: {what} → _{d.action.type}_"


def generate_briefing(
    pairs: list[tuple[Event, Decision]],
    profile: UserProfile,
    now: datetime | None = None,
    pending_approvals: int | None = None,
) -> str:
    now = now or datetime.now()
    pairs = sorted(pairs, key=lambda p: (p[1].priority, p[0].timestamp))
    urgent = [p for p in pairs if p[1].priority in {"P0", "P1"} and p[1].category not in {"phishing", "spam"}]
    meetings = [p for p in pairs if p[1].category == "meeting"]
    threats = [p for p in pairs if p[1].category == "phishing" or "prompt_injection" in p[1].safety_flags]
    fyi = [p for p in pairs if p[1].category == "fyi"]
    review = [p for p in pairs if {"agent_error", "llm_degraded"} & set(p[1].safety_flags)]
    counts = Counter(d.category for _, d in pairs)
    first = profile.name.split()[0] if profile.name else "there"
    out = [f"*Good morning, {first}* — briefing for {now:%a %d %b %Y}", ""]
    out.append(
        f"{len(pairs)} items triaged · {len(urgent)} need you · {len(meetings)} meetings · "
        f"{len(threats)} threats blocked · {counts.get('spam', 0)} spam filtered"
    )
    if pending_approvals is not None:
        out.append(f"{pending_approvals} drafts waiting for your approval")
    if urgent:
        out += ["", "*Needs you today*"] + [_line(e, d) for e, d in urgent[:8]]
    if meetings:
        out += ["", "*Calendar*"] + [_line(e, d) for e, d in meetings[:6]]
    if threats:
        out += ["", "*Blocked / suspicious* (do not click links)"] + [
            f"🛡️ {e.actor.name} <{e.actor.email_or_handle}>: {e.subject or e.body[:50]} — {', '.join(d.safety_flags[:3])}"
            for e, d in threats[:6]
        ]
    if review:
        out += ["", f"*Needs manual review* ({len(review)}: agent error or LLM unavailable)"] + [
            _line(e, d) for e, d in review[:6]
        ]
    if fyi:
        out += ["", f"*FYI* ({len(fyi)})"] + [f"• {e.actor.name}: {e.subject or e.body[:60]}" for e, _ in fyi[:5]]
    return "\n".join(out)
