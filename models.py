"""Advisor data models."""

import json
import logging
import re
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum

logger = logging.getLogger(__name__)

# A review note is prose advice. These markers mean the model returned leaked
# machine output instead — a tool call it tried to make, or raw structured
# data. Such a note is dropped (with a WARNING) rather than delivered:
# a malformed review must cost silence, not garbage in the agent's context.
_TOOL_CALL_MARKERS = (
    "<tool_call>",
    "</tool_call>",
    "<function",
    "<parameter",
    "<tool_use",
    "<invoke",
)
MAX_NOTE_CHARS = 1200


def is_malformed_note(note: str) -> bool:
    """True when a note is leaked machine output rather than prose advice."""
    if not note or not note.strip():
        return True
    stripped = note.strip()
    if len(stripped) > MAX_NOTE_CHARS:
        return True
    lowered = stripped.casefold()
    if any(marker in lowered for marker in _TOOL_CALL_MARKERS):
        return True
    # Bare JSON payload — a dict/list serialised straight into the review.
    if stripped[0] in "{[":
        try:
            json.loads(stripped)
            return True
        except (ValueError, TypeError):
            pass
    return False


class Severity(str, Enum):
    NIT = "nit"
    CONCERN = "concern"
    BLOCKER = "blocker"


SEVERITY_RANK = {Severity.NIT: 1, Severity.CONCERN: 2, Severity.BLOCKER: 3}

# Delivery policy, after oh-my-pi's advisor: a delivered concern or blocker
# starts a cooldown of this many completed primary turns, during which further
# concerns reach the agent as asides instead of starting a turn.
IMMUNE_TURNS = 3
# Non-blocker notes accepted per review; blockers are exempt.
MAX_NOTES_PER_REVIEW = 4
# Delivered notes remembered per session for dedupe, and how many of the most
# recent are shown to the (stateless) reviewer so it does not repeat itself.
DELIVERED_HISTORY = 256
PROMPT_HISTORY = 10


@dataclass
class Advice:
    """A single piece of advice with severity."""

    note: str
    severity: Severity = Severity.NIT

    def tag(self) -> str:
        return f"[{self.severity.value.upper()}]"


@dataclass
class TurnDelta:
    """Data about one agent turn."""

    session_id: str
    turn_id: str
    user_message: str
    assistant_response: str
    conversation_history: list  # full message list
    model: str
    # Gateway route key of the reviewed session, captured on the hook's thread:
    # the review worker thread has no session context of its own.
    session_key: str = ""
    # Working directory of the reviewed session (``ctx.session_cwd()``), where
    # WATCHDOG.md is looked up; the gateway's own cwd is shared by all sessions.
    cwd: str = ""
    # The session's boundary generation when the turn ended; a finalize or
    # reset in between bumps it and makes this review's advice stale.
    generation: int = 0


def note_key(note: str) -> str:
    """Dedupe key: NFKC, casefolded, every run of non-alphanumerics one space."""
    return re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", note).casefold()).strip()


def parse_review(text: str) -> list[Advice]:
    """Parse a review into advice; ``nothing to flag`` or empty text is silence."""
    if not text or not text.strip():
        return []

    text = text.strip()

    # Check for silence signal
    if "nothing to flag" in text.lower():
        return []

    parsed: list[Advice] = []

    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        for sev in Severity:
            tag = f"[{sev.value.upper()}]"
            if tag in line:
                note = line.replace(tag, "").strip().strip(":").strip()
                if note and is_malformed_note(note):
                    logger.warning(
                        "Advisor: dropping malformed %s note (%d chars): %.120s",
                        sev.value,
                        len(note),
                        note,
                    )
                elif note:
                    parsed.append(Advice(note=note, severity=sev))
                break

    if not parsed:
        # Unstructured response — a prose reply with substance is a concern,
        # but leaked tool-call or structured output is machine noise, not
        # advice. Drop it so a bad review costs silence, not context.
        if len(text) > 20:
            if is_malformed_note(text):
                logger.warning(
                    "Advisor: dropping malformed unstructured review "
                    "(%d chars): %.120s",
                    len(text),
                    text,
                )
            else:
                parsed.append(Advice(note=text, severity=Severity.CONCERN))

    return parsed


@dataclass
class SessionAdvice:
    """One session's delivery state; in memory, cleared at session boundaries."""

    # note_key -> (note, highest severity delivered), oldest first
    delivered: OrderedDict = field(default_factory=OrderedDict)
    # Notes waiting to ride along with the session's next turn (no turn of their own)
    asides: list[Advice] = field(default_factory=list)
    # Completed primary turns left in which concerns are downgraded to asides
    cooldown: int = 0

    def admit(self, advice: list[Advice]) -> list[Advice]:
        """Drop repeats at equal or lower severity and cap non-blockers per review.

        A repeat at a higher severity stays eligible (nit -> concern -> blocker).
        """
        admitted: list[Advice] = []
        non_blockers = 0
        for item in sorted(advice, key=lambda a: -SEVERITY_RANK[a.severity]):
            key = note_key(item.note)
            if not key:
                continue
            seen = self.delivered.get(key)
            if seen is not None and SEVERITY_RANK[item.severity] <= SEVERITY_RANK[seen[1]]:
                continue
            if item.severity != Severity.BLOCKER:
                if non_blockers >= MAX_NOTES_PER_REVIEW:
                    continue
                non_blockers += 1
            self.delivered[key] = (item.note, item.severity)
            self.delivered.move_to_end(key)
            admitted.append(item)
        while len(self.delivered) > DELIVERED_HISTORY:
            self.delivered.popitem(last=False)
        return admitted

    def route(self, advice: list[Advice], *, can_interrupt: bool = True) -> list[Advice]:
        """Return the notes to inject now (starting a turn), or [] when they wait as asides.

        A blocker always interrupts; a concern interrupts unless the cooldown is
        running; a nit never does. An interrupting review carries every pending
        aside with it, and starts the cooldown. Without a way to interrupt
        (no session key), everything waits as an aside.
        """
        if not advice:
            return []
        interrupting = can_interrupt and any(
            a.severity == Severity.BLOCKER or (a.severity == Severity.CONCERN and self.cooldown == 0)
            for a in advice
        )
        if not interrupting:
            self.asides.extend(advice)
            return []
        notes = sorted(self.asides + advice, key=lambda a: -SEVERITY_RANK[a.severity])
        self.asides = []
        self.cooldown = IMMUNE_TURNS
        return notes

    def interrupt_failed(self, notes: list[Advice]) -> None:
        """The injection was refused: keep the notes as asides and undo the cooldown."""
        self.asides = notes + self.asides
        self.cooldown = 0

    def take_asides(self) -> list[Advice]:
        notes = sorted(self.asides, key=lambda a: -SEVERITY_RANK[a.severity])
        self.asides = []
        return notes

    def turn_completed(self) -> None:
        if self.cooldown:
            self.cooldown -= 1

    def recent_notes(self) -> list[tuple[str, Severity]]:
        return list(self.delivered.values())[-PROMPT_HISTORY:]


@dataclass
class AdvisorState:
    """Persistent settings for the advisor plugin."""

    enabled: bool = False
    # Per-advisor model override — empty means inherit primary model
    model: str = ""
    provider: str = ""

    def serialize(self) -> dict:
        return {
            "enabled": self.enabled,
            "model": self.model,
            "provider": self.provider,
        }

    @classmethod
    def deserialize(cls, data: dict) -> "AdvisorState":
        return cls(
            enabled=data.get("enabled", True),
            model=data.get("model", ""),
            provider=data.get("provider", ""),
        )
