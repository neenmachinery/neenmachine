"""Deterministic local classification and anchored date/tax-year extraction rules.

Pure local logic for NM-268 S2b:
- Consumes OCR page text and confidence values; never performs network, disk,
  Keychain, or provider calls.
- Classifies into a fixed category enum using fixed token/regex scores only.
- Extracts optional issue date, expiry date, and tax year only near explicit
  labels, handling ISO and common Canadian English/French forms plus OCR `0`/`O`
  drift. Ambiguous dates, drifted dates, impossible dates, low OCR confidence,
  conflicting evidence, truncation, or malformed text never auto-confirm and
  always require operator review.
- Never extracts or stores document numbers. Output reasons and errors are fixed
  content-free enums and never include OCR text.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal, Protocol

from .errors import VaultError

RULES_VERSION = "nm-rules-v1"

Category = Literal[
    "identity",
    "passport",
    "driver_licence",
    "lease",
    "warranty",
    "tax_receipt",
    "insurance",
    "other",
]

CATEGORIES: tuple[Category, ...] = (
    "identity",
    "passport",
    "driver_licence",
    "lease",
    "warranty",
    "tax_receipt",
    "insurance",
    "other",
)
ALLOWED_CATEGORIES: frozenset[str] = frozenset(CATEGORIES)
EXPIRY_CATEGORIES: frozenset[str] = frozenset(
    {
        "identity",
        "passport",
        "driver_licence",
        "lease",
        "warranty",
        "insurance",
    }
)

ReasonCode = Literal[
    "category_anchor_match",
    "expiry_label_match",
    "issue_label_match",
    "tax_year_label_match",
    "empty_text",
    "no_category_match",
    "low_category_confidence",
    "conflicting_categories",
    "missing_ocr_confidence",
    "low_ocr_confidence",
    "ambiguous_date",
    "impossible_date",
    "conflicting_dates",
    "expiry_before_issue",
    "conflicting_tax_years",
    "ocr_digit_drift",
    "input_truncated",
    "malformed_text",
    "category_expiry_mismatch",
    "category_tax_year_mismatch",
]

CANONICAL_REASONS: tuple[ReasonCode, ...] = (
    "category_anchor_match",
    "expiry_label_match",
    "issue_label_match",
    "tax_year_label_match",
    "empty_text",
    "no_category_match",
    "low_category_confidence",
    "conflicting_categories",
    "missing_ocr_confidence",
    "low_ocr_confidence",
    "ambiguous_date",
    "impossible_date",
    "conflicting_dates",
    "expiry_before_issue",
    "conflicting_tax_years",
    "ocr_digit_drift",
    "input_truncated",
    "malformed_text",
    "category_expiry_mismatch",
    "category_tax_year_mismatch",
)
ALLOWED_REASONS: frozenset[str] = frozenset(CANONICAL_REASONS)
REVIEW_REASONS: frozenset[str] = frozenset(
    {
        "empty_text",
        "no_category_match",
        "low_category_confidence",
        "conflicting_categories",
        "missing_ocr_confidence",
        "low_ocr_confidence",
        "ambiguous_date",
        "impossible_date",
        "conflicting_dates",
        "expiry_before_issue",
        "conflicting_tax_years",
        "ocr_digit_drift",
        "input_truncated",
        "malformed_text",
        "category_expiry_mismatch",
        "category_tax_year_mismatch",
    }
)

RULES_ERROR_CODES: frozenset[str] = frozenset(
    {
        "invalid_pages",
        "invalid_page_text",
        "invalid_confidence",
        "invalid_locale",
    }
)

DEFAULT_LOCALE = "en-CA"
SUPPORTED_LOCALES: frozenset[str] = frozenset({"en-CA", "fr-CA", "en-GB", "en-US"})
_DMY_LOCALES: frozenset[str] = frozenset({"en-CA", "fr-CA", "en-GB"})
_LOCALE_CANONICAL: dict[str, str] = {loc.lower(): loc for loc in SUPPORTED_LOCALES}

MAX_ANALYZED_PAGES = 100
MAX_ANALYZED_CHARS = 200_000
MAX_LABEL_MATCHES = 200
MAX_WINDOW_CANDIDATES = 16
LABEL_PROXIMITY_CHARS = 64
MAX_GAP_WORDS = 3

MIN_CATEGORY_SCORE = 4
AUTO_CONFIRM_SCORE = 6
AUTO_CONFIRM_MARGIN = 3
CONFLICT_MARGIN = 4

LOW_OCR_CONFIDENCE_THRESHOLD = 0.80
MIN_PAGE_OCR_CONFIDENCE_THRESHOLD = 0.70

MIN_DATE_YEAR = 1900
MAX_DATE_YEAR = 2150
MIN_TAX_YEAR = 1970
MAX_TAX_YEAR = 2100

_INVISIBLE_FORMAT_CHARS = frozenset(
    "\u00ad\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2060\u2066\u2067\u2068\u2069\ufeff"
)
_QUOTE_DASH_TABLE = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201b": "'",
        "\u2032": "'",
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
    }
)


class RulesInputError(VaultError):
    """Fixed, content-free validation error for invalid rules API arguments."""

    def __init__(self, code: str) -> None:
        if code not in RULES_ERROR_CODES:
            raise ValueError("unsupported rules error code")
        super().__init__(code)


class OCRPageProtocol(Protocol):
    """Minimal duck-typed OCR page contract accepted by `classify_pages`."""

    @property
    def text(self) -> str: ...

    @property
    def confidence(self) -> float | None: ...


@dataclass(frozen=True, slots=True)
class OCRPageInput:
    """One OCR page's text and optional confidence (0.0..1.0)."""

    text: str
    confidence: float | None = None
    page_number: int | None = None

    def __repr__(self) -> str:
        length = len(self.text) if type(self.text) is str else -1
        return (
            f"OCRPageInput(chars={length}, confidence={self.confidence!r}, "
            f"page_number={self.page_number!r})"
        )


@dataclass(frozen=True, slots=True)
class CategoryCandidate:
    """One non-zero deterministic category score candidate (content-free)."""

    category: Category
    score: int


@dataclass(frozen=True, slots=True)
class FieldConfirmations:
    """Per-field auto-confirmation flags."""

    category: bool
    issue_date: bool
    expiry_date: bool
    tax_year: bool


@dataclass(frozen=True, slots=True)
class ClassificationResult:
    """Deterministic candidate metadata returned by local classification rules."""

    category: Category
    issue_date: str | None
    expiry_date: str | None
    tax_year: int | None
    confidence: float
    category_confidence: float
    ocr_confidence: float | None
    needs_review: bool
    confirmations: FieldConfirmations
    reasons: tuple[ReasonCode, ...]
    candidates: tuple[CategoryCandidate, ...]

    def to_metadata(self) -> dict[str, Any]:
        """Serialize strictly content-free candidate metadata for encrypted storage."""
        return {
            "rules_version": RULES_VERSION,
            "category": self.category,
            "issue_date": self.issue_date,
            "expiry_date": self.expiry_date,
            "tax_year": self.tax_year,
            "confidence": self.confidence,
            "category_confidence": self.category_confidence,
            "ocr_confidence": self.ocr_confidence,
            "needs_review": self.needs_review,
            "confirmations": {
                "category": self.confirmations.category,
                "issue_date": self.confirmations.issue_date,
                "expiry_date": self.confirmations.expiry_date,
                "tax_year": self.confirmations.tax_year,
            },
            "reasons": list(self.reasons),
            "candidates": [
                {"category": c.category, "score": c.score} for c in self.candidates
            ],
        }


@dataclass(frozen=True, slots=True)
class _ScoreRule:
    weight: int
    pattern: re.Pattern[str]


def _r(weight: int, pattern: str) -> _ScoreRule:
    return _ScoreRule(weight=weight, pattern=re.compile(pattern))


# Fixed, readable token/regex scoring tables evaluated against folded text.
# Each rule contributes at most once per document (no repetition amplification).
_CATEGORY_RULES: dict[Category, tuple[_ScoreRule, ...]] = {
    "passport": (
        _r(4, r"\bpassport\b"),
        _r(4, r"\bpasseport\b"),
        _r(4, r"(?m)^p<[a-z]{3}[a-z<]{10,}"),
        _r(2, r"\bplace\s+of\s+birth\b"),
        _r(2, r"\blieu\s+de\s+naissance\b"),
        _r(2, r"\bissuing\s+authority\b"),
        _r(2, r"\bautorite\s+de\s+delivrance\b"),
        _r(2, r"\bnationality\b"),
        _r(2, r"\bnationalite\b"),
        _r(2, r"\bcountry\s+code\b"),
        _r(2, r"\bcode\s+du\s+pays\b"),
        _r(1, r"\bsurname\b"),
        _r(1, r"\bgiven\s+names?\b"),
        _r(1, r"\bprenoms?\b"),
    ),
    "driver_licence": (
        _r(4, r"\bdriver[' ]?s?\s+licen[cs]e\b"),
        _r(4, r"\bdriving\s+licen[cs]e\b"),
        _r(4, r"\boperator[' ]?s?\s+licen[cs]e\b"),
        _r(4, r"\bpermis\s+de\s+conduire\b"),
        _r(2, r"\blicen[cs]e\s+class\b"),
        _r(2, r"\bclass\s*[:#]?\s*[a-z][0-9]?\b"),
        _r(2, r"\bministry\s+of\s+transportation\b"),
        _r(2, r"\bmotor\s+vehicle\b"),
        _r(2, r"\bsaaq\b"),
        _r(2, r"\bicbc\b"),
        _r(2, r"\bserviceontario\b"),
        _r(2, r"\brestrictions?\b"),
        _r(2, r"\bendorsements?\b"),
        _r(1, r"\borgan\s+donor\b"),
        _r(1, r"\bdriver\b"),
    ),
    "identity": (
        _r(4, r"\bpermanent\s+resident\b"),
        _r(4, r"\bresident\s+permanent\b"),
        _r(4, r"\bidentity\s+card\b"),
        _r(4, r"\bcarte\s+d[' ]?identite\b"),
        _r(4, r"\bidentification\s+card\b"),
        _r(4, r"\bcarte\s+d[' ]?identification\b"),
        _r(4, r"\bphoto\s+card\b"),
        _r(4, r"\bhealth\s+card\b"),
        _r(4, r"\bcarte\s+d[' ]?assurance\s+maladie\b"),
        _r(4, r"\bbirth\s+certificate\b"),
        _r(4, r"\bcertificat\s+de\s+naissance\b"),
        _r(4, r"\bcitizenship\s+certificate\b"),
        _r(4, r"\bcertificat\s+de\s+citoyennete\b"),
        _r(4, r"\bnational\s+id(?:entity)?\b"),
        _r(4, r"\bservices\s+card\b"),
        _r(4, r"\bnexus\s+card\b"),
        _r(4, r"\bsocial\s+insurance\s+number\b"),
        _r(2, r"\bohip\b"),
        _r(2, r"\bramq\b"),
        _r(2, r"\bircc\b"),
        _r(2, r"\bimmigration,?\s+refugees\s+and\s+citizenship\b"),
        _r(2, r"\bhealth\s+insurance\s+card\b"),
        _r(2, r"\bgovernment\s+issued\s+id\b"),
        _r(1, r"\bdate\s+of\s+birth\b"),
        _r(1, r"\bdate\s+de\s+naissance\b"),
        _r(1, r"\bholder[' ]?s?\s+signature\b"),
    ),
    "lease": (
        _r(4, r"\blease\s+agreement\b"),
        _r(4, r"\bresidential\s+tenancy\b"),
        _r(4, r"\btenancy\s+agreement\b"),
        _r(4, r"\brental\s+agreement\b"),
        _r(4, r"\bbail\s+de\s+logement\b"),
        _r(4, r"\bcontrat\s+de\s+location\b"),
        _r(2, r"\blandlord\b"),
        _r(2, r"\btenant\b"),
        _r(2, r"\blessor\b"),
        _r(2, r"\blessee\b"),
        _r(2, r"\bmonthly\s+rent\b"),
        _r(2, r"\bsecurity\s+deposit\b"),
        _r(2, r"\blease\s+term\b"),
        _r(2, r"\brental\s+unit\b"),
        _r(2, r"\blocateur\b"),
        _r(2, r"\blocataire\b"),
        _r(2, r"\bloyer\b"),
        _r(1, r"\bpremises\b"),
        _r(1, r"\blease\b"),
        _r(1, r"\bsublet\b"),
    ),
    "warranty": (
        _r(4, r"\blimited\s+warranty\b"),
        _r(4, r"\bextended\s+warranty\b"),
        _r(4, r"\bwarranty\s+certificate\b"),
        _r(4, r"\bwarranty\s+coverage\b"),
        _r(4, r"\bmanufacturer[' ]?s?\s+warranty\b"),
        _r(4, r"\bproduct\s+warranty\b"),
        _r(4, r"\bprotection\s+plan\b"),
        _r(4, r"\bgarantie\s+limitee\b"),
        _r(4, r"\bgarantie\s+prolongee\b"),
        _r(4, r"\bcertificat\s+de\s+garantie\b"),
        _r(2, r"\bwarranty\b"),
        _r(2, r"\bgarantie\b"),
        _r(2, r"\bwarranty\s+period\b"),
        _r(2, r"\bproof\s+of\s+purchase\b"),
        _r(2, r"\bdefects?\s+in\s+materials?\b"),
        _r(2, r"\brepair\s+or\s+replace\b"),
        _r(2, r"\bapplecare\b"),
        _r(1, r"\bcoverage\s+period\b"),
        _r(1, r"\bpurchase\s+date\b"),
        _r(1, r"\bserial\b"),
    ),
    "tax_receipt": (
        _r(4, r"\btax\s+receipt\b"),
        _r(4, r"\bofficial\s+donation\s+receipt\b"),
        _r(4, r"\bcharitable\s+donation\s+receipt\b"),
        _r(4, r"\bnotice\s+of\s+assessment\b"),
        _r(4, r"\bavis\s+de\s+cotisation\b"),
        _r(4, r"\bcanada\s+revenue\s+agency\b"),
        _r(4, r"\bagence\s+du\s+revenu\s+du\s+canada\b"),
        _r(4, r"\brevenu\s+quebec\b"),
        _r(4, r"\bincome\s+tax\b"),
        _r(4, r"\bstatement\s+of\s+remuneration\s+paid\b"),
        _r(4, r"\bstatement\s+of\s+investment\s+income\b"),
        _r(4, r"\brrsp\s+contribution\s+receipt\b"),
        _r(4, r"\brecu\s+(?:officiel\s+)?d[' ]?impot\b"),
        _r(4, r"\brecu\s+de\s+don\b"),
        _r(4, r"\btuition\s+and\s+enrolment\s+certificate\b"),
        _r(4, r"\bt2202\b"),
        _r(4, r"\breleve\s+1\b"),
        _r(4, r"\bt4a?\s+(?:slip|statement|summary)\b"),
        _r(4, r"\bt5\s+(?:slip|statement|summary)\b"),
        _r(2, r"\btax\s+year\b"),
        _r(2, r"\btaxation\s+year\b"),
        _r(2, r"\bannee\s+d[' ]?imposition\b"),
        _r(2, r"\bcharitable\s+registration\b"),
        _r(2, r"\btax\s+deductible\b"),
        _r(2, r"\bgst\s*/?\s*hst\b"),
        _r(2, r"\btps\s*/?\s*tvq\b"),
        _r(2, r"\bsales\s+receipt\b"),
        _r(2, r"\bpayment\s+receipt\b"),
        _r(2, r"\bofficial\s+receipt\b"),
        _r(2, r"\breceipt\b"),
        _r(2, r"\brecu\b"),
        _r(1, r"\bsubtotal\b"),
        _r(1, r"\btotal\s+paid\b"),
        _r(1, r"\bamount\s+paid\b"),
        _r(1, r"\bdonation\b"),
    ),
    "insurance": (
        _r(4, r"\binsurance\s+policy\b"),
        _r(4, r"\bcertificate\s+of\s+insurance\b"),
        _r(4, r"\bpolice\s+d[' ]?assurance\b"),
        _r(4, r"\bcertificat\s+d[' ]?assurance\b"),
        _r(4, r"\bauto\s+insurance\b"),
        _r(4, r"\bhome\s+insurance\b"),
        _r(4, r"\btenant\s+insurance\b"),
        _r(4, r"\brenter[' ]?s?\s+insurance\b"),
        _r(4, r"\btravel\s+insurance\b"),
        _r(4, r"\blife\s+insurance\b"),
        _r(4, r"\bproof\s+of\s+insurance\b"),
        _r(4, r"\bmotor\s+vehicle\s+liability\s+insurance\b"),
        _r(4, r"\bdeclaration\s+page\b"),
        _r(2, r"\binsurance\b"),
        _r(2, r"\bassurance\b(?!\s+maladie\b)"),
        _r(2, r"\bpolicyholder\b"),
        _r(2, r"\binsured\b"),
        _r(2, r"\bdeductible\b"),
        _r(2, r"\bpremium\b"),
        _r(2, r"\bprime\s+d[' ]?assurance\b"),
        _r(2, r"\bunderwriter\b"),
        _r(2, r"\bliability\s+coverage\b"),
        _r(2, r"\bpolicy\s+term\b"),
        _r(2, r"\bpolicy\s+period\b"),
        _r(1, r"\bbeneficiary\b"),
        _r(1, r"\binsurer\b"),
        _r(1, r"\bcoverage\b"),
    ),
}

# Month name lookup (folded English + French) -> (month_number, had_ocr_drift).
_MONTH_MAP: dict[str, tuple[int, bool]] = {
    "jan": (1, False),
    "janv": (1, False),
    "january": (1, False),
    "janvier": (1, False),
    "feb": (2, False),
    "fev": (2, False),
    "fevr": (2, False),
    "february": (2, False),
    "fevrier": (2, False),
    "mar": (3, False),
    "march": (3, False),
    "mars": (3, False),
    "apr": (4, False),
    "avr": (4, False),
    "april": (4, False),
    "avril": (4, False),
    "may": (5, False),
    "mai": (5, False),
    "jun": (6, False),
    "june": (6, False),
    "juin": (6, False),
    "jul": (7, False),
    "juil": (7, False),
    "july": (7, False),
    "juillet": (7, False),
    "aug": (8, False),
    "august": (8, False),
    "aout": (8, False),
    "a0ut": (8, True),
    "sep": (9, False),
    "sept": (9, False),
    "september": (9, False),
    "septembre": (9, False),
    "oct": (10, False),
    "october": (10, False),
    "octobre": (10, False),
    "0ct": (10, True),
    "0ctober": (10, True),
    "0ctobre": (10, True),
    "nov": (11, False),
    "november": (11, False),
    "novembre": (11, False),
    "n0v": (11, True),
    "n0vember": (11, True),
    "n0vembre": (11, True),
    "dec": (12, False),
    "december": (12, False),
    "decembre": (12, False),
}

_MONTH_ALT = "|".join(sorted(_MONTH_MAP.keys(), key=len, reverse=True))
_MONTH_PAIR = rf"(?P<m1>{_MONTH_ALT})\.?(?:\s*/\s*(?P<m2>{_MONTH_ALT})\.?)?"

_EXPIRY_LABEL_PATTERNS: tuple[str, ...] = (
    r"\bdate\s+of\s+expiry\b",
    r"\bdate\s+of\s+expiration\b",
    r"\bdate\s+d[' ]?expiration\b",
    r"\bexpiry\s+date\b",
    r"\bexpiration\s+date\b",
    r"\bwarranty\s+end\s+date\b",
    r"\bwarranty\s+expires?\b",
    r"\bwarranty\s+until\b",
    r"\bpolicy\s+end\s+date\b",
    r"\bpolicy\s+expires?\b",
    r"\blease\s+end\s+date\b",
    r"\blease\s+ends?\b",
    r"\bcoverage\s+ends?\b",
    r"\bterm\s+ends?\b",
    r"\bvalid\s+until\b",
    r"\bvalid\s+through\b",
    r"\bvalid\s+thru\b",
    r"\bvalid\s+to\b",
    r"\bgood\s+through\b",
    r"\bgood\s+thru\b",
    r"\bvalide\s+jusqu[' ]?au\b",
    r"\bdate\s+de\s+fin\b",
    r"\bend\s+date\b",
    r"\bexpires\s+on\b",
    r"\bexpired\s+on\b",
    r"\bexpire\s+le\b",
    r"\bexpiry\b",
    r"\bexpiration\b",
    r"\bexpires\b",
    r"\bexpired\b",
    r"\becheance\b",
    r"\bexp\s+date\b",
    rf"\bexp(?:\.(?=\s|$|:)|(?=\s*[:#/-]|\s+(?:[0-9o]|{_MONTH_ALT}\b)))",
)

_ISSUE_LABEL_PATTERNS: tuple[str, ...] = (
    r"\bdate\s+of\s+issue\b",
    r"\bdate\s+de\s+delivrance\b",
    r"\bdate\s+d[' ]?emission\b",
    r"\bdate\s+d[' ]?entree\s+en\s+vigueur\b",
    r"\bdate\s+of\s+purchase\b",
    r"\bdate\s+d[' ]?achat\b",
    r"\bdate\s+of\s+receipt\b",
    r"\bdate\s+du\s+recu\b",
    r"\bdate\s+of\s+assessment\b",
    r"\bissue\s+date\b",
    r"\bissued\s+on\b",
    r"\bdelivre\s+le\b",
    r"\bemis\s+le\b",
    r"\beffective\s+date\b",
    r"\bcommencement\s+date\b",
    r"\blease\s+start\s+date\b",
    r"\blease\s+start\b",
    r"\bdate\s+de\s+debut\b",
    r"\bstart\s+date\b",
    r"\bpurchase\s+date\b",
    r"\breceipt\s+date\b",
    r"\bassessment\s+date\b",
    r"\bissued\b",
    r"\biss\s+date\b",
    rf"\biss(?:\.(?=\s|$|:)|(?=\s*[:#/-]|\s+(?:[0-9o]|{_MONTH_ALT}\b)))",
)

_TAX_YEAR_LABEL_PATTERNS: tuple[str, ...] = (
    r"\bfor\s+(?:the\s+)?tax(?:ation)?\s+year\b",
    r"\btaxation\s+year\b",
    r"\btax\s+year\b",
    r"\bpour\s+l[' ]?annee\s+d[' ]?imposition\b",
    r"\bannee\s+d[' ]?imposition\b",
    r"\bannee\s+fiscale\b",
)

_NON_TARGET_STOP_PATTERNS: tuple[str, ...] = (
    r"\bdate\s+of\s+birth\b",
    r"\bdate\s+de\s+naissance\b",
    r"\bbirth\s*date\b",
    r"\bdob\b",
    r"\bsigned\s+on\b",
    r"\bsignature\b",
    r"\bprinted\s+on\b",
    r"\bprinted\b",
    r"\bpassport\s+(?:no\.?|number)\b",
    r"\blicen[cs]e\s+(?:no\.?|number)\b",
    r"\bpolicy\s+(?:no\.?|number)\b",
    r"\bdocument\s+(?:no\.?|number)\b",
    r"\baccount\s+(?:no\.?|number)\b",
    r"\bserial\s+(?:no\.?|number)\b",
)

_EXPIRY_LABEL_RE = re.compile("|".join(_EXPIRY_LABEL_PATTERNS))
_ISSUE_LABEL_RE = re.compile("|".join(_ISSUE_LABEL_PATTERNS))
_TAX_YEAR_LABEL_RE = re.compile("|".join(_TAX_YEAR_LABEL_PATTERNS))
_STOP_LABEL_RE = re.compile(
    "|".join(
        _EXPIRY_LABEL_PATTERNS
        + _ISSUE_LABEL_PATTERNS
        + _TAX_YEAR_LABEL_PATTERNS
        + _NON_TARGET_STOP_PATTERNS
    )
)

# Date candidate regexes evaluated on short proximity slices only (O(1) bounded).
_ISO_NUMERIC_RE = re.compile(
    r"(?<![0-9a-z])(?P<y>[0-9o]{4})(?P<sep>[/.\-])(?P<m>[0-9o]{1,2})(?P=sep)(?P<d>[0-9o]{1,2})(?![0-9a-z])"
)
_NAMED_YMD_RE = re.compile(
    rf"(?<![0-9a-z])(?P<y>[0-9o]{{4}})[\s,\-/]+{_MONTH_PAIR}[\s,\-/]+(?P<d>[0-9o]{{1,2}})(?:st|nd|rd|th|er)?(?![0-9a-z])"
)
_NAMED_DMY_RE = re.compile(
    rf"(?<![0-9a-z])(?P<d>[0-9o]{{1,2}})(?:st|nd|rd|th|er)?[\s,\-/]+{_MONTH_PAIR}[\s,\-/]+(?P<y>[0-9o]{{4}})(?![0-9a-z])"
)
_NAMED_MDY_RE = re.compile(
    rf"(?<![0-9a-z]){_MONTH_PAIR}[\s,\-]+(?P<d>[0-9o]{{1,2}})(?:st|nd|rd|th|er)?[\s,]+(?P<y>[0-9o]{{4}})(?![0-9a-z])"
)
_SLASH_NUMERIC_RE = re.compile(
    r"(?<![0-9a-z])(?P<a>[0-9o]{1,2})(?P<sep>[/.\-])(?P<b>[0-9o]{1,2})(?P=sep)(?P<y>[0-9o]{4})(?![0-9a-z])"
)
_SHORT_TWO_DIGIT_DATE_RE = re.compile(
    r"(?<![0-9a-z/.\-])(?P<a>[0-9o]{1,2})(?P<sep>[/.\-])(?P<b>[0-9o]{1,2})(?:(?P=sep)(?P<y>[0-9o]{2}))?(?![0-9a-z/.\-])"
)
_TAX_YEAR_TOKEN_RE = re.compile(
    r"(?<![0-9a-z/.\-$£€])(?P<y>[0-9o]{4})(?![0-9a-z]|[/.\-][0-9o]{1,2}[/.\-][0-9o]{1,2})"
)
_TAX_YEAR_RANGE_NEXT_RE = re.compile(
    r"^\s*(?:[-/,]|to|or|ou|a|and|et)\s*(?P<y>[0-9o]{4})(?![0-9a-z]|[/.\-][0-9o]{1,2}[/.\-][0-9o]{1,2})"
)
_TAX_YEAR_BEFORE_RE = re.compile(r"(?<![0-9a-z/.\-$£€])(?P<y>[0-9o]{4})\s*$")
_GAP_WORD_RE = re.compile(r"[a-z0-9]+")
_MAX_COMBINING_RUN = 4
_COMBINING_STORM_THRESHOLD = 8


@dataclass(frozen=True, slots=True)
class _PreparedDocument:
    text: str
    ocr_confidence: float | None
    min_page_confidence: float | None
    has_text: bool
    truncated: bool
    malformed: bool


@dataclass(frozen=True, slots=True)
class _DateParseOutcome:
    iso_date: str | None
    ambiguous: bool = False
    drifted: bool = False
    impossible: bool = False


@dataclass(frozen=True, slots=True)
class _DateFieldResult:
    iso_date: str | None
    matched_label: bool
    ambiguous: bool
    drifted: bool
    impossible: bool
    conflicting: bool
    truncated: bool


@dataclass(frozen=True, slots=True)
class _TaxYearFieldResult:
    tax_year: int | None
    matched_label: bool
    drifted: bool
    impossible: bool
    conflicting: bool
    truncated: bool


def _normalize_locale(locale: str) -> str:
    if type(locale) is not str:
        raise RulesInputError("invalid_locale")
    key = locale.strip().replace("_", "-").lower()
    canonical = _LOCALE_CANONICAL.get(key)
    if canonical is None:
        raise RulesInputError("invalid_locale")
    return canonical


def _validate_confidence(value: object) -> float | None:
    if value is None:
        return None
    if type(value) is bool or not isinstance(value, (int, float)):
        raise RulesInputError("invalid_confidence")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        raise RulesInputError("invalid_confidence")
    return numeric


def _clean_raw_chars(raw: str) -> tuple[str, bool]:
    malformed = False
    combining_run = 0
    cleaned_chars: list[str] = []
    for ch in raw:
        code = ord(ch)
        if (
            0xD800 <= code <= 0xDFFF
            or code == 0
            or code == 0xFFFD
            or (code < 32 and ch not in ("\n", "\r", "\t"))
            or 0x7F <= code <= 0x9F
        ):
            malformed = True
            combining_run = 0
            cleaned_chars.append(" ")
            continue
        if ch in _INVISIBLE_FORMAT_CHARS:
            continue
        if unicodedata.category(ch) == "Mn":
            combining_run += 1
            if combining_run > _COMBINING_STORM_THRESHOLD:
                malformed = True
            if combining_run > _MAX_COMBINING_RUN:
                continue
        else:
            combining_run = 0
        cleaned_chars.append(ch)
    return "".join(cleaned_chars), malformed


def _sanitize_and_fold(raw: str, max_chars: int) -> tuple[str, bool, bool]:
    """Sanitize bad Unicode and fold accents/case within strict character bounds."""
    truncated = False
    if len(raw) > max_chars:
        raw = raw[:max_chars]
        truncated = True

    cleaned, malformed = _clean_raw_chars(raw)
    sanitized = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    folded = unicodedata.normalize("NFKC", sanitized).translate(_QUOTE_DASH_TABLE)
    if len(folded) > max_chars:
        folded = folded[:max_chars]
        truncated = True
    decomposed = unicodedata.normalize("NFD", folded)
    stripped = "".join(
        ch for ch in decomposed if unicodedata.category(ch) != "Mn"
    ).casefold()
    return stripped, malformed, truncated


def _aggregate_ocr_confidence(
    page_metrics: list[tuple[float, int]],
) -> tuple[float | None, float | None]:
    if not page_metrics:
        return None, None
    weighted_chars = sum(chars for _, chars in page_metrics if chars > 0)
    if weighted_chars > 0:
        weighted_sum = sum(conf * chars for conf, chars in page_metrics if chars > 0)
        ocr_conf = round(weighted_sum / weighted_chars, 3)
        min_conf = min(conf for conf, chars in page_metrics if chars > 0)
        return ocr_conf, min_conf
    mean_conf = round(sum(conf for conf, _ in page_metrics) / len(page_metrics), 3)
    return mean_conf, mean_conf


def _prepare_pages(pages: Sequence[OCRPageProtocol]) -> _PreparedDocument:
    if isinstance(pages, (str, bytes, bytearray)) or not isinstance(pages, Sequence):
        raise RulesInputError("invalid_pages")

    truncated = len(pages) > MAX_ANALYZED_PAGES
    malformed = False
    remaining = MAX_ANALYZED_CHARS
    page_texts: list[str] = []
    page_metrics: list[tuple[float, int]] = []

    for page in pages[:MAX_ANALYZED_PAGES]:
        raw_text = getattr(page, "text", None)
        if type(raw_text) is not str:
            raise RulesInputError("invalid_page_text")
        conf = _validate_confidence(getattr(page, "confidence", None))

        if remaining <= 0:
            truncated = truncated or bool(raw_text)
            continue

        folded, page_malformed, page_truncated = _sanitize_and_fold(raw_text, remaining)
        malformed = malformed or page_malformed
        truncated = truncated or page_truncated
        remaining -= len(folded)
        page_texts.append(folded)
        if conf is not None:
            page_metrics.append((conf, sum(not ch.isspace() for ch in folded)))

    joined = "\n\n".join(text for text in page_texts if text.strip())
    ocr_conf, min_conf = _aggregate_ocr_confidence(page_metrics)
    return _PreparedDocument(
        text=joined,
        ocr_confidence=ocr_conf,
        min_page_confidence=min_conf,
        has_text=bool(joined),
        truncated=truncated,
        malformed=malformed,
    )


def _score_categories(
    text: str,
) -> tuple[Category, tuple[CategoryCandidate, ...], float, bool, list[ReasonCode]]:
    if not text:
        return "other", (), 0.0, False, ["empty_text"]

    scored: list[CategoryCandidate] = []
    for category in CATEGORIES:
        rules = _CATEGORY_RULES.get(category)
        if not rules:
            continue
        total = sum(rule.weight for rule in rules if rule.pattern.search(text))
        if total > 0:
            scored.append(CategoryCandidate(category=category, score=total))

    if not scored:
        return "other", (), 0.0, False, ["no_category_match"]

    scored.sort(key=lambda item: (-item.score, CATEGORIES.index(item.category)))
    candidates = tuple(scored)
    top = scored[0]
    runner_up_score = scored[1].score if len(scored) > 1 else 0
    margin = top.score - runner_up_score

    if top.score < MIN_CATEGORY_SCORE:
        conf = round(min(0.45, top.score / 10.0), 3)
        return "other", candidates, conf, False, ["low_category_confidence"]

    conflicting = runner_up_score >= MIN_CATEGORY_SCORE and (
        margin < CONFLICT_MARGIN or top.score < runner_up_score * 2
    )
    base = 0.55 + 0.40 * min(1.0, (top.score - MIN_CATEGORY_SCORE) / 6.0)
    if runner_up_score > 0:
        base *= top.score / (top.score + runner_up_score)
    category_conf = round(max(0.0, min(1.0, base)), 3)

    reasons: list[ReasonCode] = ["category_anchor_match"]
    if conflicting:
        reasons.append("conflicting_categories")
        return top.category, candidates, category_conf, False, reasons

    if top.score < AUTO_CONFIRM_SCORE or margin < AUTO_CONFIRM_MARGIN:
        reasons.append("low_category_confidence")
        return top.category, candidates, category_conf, False, reasons

    return top.category, candidates, category_conf, True, reasons


def _parse_digit_token(raw: str) -> tuple[int, bool] | None:
    if not raw or any(ch not in "0123456789o" for ch in raw):
        return None
    drifted = "o" in raw
    return int(raw.replace("o", "0")), drifted


def _build_iso_date(year: int, month: int, day: int) -> str | None:
    if not (MIN_DATE_YEAR <= year <= MAX_DATE_YEAR):
        return None
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _resolve_month_pair(
    first: str, second: str | None
) -> tuple[int | None, bool, bool]:
    """Return (month_number, drifted, mismatched)."""
    m1 = _MONTH_MAP.get(first)
    if m1 is None:
        return None, False, False
    month_num, drifted = m1
    if second is None:
        return month_num, drifted, False
    m2 = _MONTH_MAP.get(second)
    if m2 is None or m2[0] != month_num:
        return None, drifted or (m2 is not None and m2[1]), True
    return month_num, drifted or m2[1], False


def _parse_iso_numeric(match: re.Match[str]) -> _DateParseOutcome | None:
    year_tok = _parse_digit_token(match.group("y"))
    month_tok = _parse_digit_token(match.group("m"))
    day_tok = _parse_digit_token(match.group("d"))
    if year_tok is None or month_tok is None or day_tok is None:
        return None
    drifted = year_tok[1] or month_tok[1] or day_tok[1]
    iso = _build_iso_date(year_tok[0], month_tok[0], day_tok[0])
    if iso is None:
        return _DateParseOutcome(iso_date=None, drifted=drifted, impossible=True)
    return _DateParseOutcome(iso_date=iso, drifted=drifted)


def _parse_named_month(match: re.Match[str]) -> _DateParseOutcome | None:
    year_tok = _parse_digit_token(match.group("y"))
    day_tok = _parse_digit_token(match.group("d"))
    if year_tok is None or day_tok is None:
        return None
    month_num, month_drifted, mismatched = _resolve_month_pair(
        match.group("m1"), match.group("m2")
    )
    drifted = year_tok[1] or day_tok[1] or month_drifted
    if mismatched or month_num is None:
        return _DateParseOutcome(iso_date=None, drifted=drifted, impossible=True)
    iso = _build_iso_date(year_tok[0], month_num, day_tok[0])
    if iso is None:
        return _DateParseOutcome(iso_date=None, drifted=drifted, impossible=True)
    return _DateParseOutcome(iso_date=iso, drifted=drifted)


def _parse_slash_numeric(
    match: re.Match[str], *, dmy_preferred: bool
) -> _DateParseOutcome | None:
    first_tok = _parse_digit_token(match.group("a"))
    second_tok = _parse_digit_token(match.group("b"))
    year_tok = _parse_digit_token(match.group("y"))
    if first_tok is None or second_tok is None or year_tok is None:
        return None
    a, b, year = first_tok[0], second_tok[0], year_tok[0]
    drifted = first_tok[1] or second_tok[1] or year_tok[1]

    dmy_iso = _build_iso_date(year, b, a)
    mdy_iso = _build_iso_date(year, a, b)

    if dmy_iso is None and mdy_iso is None:
        return _DateParseOutcome(iso_date=None, drifted=drifted, impossible=True)
    if dmy_iso is not None and mdy_iso is not None:
        if dmy_iso == mdy_iso:
            return _DateParseOutcome(iso_date=dmy_iso, drifted=drifted)
        chosen = dmy_iso if dmy_preferred else mdy_iso
        return _DateParseOutcome(iso_date=chosen, ambiguous=True, drifted=drifted)
    return _DateParseOutcome(iso_date=dmy_iso or mdy_iso, drifted=drifted)


def _parse_short_ambiguous(match: re.Match[str]) -> _DateParseOutcome | None:
    first_tok = _parse_digit_token(match.group("a"))
    second_tok = _parse_digit_token(match.group("b"))
    if first_tok is None or second_tok is None:
        return None
    year_group = match.group("y")
    year_tok = _parse_digit_token(year_group) if year_group is not None else None
    if year_group is not None and year_tok is None:
        return None
    drifted = first_tok[1] or second_tok[1] or (year_tok is not None and year_tok[1])
    if year_group is None:
        # Require plausible MM/YY (2-digit month 1..12 and 2-digit year).
        if 1 <= first_tok[0] <= 12 and len(match.group("b")) == 2:
            return _DateParseOutcome(iso_date=None, ambiguous=True, drifted=drifted)
        if drifted and len(match.group("a")) == 2 and len(match.group("b")) == 2:
            return _DateParseOutcome(iso_date=None, drifted=True, impossible=True)
        return None
    a, b = first_tok[0], second_tok[0]
    if a == 0 or b == 0 or a > 31 or b > 31 or (a > 12 and b > 12):
        return _DateParseOutcome(iso_date=None, drifted=drifted, impossible=True)
    return _DateParseOutcome(iso_date=None, ambiguous=True, drifted=drifted)


def _slice_proximity_window(text: str, start: int) -> str:
    window = text[start : start + LABEL_PROXIMITY_CHARS]
    blank_idx = window.find("\n\n")
    if blank_idx != -1:
        window = window[:blank_idx]
    first_nl = window.find("\n")
    if first_nl != -1:
        second_nl = window.find("\n", first_nl + 1)
        if second_nl != -1:
            window = window[:second_nl]
    stop = _STOP_LABEL_RE.search(window)
    if stop is not None:
        window = window[: stop.start()]
    return window


def _is_valid_gap(prefix: str, *, allow_leading_dot: bool = True) -> bool:
    if ";" in prefix:
        return False
    check = prefix.lstrip()
    if allow_leading_dot and check.startswith("."):
        check = check[1:]
    # Reject sentence boundaries while allowing label abbreviations like "exp."
    if ". " in check:
        return False
    words = _GAP_WORD_RE.findall(prefix)
    return len(words) <= MAX_GAP_WORDS


_DATE_PARSERS: tuple[tuple[re.Pattern[str], int], ...] = (
    (_ISO_NUMERIC_RE, 0),
    (_NAMED_YMD_RE, 1),
    (_NAMED_DMY_RE, 1),
    (_NAMED_MDY_RE, 1),
    (_SLASH_NUMERIC_RE, 2),
    (_SHORT_TWO_DIGIT_DATE_RE, 3),
)


def _parse_date_candidate(
    kind: int,
    match: re.Match[str],
    *,
    dmy_preferred: bool,
) -> _DateParseOutcome | None:
    if kind == 0:
        return _parse_iso_numeric(match)
    if kind == 1:
        return _parse_named_month(match)
    if kind == 2:
        return _parse_slash_numeric(match, dmy_preferred=dmy_preferred)
    return _parse_short_ambiguous(match)


def _collect_window_dates(
    window: str, *, dmy_preferred: bool
) -> tuple[list[_DateParseOutcome], bool]:
    """Collect and parse every non-overlapping date-shaped candidate in one window."""
    candidates: list[tuple[int, int, int, re.Match[str]]] = []
    truncated = False
    for pattern, kind in _DATE_PARSERS:
        for count, match in enumerate(pattern.finditer(window)):
            if count >= MAX_WINDOW_CANDIDATES:
                truncated = True
                break
            candidates.append(
                (match.start(), kind, -(match.end() - match.start()), match)
            )
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))

    outcomes: list[_DateParseOutcome] = []
    cursor = 0
    for start, kind, _, match in candidates:
        if start < cursor:
            continue
        if not _is_valid_gap(window[cursor:start], allow_leading_dot=not outcomes):
            break
        outcome = _parse_date_candidate(kind, match, dmy_preferred=dmy_preferred)
        if outcome is None:
            continue
        outcomes.append(outcome)
        cursor = match.end()
    return outcomes, truncated


def _extract_labeled_dates(
    text: str,
    label_re: re.Pattern[str],
    *,
    dmy_preferred: bool,
) -> _DateFieldResult:
    if not text:
        return _DateFieldResult(None, False, False, False, False, False, False)

    found_dates: set[str] = set()
    matched_label = False
    ambiguous = False
    drifted = False
    impossible = False
    truncated = False

    for count, match in enumerate(label_re.finditer(text)):
        if count >= MAX_LABEL_MATCHES:
            truncated = True
            break
        window = _slice_proximity_window(text, match.end())
        outcomes, win_truncated = _collect_window_dates(
            window, dmy_preferred=dmy_preferred
        )
        truncated = truncated or win_truncated
        for outcome in outcomes:
            matched_label = True
            ambiguous = ambiguous or outcome.ambiguous
            drifted = drifted or outcome.drifted
            impossible = impossible or outcome.impossible
            if outcome.iso_date is not None:
                found_dates.add(outcome.iso_date)

    conflicting = len(found_dates) > 1
    iso_date = None if conflicting or not found_dates else next(iter(found_dates))
    return _DateFieldResult(
        iso_date=iso_date,
        matched_label=matched_label,
        ambiguous=ambiguous,
        drifted=drifted,
        impossible=impossible,
        conflicting=conflicting,
        truncated=truncated,
    )


def _record_tax_year_candidate(
    raw: str,
    years: set[int],
) -> tuple[bool, bool, bool]:
    """Return (matched, drifted, impossible)."""
    parsed = _parse_digit_token(raw)
    if parsed is None:
        return False, False, False
    year_val, drifted = parsed
    if MIN_TAX_YEAR <= year_val <= MAX_TAX_YEAR:
        years.add(year_val)
        return True, drifted, False
    return True, drifted, True


def _scan_forward_tax_years(window: str, years: set[int]) -> tuple[bool, bool, bool]:
    """Scan one label's forward window for a tax year (and optional range end)."""
    tok = _TAX_YEAR_TOKEN_RE.search(window)
    if tok is None or not _is_valid_gap(window[: tok.start()]):
        return False, False, False
    matched, drifted, impossible = _record_tax_year_candidate(tok.group("y"), years)
    if not matched:
        return False, False, False
    pos = tok.end()
    while True:
        tail_match = _TAX_YEAR_RANGE_NEXT_RE.match(window[pos:])
        if tail_match is None:
            break
        _, tail_drift, tail_imp = _record_tax_year_candidate(
            tail_match.group("y"), years
        )
        drifted = drifted or tail_drift
        impossible = impossible or tail_imp
        pos += tail_match.end()
    return True, drifted, impossible


def _extract_tax_year(text: str) -> _TaxYearFieldResult:
    if not text:
        return _TaxYearFieldResult(None, False, False, False, False, False)

    years: set[int] = set()
    matched_label = False
    drifted = False
    impossible = False
    truncated = False

    for count, match in enumerate(_TAX_YEAR_LABEL_RE.finditer(text)):
        if count >= MAX_LABEL_MATCHES:
            truncated = True
            break

        window = _slice_proximity_window(text, match.end())
        fwd_matched, fwd_drift, fwd_imp = _scan_forward_tax_years(window, years)
        if fwd_matched:
            matched_label = True
            drifted = drifted or fwd_drift
            impossible = impossible or fwd_imp

        line_start = text.rfind("\n", 0, match.start()) + 1
        before = text[max(line_start, match.start() - 12) : match.start()]
        back_match = _TAX_YEAR_BEFORE_RE.search(before)
        if back_match is not None:
            back_matched, back_drift, back_imp = _record_tax_year_candidate(
                back_match.group("y"), years
            )
            if back_matched:
                matched_label = True
                drifted = drifted or back_drift
                impossible = impossible or back_imp

    if len(years) > 1:
        return _TaxYearFieldResult(
            tax_year=None,
            matched_label=matched_label,
            drifted=drifted,
            impossible=impossible,
            conflicting=True,
            truncated=truncated,
        )

    tax_year = next(iter(years)) if years else None
    return _TaxYearFieldResult(
        tax_year=tax_year,
        matched_label=matched_label,
        drifted=drifted,
        impossible=impossible,
        conflicting=False,
        truncated=truncated,
    )


def _collect_date_reasons(
    field: _DateFieldResult,
    label_reason: ReasonCode,
    reasons: set[ReasonCode],
) -> None:
    if field.matched_label and field.iso_date is not None:
        reasons.add(label_reason)
    if field.ambiguous:
        reasons.add("ambiguous_date")
    if field.drifted:
        reasons.add("ocr_digit_drift")
    if field.impossible:
        reasons.add("impossible_date")
    if field.conflicting:
        reasons.add("conflicting_dates")
    if field.truncated:
        reasons.add("input_truncated")


def _order_reasons(reasons: set[ReasonCode]) -> tuple[ReasonCode, ...]:
    return tuple(code for code in CANONICAL_REASONS if code in reasons)


def _compute_overall_confidence(
    category_conf: float,
    ocr_conf: float | None,
    reasons: set[ReasonCode],
) -> float:
    score = category_conf
    if ocr_conf is not None:
        score = min(score, ocr_conf)
    else:
        score = min(score, 0.5)
    if reasons & {
        "conflicting_categories",
        "conflicting_dates",
        "conflicting_tax_years",
        "expiry_before_issue",
        "impossible_date",
        "malformed_text",
        "input_truncated",
    }:
        score = min(score, 0.45)
    elif reasons & {"ambiguous_date", "ocr_digit_drift"}:
        score = min(score, 0.65)
    return round(max(0.0, min(1.0, score)), 3)


def _collect_quality_reasons(
    prepared: _PreparedDocument, reasons: set[ReasonCode]
) -> None:
    if prepared.truncated:
        reasons.add("input_truncated")
    if prepared.malformed:
        reasons.add("malformed_text")
    if prepared.ocr_confidence is None:
        reasons.add("missing_ocr_confidence")
    elif prepared.ocr_confidence < LOW_OCR_CONFIDENCE_THRESHOLD or (
        prepared.min_page_confidence is not None
        and prepared.min_page_confidence < MIN_PAGE_OCR_CONFIDENCE_THRESHOLD
    ):
        reasons.add("low_ocr_confidence")


def _collect_tax_reasons(tax: _TaxYearFieldResult, reasons: set[ReasonCode]) -> None:
    if tax.matched_label and tax.tax_year is not None:
        reasons.add("tax_year_label_match")
    if tax.drifted:
        reasons.add("ocr_digit_drift")
    if tax.impossible:
        reasons.add("impossible_date")
    if tax.conflicting:
        reasons.add("conflicting_tax_years")
    if tax.truncated:
        reasons.add("input_truncated")


def _build_confirmations(
    *,
    category: Category,
    raw_cat_confirmed: bool,
    issue: _DateFieldResult,
    expiry: _DateFieldResult,
    tax: _TaxYearFieldResult,
    expiry_before_issue: bool,
    reasons: set[ReasonCode],
) -> FieldConfirmations:
    quality_ok = not (
        reasons
        & {
            "missing_ocr_confidence",
            "low_ocr_confidence",
            "malformed_text",
            "input_truncated",
        }
    )
    cat_confirmed = quality_ok and raw_cat_confirmed
    issue_clean = issue.iso_date is not None and not (
        issue.ambiguous or issue.drifted or issue.impossible or issue.conflicting
    )
    expiry_clean = expiry.iso_date is not None and not (
        expiry.ambiguous or expiry.drifted or expiry.impossible or expiry.conflicting
    )
    tax_clean = tax.tax_year is not None and not (
        tax.drifted or tax.impossible or tax.conflicting
    )
    return FieldConfirmations(
        category=cat_confirmed,
        issue_date=cat_confirmed and issue_clean and not expiry_before_issue,
        expiry_date=(
            cat_confirmed
            and category in EXPIRY_CATEGORIES
            and expiry_clean
            and not expiry_before_issue
        ),
        tax_year=cat_confirmed and category == "tax_receipt" and tax_clean,
    )


def classify_pages(
    pages: Sequence[OCRPageProtocol],
    *,
    locale: str = DEFAULT_LOCALE,
) -> ClassificationResult:
    """Classify OCR pages and extract anchored candidate dates/tax year locally.

    Returns deterministic candidate metadata with fixed content-free reason enums
    and explicit confirmation / needs-review flags. Never extracts document numbers.
    """
    canonical_locale = _normalize_locale(locale)
    dmy_preferred = canonical_locale in _DMY_LOCALES
    prepared = _prepare_pages(pages)

    reasons: set[ReasonCode] = set()
    _collect_quality_reasons(prepared, reasons)

    category, candidates, category_conf, raw_cat_confirmed, cat_reasons = (
        _score_categories(prepared.text)
    )
    reasons.update(cat_reasons)

    expiry = _extract_labeled_dates(
        prepared.text, _EXPIRY_LABEL_RE, dmy_preferred=dmy_preferred
    )
    issue = _extract_labeled_dates(
        prepared.text, _ISSUE_LABEL_RE, dmy_preferred=dmy_preferred
    )
    tax = _extract_tax_year(prepared.text)

    _collect_date_reasons(expiry, "expiry_label_match", reasons)
    _collect_date_reasons(issue, "issue_label_match", reasons)
    _collect_tax_reasons(tax, reasons)

    expiry_before_issue = (
        expiry.iso_date is not None
        and issue.iso_date is not None
        and expiry.iso_date < issue.iso_date
    )
    if expiry_before_issue:
        reasons.add("expiry_before_issue")
    if expiry.iso_date is not None and category not in EXPIRY_CATEGORIES:
        reasons.add("category_expiry_mismatch")
    if tax.tax_year is not None and category != "tax_receipt":
        reasons.add("category_tax_year_mismatch")

    confirmations = _build_confirmations(
        category=category,
        raw_cat_confirmed=raw_cat_confirmed,
        issue=issue,
        expiry=expiry,
        tax=tax,
        expiry_before_issue=expiry_before_issue,
        reasons=reasons,
    )
    needs_review = (
        not confirmations.category
        or bool(reasons & REVIEW_REASONS)
        or (issue.iso_date is not None and not confirmations.issue_date)
        or (expiry.iso_date is not None and not confirmations.expiry_date)
        or (tax.tax_year is not None and not confirmations.tax_year)
    )
    overall_conf = _compute_overall_confidence(
        category_conf, prepared.ocr_confidence, reasons
    )

    return ClassificationResult(
        category=category,
        issue_date=issue.iso_date,
        expiry_date=expiry.iso_date,
        tax_year=tax.tax_year,
        confidence=overall_conf,
        category_confidence=category_conf,
        ocr_confidence=prepared.ocr_confidence,
        needs_review=needs_review,
        confirmations=confirmations,
        reasons=_order_reasons(reasons),
        candidates=candidates,
    )
