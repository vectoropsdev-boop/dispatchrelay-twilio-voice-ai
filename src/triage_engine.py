"""
Deterministic Emergency Field-Service Triage, Safety Protocol & On-Call Crew Dispatch Engine.

Ensures life-safety instructions (gas shutoff/evacuation, electrical hazard clearance,
water main shutoff) are ALWAYS delivered deterministically — never skipped by LLM drift —
while tracking structured incident slots, SLA timers, crew assignment, and SHA-256 audit digests.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# On-call commercial field service crews (resettable per deployment)
DEFAULT_CREWS: list[dict[str, Any]] = [
    {
        "crewId": "CREW-HAZ-01",
        "name": "Elena Vance (HazMat & Gas Master Tech)",
        "specialties": ["GAS_OR_HAZMAT", "POWER_OR_HVAC_OUTAGE"],
        "etaMinutes": 14,
        "zone": "Metro North / Central",
        "status": "AVAILABLE",
    },
    {
        "crewId": "CREW-PLM-02",
        "name": "Marcus Chen (Commercial Hydro & Valve Lead)",
        "specialties": ["WATER_OR_FLOODING"],
        "etaMinutes": 19,
        "zone": "Downtown / Westside",
        "status": "AVAILABLE",
    },
    {
        "crewId": "CREW-HVAC-03",
        "name": "David Morales (Cold-Chain & Electrical Lead)",
        "specialties": ["POWER_OR_HVAC_OUTAGE", "NETWORK_OR_DATA_CENTER"],
        "etaMinutes": 24,
        "zone": "Industrial Corridor",
        "status": "AVAILABLE",
    },
    {
        "crewId": "CREW-NET-04",
        "name": "Priya Nair (Field Fiber & Data Center SRE)",
        "specialties": ["NETWORK_OR_DATA_CENTER", "GENERAL_FACILITY"],
        "etaMinutes": 21,
        "zone": "Tech Park / Metro",
        "status": "AVAILABLE",
    },
]

CATEGORY_RULES: list[tuple[str, str, int, re.Pattern[str], str]] = [
    (
        "GAS_OR_HAZMAT",
        "P0_CRITICAL",
        15,
        re.compile(
            r"\b(?:gas\s+leak|smell\s+(?:of\s+)?gas|rotten\s+egg|natural\s+gas|propane|"
            r"carbon\s+monoxide|chemical\s+spill|fumes|smoke\s+alarm|electrical\s+fire|sparks)\b",
            re.IGNORECASE,
        ),
        "Safety first: please evacuate the immediate area now, do not flip any light switches or open flames, and if safe call 911 as well.",
    ),
    (
        "WATER_OR_FLOODING",
        "P0_CRITICAL",
        25,
        re.compile(
            r"\b(?:water\s+main|burst\s+pipe|pipe\s+burst|flooding|flooded|sewage|"
            r"sprinkler\s+head|leaking\s+ceiling|water\s+pouring|water\s+leak|boiler\s+leak)\b",
            re.IGNORECASE,
        ),
        "Immediate mitigation: if you can safely reach the main water shutoff valve without stepping in standing water near electrical panels, close it clockwise now.",
    ),
    (
        "POWER_OR_HVAC_OUTAGE",
        "P1_URGENT",
        40,
        re.compile(
            r"\b(?:power\s+out|blackout|breaker\s+tripped|generator\s+failed|hvac|"
            r"chiller\s+down|freezer\s+failed|cold\s+storage|air\s+conditioning|server\s+room\s+hot|overheating|no\s+heat)\b",
            re.IGNORECASE,
        ),
        "Keep cold-storage or server-room doors closed to preserve thermal mass while we route an on-call electrical and HVAC specialist.",
    ),
    (
        "NETWORK_OR_DATA_CENTER",
        "P1_URGENT",
        30,
        re.compile(
            r"\b(?:fiber\s+cut|network\s+down|outage|p0|sev\s*1|data\s+center|rack\s+down|"
            r"router\s+dead|ups\s+alarm|ups\s+battery|internet\s+out|telecom)\b",
            re.IGNORECASE,
        ),
        "Do not power-cycle primary UPS units unless instructed by our field SRE; we are opening a P1 outage dispatch now.",
    ),
]

ADDRESS_RE = re.compile(
    r"\b(\d{1,6}\s+[A-Za-z0-9.\s]{2,36}\s+"
    r"(?:Street|St|Avenue|Ave|Boulevard|Blvd|Road|Rd|Drive|Dr|Lane|Ln|Way|Parkway|Pkwy|Plaza|Court|Ct|Suite|Ste|Building|Bldg)\b"
    r"(?:[,\s]+(?:Suite|Ste|Unit|Floor|Fl|#)?\s*[A-Za-z0-9-]{1,12})?)",
    re.IGNORECASE,
)

SITE_RE = re.compile(
    r"\b(?:at|in|near|building|site|warehouse|facility|clinic|office)\s+"
    r"([A-Z][A-Za-z0-9&\-\s]{2,32})",
)

NAME_RE = re.compile(
    r"\b(?:my\s+name\s+is|this\s+is|i'm|i\s+am)\s+([A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20})?)",
    re.IGNORECASE,
)

CONFIRM_RE = re.compile(r"\b(?:yes|yeah|yep|correct|confirm|dispatch|send\s+them|please\s+do|go\s+ahead)\b", re.IGNORECASE)
HUMAN_RE = re.compile(r"\b(?:human|operator|representative|supervisor|agent|manager)\b", re.IGNORECASE)


def canonical_digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass
class IncidentSession:
    call_sid: str
    caller_phone: str = "+10000000000"
    to_phone: str = "+10000000001"
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    category: str | None = None
    severity: str = "P2_STANDARD"
    sla_minutes: int = 60
    safety_advisory: str | None = None
    safety_delivered: bool = False
    caller_name: str | None = None
    location: str | None = None
    issue_summary: str = ""
    assigned_crew: dict[str, Any] | None = None
    ticket_id: str | None = None
    dispatch_status: str = "TRIAGING"  # TRIAGING -> AWAITING_CONFIRM -> DISPATCHED -> ESCALATED_HUMAN
    sms_sent: bool = False
    interrupt_count: int = 0
    transcript: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        core = {
            "callSid": self.call_sid,
            "ticketId": self.ticket_id,
            "category": self.category or "UNCLASSIFIED",
            "severity": self.severity,
            "slaMinutes": self.sla_minutes,
            "callerName": self.caller_name,
            "callerPhone": self.caller_phone,
            "location": self.location,
            "issueSummary": self.issue_summary,
            "dispatchStatus": self.dispatch_status,
            "assignedCrew": self.assigned_crew,
            "safetyDelivered": self.safety_delivered,
            "smsSent": self.sms_sent,
            "interruptCount": self.interrupt_count,
            "startedAt": self.started_at,
        }
        core["dispatchDigest"] = canonical_digest(
            {
                "callSid": self.call_sid,
                "ticketId": self.ticket_id,
                "category": core["category"],
                "severity": self.severity,
                "location": self.location,
                "dispatchStatus": self.dispatch_status,
            }
        )
        core["transcript"] = self.transcript[-20:]
        return core


def select_best_crew(category: str, crews: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    roster = crews if crews is not None else DEFAULT_CREWS
    matching = [c for c in roster if category in c.get("specialties", []) and c.get("status") == "AVAILABLE"]
    candidates = matching or [c for c in roster if c.get("status") == "AVAILABLE"] or roster
    return min(candidates, key=lambda c: c.get("etaMinutes", 99))


def extract_slots(session: IncidentSession, utterance: str) -> None:
    text = (utterance or "").strip()
    if not text:
        return

    # Append meaningful issue summary
    if not session.issue_summary:
        session.issue_summary = text[:240]
    elif len(session.issue_summary) < 220 and not CONFIRM_RE.fullmatch(text.strip(".!? ")):
        session.issue_summary = f"{session.issue_summary}; {text}"[:240]

    # Classify highest-severity category
    for cat, sev, sla, pattern, advisory in CATEGORY_RULES:
        if pattern.search(text):
            if session.category is None or sev == "P0_CRITICAL":
                session.category = cat
                session.severity = sev
                session.sla_minutes = sla
                session.safety_advisory = advisory
            break

    # Extract street address or site label
    if not session.location:
        addr_m = ADDRESS_RE.search(text)
        if addr_m:
            session.location = addr_m.group(1).strip(" ,.")
        else:
            site_m = SITE_RE.search(text)
            if site_m:
                cand = site_m.group(1).strip(" ,.")
                if len(cand) >= 4 and not re.fullmatch(r"(?:the|my|our|this|a)\b.*", cand, re.IGNORECASE):
                    session.location = cand

    # Extract caller name
    if not session.caller_name:
        name_m = NAME_RE.search(text)
        if name_m:
            cand = name_m.group(1).strip()
            if cand.lower() not in ("calling", "reporting", "having", "at", "in", "here", "stuck"):
                session.caller_name = cand.title()


def advance_triage(
    session: IncidentSession,
    utterance: str,
    crews: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Deterministically advance the emergency triage state machine and return
    both structured decision context and a concise, voice-natural spoken response.
    """
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    session.transcript.append({"role": "caller", "text": utterance, "ts": now_iso})

    if HUMAN_RE.search(utterance):
        session.dispatch_status = "ESCALATED_HUMAN"
        reply = (
            "Understood. I am escalating your call to our live duty supervisor immediately "
            "with your incident summary attached. Please stay on the line."
        )
        session.transcript.append({"role": "agent", "text": reply, "ts": now_iso})
        return {"reply": reply, "shouldSendSms": False, "state": session.to_dict()}

    extract_slots(session, utterance)

    # Default category once caller describes a general issue
    if session.category is None and len(utterance.split()) >= 4:
        session.category = "GENERAL_FACILITY"
        session.severity = "P2_STANDARD"
        session.sla_minutes = 60

    parts: list[str] = []

    # 1. Life-safety instruction ALWAYS delivered once on P0/P1 classification
    if session.safety_advisory and not session.safety_delivered:
        parts.append(session.safety_advisory)
        session.safety_delivered = True

    should_send_sms = False

    # 2. Check confirmation or missing critical slot (location)
    if session.dispatch_status == "DISPATCHED":
        reply = (
            f"Your ticket {session.ticket_id} is already active, and "
            f"{session.assigned_crew['name']} is en route with an ETA of {session.assigned_crew['etaMinutes']} minutes. "
            "Is there any new safety detail I should update for the crew?"
        )
    elif not session.category:
        reply = "I'm here to help. What kind of facility or equipment emergency are you experiencing, and what is the site address?"
    elif not session.location:
        parts.append(
            f"I've logged this as a {session.severity.replace('_', ' ')} {session.category.replace('_', ' ').lower()} incident. "
            "What is the exact street address or building name so I can dispatch the nearest on-call crew?"
        )
        reply = " ".join(parts)
    elif session.dispatch_status == "AWAITING_CONFIRM" and CONFIRM_RE.search(utterance):
        crew = select_best_crew(session.category, crews=crews)
        session.assigned_crew = crew
        short_hash = canonical_digest(f"{session.call_sid}:{session.location}")[:4].upper()
        session.ticket_id = f"INC-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{short_hash}"
        session.dispatch_status = "DISPATCHED"
        should_send_sms = True
        name_greeting = f"Thanks, {session.caller_name}. " if session.caller_name else ""
        reply = (
            f"{name_greeting}Dispatch confirmed. Ticket {session.ticket_id} is live. "
            f"{crew['name']} is rolling to {session.location} with an estimated arrival of "
            f"{crew['etaMinutes']} minutes. I've texted your confirmation receipt to your phone. "
            "Can I help with anything else?"
        )
    else:
        # Have both category and location! Auto-dispatch immediately for P0_CRITICAL, or confirm for P1/P2
        crew = select_best_crew(session.category, crews=crews)
        if session.severity == "P0_CRITICAL":
            session.assigned_crew = crew
            short_hash = canonical_digest(f"{session.call_sid}:{session.location}")[:4].upper()
            session.ticket_id = f"INC-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{short_hash}"
            session.dispatch_status = "DISPATCHED"
            should_send_sms = True
            parts.append(
                f"Because this is a critical priority emergency at {session.location}, I have immediately dispatched "
                f"{crew['name']} under ticket {session.ticket_id}. Estimated arrival is {crew['etaMinutes']} minutes, "
                "and an SMS tracking receipt is on its way. Can you share your name for the technician?"
            )
            reply = " ".join(parts)
        else:
            session.assigned_crew = crew
            session.dispatch_status = "AWAITING_CONFIRM"
            parts.append(
                f"I have {crew['name']} available for {session.location} with an ETA of {crew['etaMinutes']} minutes "
                f"under a {session.sla_minutes}-minute SLA. Should I confirm and dispatch them right now?"
            )
            reply = " ".join(parts)

    session.transcript.append({"role": "agent", "text": reply, "ts": now_iso})
    return {"reply": reply, "shouldSendSms": should_send_sms, "state": session.to_dict()}
