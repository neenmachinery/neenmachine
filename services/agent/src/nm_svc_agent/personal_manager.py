"""Structured people and commitments store in agent.db (NM-267).

This module is the single seam for structured operational records (people,
commitments, and the identity-ready schema for a later email slice). It owns
schema initialization, strict input validation, SQLite transactions,
compare-and-set optimistic concurrency, and deletion/cascade semantics.

Narrative context stays in zeta memory; raw source text and sensitive
third-party content (phone/contact identifiers, email addresses, postal
addresses, exact locations, credentials, medical/financial facts, and sensitive
profiles) do not belong in this store.

All structured free text is checked against one bounded, normalized inspection
form. Only the original display text (with existing outer trimming) is stored;
name/alias fields additionally require concise name-like formatting.
Residual limit: deterministic local patterns cannot perform general semantic
classification, so heavily paraphrased or coded sensitive prose without
recognizable markers, numbers, labels, or vocabulary can still evade local
checks; prompt rules (S2) and operator review (S4) remain complementary layers.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from unicodedata import category, normalize
from uuid import UUID

from nm_core.cron import schedule_zone
from nm_core.db import connect, transaction

# Field and collection bounds.
MAX_PEOPLE = 1000
MAX_COMMITMENTS = 5000
MAX_DISPLAY_NAME_CHARS = 120
MAX_DISPLAY_NAME_BYTES = 360
MAX_ALIAS_CHARS = 120
MAX_ALIAS_BYTES = 360
MAX_ALIASES = 10
MAX_SUMMARY_CHARS = 500
MAX_SUMMARY_BYTES = 1500
MAX_SEARCH_CHARS = 120
MAX_SEARCH_BYTES = 360
MIN_BIRTHDAY_YEAR = 1900
MAX_BIRTHDAY_YEAR = 2100
MIN_CONTACT_INTERVAL_DAYS = 7
MAX_CONTACT_INTERVAL_DAYS = 730
MIN_SNOOZE_DAYS = 1
MAX_SNOOZE_DAYS = 365
DEFAULT_REVIEW_DAYS = 7
COMMITMENT_RETENTION_DAYS = 90
COMMITMENT_RETENTION = timedelta(days=COMMITMENT_RETENTION_DAYS)
_DELETE_CHUNK = 400

# Bounded list defaults so model-facing reads never expose excess data.
DEFAULT_LIST_LIMIT = 20
MCP_MAX_LIST_LIMIT = 30
HTTP_MAX_LIST_LIMIT = 100
DETAIL_COMMITMENTS_LIMIT = 20

MAX_VERSION = 2**63 - 1
MAX_OFFSET = 2**31 - 1

DIRECTIONS = frozenset({"operator_to_person", "person_to_operator"})
COMMITMENT_STATUSES = frozenset({"active", "completed", "canceled"})
LIST_STATUSES = COMMITMENT_STATUSES | {"all"}
SOURCE_CHANNELS = frozenset({"web", "imessage", "email", "operator"})
LEAP_DAY_POLICIES = frozenset({"march_1", "february_28"})

# Deterministic reminder stages emitted by `due(now)` (NM-267 S3).
_DATED_COMMITMENT_STAGES: tuple[tuple[str, int], ...] = (
    ("commitment_due_7d", -7),
    ("commitment_due_1d", -1),
    ("commitment_due_day", 0),
    ("commitment_overdue_3d", 3),
)
REMINDER_STAGES = frozenset(
    {
        *(stage for stage, _ in _DATED_COMMITMENT_STAGES),
        "commitment_review",
        "birthday_14d",
        "birthday_2d",
        "birthday_day",
        "contact_7d",
        "contact_lapsed",
    }
)

RETAINED_STORES = (
    "zeta_memory_history",
    "transcript",
    "message_outbox",
    "activity_trace",
    "sqlite_backups",
)
_PERSON_RETENTION_NOTE = (
    "Structured person and linked commitment rows were deleted. "
    "Zeta memory entries and history, conversation transcripts, sent message "
    "outbox rows, activity traces, and older SQLite backups follow separate retention."
)
_COMMITMENT_RETENTION_NOTE = (
    "Structured commitment row was deleted. "
    "Zeta memory entries and history, conversation transcripts, sent message "
    "outbox rows, activity traces, and older SQLite backups follow separate retention."
)

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^\d{2}:\d{2}$")
_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})$"
)
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_UNSET = object()

# Structured-text privacy rules: deterministic local patterns and name-like
# field grammar. Patterns stay bounded and avoid nested unbounded quantifiers.
_MAX_NAME_DIGITS = 4
_MAX_NAME_TOKENS = 8

# Only lookalikes for ASCII marker letters and contact/token separators. Keep
# case for shape checks. This is not a transliteration or a Unicode-wide map.
_INSPECTION_LOOKALIKES = str.maketrans(
    {
        "А": "A",
        "а": "a",
        "В": "B",
        "С": "C",
        "с": "c",
        "ԁ": "d",
        "Е": "E",
        "е": "e",
        "һ": "h",
        "І": "I",
        "і": "i",
        "Ј": "J",
        "ј": "j",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "о": "o",
        "Р": "P",
        "р": "p",
        "Ѕ": "S",
        "ѕ": "s",
        "Т": "T",
        "Х": "X",
        "х": "x",
        "у": "y",
        "Α": "A",
        "Β": "B",
        "Ε": "E",
        "Η": "H",
        "Ι": "I",
        "ι": "i",
        "Κ": "K",
        "Μ": "M",
        "Ν": "N",
        "Ο": "O",
        "ο": "o",
        "Ρ": "P",
        "ρ": "p",
        "Τ": "T",
        "Χ": "X",
        "\u2010": "-",
        "\u2212": "-",
    }
)
_NAME_FORBIDDEN_CHARS = frozenset('@:;=<>[]{}\\|`$€£¥#"“”«»/?!')
_NAME_URL_RE = re.compile(
    r"(?i)(?:https?://|www\.|\b[A-Za-z0-9-]{2,}\."
    r"(?:com|org|net|edu|gov|io|co|ai|app|dev|me|uk|ca|de|fr|invalid|example|test)\b)"
)

_EMAIL_PATTERNS = (
    re.compile(
        r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}\b"
    ),
    re.compile(r"(?i)\bmailto:"),
    re.compile(
        r"(?i)\b[A-Za-z0-9._%+-]{1,64}\s*(?:\[at\]|\(at\))\s*"
        r"[A-Za-z0-9.-]+\s*(?:\[dot\]|\(dot\)|\.)\s*[A-Za-z]{2,24}\b"
    ),
    re.compile(r"(?i)\be-?mail(?:\s+address)?\s*(?::|=|\bis\b)\s*\S+"),
)

_PHONE_CONTACT_PATTERNS = (
    re.compile(r"(?i)\b(?:tel|sms|facetime|whatsapp|tg|sgnl|callto):"),
    re.compile(r"(?<![A-Za-z0-9])\+\s*\d(?:[\s().-]{0,3}\d){6,14}(?!\d)"),
    re.compile(
        r"(?<![A-Za-z0-9])(?:\+?1[\s.-]?)?\(\d{2,4}\)[\s.-]?\d{3,4}[\s.-]?\d{3,4}(?!\d)"
    ),
    re.compile(
        r"(?<![A-Za-z0-9-])(?:\+?1[\s.-])?\d{3}[\s.-]\d{3}[\s.-]\d{4}(?![A-Za-z0-9-])"
    ),
    re.compile(r"(?<![A-Za-z0-9-])\d{3}[-.]\d{4}(?![A-Za-z0-9-])"),
    re.compile(
        r"(?<![A-Za-z0-9-])00\d{1,3}[\s.-]\d{2,4}[\s.-]\d{3,4}(?:[\s.-]\d{3,4})?(?!\d)"
    ),
    re.compile(r"(?<![A-Za-z0-9-])\d{10,15}(?![A-Za-z0-9-])"),
    re.compile(
        r"(?i)\b(?:phone|tel|telephone|mobile|cell|fax|whatsapp|signal|telegram|"
        r"imessage|sms|wechat|discord|slack)\s*(?:number|no\.?|#|id|handle)?\s*"
        r"(?::|=|\bis\b)\s*[+@#A-Za-z0-9._()-]{3,}"
    ),
    re.compile(
        r"(?i)\b(?:phone|tel|telephone|mobile|cell|fax)\s*(?:number|no\.?|#)?\s+"
        r"\+?\d[\d\s().-]{5,}"
    ),
    re.compile(r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9_][A-Za-z0-9._-]{1,63}\b"),
    re.compile(
        r"(?i)(?:https?://|www\.)(?:t\.me|wa\.me|signal\.me|linkedin\.com/in|"
        r"instagram\.com|x\.com|twitter\.com|facebook\.com|venmo\.com|"
        r"paypal\.me|cash\.app)/\S+"
    ),
)

_STREET_RE = re.compile(
    r"(?i)\b(\d{1,6}[A-Za-z]?(?:-\d{1,5})?)\s+"
    r"([A-Za-z0-9'.-]+(?:\s+[A-Za-z0-9'.-]+){0,2})\s+"
    r"(street|st|avenue|ave|boulevard|blvd|road|rd|drive|dr|lane|ln|"
    r"court|ct|place|pl|terrace|ter|parkway|pkwy|circle|cir|way|"
    r"highway|hwy|trail|trl|square|sq|alley|aly|plaza|plz|crescent|cres)\b\.?"
)
_STREET_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "of",
        "to",
        "for",
        "in",
        "on",
        "at",
        "by",
        "with",
        "from",
        "about",
        "into",
        "over",
        "under",
        "and",
        "or",
        "but",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "my",
        "your",
        "our",
        "their",
        "his",
        "her",
        "its",
        "this",
        "that",
        "these",
        "those",
        "all",
        "some",
        "more",
        "few",
        "per",
        "via",
        "after",
        "before",
        "during",
        "until",
    }
)
_LOCATION_PATTERNS = (
    re.compile(r"(?i)\bP\.?\s*O\.?\s*Box\s+\d+\b"),
    re.compile(
        r"(?i)\b(?:(?:apt\.?|apartment|suite|ste\.?|flat)\s*#?\s*[A-Za-z0-9-]{1,8}|"
        r"unit\s*(?:#\s*[A-Za-z0-9-]{1,8}|\d+[A-Za-z]))\b"
    ),
    re.compile(
        r"(?i)\b[A-Za-z][A-Za-z .'-]{1,30},\s*"
        r"(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|"
        r"MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|"
        r"VA|WA|WV|WI|WY|DC)\s+\d{5}(?:-\d{4})?\b"
    ),
    re.compile(r"(?<![A-Za-z0-9-])\d{5}-\d{4}(?![A-Za-z0-9-])"),
    re.compile(r"(?i)\b(?:zip|postal)\s*(?:code)?\s*[:=#]?\s*\d{5}(?:-\d{4})?\b"),
    re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s+\d[A-Z]{2}\b"),
    re.compile(r"\b[ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z]\s?\d[ABCEGHJ-NPRSTV-Z]\d\b"),
    re.compile(
        r"(?i)\b(?:home\s+address|street\s+address|mailing\s+address|"
        r"postal\s+address|address|lives\s+at|located\s+at|location|gps|"
        r"coordinates?|lat(?:itude)?|lon(?:gitude)?|zip\s*code|postal\s*code)"
        r"\s*(?::|=|\bis\b)\s*\S+"
    ),
    re.compile(
        r"(?i)\b(?:lives\s+at|(?:(?:home|street|mailing|postal)\s+)?address)\s+\d+\b"
    ),
    re.compile(
        r"(?<![A-Za-z0-9.-])-?(?:[1-8]?\d\.\d{2,}|90\.0{2,})\s*[,;]\s*"
        r"-?(?:1[0-7]\d\.\d{2,}|[1-9]?\d\.\d{2,}|180\.0{2,})(?![A-Za-z0-9.])"
    ),
    re.compile(
        r"(?<![A-Za-z0-9.-])-?(?:[1-8]?\d\.\d{3,}|90\.0{3,})\s+"
        r"-?(?:1[0-7]\d\.\d{3,}|[1-9]?\d\.\d{3,}|180\.0{3,})(?![A-Za-z0-9.])"
    ),
    re.compile(
        r"(?i)\b\d{1,2}(?:\.\d+)?\s*°?\s*[NS]\b[\s,;]+\d{1,3}(?:\.\d+)?\s*°?\s*[EW]\b"
    ),
    re.compile(r"""\b\d{1,3}°\s*\d{1,2}['′]\s*\d{1,2}(?:\.\d+)?["″]?\s*[NSEW]\b"""),
    re.compile(
        r"(?i)(?:\bgeo:-?\d|(?:maps\.google\.|maps\.apple\.|goo\.gl/maps|openstreetmap\.org))"
    ),
)

_RAW_SOURCE_PATTERNS = (
    re.compile(
        r"\[\d{1,2}:\d{2}(?::\d{2})?(?:\s*[APap][Mm])?\]|"
        r"\[\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?\]"
    ),
    re.compile(
        r"(?i)\[(?:in reply to|tapback|channel event|transcript|raw|email|"
        r"message|sms|imessage|chat|voice note|forwarded|quoted|speaker|user|"
        r"assistant|operator)\b[^\]]*\]"
    ),
    re.compile(
        r"(?i)(?:^|\s)(?:from|sent|subject|reply-to|message-id|return-path)\s*:\s*\S+"
    ),
    re.compile(r"(?i)^(?:to|cc|bcc|date|re|fwd|fw)\s*:\s*\S+"),
    re.compile(
        r"(?i)-----\s*(?:original|forwarded)\s+message\s*-----|"
        r"\bbegin\s+forwarded\s+message\b|\bon\s+[^:]{3,60}\s+wrote\s*:"
    ),
    re.compile(
        r"(?i)\b(?:transcript|raw[ _-]?text|raw[ _-]?message|raw[ _-]?email|"
        r"email[ _-]?body|message[ _-]?body|chat[ _-]?log|verbatim|"
        r"direct[ _-]?quote|quoted[ _-]?message|original[ _-]?message|"
        r"source[ _-]?text)\s*(?::|=|\bis\b)"
    ),
    re.compile(
        r"(?i)(?:^|[|;]\s*)(?:user|assistant|operator|sender|recipient|speaker\s*\d*)\s*:\s*\S+"
    ),
    re.compile(
        r"(?i)\b(?:imessage|sms|text|email|message|dm|chat|voicemail)\s+from\s+[^:]{1,40}:\s*\S+"
    ),
    re.compile(r"(?i)\bsent\s+from\s+my\s+(?:iphone|ipad|mac|android|mobile)\b"),
    re.compile(r"^>+\s*\S|```|^(?:\{.*\}|\[.*\])$"),
    re.compile(r"""^(?:"[^"]{2,}"|'[^']{2,}'|“[^”]{2,}”|‘[^’]{2,}’)$"""),
    re.compile(
        r"""(?i)\b(?:wrote|texted|emailed|messaged|replied|quoted|said)\s*"""
        r"""(?::\s*\S+|\s+["'“][^"'”]{3,}["'”])"""
    ),
)

_MEDICAL_PATTERNS = (
    re.compile(r"(?i)\b\d+(?:\.\d+)?\s*(?:mg(?:/dl)?|mcg|mmhg|mmol/l)\b"),
    re.compile(
        r"(?i)\b(?:blood\s+pressure|bp)\s*(?::|=|\bis\b)?\s*\d{2,3}\s*/\s*\d{2,3}\b|"
        r"\bblood\s+type\s*(?::|=|\bis\b)?\s*(?:AB|A|B|O)[+-]?\b"
    ),
    # Require a clinical value, status, or treatment context, not a topic word.
    re.compile(
        r"(?i)\b(?:diagnosis|prognosis|allerg(?:y|ies)|symptoms?|prescription|dosage|"
        r"medications?|health\s+(?:condition|history|profile)|"
        r"patient\s+(?:id|number|record|chart|history))\b\s*(?::|=|\bis\b)\s*\w"
    ),
    re.compile(r"(?i)\b(?:diagnosis|allergy)\s+(?:pending|follow[ -]?up)\b"),
    re.compile(r"(?i)\b(?:diagnosed\s+with|allergic\s+to|hospitalized\s+for)\s+\w"),
    re.compile(
        r"(?i)\b(?:after\s+(?:[\w-]+\s+){0,2}surgery|"
        r"(?:pick\s+up|collect)\s+(?:[\w-]+\s+){0,2}prescription\s+refill)\b"
    ),
)

_FINANCIAL_SENSITIVE_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9-])\d{3}-\d{2}-\d{4}(?![A-Za-z0-9-])"),
    re.compile(
        r"(?<![A-Za-z0-9-])(?:\d{4}[\s-]){3}\d{3,4}(?![A-Za-z0-9-])|"
        r"(?<![A-Za-z0-9-])\d{4}[\s-]\d{6}[\s-]\d{5}(?![A-Za-z0-9-])"
    ),
    re.compile(r"\b[A-Z]{2}\d{2}(?:[\s-]?[A-Z0-9]{4}){2,7}\b"),
    re.compile(
        r"(?i)(?:[$€£¥]\s*\d[\d,]*(?:\.\d{1,2})?(?:\s*[kmb]\b)?|"
        r"\b\d[\d,]*(?:\.\d{1,2})?\s*(?:[kmb]\s*)?"
        r"(?:usd|eur|gbp|cad|aud|chf|jpy|btc|eth|dollars|euros|pounds)\b)"
    ),
    # Financial labels need a value; a discussion of income or credit is fine.
    re.compile(
        r"(?i)\b(?:ssn|social\s+security(?:\s+number)?|itin|ein|tax\s+id|"
        r"routing(?:\s+(?:number|no\.?))?|account(?:\s+(?:number|no\.?|balance))?|"
        r"acct|(?:card\s+number|cvv|cvc|pin\s+code)|credit\s+(?:score|limit)|fico|"
        r"(?:bank|loan)\s+balance|net\s+worth|salary|income|debt)"
        r"(?:\s*[:=#]\s*|\s+(?:is\s+)?)\d"
    ),
    re.compile(
        r"(?i)\b(?:political\s+(?:party|affiliation|views?|leaning)|"
        r"religious\s+(?:affiliation|views?|beliefs?)|sexual\s+orientation|"
        r"intimate\s+(?:life|profile|relationship|details?)|"
        r"dating\s+(?:history|profile)|"
        r"relationship\s+(?:score|strength|rating|tier)|"
        r"intimacy\s+(?:score|level)|sentiment\s+(?:score|rating|analysis)|"
        r"criminal\s+record|arrest\s+record|immigration\s+status|visa\s+status|"
        r"citizenship\s+status|"
        r"(?:profile|dossier|background\s+check|personality\s+type|mbti|enneagram|"
        r"religion|politics|ethnicity|nationality|citizenship|marital\s+status|"
        r"relationship\s+status)\s*(?::|=|\bis\b))"
    ),
)

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS people (
        id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        aliases_json TEXT NOT NULL DEFAULT '[]',
        birthday_month INTEGER,
        birthday_day INTEGER,
        birthday_year INTEGER,
        last_contact_at TEXT,
        last_contact_source TEXT,
        contact_interval_days INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        CHECK ((birthday_month IS NULL) = (birthday_day IS NULL)),
        CHECK (birthday_year IS NULL OR birthday_month IS NOT NULL),
        CHECK (birthday_month IS NULL OR birthday_month BETWEEN 1 AND 12),
        CHECK (birthday_day IS NULL OR birthday_day BETWEEN 1 AND 31),
        CHECK (birthday_year IS NULL OR birthday_year BETWEEN 1900 AND 2100),
        CHECK ((last_contact_at IS NULL) = (last_contact_source IS NULL)),
        CHECK (last_contact_source IS NULL OR last_contact_source IN ('web','imessage','email','operator')),
        CHECK (contact_interval_days IS NULL OR contact_interval_days BETWEEN 7 AND 730),
        CHECK (version >= 1)
    )""",
    """CREATE TABLE IF NOT EXISTS commitments (
        id TEXT PRIMARY KEY,
        person_id TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE,
        direction TEXT NOT NULL CHECK (direction IN ('operator_to_person','person_to_operator')),
        summary TEXT NOT NULL,
        due_at TEXT,
        review_on TEXT,
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','completed','canceled')),
        source_channel TEXT NOT NULL CHECK (source_channel IN ('web','imessage','email','operator')),
        source_event_id TEXT,
        completed_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        CHECK (version >= 1),
        CHECK ((status = 'completed') = (completed_at IS NOT NULL))
    )""",
    # No foreign key: deleting the record must not release its UUID.
    """CREATE TABLE IF NOT EXISTS personal_create_ids (
        family TEXT NOT NULL CHECK (family IN ('people', 'commitments')),
        id TEXT NOT NULL,
        PRIMARY KEY (family, id)
    ) WITHOUT ROWID""",
    # Identity-ready schema reserved for the later email slice (S6); no contact
    # values are accepted or stored in S1.
    """CREATE TABLE IF NOT EXISTS contact_identities (
        id TEXT PRIMARY KEY,
        person_id TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('email')),
        normalized_value TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(kind, normalized_value)
    )""",
    "CREATE INDEX IF NOT EXISTS commitments_person ON commitments(person_id)",
    "CREATE INDEX IF NOT EXISTS commitments_status_due ON commitments(status, due_at, review_on)",
    "CREATE INDEX IF NOT EXISTS contact_identities_person ON contact_identities(person_id)",
)

_PERSON_CREATE_FIELDS = frozenset(
    {
        "display_name",
        "aliases",
        "birthday_month",
        "birthday_day",
        "birthday_year",
        "last_contact_at",
        "contact_interval_days",
    }
)
_PERSON_UPDATE_FIELDS = _PERSON_CREATE_FIELDS
_COMMITMENT_CREATE_FIELDS = frozenset(
    {"person_id", "person_name", "direction", "summary", "due_at", "review_on"}
)
_COMMITMENT_UPDATE_FIELDS = frozenset(
    {"summary", "direction", "due_at", "review_on", "snooze_days", "status"}
)
_COMMITMENT_LIST_FIELDS = frozenset(
    {
        "person_id",
        "person_name",
        "status",
        "direction",
        "due_before",
        "review_before",
        "limit",
        "offset",
    }
)


class PersonalManagerError(Exception):
    """Safe, stable domain or validation failure.

    `code` is one of: invalid_params, invalid_date, text_too_long,
    unsupported_control, prohibited_content, ambiguous_target, not_found,
    conflict, invalid_state, limit, create_id_consumed. `detail` never echoes third-party content.
    """

    def __init__(
        self, code: str, detail: str, *, issues: tuple[dict[str, str], ...] = ()
    ):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.issues = issues


@dataclass(frozen=True, slots=True)
class PreparedChange:
    """Validated write ready to execute atomically in `apply_change`."""

    op: str
    payload: dict[str, Any]
    expected_version: int | None
    source_channel: str
    source_event_id: str | None
    now: datetime | None


@dataclass(frozen=True, slots=True)
class ReminderSignal:
    """Deterministic, PII-free due reminder signal returned by `due(now)`."""

    record_type: Literal["person", "commitment"]
    record_id: str
    record_version: int
    stage: str
    external_id: str
    occurrence: int | None = None

    def activity_extra(self) -> dict[str, Any]:
        """Generic PII-free activity `extra` containing only approved fields."""
        return {
            "record_type": self.record_type,
            "record_id": self.record_id,
            "record_version": self.record_version,
            "stage": self.stage,
        }


def initialize() -> None:
    """Create personal-manager tables and indexes in agent.db (idempotent, additive)."""
    with closing(connect("agent")) as db, transaction(db, write=True):
        for statement in _SCHEMA:
            db.execute(statement)
        # Adopt still-live UUIDs from a previous writer, including after a rollback.
        for family in ("people", "commitments"):
            db.executemany(
                "INSERT OR IGNORE INTO personal_create_ids (family, id) VALUES (?, ?)",
                (
                    (family, row[0])
                    for row in db.execute(
                        f"SELECT id FROM {family} WHERE length(id)=36"
                    )
                    if _is_create_uuid(row[0])
                ),
            )


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise PersonalManagerError(
            "invalid_date", "Reference time must be timezone-aware."
        )
    return now.astimezone(UTC)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds")


def _local_today(now: datetime) -> date:
    return now.astimezone(schedule_zone()).date()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(12)}"


def _param_error(
    path: str, message: str, *, detail: str | None = None
) -> PersonalManagerError:
    return PersonalManagerError(
        "invalid_params",
        detail or message,
        issues=({"path": path[:96], "message": message[:160]},),
    )


def _check_keys(
    mapping: dict[str, Any],
    allowed: frozenset[str],
    *,
    required: frozenset[str] = frozenset(),
) -> None:
    missing = sorted(required - mapping.keys())
    extra = sorted(mapping.keys() - allowed)
    if not missing and not extra:
        return
    issues: list[dict[str, str]] = [
        {"path": f"params.{key}", "message": "Field required."} for key in missing[:8]
    ]
    if extra and len(issues) < 8:
        issues.append({"path": "params", "message": "Remove fields not in the schema."})
    detail = (
        f"Missing required field: {missing[0]}."
        if missing
        else "Unexpected field not in schema."
    )
    raise PersonalManagerError("invalid_params", detail, issues=tuple(issues))


def _check_no_controls(value: str, field: str) -> None:
    if any(category(ch) in _FORBIDDEN_CATEGORIES for ch in value):
        raise PersonalManagerError(
            "unsupported_control",
            f"{field} contains unsupported control or invisible characters.",
        )


# Admit ordinary prose, not credentials. A scheme word alone is not evidence
# of authentication; require a label, private-key header, or known token shape.
_CREDENTIAL_LABEL = (
    r"(?:password|passwd|pwd|passcode|passphrase|api[ _-]?key|secret(?:[ _-]key)?|"
    r"(?:access[ _-])?token|credentials?|private[ _-]key|recovery[ _-]code|"
    r"seed[ _-]phrase|2fa[ _-]code)"
)
_CREDENTIAL_VALUE = r"""(?:"[^"\n]+"|'[^'\n]+'|[^\s"';&|]+)"""
_CREDENTIAL_PATTERNS = (
    re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}"
        r"|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}"
        r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|glpat-[A-Za-z0-9_-]{20,})"
    ),
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
    re.compile(r"(?i)\bauthorization\s*:\s*" + _CREDENTIAL_VALUE),
    re.compile(r"://[^/\s:@]+:[^/\s@]+@"),
    re.compile(r"(?i)[?&](?:key|sig|signature)=" + _CREDENTIAL_VALUE),
    re.compile(
        rf"(?i)(?<![\w-])(?:[a-z0-9]+[_-])*{_CREDENTIAL_LABEL}[\"']?"
        rf"(?:\s*[:=]\s*|\s*\bis\b\s+){_CREDENTIAL_VALUE}"
    ),
    re.compile(rf"(?i)(?<![\w-])--?{_CREDENTIAL_LABEL}(?:=|\s+){_CREDENTIAL_VALUE}"),
)


def _has_credential(text: str) -> bool:
    return _matches_any(_CREDENTIAL_PATTERNS, text)


def _has_street_address(text: str) -> bool:
    for match in _STREET_RE.finditer(text):
        words = [word.strip(".").casefold() for word in match.group(2).split()]
        if words and not any(word in _STREET_STOPWORDS for word in words):
            return True
    return False


def _matches_any(patterns: tuple[re.Pattern[str], ...], text: str) -> bool:
    return any(pattern.search(text) for pattern in patterns)


_PRIVACY_RULES: tuple[tuple[Callable[[str], bool], str], ...] = (
    (
        lambda text: _matches_any(_EMAIL_PATTERNS, text),
        "{field} cannot include email addresses.",
    ),
    (
        lambda text: _matches_any(_PHONE_CONTACT_PATTERNS, text),
        "{field} cannot include phone numbers or contact identifiers.",
    ),
    (
        lambda text: (
            _has_street_address(text) or _matches_any(_LOCATION_PATTERNS, text)
        ),
        "{field} cannot include postal addresses or exact locations.",
    ),
    (
        lambda text: _matches_any(_RAW_SOURCE_PATTERNS, text),
        "{field} cannot include raw source text or transcript markers.",
    ),
    (
        lambda text: _matches_any(_MEDICAL_PATTERNS, text),
        "{field} cannot include medical facts or health profiles.",
    ),
    (
        lambda text: (
            _has_credential(text) or _matches_any(_FINANCIAL_SENSITIVE_PATTERNS, text)
        ),
        "{field} cannot include financial, credential, or sensitive profile data.",
    ),
)


def _validate_name_shape(text: str, field: str) -> None:
    if (
        not any(ch.isalpha() for ch in text)
        or any(ch in _NAME_FORBIDDEN_CHARS for ch in text)
        or text.count(",") > 1
        or sum(ch.isdigit() for ch in text) > _MAX_NAME_DIGITS
        or len(text.split()) > _MAX_NAME_TOKENS
        or _NAME_URL_RE.search(text) is not None
    ):
        raise PersonalManagerError(
            "prohibited_content",
            f"{field} must be a concise name or alias without prohibited formatting.",
        )


def _inspection_form(text: str) -> str:
    """Build the privacy-only form of text already bounded by _clean_text."""
    return normalize("NFKC", text).translate(_INSPECTION_LOOKALIKES).strip()


def _validate_structured_text(text: str, field: str, *, kind: str) -> None:
    """Enforce deterministic structured-store privacy rules without echoing input."""
    inspection = _inspection_form(text)
    for check, template in _PRIVACY_RULES:
        if check(inspection):
            raise PersonalManagerError(
                "prohibited_content", template.format(field=field)
            )
    if kind == "name":
        _validate_name_shape(inspection, field)


def _clean_text(
    value: Any,
    field: str,
    *,
    max_chars: int,
    max_bytes: int,
    allow_empty: bool = False,
    kind: str = "summary",
) -> str:
    if type(value) is not str:
        raise _param_error(f"params.{field}", f"{field} must be a string.")
    # Guard against huge inputs before per-character scanning.
    if len(value) > max_chars * 4:
        _check_no_controls(value[: max_chars * 4], field)
        raise PersonalManagerError(
            "text_too_long", f"{field} exceeds {max_chars} characters."
        )
    _check_no_controls(value, field)
    cleaned = value.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise _param_error(f"params.{field}", f"{field} must not be blank.")
    if len(cleaned) > max_chars:
        raise PersonalManagerError(
            "text_too_long", f"{field} exceeds {max_chars} characters."
        )
    if len(cleaned.encode("utf-8")) > max_bytes:
        raise PersonalManagerError(
            "text_too_long", f"{field} exceeds {max_bytes} UTF-8 bytes."
        )
    _validate_structured_text(cleaned, field, kind=kind)
    return cleaned


def _clean_name(value: Any, field: str = "display_name") -> str:
    return _clean_text(
        value,
        field,
        max_chars=MAX_DISPLAY_NAME_CHARS,
        max_bytes=MAX_DISPLAY_NAME_BYTES,
        kind="name",
    )


def _clean_summary(value: Any, field: str = "summary") -> str:
    return _clean_text(
        value,
        field,
        max_chars=MAX_SUMMARY_CHARS,
        max_bytes=MAX_SUMMARY_BYTES,
        kind="summary",
    )


def _clean_search(value: Any) -> str | None:
    return (
        _clean_text(
            value,
            "q",
            max_chars=MAX_SEARCH_CHARS,
            max_bytes=MAX_SEARCH_BYTES,
            allow_empty=True,
            kind="search",
        )
        or None
    )


def _clean_id(value: Any, field: str = "id") -> str:
    if type(value) is not str:
        raise _param_error(f"params.{field}", f"{field} must be a string.")
    _check_no_controls(value, field)
    if not _ID_RE.fullmatch(value):
        raise _param_error(f"params.{field}", f"{field} must be an opaque identifier.")
    return value


def _clean_int(
    value: Any, field: str, *, lo: int, hi: int, code: str = "invalid_params"
) -> int:
    if type(value) is not int:
        raise _param_error(f"params.{field}", f"{field} must be an integer.")
    if not lo <= value <= hi:
        msg = f"{field} must be between {lo} and {hi}."
        if code == "invalid_params":
            raise _param_error(f"params.{field}", msg)
        raise PersonalManagerError(code, msg)
    return value


def _clean_version(value: Any, field: str = "expected_version") -> int:
    if value is None:
        raise _param_error(f"params.{field}", f"{field} is required.")
    return _clean_int(value, field, lo=1, hi=MAX_VERSION)


def _clean_aliases(value: Any) -> list[str]:
    if type(value) is not list:
        raise _param_error("params.aliases", "aliases must be an array of strings.")
    if len(value) > MAX_ALIASES:
        raise _param_error(
            "params.aliases", f"aliases may contain at most {MAX_ALIASES} entries."
        )
    seen: set[str] = set()
    cleaned: list[str] = []
    for index, item in enumerate(value):
        alias = _clean_text(
            item,
            f"aliases[{index}]",
            max_chars=MAX_ALIAS_CHARS,
            max_bytes=MAX_ALIAS_BYTES,
            kind="name",
        )
        folded = alias.casefold()
        if folded not in seen:
            seen.add(folded)
            cleaned.append(alias)
    return cleaned


def _validate_birthday_parts(
    month: int | None, day: int | None, year: int | None
) -> tuple[int | None, int | None, int | None]:
    if (month is None) != (day is None):
        raise PersonalManagerError(
            "invalid_date", "birthday_month and birthday_day must be set together."
        )
    if year is not None and month is None:
        raise PersonalManagerError(
            "invalid_date", "birthday_year requires birthday_month and birthday_day."
        )
    if month is None:
        return None, None, None
    assert day is not None
    # Use a leap year (2000) when year is omitted so Feb 29 is valid without a year.
    check_year = 2000 if year is None else year
    try:
        date(check_year, month, day)
    except ValueError:
        raise PersonalManagerError(
            "invalid_date", "Invalid calendar date for birthday."
        ) from None
    return month, day, year


def birthday_occurrence(
    month: int, day: int, year: int, *, leap_day_policy: str = "march_1"
) -> date:
    """Calendar occurrence of a birthday in `year` under the leap-day policy.

    Default policy maps February 29 in non-leap years to March 1 (or February 28
    when `leap_day_policy == "february_28"`).
    """
    if leap_day_policy not in LEAP_DAY_POLICIES:
        raise PersonalManagerError("invalid_params", "Unsupported leap_day_policy.")
    _validate_birthday_parts(month, day, None)
    _clean_int(
        year, "year", lo=MIN_BIRTHDAY_YEAR, hi=MAX_BIRTHDAY_YEAR, code="invalid_date"
    )
    try:
        return date(year, month, day)
    except ValueError:
        if (month, day) == (2, 29):
            return (
                date(year, 2, 28)
                if leap_day_policy == "february_28"
                else date(year, 3, 1)
            )
        raise PersonalManagerError(
            "invalid_date", "Invalid calendar date for birthday."
        ) from None


def _clean_timestamp(value: Any, field: str) -> str:
    if type(value) is not str:
        raise _param_error(
            f"params.{field}", f"{field} must be an ISO-8601 timestamp string."
        )
    if len(value) > 64:
        raise PersonalManagerError(
            "invalid_date", f"{field} is not a valid aware ISO-8601 timestamp."
        )
    _check_no_controls(value, field)
    if not _TIMESTAMP_RE.fullmatch(value):
        raise PersonalManagerError(
            "invalid_date",
            f"{field} must be an aware ISO-8601 timestamp (e.g. 2026-12-21T15:30:00Z).",
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise PersonalManagerError(
            "invalid_date", f"{field} is not a valid calendar timestamp."
        ) from None
    offset = parsed.utcoffset()
    if (
        parsed.tzinfo is None
        or offset is None
        or not -timedelta(hours=24) < offset < timedelta(hours=24)
    ):
        raise PersonalManagerError(
            "invalid_date", f"{field} must include a valid timezone offset."
        )
    utc = parsed.astimezone(UTC)
    if not MIN_BIRTHDAY_YEAR <= utc.year <= MAX_BIRTHDAY_YEAR:
        raise PersonalManagerError(
            "invalid_date",
            f"{field} year must be between {MIN_BIRTHDAY_YEAR} and {MAX_BIRTHDAY_YEAR}.",
        )
    return _format_utc(utc)


def _clean_date(value: Any, field: str) -> str:
    if type(value) is not str:
        raise _param_error(
            f"params.{field}", f"{field} must be a YYYY-MM-DD date string."
        )
    if len(value) > 32:
        raise PersonalManagerError(
            "invalid_date", f"{field} must be a YYYY-MM-DD calendar date."
        )
    _check_no_controls(value, field)
    if not _DATE_RE.fullmatch(value):
        raise PersonalManagerError(
            "invalid_date", f"{field} must be a YYYY-MM-DD calendar date."
        )
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise PersonalManagerError(
            "invalid_date", f"{field} is not a valid calendar date."
        ) from None
    if not MIN_BIRTHDAY_YEAR <= parsed.year <= MAX_BIRTHDAY_YEAR:
        raise PersonalManagerError(
            "invalid_date",
            f"{field} year must be between {MIN_BIRTHDAY_YEAR} and {MAX_BIRTHDAY_YEAR}.",
        )
    return parsed.isoformat()


def _clean_time(value: Any, field: str) -> tuple[int, int]:
    if type(value) is not str:
        raise _param_error(f"params.{field}", f"{field} must be an HH:MM time string.")
    if len(value) > 16:
        raise PersonalManagerError("invalid_date", f"{field} must be an HH:MM time.")
    _check_no_controls(value, field)
    if not _TIME_RE.fullmatch(value):
        raise PersonalManagerError("invalid_date", f"{field} must be an HH:MM time.")
    hour, minute = int(value[:2]), int(value[3:])
    if hour > 23 or minute > 59:
        raise PersonalManagerError("invalid_date", f"{field} is not a valid wall time.")
    return hour, minute


def _first_valid_after_gap(naive: datetime, zone: Any, post_utc: datetime) -> datetime:
    """First valid UTC minute on or after a DST spring-forward skipped wall time."""
    target = (naive.year, naive.month, naive.day, naive.hour, naive.minute)
    lo = int(naive.replace(tzinfo=zone, fold=1).astimezone(UTC).timestamp()) // 60
    hi = int(post_utc.timestamp()) // 60
    if lo > hi:
        lo, hi = hi, lo
    while lo < hi:
        mid = (lo + hi) // 2
        local = datetime.fromtimestamp(mid * 60, tz=UTC).astimezone(zone)
        if (local.year, local.month, local.day, local.hour, local.minute) >= target:
            hi = mid
        else:
            lo = mid + 1
    return datetime.fromtimestamp(hi * 60, tz=UTC)


def host_local_to_utc(
    ymd: Any,
    hhmm: Any = None,
    *,
    field: str = "date",
    time_field: str = "time",
) -> str:
    """Convert a host-schedule calendar date (and optional HH:MM wall time,
    defaulting to 12:00 noon) in `schedule_zone()` to an aware UTC ISO-8601
    timestamp. Skipped DST times move to the first valid minute; repeated times
    use the first occurrence (`fold=0`)."""
    parsed = date.fromisoformat(_clean_date(ymd, field))
    hour, minute = (12, 0) if hhmm is None else _clean_time(hhmm, time_field)
    zone = schedule_zone()
    naive = datetime(parsed.year, parsed.month, parsed.day, hour, minute)
    utc = naive.replace(tzinfo=zone, fold=0).astimezone(UTC)
    rt = utc.astimezone(zone)
    if (rt.year, rt.month, rt.day, rt.hour, rt.minute) != (
        parsed.year,
        parsed.month,
        parsed.day,
        hour,
        minute,
    ):
        utc = _first_valid_after_gap(naive, zone, utc)
        rt = utc.astimezone(zone)
    if rt.date() != parsed:
        raise PersonalManagerError(
            "invalid_date",
            f"{field} does not exist as a calendar date in the host schedule zone.",
        )
    if not MIN_BIRTHDAY_YEAR <= utc.year <= MAX_BIRTHDAY_YEAR:
        raise PersonalManagerError(
            "invalid_date",
            f"{field} year must be between {MIN_BIRTHDAY_YEAR} and {MAX_BIRTHDAY_YEAR}.",
        )
    return _format_utc(utc)


def _utc_to_host_date(timestamp: str | None, zone: Any) -> str | None:
    if timestamp is None:
        return None
    return _local_timestamp_date(timestamp, zone).isoformat()


def _utc_to_host_time(timestamp: str | None, zone: Any) -> str | None:
    if timestamp is None:
        return None
    local = datetime.fromisoformat(timestamp).astimezone(zone)
    return f"{local.hour:02d}:{local.minute:02d}"


def _enrich_http_person(person: dict[str, Any], zone: Any) -> dict[str, Any]:
    return person | {
        "last_contact_date": _utc_to_host_date(person["last_contact_at"], zone)
    }


def _enrich_http_commitment(commitment: dict[str, Any], zone: Any) -> dict[str, Any]:
    return commitment | {
        "due_date": _utc_to_host_date(commitment["due_at"], zone),
        "due_time": _utc_to_host_time(commitment["due_at"], zone),
    }


def _clean_source(source_channel: Any, source_event_id: Any) -> tuple[str, str | None]:
    if type(source_channel) is not str or source_channel not in SOURCE_CHANNELS:
        raise _param_error("source_channel", "Unsupported source_channel.")
    if source_event_id is None:
        return source_channel, None
    return source_channel, _clean_id(source_event_id, "source_event_id")


def _clean_optional_birthday_field(
    value: Any, field: str, lo: int, hi: int
) -> int | None:
    if value is None:
        return None
    return _clean_int(value, field, lo=lo, hi=hi, code="invalid_date")


def _clean_optional_cadence(value: Any) -> int | None:
    if value is None:
        return None
    return _clean_int(
        value,
        "contact_interval_days",
        lo=MIN_CONTACT_INTERVAL_DAYS,
        hi=MAX_CONTACT_INTERVAL_DAYS,
    )


def _clean_direction(value: Any) -> str:
    if type(value) is not str or value not in DIRECTIONS:
        raise _param_error(
            "params.direction",
            "direction must be operator_to_person or person_to_operator.",
        )
    return value


def _clean_optional_timestamp(value: Any, field: str) -> str | None:
    return None if value is None else _clean_timestamp(value, field)


def _clean_optional_date(value: Any, field: str) -> str | None:
    return None if value is None else _clean_date(value, field)


def _clean_list_status(value: Any) -> str:
    if type(value) is not str or value not in LIST_STATUSES:
        raise _param_error(
            "params.status",
            "status must be active, completed, canceled, or all.",
        )
    return value


def _optional_limit(params: dict[str, Any], max_limit: int) -> int:
    if "limit" not in params:
        return DEFAULT_LIST_LIMIT
    return _clean_int(params["limit"], "limit", lo=1, hi=max_limit)


def _optional_offset(params: dict[str, Any]) -> int:
    if "offset" not in params:
        return 0
    return _clean_int(params["offset"], "offset", lo=0, hi=MAX_OFFSET)


def _clean_person_ref(
    params: dict[str, Any],
    *,
    id_key: str,
    name_key: str,
    required: bool,
) -> tuple[str | None, str | None]:
    has_id = id_key in params
    has_name = name_key in params
    if required and has_id == has_name:
        raise _param_error("params", f"Provide exactly one of {id_key} or {name_key}.")
    if not required and has_id and has_name:
        raise _param_error("params", f"Provide at most one of {id_key} or {name_key}.")
    person_id = _clean_id(params[id_key], id_key) if has_id else None
    person_name = _clean_name(params[name_key], name_key) if has_name else None
    return person_id, person_name


def _person_view(row: Any, active_commitments: int) -> dict[str, Any]:
    return {
        "id": row["id"],
        "display_name": row["display_name"],
        "aliases": json.loads(row["aliases_json"]),
        "birthday_month": row["birthday_month"],
        "birthday_day": row["birthday_day"],
        "birthday_year": row["birthday_year"],
        "last_contact_at": row["last_contact_at"],
        "last_contact_source": row["last_contact_source"],
        "contact_interval_days": row["contact_interval_days"],
        "active_commitments": active_commitments,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "version": row["version"],
    }


def _commitment_view(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "person_id": row["person_id"],
        "person_name": row["person_name"],
        "direction": row["direction"],
        "summary": row["summary"],
        "due_at": row["due_at"],
        "review_on": row["review_on"],
        "status": row["status"],
        "source_channel": row["source_channel"],
        "source_event_id": row["source_event_id"],
        "completed_at": row["completed_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "version": row["version"],
    }


_COMMITMENT_SELECT = """
    SELECT c.*, p.display_name AS person_name
    FROM commitments c
    JOIN people p ON p.id = c.person_id
"""
_COMMITMENT_ORDER = """
    ORDER BY
        (c.status != 'active') ASC,
        (c.due_at IS NULL) ASC,
        c.due_at ASC,
        (c.review_on IS NULL) ASC,
        c.review_on ASC,
        c.created_at ASC,
        c.id ASC
"""


def _active_counts(db: Any, person_ids: list[str] | None = None) -> dict[str, int]:
    if person_ids is not None:
        if not person_ids:
            return {}
        marks = ",".join("?" for _ in person_ids)
        rows = db.execute(
            f"""SELECT person_id, count(*) AS total
                FROM commitments
                WHERE status='active' AND person_id IN ({marks})
                GROUP BY person_id""",
            person_ids,
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT person_id, count(*) AS total FROM commitments WHERE status='active' GROUP BY person_id"
        ).fetchall()
    return {row["person_id"]: row["total"] for row in rows}


def _person_by_id(db: Any, person_id: str, *, report_consumed: bool = False) -> Any:
    row = db.execute("SELECT * FROM people WHERE id=?", (person_id,)).fetchone()
    if row is None:
        if report_consumed:
            _check_consumed(db, "people", person_id)
        raise PersonalManagerError("not_found", "Person record not found.")
    return row


def _person_by_name(db: Any, name: str) -> Any:
    needle = name.casefold()
    matches = []
    for row in db.execute(
        "SELECT * FROM people ORDER BY display_name COLLATE NOCASE ASC, id ASC"
    ):
        aliases = json.loads(row["aliases_json"])
        if row["display_name"].casefold() == needle or any(
            alias.casefold() == needle for alias in aliases
        ):
            matches.append(row)
    if not matches:
        raise PersonalManagerError("not_found", "Person record not found.")
    if len(matches) > 1:
        raise PersonalManagerError(
            "ambiguous_target",
            "Multiple people match that name; query person.list and specify an exact id.",
        )
    return matches[0]


def _commitment_by_id(
    db: Any, commitment_id: str, *, report_consumed: bool = False
) -> Any:
    row = db.execute(f"{_COMMITMENT_SELECT} WHERE c.id=?", (commitment_id,)).fetchone()
    if row is None:
        if report_consumed:
            _check_consumed(db, "commitments", commitment_id)
        raise PersonalManagerError("not_found", "Commitment record not found.")
    return row


def _check_person_version(db: Any, person_id: str, expected_version: int) -> Any:
    row = _person_by_id(db, person_id)
    if row["version"] != expected_version:
        raise PersonalManagerError(
            "conflict",
            f"Person record is at version {row['version']}; read it again.",
        )
    return row


def _check_commitment_version(
    db: Any, commitment_id: str, expected_version: int
) -> Any:
    row = _commitment_by_id(db, commitment_id)
    if row["version"] != expected_version:
        raise PersonalManagerError(
            "conflict",
            f"Commitment record is at version {row['version']}; read it again.",
        )
    return row


# --- Queries ------------------------------------------------------------------


def _handle_person_list(params: dict[str, Any], max_limit: int) -> dict[str, Any]:
    _check_keys(params, frozenset({"q", "limit", "offset"}))
    q = _clean_search(params["q"]) if "q" in params else None
    return _query_person_list(
        q=q,
        limit=_optional_limit(params, max_limit),
        offset=_optional_offset(params),
    )


def _handle_person_get(
    params: dict[str, Any], _max_limit: int, *, report_consumed: bool = False
) -> dict[str, Any]:
    _check_keys(params, frozenset({"id", "name"}))
    person_id, name = _clean_person_ref(
        params, id_key="id", name_key="name", required=True
    )
    return _query_person_get(
        person_id=person_id, name=name, report_consumed=report_consumed
    )


def _handle_commitment_list(params: dict[str, Any], max_limit: int) -> dict[str, Any]:
    _check_keys(params, _COMMITMENT_LIST_FIELDS)
    person_id, person_name = _clean_person_ref(
        params, id_key="person_id", name_key="person_name", required=False
    )
    status = _clean_list_status(params.get("status", "active"))
    direction = _clean_direction(params["direction"]) if "direction" in params else None
    due_before = (
        _clean_timestamp(params["due_before"], "due_before")
        if "due_before" in params
        else None
    )
    review_before = (
        _clean_date(params["review_before"], "review_before")
        if "review_before" in params
        else None
    )
    return _query_commitment_list(
        person_id=person_id,
        person_name=person_name,
        status=status,
        direction=direction,
        due_before=due_before,
        review_before=review_before,
        limit=_optional_limit(params, max_limit),
        offset=_optional_offset(params),
    )


def _handle_commitment_get(
    params: dict[str, Any], _max_limit: int, *, report_consumed: bool = False
) -> dict[str, Any]:
    _check_keys(params, frozenset({"id"}), required=frozenset({"id"}))
    return _query_commitment_get(
        _clean_id(params["id"], "id"), report_consumed=report_consumed
    )


_QUERY_HANDLERS: dict[str, Callable[[dict[str, Any], int], dict[str, Any]]] = {
    "person.list": _handle_person_list,
    "person.get": _handle_person_get,
    "commitment.list": _handle_commitment_list,
    "commitment.get": _handle_commitment_get,
}


def query(
    request: dict[str, Any], *, max_limit: int = MCP_MAX_LIST_LIMIT
) -> dict[str, Any]:
    """Validate and execute one read query (`person.list`, `person.get`,
    `commitment.list`, `commitment.get`)."""
    if type(request) is not dict:
        raise _param_error("params", "Request must be an object.")
    op = request.get("op")
    if type(op) is not str:
        raise _param_error("params.op", "op must be a string.")
    handler = _QUERY_HANDLERS.get(op)
    if handler is None:
        raise _param_error("params.op", "Unsupported query operation.")
    params = {k: v for k, v in request.items() if k != "op"}
    return handler(params, max_limit)


def _query_person_list(*, q: str | None, limit: int, offset: int) -> dict[str, Any]:
    with closing(connect("agent")) as db, transaction(db):
        rows = db.execute(
            "SELECT * FROM people ORDER BY display_name COLLATE NOCASE ASC, id ASC"
        ).fetchall()
        if q is not None:
            needle = q.casefold()
            rows = [
                row
                for row in rows
                if needle in row["display_name"].casefold()
                or any(
                    needle in alias.casefold()
                    for alias in json.loads(row["aliases_json"])
                )
            ]
        total = len(rows)
        page = rows[offset : offset + limit]
        counts = _active_counts(db, [row["id"] for row in page])
    end = offset + len(page)
    return {
        "people": [_person_view(row, counts.get(row["id"], 0)) for row in page],
        "total": total,
        "limit": limit,
        "offset": offset,
        "next_offset": end if end <= MAX_OFFSET and end < total else None,
    }


def _query_person_get(
    *, person_id: str | None, name: str | None, report_consumed: bool
) -> dict[str, Any]:
    with closing(connect("agent")) as db, transaction(db):
        row = (
            _person_by_id(db, person_id, report_consumed=report_consumed)
            if person_id is not None
            else _person_by_name(db, name or "")
        )
        active_total = db.execute(
            "SELECT count(*) FROM commitments WHERE person_id=? AND status='active'",
            (row["id"],),
        ).fetchone()[0]
        commitments = db.execute(
            f"{_COMMITMENT_SELECT} WHERE c.person_id=? AND c.status='active' "
            f"{_COMMITMENT_ORDER} LIMIT ?",
            (row["id"], DETAIL_COMMITMENTS_LIMIT),
        ).fetchall()
    return _person_view(row, active_total) | {
        "commitments": [_commitment_view(c) for c in commitments],
        "commitments_truncated": active_total > len(commitments),
    }


def _query_commitment_list(
    *,
    person_id: str | None,
    person_name: str | None,
    status: str,
    direction: str | None,
    due_before: str | None,
    review_before: str | None,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    with closing(connect("agent")) as db, transaction(db):
        if person_name is not None:
            person_id = _person_by_name(db, person_name)["id"]
        clauses: list[str] = []
        args: list[Any] = []
        if person_id is not None:
            clauses.append("c.person_id=?")
            args.append(person_id)
        if status != "all":
            clauses.append("c.status=?")
            args.append(status)
        if direction is not None:
            clauses.append("c.direction=?")
            args.append(direction)
        if due_before is not None:
            clauses.append("c.due_at IS NOT NULL AND c.due_at <= ?")
            args.append(due_before)
        if review_before is not None:
            clauses.append("c.review_on IS NOT NULL AND c.review_on <= ?")
            args.append(review_before)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = db.execute(
            f"SELECT count(*) FROM commitments c {where}", args
        ).fetchone()[0]
        rows = db.execute(
            f"{_COMMITMENT_SELECT} {where} {_COMMITMENT_ORDER} LIMIT ? OFFSET ?",
            (*args, limit, offset),
        ).fetchall()
    end = offset + len(rows)
    return {
        "commitments": [_commitment_view(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        "next_offset": end if end <= MAX_OFFSET and end < total else None,
    }


def _query_commitment_get(
    commitment_id: str, *, report_consumed: bool
) -> dict[str, Any]:
    with closing(connect("agent")) as db, transaction(db):
        return _commitment_view(
            _commitment_by_id(db, commitment_id, report_consumed=report_consumed)
        )


# --- Writes -------------------------------------------------------------------


def _forbid_expected_version(expected_version: int | None) -> None:
    if expected_version is not None:
        raise _param_error(
            "params.expected_version", "expected_version is not allowed on create."
        )


def _extract_expected_version(
    params: dict[str, Any], expected_version: int | None
) -> int | None:
    if "expected_version" not in params:
        return expected_version
    in_cmd = params.pop("expected_version")
    if expected_version is not None and in_cmd != expected_version:
        raise _param_error(
            "params.expected_version", "Conflicting expected_version values."
        )
    return in_cmd


def _clean_commitment_update_status(value: Any) -> str:
    if type(value) is not str or value not in COMMITMENT_STATUSES:
        raise _param_error(
            "params.status",
            "status must be canceled (use commitment.complete to complete).",
        )
    if value == "completed":
        raise PersonalManagerError(
            "invalid_state",
            "Use commitment.complete to mark a commitment completed.",
        )
    if value == "active":
        raise PersonalManagerError(
            "invalid_state",
            "Cannot transition a commitment back to active via update.",
        )
    return value


_PERSON_PATCH_CLEANERS: dict[str, Callable[[Any], Any]] = {
    "display_name": _clean_name,
    "aliases": _clean_aliases,
    "birthday_month": lambda v: _clean_optional_birthday_field(
        v, "birthday_month", 1, 12
    ),
    "birthday_day": lambda v: _clean_optional_birthday_field(v, "birthday_day", 1, 31),
    "birthday_year": lambda v: _clean_optional_birthday_field(
        v, "birthday_year", MIN_BIRTHDAY_YEAR, MAX_BIRTHDAY_YEAR
    ),
    "last_contact_at": lambda v: _clean_optional_timestamp(v, "last_contact_at"),
    "contact_interval_days": _clean_optional_cadence,
}

_COMMITMENT_PATCH_CLEANERS: dict[str, Callable[[Any], Any]] = {
    "summary": _clean_summary,
    "direction": _clean_direction,
    "due_at": lambda v: _clean_optional_timestamp(v, "due_at"),
    "review_on": lambda v: _clean_optional_date(v, "review_on"),
    "snooze_days": lambda v: _clean_int(
        v, "snooze_days", lo=MIN_SNOOZE_DAYS, hi=MAX_SNOOZE_DAYS
    ),
    "status": _clean_commitment_update_status,
}


def _prepare_person_create(
    params: dict[str, Any], expected_version: int | None
) -> tuple[dict[str, Any], int | None]:
    _forbid_expected_version(expected_version)
    _check_keys(params, _PERSON_CREATE_FIELDS, required=frozenset({"display_name"}))
    display_name = _clean_name(params["display_name"])
    aliases = _clean_aliases(params.get("aliases", []))
    month, day, year = _validate_birthday_parts(
        _clean_optional_birthday_field(
            params.get("birthday_month"), "birthday_month", 1, 12
        ),
        _clean_optional_birthday_field(
            params.get("birthday_day"), "birthday_day", 1, 31
        ),
        _clean_optional_birthday_field(
            params.get("birthday_year"),
            "birthday_year",
            MIN_BIRTHDAY_YEAR,
            MAX_BIRTHDAY_YEAR,
        ),
    )
    payload = {
        "display_name": display_name,
        "aliases": aliases,
        "birthday_month": month,
        "birthday_day": day,
        "birthday_year": year,
        "last_contact_at": _clean_optional_timestamp(
            params.get("last_contact_at"), "last_contact_at"
        ),
        "contact_interval_days": _clean_optional_cadence(
            params.get("contact_interval_days")
        ),
    }
    return payload, None


def _prepare_person_update(
    params: dict[str, Any], expected_version: int | None
) -> tuple[dict[str, Any], int | None]:
    version = _clean_version(expected_version)
    _check_keys(params, _PERSON_UPDATE_FIELDS | {"id"}, required=frozenset({"id"}))
    person_id = _clean_id(params["id"], "id")
    patch = {
        field: cleaner(params[field])
        for field, cleaner in _PERSON_PATCH_CLEANERS.items()
        if field in params
    }
    if "birthday_month" in patch and "birthday_day" in patch:
        # Validate explicitly provided month/day pairs up front so impossible
        # calendar dates (e.g. Feb 30) fail before any audit/write step.
        _validate_birthday_parts(
            patch["birthday_month"],
            patch["birthday_day"],
            patch.get("birthday_year"),
        )
    if not patch:
        raise _param_error("params", "Provide at least one field to update.")
    return {"id": person_id, "patch": patch}, version


def _prepare_id_with_version(
    params: dict[str, Any], expected_version: int | None
) -> tuple[dict[str, Any], int | None]:
    version = _clean_version(expected_version)
    _check_keys(params, frozenset({"id"}), required=frozenset({"id"}))
    return {"id": _clean_id(params["id"], "id")}, version


def _prepare_commitment_create(
    params: dict[str, Any], expected_version: int | None
) -> tuple[dict[str, Any], int | None]:
    _forbid_expected_version(expected_version)
    _check_keys(
        params,
        _COMMITMENT_CREATE_FIELDS,
        required=frozenset({"direction", "summary"}),
    )
    person_id, person_name = _clean_person_ref(
        params, id_key="person_id", name_key="person_name", required=True
    )
    payload = {
        "person_id": person_id,
        "person_name": person_name,
        "direction": _clean_direction(params["direction"]),
        "summary": _clean_summary(params["summary"]),
        "due_at": _clean_optional_timestamp(params.get("due_at"), "due_at"),
        "review_on": _clean_optional_date(params.get("review_on"), "review_on"),
    }
    return payload, None


def _prepare_commitment_update(
    params: dict[str, Any], expected_version: int | None
) -> tuple[dict[str, Any], int | None]:
    version = _clean_version(expected_version)
    _check_keys(params, _COMMITMENT_UPDATE_FIELDS | {"id"}, required=frozenset({"id"}))
    commitment_id = _clean_id(params["id"], "id")
    if "snooze_days" in params and "review_on" in params:
        raise _param_error(
            "params", "Provide either review_on or snooze_days, not both."
        )
    patch = {
        field: cleaner(params[field])
        for field, cleaner in _COMMITMENT_PATCH_CLEANERS.items()
        if field in params
    }
    if not patch:
        raise _param_error("params", "Provide at least one field to update.")
    return {"id": commitment_id, "patch": patch}, version


_CHANGE_PREPARERS: dict[
    str, Callable[[dict[str, Any], int | None], tuple[dict[str, Any], int | None]]
] = {
    "person.create": _prepare_person_create,
    "person.update": _prepare_person_update,
    "person.delete": _prepare_id_with_version,
    "commitment.create": _prepare_commitment_create,
    "commitment.update": _prepare_commitment_update,
    "commitment.complete": _prepare_id_with_version,
    "commitment.delete": _prepare_id_with_version,
}


def _translate_http_local_dates(command: dict[str, Any]) -> dict[str, Any]:
    op = command.get("op")
    translated = dict(command)
    if op in ("person.create", "person.update") and "last_contact_date" in translated:
        if "last_contact_at" in translated:
            raise _param_error(
                "params",
                "Provide either last_contact_at or last_contact_date, not both.",
            )
        raw_date = translated.pop("last_contact_date")
        translated["last_contact_at"] = (
            None
            if raw_date is None
            else host_local_to_utc(raw_date, field="last_contact_date")
        )
    elif op in ("commitment.create", "commitment.update") and (
        "due_date" in translated or "due_time" in translated
    ):
        if "due_at" in translated:
            raise _param_error("params", "Provide either due_at or due_date, not both.")
        has_due_date = "due_date" in translated
        raw_date = translated.pop("due_date", None)
        raw_time = translated.pop("due_time", None)
        if raw_date is None:
            if not has_due_date or raw_time is not None:
                raise _param_error("params.due_time", "due_time requires due_date.")
            translated["due_at"] = None
        else:
            translated["due_at"] = host_local_to_utc(
                raw_date, raw_time, field="due_date", time_field="due_time"
            )
    return translated


def prepare_http_change(
    command: dict[str, Any],
    expected_version: int | None = None,
    *,
    source_channel: str = "operator",
    source_event_id: str | None = None,
    now: datetime | None = None,
) -> PreparedChange:
    """Validate one HTTP write command, converting explicit host-schedule
    calendar fields (`last_contact_date`, `due_date`, `due_time`) into canonical
    aware UTC timestamps before delegating to `prepare_change`."""
    if type(command) is not dict:
        raise _param_error("params", "Command must be an object.")
    translated = _translate_http_local_dates(command)
    record_id = _http_create_id(translated)
    prepared = prepare_change(
        translated,
        expected_version,
        source_channel=source_channel,
        source_event_id=source_event_id,
        now=now,
    )
    if record_id is not None:
        prepared.payload["create_id"] = record_id
    return prepared


def _http_create_id(command: dict[str, Any]) -> str | None:
    if command.get("op") not in ("person.create", "commitment.create"):
        return None
    if "create_id" not in command:
        return None
    value = command.pop("create_id")
    if _is_create_uuid(value):
        return value
    raise _param_error("params.create_id", "create_id must be a canonical UUIDv4.")


def _is_create_uuid(value: Any) -> bool:
    if type(value) is not str or len(value) != 36:
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value


_CreateFamily = Literal["people", "commitments"]


def _claim_create_id(db: Any, family: _CreateFamily, record_id: str) -> bool:
    """True for a first create; commit the claim only with the record insert."""
    return (
        db.execute(
            "INSERT INTO personal_create_ids (family, id) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (family, record_id),
        ).rowcount
        == 1
    )


def _check_consumed(db: Any, family: _CreateFamily, record_id: str) -> None:
    # Called only on a record miss, in the same snapshot as that read.
    if db.execute(
        "SELECT 1 FROM personal_create_ids WHERE family=? AND id=?", (family, record_id)
    ).fetchone():
        raise PersonalManagerError(
            "create_id_consumed", "This create's record was deleted."
        )


def http_query(
    request: dict[str, Any],
    *,
    max_limit: int = HTTP_MAX_LIST_LIMIT,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Execute one HTTP read query and project authoritative host-schedule
    calendar fields (`today`, `last_contact_date`, `due_date`, `due_time`)
    without exposing any local timezone identifier."""
    op = request.get("op") if type(request) is dict else None
    if op == "person.get":
        result = _handle_person_get(
            {k: v for k, v in request.items() if k != "op"},
            max_limit,
            report_consumed=True,
        )
    elif op == "commitment.get":
        result = _handle_commitment_get(
            {k: v for k, v in request.items() if k != "op"},
            max_limit,
            report_consumed=True,
        )
    else:
        result = query(request, max_limit=max_limit)
    zone = schedule_zone()
    today = _utc_now(now).astimezone(zone).date().isoformat()
    if op == "person.list":
        return result | {
            "people": [_enrich_http_person(p, zone) for p in result["people"]],
            "today": today,
        }
    if op == "person.get":
        enriched = _enrich_http_person(result, zone)
        return enriched | {
            "commitments": [
                _enrich_http_commitment(c, zone) for c in result["commitments"]
            ],
            "today": today,
        }
    if op == "commitment.list":
        return result | {
            "commitments": [
                _enrich_http_commitment(c, zone) for c in result["commitments"]
            ],
            "today": today,
        }
    if op == "commitment.get":
        return _enrich_http_commitment(result, zone) | {"today": today}
    return result


def http_apply_change(prepared: PreparedChange) -> dict[str, Any]:
    """Execute one prepared HTTP write and attach host-schedule calendar fields."""
    result = apply_change(prepared)
    zone = schedule_zone()
    if prepared.op in ("person.create", "person.update"):
        return _enrich_http_person(result, zone)
    if prepared.op in ("commitment.create", "commitment.update", "commitment.complete"):
        return _enrich_http_commitment(result, zone)
    return result


def prepare_change(
    command: dict[str, Any],
    expected_version: int | None = None,
    *,
    source_channel: str = "operator",
    source_event_id: str | None = None,
    now: datetime | None = None,
) -> PreparedChange:
    """Validate one write command without touching SQLite.

    Used directly by HTTP and MCP adapters so malformed inputs are refused
    before writing an audit `dispatched` row.
    """
    if type(command) is not dict:
        raise _param_error("params", "Command must be an object.")
    op = command.get("op")
    if type(op) is not str:
        raise _param_error("params.op", "op must be a string.")
    channel, event_id = _clean_source(source_channel, source_event_id)
    if now is not None:
        _utc_now(now)
    preparer = _CHANGE_PREPARERS.get(op)
    if preparer is None:
        raise _param_error("params.op", "Unsupported change operation.")
    params = {k: v for k, v in command.items() if k != "op"}
    version = _extract_expected_version(params, expected_version)
    payload, resolved_version = preparer(params, version)
    return PreparedChange(
        op=op,
        payload=payload,
        expected_version=resolved_version,
        source_channel=channel,
        source_event_id=event_id,
        now=now,
    )


def apply_change(
    prepared: PreparedChange,
    *,
    source_channel: str | None = None,
    source_event_id: Any = _UNSET,
) -> dict[str, Any]:
    """Execute one previously validated change inside a single write transaction."""
    channel = prepared.source_channel if source_channel is None else source_channel
    event_id = (
        prepared.source_event_id if source_event_id is _UNSET else source_event_id
    )
    channel, event_id = _clean_source(channel, event_id)
    current_time = _utc_now(prepared.now)
    at = _format_utc(current_time)

    if prepared.op == "person.create":
        return _apply_person_create(prepared.payload, channel=channel, at=at)
    if prepared.op == "person.update":
        assert prepared.expected_version is not None
        return _apply_person_update(
            prepared.payload["id"],
            prepared.expected_version,
            prepared.payload["patch"],
            channel=channel,
            at=at,
        )
    if prepared.op == "person.delete":
        assert prepared.expected_version is not None
        return _apply_person_delete(prepared.payload["id"], prepared.expected_version)
    if prepared.op == "commitment.create":
        return _apply_commitment_create(
            prepared.payload,
            channel=channel,
            event_id=event_id,
            now=current_time,
            at=at,
        )
    if prepared.op == "commitment.update":
        assert prepared.expected_version is not None
        return _apply_commitment_update(
            prepared.payload["id"],
            prepared.expected_version,
            prepared.payload["patch"],
            now=current_time,
            at=at,
        )
    if prepared.op == "commitment.complete":
        assert prepared.expected_version is not None
        return _apply_commitment_complete(
            prepared.payload["id"], prepared.expected_version, at=at
        )
    if prepared.op == "commitment.delete":
        assert prepared.expected_version is not None
        return _apply_commitment_delete(
            prepared.payload["id"], prepared.expected_version
        )
    raise _param_error("params.op", "Unsupported change operation.")


def change(
    command: dict[str, Any],
    expected_version: int | None = None,
    *,
    source_channel: str = "operator",
    source_event_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate and apply one person or commitment write atomically."""
    prepared = prepare_change(
        command,
        expected_version,
        source_channel=source_channel,
        source_event_id=source_event_id,
        now=now,
    )
    return apply_change(prepared)


def _apply_person_create(
    payload: dict[str, Any], *, channel: str, at: str
) -> dict[str, Any]:
    last_contact_at = payload["last_contact_at"]
    last_contact_source = channel if last_contact_at is not None else None
    person_id = payload.get("create_id") or _new_id("per")
    with closing(connect("agent")) as db, transaction(db, write=True):
        if "create_id" in payload and not _claim_create_id(db, "people", person_id):
            row = _person_by_id(db, person_id, report_consumed=True)
            return _person_view(row, _active_counts(db, [person_id]).get(person_id, 0))
        if db.execute("SELECT count(*) FROM people").fetchone()[0] >= MAX_PEOPLE:
            raise PersonalManagerError("limit", f"At most {MAX_PEOPLE} people records.")
        db.execute(
            """INSERT INTO people (
                id, display_name, aliases_json,
                birthday_month, birthday_day, birthday_year,
                last_contact_at, last_contact_source, contact_interval_days,
                created_at, updated_at, version
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)""",
            (
                person_id,
                payload["display_name"],
                json.dumps(payload["aliases"], ensure_ascii=False),
                payload["birthday_month"],
                payload["birthday_day"],
                payload["birthday_year"],
                last_contact_at,
                last_contact_source,
                payload["contact_interval_days"],
                at,
                at,
            ),
        )
        row = _person_by_id(db, person_id)
    return _person_view(row, 0)


def _apply_person_update(
    person_id: str,
    expected_version: int,
    patch: dict[str, Any],
    *,
    channel: str,
    at: str,
) -> dict[str, Any]:
    with closing(connect("agent")) as db, transaction(db, write=True):
        existing = _check_person_version(db, person_id, expected_version)
        display_name = patch.get("display_name", existing["display_name"])
        aliases_json = (
            json.dumps(patch["aliases"], ensure_ascii=False)
            if "aliases" in patch
            else existing["aliases_json"]
        )
        month = (
            patch["birthday_month"]
            if "birthday_month" in patch
            else existing["birthday_month"]
        )
        day = (
            patch["birthday_day"]
            if "birthday_day" in patch
            else existing["birthday_day"]
        )
        if (
            "birthday_year" not in patch
            and "birthday_month" in patch
            and "birthday_day" in patch
            and month is None
            and day is None
        ):
            year = None
        else:
            year = (
                patch["birthday_year"]
                if "birthday_year" in patch
                else existing["birthday_year"]
            )
        month, day, year = _validate_birthday_parts(month, day, year)

        if "last_contact_at" in patch:
            last_contact_at = patch["last_contact_at"]
            last_contact_source = channel if last_contact_at is not None else None
        else:
            last_contact_at = existing["last_contact_at"]
            last_contact_source = existing["last_contact_source"]

        cadence = (
            patch["contact_interval_days"]
            if "contact_interval_days" in patch
            else existing["contact_interval_days"]
        )
        db.execute(
            """UPDATE people SET
                display_name=?, aliases_json=?,
                birthday_month=?, birthday_day=?, birthday_year=?,
                last_contact_at=?, last_contact_source=?, contact_interval_days=?,
                updated_at=?, version=version+1
               WHERE id=?""",
            (
                display_name,
                aliases_json,
                month,
                day,
                year,
                last_contact_at,
                last_contact_source,
                cadence,
                at,
                person_id,
            ),
        )
        row = _person_by_id(db, person_id)
        active_count = _active_counts(db, [person_id]).get(person_id, 0)
    return _person_view(row, active_count)


def _apply_person_delete(person_id: str, expected_version: int) -> dict[str, Any]:
    with closing(connect("agent")) as db, transaction(db, write=True):
        _check_person_version(db, person_id, expected_version)
        deleted_commitments = db.execute(
            "SELECT count(*) FROM commitments WHERE person_id=?", (person_id,)
        ).fetchone()[0]
        db.execute("DELETE FROM people WHERE id=?", (person_id,))
    return {
        "deleted": True,
        "id": person_id,
        "deleted_commitments": deleted_commitments,
        "retained_stores": list(RETAINED_STORES),
        "retention_note": _PERSON_RETENTION_NOTE,
    }


def _apply_commitment_create(
    payload: dict[str, Any],
    *,
    channel: str,
    event_id: str | None,
    now: datetime,
    at: str,
) -> dict[str, Any]:
    commitment_id = payload.get("create_id") or _new_id("cmt")
    due_at = payload["due_at"]
    review_on = payload["review_on"]
    if due_at is None and review_on is None:
        review_on = (
            _local_today(now) + timedelta(days=DEFAULT_REVIEW_DAYS)
        ).isoformat()

    with closing(connect("agent")) as db, transaction(db, write=True):
        if "create_id" in payload and not _claim_create_id(
            db, "commitments", commitment_id
        ):
            return _commitment_view(
                _commitment_by_id(db, commitment_id, report_consumed=True)
            )
        if (
            db.execute("SELECT count(*) FROM commitments").fetchone()[0]
            >= MAX_COMMITMENTS
        ):
            raise PersonalManagerError(
                "limit", f"At most {MAX_COMMITMENTS} commitment records."
            )
        person = (
            _person_by_id(db, payload["person_id"])
            if payload["person_id"] is not None
            else _person_by_name(db, payload["person_name"])
        )
        db.execute(
            """INSERT INTO commitments (
                id, person_id, direction, summary,
                due_at, review_on, status,
                source_channel, source_event_id,
                completed_at, created_at, updated_at, version
            ) VALUES (?,?,?,?,?,?,'active',?,?,NULL,?,?,1)""",
            (
                commitment_id,
                person["id"],
                payload["direction"],
                payload["summary"],
                due_at,
                review_on,
                channel,
                event_id,
                at,
                at,
            ),
        )
        row = _commitment_by_id(db, commitment_id)
    return _commitment_view(row)


def _apply_commitment_update(
    commitment_id: str,
    expected_version: int,
    patch: dict[str, Any],
    *,
    now: datetime,
    at: str,
) -> dict[str, Any]:
    with closing(connect("agent")) as db, transaction(db, write=True):
        existing = _check_commitment_version(db, commitment_id, expected_version)
        if existing["status"] != "active":
            raise PersonalManagerError(
                "invalid_state",
                f"Cannot update a commitment in status {existing['status']}.",
            )
        summary = patch.get("summary", existing["summary"])
        direction = patch.get("direction", existing["direction"])
        due_at = patch["due_at"] if "due_at" in patch else existing["due_at"]
        status = patch.get("status", existing["status"])

        if "snooze_days" in patch:
            review_on: str | None = (
                _local_today(now) + timedelta(days=patch["snooze_days"])
            ).isoformat()
        elif "review_on" in patch:
            review_on = patch["review_on"]
            if status == "active" and due_at is None and review_on is None:
                raise PersonalManagerError(
                    "invalid_state",
                    "An active undated commitment requires review_on or due_at.",
                )
        else:
            review_on = existing["review_on"]
            if (
                status == "active"
                and "due_at" in patch
                and due_at is None
                and review_on is None
            ):
                review_on = (
                    _local_today(now) + timedelta(days=DEFAULT_REVIEW_DAYS)
                ).isoformat()

        db.execute(
            """UPDATE commitments SET
                direction=?, summary=?, due_at=?, review_on=?, status=?,
                updated_at=?, version=version+1
               WHERE id=?""",
            (direction, summary, due_at, review_on, status, at, commitment_id),
        )
        row = _commitment_by_id(db, commitment_id)
    return _commitment_view(row)


def _apply_commitment_complete(
    commitment_id: str, expected_version: int, *, at: str
) -> dict[str, Any]:
    with closing(connect("agent")) as db, transaction(db, write=True):
        existing = _check_commitment_version(db, commitment_id, expected_version)
        if existing["status"] != "active":
            raise PersonalManagerError(
                "invalid_state",
                f"Commitment is already {existing['status']}.",
            )
        db.execute(
            """UPDATE commitments SET
                status='completed', completed_at=?, updated_at=?, version=version+1
               WHERE id=?""",
            (at, at, commitment_id),
        )
        row = _commitment_by_id(db, commitment_id)
    return _commitment_view(row)


def _apply_commitment_delete(
    commitment_id: str, expected_version: int
) -> dict[str, Any]:
    with closing(connect("agent")) as db, transaction(db, write=True):
        _check_commitment_version(db, commitment_id, expected_version)
        db.execute("DELETE FROM commitments WHERE id=?", (commitment_id,))
    return {
        "deleted": True,
        "id": commitment_id,
        "retained_stores": list(RETAINED_STORES),
        "retention_note": _COMMITMENT_RETENTION_NOTE,
    }


# --- Deterministic reminder due scan (NM-267 S3) ------------------------------


def _local_timestamp_date(timestamp: str, zone: Any) -> date:
    return datetime.fromisoformat(timestamp).astimezone(zone).date()


def _latest_dated_stage_index(due_date: date, on_date: date) -> int | None:
    delta = (on_date - due_date).days
    matched: int | None = None
    for index, (_stage, offset) in enumerate(_DATED_COMMITMENT_STAGES):
        if delta >= offset:
            matched = index
    return matched


def _dated_commitment_stage(
    due_date: date, created_date: date, today: date
) -> str | None:
    """Active dated-commitment stage on `today`, skipping stages already in
    the past at creation except the nearest current stage."""
    current_index = _latest_dated_stage_index(due_date, today)
    if current_index is None:
        return None
    creation_floor = _latest_dated_stage_index(due_date, created_date)
    if creation_floor is not None and current_index < creation_floor:
        return None
    return _DATED_COMMITMENT_STAGES[current_index][0]


def _birthday_stage(
    month: int, day: int, today: date, *, leap_day_policy: str
) -> tuple[str, int] | None:
    """Return `(stage, occurrence_year)` if a birthday stage is due on `today`."""
    occ = birthday_occurrence(month, day, today.year, leap_day_policy=leap_day_policy)
    if occ < today:
        if today.year + 1 > MAX_BIRTHDAY_YEAR:
            return None
        occ = birthday_occurrence(
            month, day, today.year + 1, leap_day_policy=leap_day_policy
        )
    days_until = (occ - today).days
    if days_until > 14:
        return None
    if days_until > 2:
        return "birthday_14d", occ.year
    if days_until > 0:
        return "birthday_2d", occ.year
    return "birthday_day", occ.year


def _contact_cadence_stage(
    last_contact_date: date, interval_days: int, today: date
) -> str | None:
    """Active opt-in contact cadence stage on `today` (7d before lapse or on lapse)."""
    lapse_date = last_contact_date + timedelta(days=interval_days)
    if today >= lapse_date:
        return "contact_lapsed"
    warn_date = lapse_date - timedelta(days=7)
    if interval_days > 7 and today >= warn_date:
        return "contact_7d"
    return None


def _commitment_signal(row: Any, today: date, zone: Any) -> ReminderSignal | None:
    if row["due_at"] is not None:
        stage = _dated_commitment_stage(
            _local_timestamp_date(row["due_at"], zone),
            _local_timestamp_date(row["created_at"], zone),
            today,
        )
    elif row["review_on"] is not None:
        review_date = date.fromisoformat(row["review_on"])
        stage = "commitment_review" if today >= review_date else None
    else:
        stage = None
    if stage is None:
        return None
    record_id = row["id"]
    version = row["version"]
    return ReminderSignal(
        record_type="commitment",
        record_id=record_id,
        record_version=version,
        stage=stage,
        external_id=f"personal_reminder:commitment:{record_id}:v{version}:{stage}",
    )


def _person_signals(
    row: Any, today: date, zone: Any, *, leap_day_policy: str
) -> list[ReminderSignal]:
    signals: list[ReminderSignal] = []
    record_id = row["id"]
    version = row["version"]
    if row["birthday_month"] is not None and row["birthday_day"] is not None:
        bday = _birthday_stage(
            row["birthday_month"],
            row["birthday_day"],
            today,
            leap_day_policy=leap_day_policy,
        )
        if bday is not None:
            stage, occurrence = bday
            signals.append(
                ReminderSignal(
                    record_type="person",
                    record_id=record_id,
                    record_version=version,
                    stage=stage,
                    external_id=(
                        f"personal_reminder:person:{record_id}:v{version}:y{occurrence}:{stage}"
                    ),
                    occurrence=occurrence,
                )
            )
    if row["contact_interval_days"] is not None and row["last_contact_at"] is not None:
        stage = _contact_cadence_stage(
            _local_timestamp_date(row["last_contact_at"], zone),
            row["contact_interval_days"],
            today,
        )
        if stage is not None:
            signals.append(
                ReminderSignal(
                    record_type="person",
                    record_id=record_id,
                    record_version=version,
                    stage=stage,
                    external_id=f"personal_reminder:person:{record_id}:v{version}:{stage}",
                )
            )
    return signals


def due(
    now: datetime | None = None,
    *,
    leap_day_policy: str = "march_1",
) -> list[ReminderSignal]:
    """Compute deterministic, PII-free due reminder signals for `now`.

    Read-only: writes no reminder marker and performs no retention cleanup.
    Evaluates calendar dates in the configured schedule timezone (`NM_TZ` or
    host local zone). Default leap-day policy maps Feb 29 in non-leap years to
    March 1.
    """
    if leap_day_policy not in LEAP_DAY_POLICIES:
        raise PersonalManagerError("invalid_params", "Unsupported leap_day_policy.")
    current_time = _utc_now(now)
    zone = schedule_zone()
    today = current_time.astimezone(zone).date()

    signals: list[ReminderSignal] = []
    with closing(connect("agent")) as db, transaction(db):
        commitment_rows = db.execute(
            """SELECT id, due_at, review_on, created_at, version
               FROM commitments
               WHERE status='active'
               ORDER BY id ASC"""
        ).fetchall()
        person_rows = db.execute(
            """SELECT id, birthday_month, birthday_day,
                      last_contact_at, contact_interval_days, version
               FROM people
               WHERE birthday_month IS NOT NULL
                  OR (contact_interval_days IS NOT NULL AND last_contact_at IS NOT NULL)
               ORDER BY id ASC"""
        ).fetchall()

    for row in commitment_rows:
        if signal := _commitment_signal(row, today, zone):
            signals.append(signal)
    for row in person_rows:
        signals.extend(
            _person_signals(row, today, zone, leap_day_policy=leap_day_policy)
        )
    signals.sort(key=lambda s: (s.record_type, s.record_id, s.stage))
    return signals


# --- Deterministic 90-day retention cleanup (NM-267 S5) -----------------------


def _parse_utc_timestamp(raw: Any) -> datetime | None:
    if type(raw) is not str or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def prune_commitments(now: datetime | None = None) -> int:
    """Hard-delete completed and canceled commitments older than 90 days.

    Age is measured from `completed_at` for completed rows and `updated_at`
    for canceled rows, comparing true aware UTC instants against
    `now - COMMITMENT_RETENTION` (strictly older than 90 days; exact 90-day
    boundary rows are kept). Active commitments, people rows, and durable
    `personal_create_ids` claims are never removed.
    """
    cutoff = _utc_now(now) - COMMITMENT_RETENTION
    with closing(connect("agent")) as db, transaction(db, write=True):
        rows = db.execute(
            """SELECT id, status, completed_at, updated_at
               FROM commitments
               WHERE status IN ('completed', 'canceled')
               ORDER BY id ASC"""
        ).fetchall()
        expired = [
            row["id"]
            for row in rows
            if (
                stamp := _parse_utc_timestamp(
                    row["completed_at"]
                    if row["status"] == "completed"
                    else row["updated_at"]
                )
            )
            is not None
            and stamp < cutoff
        ]
        deleted = 0
        for start in range(0, len(expired), _DELETE_CHUNK):
            chunk = expired[start : start + _DELETE_CHUNK]
            marks = ",".join("?" for _ in chunk)
            deleted += db.execute(
                f"""DELETE FROM commitments
                    WHERE id IN ({marks}) AND status IN ('completed', 'canceled')""",
                chunk,
            ).rowcount
    return deleted


# --- Complete HTTP due-soon projection (NM-267 S4) ----------------------------


def _due_soon_birthday_days(
    row: Any, today: date, *, leap_day_policy: str
) -> int | None:
    month, day = row["birthday_month"], row["birthday_day"]
    if month is None or day is None:
        return None
    occurrence = birthday_occurrence(
        month, day, today.year, leap_day_policy=leap_day_policy
    )
    if occurrence < today and today.year + 1 <= MAX_BIRTHDAY_YEAR:
        occurrence = birthday_occurrence(
            month, day, today.year + 1, leap_day_policy=leap_day_policy
        )
    days = (occurrence - today).days
    return days if 0 <= days <= 14 else None


def _due_soon_cadence_days(row: Any, today: date, zone: Any) -> int | None:
    interval, last_contact = row["contact_interval_days"], row["last_contact_at"]
    if interval is None or last_contact is None:
        return None
    last_date = _local_timestamp_date(last_contact, zone)
    days = (last_date + timedelta(days=interval) - today).days
    return days if days <= (7 if interval > 7 else 0) else None


def _due_soon_person_alerts(
    row: Any, today: date, zone: Any, *, leap_day_policy: str
) -> list[dict[str, Any]]:
    birthday = _due_soon_birthday_days(row, today, leap_day_policy=leap_day_policy)
    cadence = _due_soon_cadence_days(row, today, zone)
    if birthday is None and cadence is None:
        return []
    aliases = json.loads(row["aliases_json"])
    person = {
        "person_id": row["id"],
        "display_name": row["display_name"],
        "alias": aliases[0] if aliases else None,
    }
    alerts = []
    if birthday is not None:
        alerts.append(
            person
            | {
                "kind": "birthday",
                "days_until": birthday,
                "birthday_month": row["birthday_month"],
                "birthday_day": row["birthday_day"],
            }
        )
    if cadence is not None:
        alerts.append(
            person
            | {
                "kind": "cadence",
                "days_until": cadence,
                "birthday_month": None,
                "birthday_day": None,
            }
        )
    return alerts


def _due_soon_commitment_days(row: Any, today: date, zone: Any) -> int | None:
    if row["due_at"] is not None:
        days = (_local_timestamp_date(row["due_at"], zone) - today).days
        return days if days <= 7 else None
    if row["review_on"] is not None:
        days = (date.fromisoformat(row["review_on"]) - today).days
        return days if days <= 1 else None
    return None


def due_soon(
    now: datetime | None = None,
    *,
    leap_day_policy: str = "march_1",
) -> dict[str, Any]:
    """Complete deterministic due-soon projection across all stored people
    (<= MAX_PEOPLE) and active commitments (<= MAX_COMMITMENTS) in host
    schedule time (`NM_TZ` or host zone). Read-only; returns only due-soon
    records and aggregate counts, without exposing local identifiers."""
    if leap_day_policy not in LEAP_DAY_POLICIES:
        raise PersonalManagerError("invalid_params", "Unsupported leap_day_policy.")
    current_time = _utc_now(now)
    zone = schedule_zone()
    today = current_time.astimezone(zone).date()

    return _project_due_soon(
        _read_due_soon_snapshot(today), today, zone, leap_day_policy=leap_day_policy
    )


@dataclass(frozen=True, slots=True)
class _DueSoonSnapshot:
    total_people: int
    total_active_commitments: int
    people: list[Any]
    commitments: list[Any]


def _read_due_soon_snapshot(today: date) -> _DueSoonSnapshot:
    with closing(connect("agent")) as db, transaction(db):
        total_people = db.execute("SELECT count(*) FROM people").fetchone()[0]
        total_active_commitments = db.execute(
            "SELECT count(*) FROM commitments WHERE status='active'"
        ).fetchone()[0]
        person_rows = db.execute(
            """SELECT id, display_name, aliases_json, birthday_month, birthday_day,
                      last_contact_at, contact_interval_days
               FROM people
               WHERE birthday_month IS NOT NULL
                  OR (contact_interval_days IS NOT NULL AND last_contact_at IS NOT NULL)
               """
        ).fetchall()
        commitment_rows = db.execute(
            """SELECT c.id, c.person_id, p.display_name AS person_name, c.direction,
                      c.summary, c.due_at, c.review_on, c.status, c.source_channel,
                      c.updated_at, c.version, c.created_at
               FROM commitments c JOIN people p ON p.id=c.person_id
               WHERE c.status='active'
                 AND (c.due_at < ? OR (c.due_at IS NULL AND c.review_on <= ?))""",
            # A conservative UTC cutoff covers every possible host offset. The
            # exact local date is checked below before including any row.
            (
                (today + timedelta(days=9)).isoformat(),
                (today + timedelta(days=1)).isoformat(),
            ),
        ).fetchall()

    return _DueSoonSnapshot(
        total_people, total_active_commitments, person_rows, commitment_rows
    )


def _project_due_soon(
    snapshot: _DueSoonSnapshot, today: date, zone: Any, *, leap_day_policy: str
) -> dict[str, Any]:
    people_alerts: list[dict[str, Any]] = []
    for row in snapshot.people:
        people_alerts.extend(
            _due_soon_person_alerts(row, today, zone, leap_day_policy=leap_day_policy)
        )
    people_alerts.sort(
        key=lambda a: (
            a["days_until"],
            a["display_name"].casefold(),
            a["person_id"],
            0 if a["kind"] == "birthday" else 1,
        )
    )

    urgent_commitments: list[tuple[Any, dict[str, Any]]] = []
    for row in snapshot.commitments:
        days = _due_soon_commitment_days(row, today, zone)
        if days is not None:
            sort_key = (
                days,
                0 if row["due_at"] is not None else 1,
                row["due_at"] or "",
                row["review_on"] or "",
                row["created_at"],
                row["id"],
            )
            urgent_commitments.append(
                (
                    sort_key,
                    _enrich_http_commitment(
                        {
                            key: value
                            for key, value in dict(row).items()
                            if key != "created_at"
                        },
                        zone,
                    ),
                )
            )
    urgent_commitments.sort(key=lambda item: item[0])

    return {
        "today": today.isoformat(),
        "total_people": snapshot.total_people,
        "total_active_commitments": snapshot.total_active_commitments,
        "people_alerts": people_alerts,
        "commitments": [item for _, item in urgent_commitments],
    }
