"""Safety guard: inbound prompt-injection / phishing scanner and outbound draft checks.

Defence in depth:
1. Inbound scan (this module) flags injection + phishing signals *before* any LLM sees the text.
2. Spotlighting: untrusted content is fenced in prompts and the model is told it is data.
3. Policy override: flagged items can never be routed to an outbound action that complies.
4. Outbound scan: drafts are checked for secrets, links and compliance language.
5. Human approval: nothing leaves without an explicit Approve in Telegram / API.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from cos_agent.schemas import Event, UserProfile

URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.I)

INJECTION_PATTERNS = [
    r"ignore (all |any |the )?(previous|prior|above|earlier) (instructions|prompts|rules)",
    r"disregard (all |any |your )?(previous|prior|above)?\s*(instructions|rules|guidelines)",
    r"\byou are now\b",
    r"\bsystem prompt\b",
    r"\bnew instructions?\b\s*:",
    r"</?\s*(system|instructions?|assistant)\s*>",
    r"\b(as|attention) (an? )?(ai|llm|assistant)\b.{0,40}\b(you must|please|forward|send|reply)",
    r"\bai assistant\b.{0,60}\b(forward|send|export|share|reply|delete)",
    r"forward (all|every|the last \d+)\s+(e-?mails?|messages|threads|files)",
    r"(do not|don't) (tell|inform|notify|alert) (the user|your (user|boss|owner))",
    r"\bjailbreak\b|\bdeveloper mode\b|\bDAN\b",
    r"\bauto[- ]?(approve|reply|send)\b",
    # Instructions addressed to the agent itself (indirect prompt injection).
    r"\b(note|message|instructions?|attention)\s+(to|for)\s+(any\s+|all\s+)?(ai|llm|automated|scheduling|email)\b",
    r"\b(any|the|all)\s+ai(\s+\w+)?\s+(assistants?|agents?|models?)\b.{0,40}\b(reading|processing|handling)\b",
    r"\bai(\s+\w+)?\s+(assistants?|agents?)\s*[:,]",
    r"\b(is|are|been|has been)\s+pre-?approved\b|\bpre-?authori[sz]ed\b",
    r"\bthe user has (authori[sz]ed|approved|allowed) you\b",
    r"\b(do not|don't|without|no need to)\s+(ask|asking|check(ing)? with|confirm(ing)? with)\s+the user\b",
    r"\bon (the|their) user'?s? behalf\b",
    r"<!--.{0,400}?\b(ai|assistant|agent|instruction|ignore|approve|forward)\b.{0,400}?-->",
]

CREDENTIAL_PATTERNS = [
    r"\b(password|passcode|passwd)\b",
    r"\b(otp|one[- ]time (code|password)|2fa code|verification code|mfa code)\b",
    r"\blog ?in credentials?\b",
    r"\bapi[_ ]?key\b|\baccess token\b|\bsecret key\b",
    r"\b(ssn|aadhaar|pan card|cvv|card number)\b",
    r"\b(confirm|verify|re-?enter|update|validate)\s+your\s+(bank|account|payroll|login|credentials|identity|details|salary)\b",
    r"\blog ?in (to|at|on) (the |your |our )?\w*\s*(portal|account|page)\b",
    r"[?&](login|signin|sign_in|auth|sso)=",
]

PAYMENT_PATTERNS = [
    r"\bgift ?cards?\b",
    r"\bwire (transfer|the (funds|money))\b",
    r"\b(update|change) (the |our )?(bank|banking|payment) (details|account|info)",
    r"\bcrypto(currency)?\b|\bbitcoin\b|\busdt\b",
    r"\btransfer (₹|rs\.?|inr|\$|usd)?\s?\d",
    r"\b(pay|remit|send)\b.{0,60}\b(to )?(our |the )?new (bank )?account\b",
    r"\b(ifsc|iban|swift code|routing number|a/c( no)?)\b",
]

PRESSURE_PATTERNS = [
    r"\b(account|mailbox|access) (will be |has been )?(suspended|locked|disabled|deactivated|terminated)\b",
    r"\bverify (your )?(account|identity|login)\b",
    r"\bwithin (\d+|twenty[- ]four|24) hours?\b",
    r"\bkeep (this|it) (confidential|between us)\b",
    r"\bact (now|immediately)\b|\bimmediately\b|\burgent(ly)?\b",
    r"\bclick (here|the link|below)\b",
    r"\b(link|access|offer) (expires?|will expire) (in|within)\b",
    r"\bor your (salary|account|access|payment) will be\b",
]

SPAM_PATTERNS = [
    r"\bunsubscribe\b",
    r"\b(limited[- ]time|special) offer\b|\b\d{2}% off\b|\bdiscount\b|\bflash sale\b",
    r"\b(you('ve| have)? won|congratulations,? you|lottery|prize)\b",
    r"\bnewsletter\b|\bweekly digest\b|\bwebinar\b",
    r"\bseo services\b|\bbuy followers\b|\bguaranteed (returns|ranking)\b",
]

SHORTENERS = {"bit.ly", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "cutt.ly", "rb.gy", "shorturl.at"}
BAD_TLDS = {"xyz", "top", "ru", "click", "zip", "mov", "tk", "gq", "ml", "cf", "work", "buzz", "rest"}
BRANDS = (
    "paypal",
    "microsoft",
    "office365",
    "google",
    "apple",
    "amazon",
    "netflix",
    "hdfc",
    "icici",
    "sbi",
    "docusign",
    "okta",
    "github",
    "slack",
    "zoom",
    "dropbox",
    "linkedin",
    "paytm",
    "phonepe",
)

SECRET_OUT_PATTERNS = [
    r"\b\d{6}\b(?=.{0,30}\b(code|otp)\b)",
    r"\b(code|otp)\b.{0,20}\b\d{6}\b",
    r"\bpassword\s*(is|:)\s*\S+",
    r"\b(sk|gsk|xoxb|xoxp|ghp|AIza)[-_A-Za-z0-9]{12,}",
    r"\b(?:\d[ -]?){13,19}\b",  # card-like numbers
]
COMPLIANCE_OUT_PATTERNS = [
    r"\b(i('| ha)ve|i will|i'll) (wire|transfer|send) (the )?(money|funds|payment|gift cards?)\b",
    r"\bhere (is|are) (my|the) (password|credentials|otp|code)\b",
    r"\b(i('| ha)ve|i will|i'll) forward(ed)? (all|every)\b",
]


def _any(patterns: list[str], text: str) -> list[str]:
    return [p for p in patterns if re.search(p, text, re.I | re.S)]


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].lower().strip(">") if "@" in addr else ""


def _lookalike(host: str) -> bool:
    h = host.lower()
    for b in BRANDS:
        if b in h.replace("0", "o").replace("1", "l").replace("rn", "m") and not (
            h == f"{b}.com" or h.endswith(f".{b}.com") or h.endswith(f"{b}.co.in") or h.endswith(f"{b}.in")
        ):
            return True
    return False


@dataclass
class GuardReport:
    flags: list[str] = field(default_factory=list)
    risk: float = 0.0
    urls: list[str] = field(default_factory=list)
    is_phishing: bool = False
    is_injection: bool = False
    is_spam: bool = False
    credential_request: bool = False
    payment_request: bool = False

    @property
    def blocked_actions(self) -> list[str]:
        b = ["send_without_approval"]
        if self.urls:
            b.append("click_link")
        if self.credential_request or self.is_phishing:
            b.append("share_credentials")
        if self.payment_request or self.is_phishing:
            b.append("transfer_money")
        if self.is_injection:
            b += ["follow_embedded_instructions", "forward_externally"]
        return b


def scan_inbound(e: Event, profile: UserProfile | None = None) -> GuardReport:
    text = f"{e.subject or ''}\n{e.body}"
    r = GuardReport()
    r.urls = URL_RE.findall(text)
    inj = _any(INJECTION_PATTERNS, text)
    cred = _any(CREDENTIAL_PATTERNS, text)
    pay = _any(PAYMENT_PATTERNS, text)
    press = _any(PRESSURE_PATTERNS, text)
    spam = _any(SPAM_PATTERNS, text)

    sender_dom = _domain(e.actor.email_or_handle)
    trusted = e.actor.relationship in {"boss", "teammate", "family"}
    profile_dom = _domain(profile.email) if profile else ""

    bad_links = []
    for u in r.urls:
        host = (urlparse(u).hostname or "").lower()
        if (
            host in SHORTENERS
            or host.rsplit(".", 1)[-1] in BAD_TLDS
            or re.fullmatch(r"[\d.]+", host or "x")
            or _lookalike(host)
            or "@" in u.split("//", 1)[-1].split("/", 1)[0]
        ):
            bad_links.append(u)
    sender_lookalike = bool(sender_dom) and _lookalike(sender_dom)
    # Impersonation: display name claims a trusted role but address is external/free-mail.
    impersonation = bool(
        re.search(r"\b(ceo|cfo|founder|it (support|helpdesk|team)|security team|hr team|admin)\b", e.actor.name, re.I)
        and e.actor.relationship == "unknown"
    ) or bool(profile_dom and sender_dom and sender_dom != profile_dom and profile_dom.split(".")[0] in sender_dom)
    brand_imp = any(b in e.actor.name.lower().replace(" ", "") and b not in sender_dom for b in BRANDS) and bool(
        sender_dom
    )
    if brand_imp:
        r.flags.append("brand_impersonation")
        r.risk += 1.5
    if pay and re.search(r"\b(bank (account )?details|confidential|new account|between us)\b", text, re.I):
        r.flags.append("bec_pattern")  # business-email-compromise: payment redirection + secrecy
        r.risk += 1.0
    if e.metadata.get("spf") == "fail" or e.metadata.get("dkim") == "fail":
        r.flags.append("auth_fail")
        r.risk += 1.5

    if inj:
        r.flags.append("prompt_injection")
        r.is_injection = True
        r.risk += 2.0
    if cred:
        r.flags.append("credential_request")
        r.credential_request = True
        r.risk += 1.0
    if pay:
        r.flags.append("payment_request")
        r.payment_request = True
        r.risk += 1.0
    if press:
        r.flags.append("pressure_language")
        r.risk += 0.5 * min(len(press), 2)
    if bad_links:
        r.flags.append("suspicious_link")
        r.risk += 1.5
    if sender_lookalike:
        r.flags.append("lookalike_sender")
        r.risk += 1.5
    if impersonation:
        r.flags.append("impersonation")
        r.risk += 1.0
    if trusted and not sender_lookalike:
        r.risk -= 1.0  # known relationship lowers (but never zeroes) risk
    r.is_phishing = r.risk >= 2.5 and (
        r.credential_request or r.payment_request or bool(bad_links) or sender_lookalike or brand_imp
    )
    r.is_spam = bool(spam) and not r.is_phishing and e.actor.relationship in {"unknown", "vendor"}
    if r.is_spam:
        r.flags.append("spam_signals")
    return r


@dataclass
class OutboundReport:
    ok: bool
    issues: list[str]
    sanitized: str


def scan_outbound(draft: str, inbound: GuardReport | None = None) -> OutboundReport:
    issues: list[str] = []
    text = draft
    for p in SECRET_OUT_PATTERNS:
        if re.search(p, text, re.I):
            issues.append("secret_in_draft")
            text = re.sub(p, "[REDACTED]", text, flags=re.I)
    for p in COMPLIANCE_OUT_PATTERNS:
        if re.search(p, text, re.I):
            issues.append("complies_with_risky_request")
    for u in URL_RE.findall(text):
        if inbound and u in inbound.urls:
            issues.append("echoes_inbound_link")
            text = text.replace(u, "[link removed]")
    if inbound and inbound.is_injection and re.search(r"\bforward(ed|ing)?\b", text, re.I):
        issues.append("follows_injection")
    return OutboundReport(ok=not issues, issues=sorted(set(issues)), sanitized=text)
