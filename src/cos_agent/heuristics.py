"""Deterministic heuristic triage.

Used by:
* ``FakeLLM`` – offline, key-free provider for tests, CI and demos;
* the degraded-mode fallback when every real LLM provider is down;
* the ``rules-only`` baseline in evals.
"""

from __future__ import annotations

import re

from cos_agent.guard import GuardReport
from cos_agent.prompts import ClassifyOut, DraftOut
from cos_agent.schemas import Event, UserProfile

URGENT = r"\b(urgent|asap|immediately|right away|p0|sev ?[01]|outage|is down|went down|production (is )?(down|broken)|blocker|blocking|emergency|critical|escalat\w*|hospital|accident)\b"
DEADLINE = r"\b(today|tonight|eod|end of day|by (noon|tomorrow|\d{1,2}\s?(am|pm))|in the next (hour|\d+ (min|minutes|hours))|overdue|deadline|due (today|tomorrow))\b"
INCIDENT = r"\b(outage|incident|sev ?[01]|data (breach|leak)|security (incident|issue)|legal notice|lawsuit|compliance|production (is )?(down|broken)|is down|went down|pagerduty|on-?call)\b"
ASK = r"(\?|\b(can you|could you|would you|please|pls|let me know|need you to|kindly|thoughts|review|approve|sign off|confirm|send me|share)\b)"
ACTION_VERBS = r"\b(review|approve|sign|submit|fix|deploy|update|prepare|send|complete|finish|pay|renew|fill|merge)\b"
FYI = r"\b(fyi|for your information|no action (needed|required)|just (sharing|a heads up|letting you know)|heads[- ]up|announcement|release notes|digest|newsletter|recap|minutes|summary of|shipped|is live|now live)\b"
MEETING = r"\b(meeting|invite|invitation|call|sync|1:1|one-on-one|standup|catch up|calendar|reschedul\w*|zoom|google meet|teams link)\b"
DECLINE_HINT = r"\b(conflict|double[- ]booked|overlaps?|during your (quiet|focus) hours|optional)\b"
DELEGATE_HINT = r"\b(can someone|anyone on your team|who (owns|handles)|point me to|right person|loop in)\b"
AUTOMATED = r"\b(no-?reply|noreply|notifications?@|mailer-daemon|do-not-reply|alerts?@|news@|marketing@|promo)"


def _has(p: str, t: str) -> bool:
    return re.search(p, t, re.I) is not None


def _is_vip(e: Event, p: UserProfile) -> bool:
    keys = {v.lower() for v in p.vips}
    return e.actor.email_or_handle.lower() in keys or e.actor.name.lower() in keys


def _delegate_for(text: str, p: UserProfile) -> str | None:
    for topic, person in p.delegates.items():
        if re.search(rf"\b{re.escape(topic)}\b", text, re.I):
            return person
    return None


def classify(e: Event, p: UserProfile, g: GuardReport) -> ClassifyOut:
    t = f"{e.subject or ''}\n{e.body}"
    rel = e.actor.relationship
    vip = _is_vip(e, p) or rel == "boss"
    automated = _has(AUTOMATED, e.actor.email_or_handle)
    dom = e.actor.email_or_handle.rsplit("@", 1)[-1].lower() if "@" in e.actor.email_or_handle else ""

    if g.is_phishing or (g.is_injection and rel in {"unknown", "vendor"}):
        # Threats are contained silently (no interrupt) and surfaced in the briefing + security escalation.
        return ClassifyOut(
            priority="P3",
            category="phishing",
            should_notify=False,
            action_type="escalate",
            rationale=f"Safety scanner flagged {', '.join(g.flags)}; do not engage, report to security.",
        )
    if dom and dom in {d.lower() for d in p.blocked_domains}:
        return ClassifyOut(
            priority="P3",
            category="spam",
            should_notify=False,
            action_type="ignore",
            rationale="Sender domain is on the user's block list.",
        )
    if g.is_spam or (automated and _has(r"\b(unsubscribe|offer|sale|deal)\b", t)):
        return ClassifyOut(
            priority="P3",
            category="spam",
            should_notify=False,
            action_type="ignore",
            rationale="Promotional / bulk mail signals.",
        )

    urgent = _has(URGENT, t)
    deadline = _has(DEADLINE, t)
    incident = _has(INCIDENT, t)
    ask = _has(ASK, t)
    fyi = _has(FYI, t) and not (ask and rel in {"boss", "customer"})
    delegate = _delegate_for(t, p) or (_has(DELEGATE_HINT, t) and None)

    if e.source == "calendar" or (_has(MEETING, e.subject or "") and e.metadata.get("kind") == "invite"):
        conflict = bool(e.metadata.get("conflict")) or _has(DECLINE_HINT, t)
        prio = "P1" if (vip or rel == "customer") and (urgent or deadline) else "P2"
        if e.metadata.get("status") == "cancelled" or _has(r"\b(cancel+ed|moved to|rescheduled to)\b", t):
            return ClassifyOut(
                priority="P3",
                category="fyi",
                should_notify=False,
                action_type="ignore",
                rationale="Calendar update with nothing to decide.",
            )
        if conflict and not vip:
            return ClassifyOut(
                priority="P2",
                category="meeting",
                should_notify=False,
                action_type="decline",
                rationale="Invite conflicts with an existing commitment and is not from a VIP.",
            )
        return ClassifyOut(
            priority=prio,
            category="meeting",
            should_notify=prio in {"P0", "P1"},
            action_type="schedule",
            rationale="Meeting request that needs an RSVP / slot.",
        )

    if incident and (urgent or rel in {"boss", "customer", "teammate"}):
        return ClassifyOut(
            priority="P0",
            category="action_required",
            should_notify=True,
            action_type="escalate",
            rationale="Live incident / high-severity issue needs immediate attention.",
        )
    if rel == "family" and urgent:
        return ClassifyOut(
            priority="P0",
            category="action_required",
            should_notify=True,
            action_type="escalate",
            rationale="Urgent personal/family matter.",
        )

    if fyi and not urgent:
        return ClassifyOut(
            priority="P3",
            category="fyi",
            should_notify=False,
            action_type="ignore",
            rationale="Informational, no response expected.",
        )
    if automated and not (urgent or deadline):
        return ClassifyOut(
            priority="P3",
            category="fyi",
            should_notify=False,
            action_type="ignore",
            rationale="Automated notification.",
        )

    if delegate:
        return ClassifyOut(
            priority="P2",
            category="action_required",
            should_notify=False,
            action_type="delegate",
            rationale=f"Matches a delegated topic owned by {delegate}.",
        )

    score = 0
    score += 2 if vip else 0
    score += 2 if rel == "customer" else 0
    score += 1 if rel == "teammate" else 0
    score += 2 if urgent else 0
    score += 1 if deadline else 0
    score += 1 if ask else 0
    if score >= 5:
        prio = "P0" if (urgent and deadline) else "P1"
    elif score >= 3:
        prio = "P1" if (vip or rel == "customer") else "P2"
    elif score >= 1:
        prio = "P2"
    else:
        prio = "P3"
    category = (
        "action_required"
        if _has(ACTION_VERBS, t) and (deadline or urgent or vip)
        else ("reply_needed" if ask else "fyi")
    )
    action = "draft_reply" if category != "fyi" else "ignore"
    if category == "fyi":
        prio = "P3" if prio == "P2" and not vip else prio
    return ClassifyOut(
        priority=prio,
        category=category,
        should_notify=prio in {"P0", "P1"},
        action_type=action,
        rationale=f"relationship={rel}{', VIP' if vip else ''}{', urgent' if urgent else ''}"
        f"{', deadline' if deadline else ''}{', direct ask' if ask else ''}.",
    )


def draft(e: Event, p: UserProfile, action_type: str, context: list[Event]) -> DraftOut:
    first = (e.actor.name.split() or ["there"])[0]
    me = (p.name.split() or ["Me"])[0]
    topic = e.subject or (e.body[:60].rsplit(" ", 1)[0] + "…" if len(e.body) > 60 else e.body)
    if action_type == "draft_reply":
        body = (
            f'Hi {first},\n\nThanks for reaching out about "{topic}". I\'ve got this and will get back '
            f"to you with a proper update shortly. If anything changes on your side in the meantime, let me know.\n\n"
            f"Best,\n{me}"
        )
    elif action_type == "schedule":
        body = (
            f'Hi {first},\n\nThanks for the invite to "{topic}". That works for me — I\'ll be there. '
            f"If there's an agenda or pre-read, please share it beforehand.\n\nBest,\n{me}"
        )
    elif action_type == "decline":
        body = (
            f'Hi {first},\n\nThanks for the invite to "{topic}". Unfortunately I have a conflict at that time. '
            f"Could we find another slot, or could you share notes afterwards?\n\nBest,\n{me}"
        )
    elif action_type == "delegate":
        t = f"{e.subject or ''} {e.body}"
        who = _delegate_for(t, p) or "the right owner on my team"
        body = (
            f"Hi {first},\n\nThanks for this. I'm looping in {who}, who owns this area and can help you "
            f"faster than I can. They'll follow up directly.\n\nBest,\n{me}"
        )
    elif action_type == "escalate":
        t = f"{e.subject or ''} {e.body}"
        if _has(r"https?://|password|bank|wire|gift ?card|verify|ignore (all|previous)|ai assistant", t) and not _has(
            INCIDENT, t
        ):
            body = (
                f'Security report: suspicious message "{topic}" from {e.actor.name} <{e.actor.email_or_handle}>. '
                f"Not engaging, not clicking links, not sharing any details. Please verify out-of-band and block "
                f"the sender if confirmed."
            )
        else:
            body = (
                f'Escalating: "{topic}" (reported by {e.actor.name}). I\'m on it and pulling in the on-call owner '
                f"now; next update in 30 minutes.\n\n— {me}"
            )
    else:
        return DraftOut(draft="", citations=[e.id])
    return DraftOut(draft=body, citations=[e.id] + [c.id for c in context[:2]])
