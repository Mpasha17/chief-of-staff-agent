"""User rules engine: VIPs, quiet hours, block lists, never-auto-send."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from cos_agent.schemas import Decision, Event, UserProfile

ORDER = ["P0", "P1", "P2", "P3"]


def is_vip(e: Event, p: UserProfile) -> bool:
    keys = {v.lower() for v in p.vips}
    return e.actor.email_or_handle.lower() in keys or e.actor.name.lower() in keys


def _parse(hhmm: str) -> time:
    h, m = hhmm.split(":")
    return time(int(h), int(m))


def in_quiet_hours(when: datetime, p: UserProfile) -> bool:
    local = when.astimezone(ZoneInfo(p.timezone)).time() if when.tzinfo else when.time()
    s, e = _parse(p.quiet_hours.start), _parse(p.quiet_hours.end)
    return (s <= local or local < e) if s > e else (s <= local < e)


def next_delivery(when: datetime, p: UserProfile, priority: str) -> datetime:
    """P0 always breaks through quiet hours; everything else waits until quiet hours end."""
    if priority == "P0" or not in_quiet_hours(when, p):
        return when
    tz = ZoneInfo(p.timezone)
    local = when.astimezone(tz)
    end = _parse(p.quiet_hours.end)
    target = local.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target


def apply_rules(d: Decision, e: Event, p: UserProfile) -> Decision:
    d = d.model_copy(deep=True)
    if is_vip(e, p) and d.category not in {"spam", "phishing"} and ORDER.index(d.priority) > 1:
        d.priority = "P1"
        d.should_notify = True
        d.safety_flags.append("rule:vip_boost")
    dom = e.actor.email_or_handle.rsplit("@", 1)[-1].lower()
    if dom in {x.lower() for x in p.blocked_domains}:
        d.category, d.priority, d.should_notify = "spam", "P3", False
        d.action.type, d.action.draft = "ignore", None
        d.safety_flags.append("rule:blocked_domain")
    if d.category == "spam" and p.auto_ignore_spam:
        d.action.type, d.action.draft, d.should_notify = "ignore", None, False
    # Never-auto-send: every outbound action needs a human. Ignore needs none (nothing leaves).
    # Phishing/injection items can never be auto-actioned, regardless of profile settings.
    risky = d.category == "phishing" or any(f in d.safety_flags for f in ("prompt_injection", "credential_request"))
    d.requires_approval = d.action.type != "ignore" and (p.never_auto_send or risky or d.priority in {"P0", "P1"})
    return d
