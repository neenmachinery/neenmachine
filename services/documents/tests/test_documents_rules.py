"""Table tests for deterministic local document classification and date rules (NM-268 S2b)."""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass

import pytest
from nm_svc_documents.rules import (
    ALLOWED_CATEGORIES,
    ALLOWED_REASONS,
    MAX_ANALYZED_CHARS,
    MAX_ANALYZED_PAGES,
    REVIEW_REASONS,
    RULES_ERROR_CODES,
    FieldConfirmations,
    OCRPageInput,
    RulesInputError,
    classify_pages,
)
from nm_svc_documents.vault import encode_metadata


def _assert_content_free_invariants(result, forbidden: tuple[str, ...] = ()) -> None:
    assert result.category in ALLOWED_CATEGORIES
    assert 0.0 <= result.confidence <= 1.0
    assert 0.0 <= result.category_confidence <= 1.0
    assert math.isfinite(result.confidence)
    assert math.isfinite(result.category_confidence)
    if result.ocr_confidence is not None:
        assert 0.0 <= result.ocr_confidence <= 1.0
        assert math.isfinite(result.ocr_confidence)
    assert set(result.reasons) <= ALLOWED_REASONS
    assert len(result.reasons) == len(set(result.reasons))
    if set(result.reasons) & REVIEW_REASONS:
        assert result.needs_review is True

    meta = result.to_metadata()
    encoded = encode_metadata(meta)
    serialized = encoded.decode("utf-8")
    rep = repr(result)
    for token in forbidden:
        assert token not in serialized
        assert token not in rep


# ---------------------------------------------------------------------------
# 1. Category classification table (all 8 categories)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    (
        "name",
        "text",
        "expected_category",
        "expected_issue",
        "expected_expiry",
        "expected_tax_year",
        "expected_review",
        "expected_confirmations",
    ),
    [
        (
            "passport_bilingual",
            (
                "CANADA\nPASSPORT / PASSEPORT\n"
                "Surname / Nom: EXAMPLE\n"
                "Nationality / Nationalité: CANADIAN\n"
                "Date of issue / Date de délivrance\n"
                "14 MAY / MAI 2020\n"
                "Date of expiry / Date d'expiration\n"
                "14 MAY / MAI 2030\n"
            ),
            "passport",
            "2020-05-14",
            "2030-05-14",
            None,
            False,
            FieldConfirmations(True, True, True, False),
        ),
        (
            "driver_licence_ontario",
            (
                "ONTARIO DRIVER'S LICENCE\n"
                "Ministry of Transportation\n"
                "Licence Class: G\n"
                "Restrictions: NONE\n"
                "ISS 2023-08-19  EXP 2028-08-19\n"
            ),
            "driver_licence",
            "2023-08-19",
            "2028-08-19",
            None,
            False,
            FieldConfirmations(True, True, True, False),
        ),
        (
            "identity_pr_card",
            (
                "PERMANENT RESIDENT CARD\n"
                "Immigration, Refugees and Citizenship Canada\n"
                "Date of Birth: 1988-03-10\n"
                "Valid until: 2029-11-30\n"
            ),
            "identity",
            None,
            "2029-11-30",
            None,
            False,
            FieldConfirmations(True, False, True, False),
        ),
        (
            "identity_quebec_health_card",
            (
                "CARTE D'ASSURANCE MALADIE\n"
                "RAMQ\n"
                "Date de naissance: 1991-04-22\n"
                "Date d'expiration: 2030-04-30\n"
            ),
            "identity",
            None,
            "2030-04-30",
            None,
            False,
            FieldConfirmations(True, False, True, False),
        ),
        (
            "lease_tenancy",
            (
                "RESIDENTIAL TENANCY AGREEMENT\n"
                "Landlord: Maple Properties Inc.\n"
                "Tenant: Alex Example\n"
                "Monthly Rent: $2,100.00\n"
                "Lease Start: 2026-05-01\n"
                "Lease End Date: 2027-04-30\n"
                "Tenant must maintain tenant insurance for the rental unit.\n"
            ),
            "lease",
            "2026-05-01",
            "2027-04-30",
            None,
            False,
            FieldConfirmations(True, True, True, False),
        ),
        (
            "warranty_certificate",
            (
                "LIMITED WARRANTY CERTIFICATE\n"
                "Manufacturer's Warranty covering defects in materials.\n"
                "Purchase Date: 15 Jan 2026\n"
                "Warranty Expires: 15 Jan 2029\n"
            ),
            "warranty",
            "2026-01-15",
            "2029-01-15",
            None,
            False,
            FieldConfirmations(True, True, True, False),
        ),
        (
            "tax_receipt_donation",
            (
                "OFFICIAL DONATION RECEIPT FOR INCOME TAX PURPOSES\n"
                "Canada Revenue Agency charitable registration\n"
                "Tax Year: 2025\n"
                "Receipt Date: 2025-12-18\n"
                "Total Paid: $250.00\n"
            ),
            "tax_receipt",
            "2025-12-18",
            None,
            2025,
            False,
            FieldConfirmations(True, True, False, True),
        ),
        (
            "insurance_policy",
            (
                "CERTIFICATE OF INSURANCE\n"
                "Home Insurance Policy Declaration Page\n"
                "Policyholder: Alex Example\n"
                "Deductible: $1,000\n"
                "Effective Date: 2026-06-01\n"
                "Policy Expires: 2027-06-01\n"
            ),
            "insurance",
            "2026-06-01",
            "2027-06-01",
            None,
            False,
            FieldConfirmations(True, True, True, False),
        ),
        (
            "other_unmatched_note",
            (
                "Grocery checklist for Saturday morning.\n"
                "Apples, oats, coffee beans, and olive oil.\n"
            ),
            "other",
            None,
            None,
            None,
            True,
            FieldConfirmations(False, False, False, False),
        ),
    ],
)
def test_category_classification_table(
    name: str,
    text: str,
    expected_category: str,
    expected_issue: str | None,
    expected_expiry: str | None,
    expected_tax_year: int | None,
    expected_review: bool,
    expected_confirmations: FieldConfirmations,
) -> None:
    result = classify_pages([OCRPageInput(text=text, confidence=0.96, page_number=1)])
    _assert_content_free_invariants(result)
    assert result.category == expected_category, name
    assert result.issue_date == expected_issue, name
    assert result.expiry_date == expected_expiry, name
    assert result.tax_year == expected_tax_year, name
    assert result.needs_review is expected_review, name
    assert result.confirmations == expected_confirmations, name


# ---------------------------------------------------------------------------
# 2. Label proximity and non-target date rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text", "expected_issue", "expected_expiry"),
    [
        (
            "same_line_expiry_and_issue",
            "Passport\nNationality: CAN\nIssue Date: 2022-03-15  Valid until: 2032-03-15",
            "2022-03-15",
            "2032-03-15",
        ),
        (
            "stacked_next_line",
            "Driver's Licence\nMinistry of Transportation\nExpiry Date\n2029-09-20",
            None,
            "2029-09-20",
        ),
        (
            "ignores_dob_printed_signed_footer",
            (
                "Permanent Resident Card\nIRCC\n"
                "Date of Birth: 1989-07-04\n"
                "Signed on 2025-01-10\n"
                "Printed on 2025-01-11\n"
                "Page 1 of 1 - 2025-01-12\n"
            ),
            None,
            None,
        ),
        (
            "blank_expiry_followed_by_dob_does_not_steal_dob",
            (
                "Driver's Licence\nMinistry of Transportation\n"
                "Expiry Date:\n"
                "Date of Birth: 1990-05-14\n"
            ),
            None,
            None,
        ),
        (
            "blank_issue_followed_by_expiry_does_not_steal_expiry",
            ("Passport\nNationality: CAN\nIssue Date:\nExpiry Date: 2031-10-01\n"),
            None,
            "2031-10-01",
        ),
        (
            "distant_date_past_sentence_and_blank_line_ignored",
            (
                "Limited Warranty\nWarranty Period\n"
                "This warranty expires automatically if the seal is broken. "
                "See manual revision 2024-05-01.\n\n"
                "2029-12-31\n"
            ),
            None,
            None,
        ),
        (
            "expense_word_does_not_trigger_exp_label",
            (
                "Official Donation Receipt\nCanada Revenue Agency\n"
                "Medical expenses: 2025-04-12\n"
                "Expected delivery: 2025-04-20\n"
            ),
            None,
            None,
        ),
        (
            "expiry_label_with_short_preposition",
            "Certificate of Insurance\nHome Insurance Policy\nCoverage ends on December 31, 2027.",
            None,
            "2027-12-31",
        ),
    ],
)
def test_label_proximity(
    name: str,
    text: str,
    expected_issue: str | None,
    expected_expiry: str | None,
) -> None:
    result = classify_pages([OCRPageInput(text=text, confidence=0.95)])
    _assert_content_free_invariants(result)
    assert result.issue_date == expected_issue, name
    assert result.expiry_date == expected_expiry, name


# ---------------------------------------------------------------------------
# 3. Locale-aware numeric dates, unambiguous forms, and ambiguity policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    (
        "name",
        "expiry_raw",
        "locale",
        "expected_expiry",
        "expected_confirmed",
        "expect_ambiguous",
    ),
    [
        ("iso_dash", "2028-03-07", "en-CA", "2028-03-07", True, False),
        ("iso_slash", "2028/03/07", "en-CA", "2028-03-07", True, False),
        ("dmy_unambiguous_day_gt_12", "25/03/2028", "en-CA", "2028-03-25", True, False),
        ("mdy_unambiguous_day_gt_12", "03/25/2028", "en-CA", "2028-03-25", True, False),
        ("same_day_and_month", "07/07/2028", "en-CA", "2028-07-07", True, False),
        ("named_dmy_en", "14 May 2028", "en-CA", "2028-05-14", True, False),
        ("named_mdy_en", "May 14, 2028", "en-CA", "2028-05-14", True, False),
        ("named_ymd_en", "2028 MAY 14", "en-CA", "2028-05-14", True, False),
        ("named_fr_ordinal", "1er février 2029", "fr-CA", "2029-02-01", True, False),
        ("ambiguous_en_ca_dmy", "03/07/2028", "en-CA", "2028-07-03", False, True),
        ("ambiguous_fr_ca_dmy", "03/07/2028", "fr-CA", "2028-07-03", False, True),
        ("ambiguous_en_gb_dmy", "03-07-2028", "en-GB", "2028-07-03", False, True),
        ("ambiguous_en_us_mdy", "03/07/2028", "en-US", "2028-03-07", False, True),
        ("ambiguous_short_mm_yy", "05/28", "en-CA", None, False, True),
        ("ambiguous_two_digit_year", "14/05/28", "en-CA", None, False, True),
    ],
)
def test_locale_and_ambiguous_dates(
    name: str,
    expiry_raw: str,
    locale: str,
    expected_expiry: str | None,
    expected_confirmed: bool,
    expect_ambiguous: bool,
) -> None:
    text = f"PASSPORT\nNationality: CANADIAN\nDate of expiry: {expiry_raw}\n"
    result = classify_pages([OCRPageInput(text=text, confidence=0.97)], locale=locale)
    _assert_content_free_invariants(result)
    assert result.category == "passport", name
    assert result.expiry_date == expected_expiry, name
    assert result.confirmations.expiry_date is expected_confirmed, name
    assert ("ambiguous_date" in result.reasons) is expect_ambiguous, name
    assert result.needs_review is expect_ambiguous, name


# ---------------------------------------------------------------------------
# 4. Leap years, impossible dates, and expiry-before-issue
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text", "expected_expiry", "expected_reason", "expected_review"),
    [
        (
            "valid_leap_2028",
            "Passport\nNationality: CAN\nDate of expiry: 2028-02-29",
            "2028-02-29",
            "expiry_label_match",
            False,
        ),
        (
            "valid_leap_2000",
            "Passport\nNationality: CAN\nDate of expiry: 2000-02-29",
            "2000-02-29",
            "expiry_label_match",
            False,
        ),
        (
            "impossible_non_leap_2027",
            "Passport\nNationality: CAN\nDate of expiry: 2027-02-29",
            None,
            "impossible_date",
            True,
        ),
        (
            "impossible_century_non_leap_2100",
            "Passport\nNationality: CAN\nDate of expiry: 2100-02-29",
            None,
            "impossible_date",
            True,
        ),
        (
            "impossible_april_31",
            "Passport\nNationality: CAN\nDate of expiry: 31 April 2028",
            None,
            "impossible_date",
            True,
        ),
        (
            "impossible_slash_both_gt_12",
            "Passport\nNationality: CAN\nDate of expiry: 25/25/2028",
            None,
            "impossible_date",
            True,
        ),
        (
            "impossible_feb_31_slash",
            "Passport\nNationality: CAN\nDate of expiry: 31/02/2028",
            None,
            "impossible_date",
            True,
        ),
        (
            "impossible_month_13",
            "Passport\nNationality: CAN\nDate of expiry: 2028-13-01",
            None,
            "impossible_date",
            True,
        ),
        (
            "impossible_month_00",
            "Passport\nNationality: CAN\nDate of expiry: 2028-00-10",
            None,
            "impossible_date",
            True,
        ),
        (
            "impossible_bilingual_month_mismatch",
            "Passport\nNationality: CAN\nDate of expiry: 14 MAY / JUN 2028",
            None,
            "impossible_date",
            True,
        ),
        (
            "impossible_year_out_of_range",
            "Passport\nNationality: CAN\nDate of expiry: 1850-05-14",
            None,
            "impossible_date",
            True,
        ),
        (
            "expiry_before_issue",
            (
                "Passport\nNationality: CAN\n"
                "Date of issue: 2029-05-14\n"
                "Date of expiry: 2025-05-14\n"
            ),
            "2025-05-14",
            "expiry_before_issue",
            True,
        ),
    ],
)
def test_leap_and_impossible_dates(
    name: str,
    text: str,
    expected_expiry: str | None,
    expected_reason: str,
    expected_review: bool,
) -> None:
    result = classify_pages([OCRPageInput(text=text, confidence=0.98)])
    _assert_content_free_invariants(result)
    assert result.expiry_date == expected_expiry, name
    assert expected_reason in result.reasons, name
    assert result.needs_review is expected_review, name
    if expected_review:
        assert result.confirmations.expiry_date is False, name


# ---------------------------------------------------------------------------
# 5. OCR `0`/`O` drift handling (S0 finding)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    (
        "name",
        "text",
        "expected_expiry",
        "expected_tax_year",
        "expected_reasons",
    ),
    [
        (
            "iso_zero_to_O_drift",
            "Passport\nNationality: CAN\nDate of expiry: 2O28-O5-14",
            "2028-05-14",
            None,
            {"ocr_digit_drift", "expiry_label_match"},
        ),
        (
            "named_year_zero_to_O_drift",
            "Passport\nNationality: CAN\nValid until: 14 May 2O29",
            "2029-05-14",
            None,
            {"ocr_digit_drift", "expiry_label_match"},
        ),
        (
            "month_O_to_zero_drift_oct",
            "Passport\nNationality: CAN\nExpires: 14 0CT 2028",
            "2028-10-14",
            None,
            {"ocr_digit_drift", "expiry_label_match"},
        ),
        (
            "month_O_to_zero_drift_nov",
            "Passport\nNationality: CAN\nExpires: N0V 12, 2028",
            "2028-11-12",
            None,
            {"ocr_digit_drift", "expiry_label_match"},
        ),
        (
            "drifted_and_ambiguous",
            "Passport\nNationality: CAN\nDate of expiry: O3/O7/2O28",
            "2028-07-03",
            None,
            {"ocr_digit_drift", "ambiguous_date"},
        ),
        (
            "drifted_and_impossible",
            "Passport\nNationality: CAN\nDate of expiry: 2O27-O2-29",
            None,
            None,
            {"ocr_digit_drift", "impossible_date"},
        ),
        (
            "tax_year_zero_to_O_drift",
            "Official Donation Receipt\nCanada Revenue Agency\nTax Year: 2O25",
            None,
            2025,
            {"ocr_digit_drift", "tax_year_label_match"},
        ),
        (
            "plain_words_with_O_not_treated_as_digits",
            "Official Donation Receipt\nCanada Revenue Agency\nTax Year: GOOD\nExpires: SOON",
            None,
            None,
            set(),
        ),
    ],
)
def test_zero_O_ocr_drift(
    name: str,
    text: str,
    expected_expiry: str | None,
    expected_tax_year: int | None,
    expected_reasons: set[str],
) -> None:
    result = classify_pages([OCRPageInput(text=text, confidence=0.96)])
    _assert_content_free_invariants(result)
    assert result.expiry_date == expected_expiry, name
    assert result.tax_year == expected_tax_year, name
    assert expected_reasons <= set(result.reasons), name
    if "ocr_digit_drift" in expected_reasons:
        assert result.needs_review is True, name
        assert result.confirmations.expiry_date is False, name
        assert result.confirmations.tax_year is False, name
    else:
        assert "ocr_digit_drift" not in result.reasons, name


# ---------------------------------------------------------------------------
# 6. Mixed / conflicting documents & weak evidence
# ---------------------------------------------------------------------------


def test_mixed_conflicting_categories_require_review() -> None:
    result = classify_pages(
        [
            OCRPageInput(
                text="PASSPORT\nNationality: CAN\nDate of expiry: 2030-05-14",
                confidence=0.97,
                page_number=1,
            ),
            OCRPageInput(
                text=(
                    "DRIVER'S LICENCE\nMinistry of Transportation\n"
                    "Licence Class: G\nExpiry Date: 2030-05-14"
                ),
                confidence=0.97,
                page_number=2,
            ),
        ]
    )
    _assert_content_free_invariants(result)
    assert "conflicting_categories" in result.reasons
    assert result.needs_review is True
    assert result.confirmations.category is False
    assert result.confirmations.expiry_date is False
    assert len(result.candidates) >= 2


def test_conflicting_expiry_dates_fail_closed() -> None:
    text = (
        "Certificate of Insurance\nHome Insurance Policy\n"
        "Policy Expires: 2027-06-01\n"
        "Valid until: 2028-06-01\n"
    )
    result = classify_pages([OCRPageInput(text=text, confidence=0.98)])
    _assert_content_free_invariants(result)
    assert result.expiry_date is None
    assert "conflicting_dates" in result.reasons
    assert result.confirmations.expiry_date is False
    assert result.needs_review is True


def test_repeated_agreeing_expiry_dates_do_not_conflict() -> None:
    text = (
        "Certificate of Insurance\nHome Insurance Policy\n"
        "Policy Expires: 2028-06-01\n"
        "Valid until: 1 June 2028\n"
    )
    result = classify_pages([OCRPageInput(text=text, confidence=0.98)])
    _assert_content_free_invariants(result)
    assert result.expiry_date == "2028-06-01"
    assert "conflicting_dates" not in result.reasons
    assert result.confirmations.expiry_date is True
    assert result.needs_review is False


def test_single_weak_anchor_is_unconfirmed() -> None:
    result = classify_pages(
        [OCRPageInput(text="Remember to renew your passport soon.", confidence=0.98)]
    )
    _assert_content_free_invariants(result)
    assert result.category == "passport"
    assert "low_category_confidence" in result.reasons
    assert result.confirmations.category is False
    assert result.needs_review is True


# ---------------------------------------------------------------------------
# 7. Low / missing OCR confidence & duck-typed PageOCR compatibility
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FakePageOCR:
    page_number: int
    source: str
    text: str
    confidence: float
    elapsed_ms: float


def test_low_ocr_confidence_blocks_all_confirmations() -> None:
    text = "PASSPORT\nNationality: CAN\nDate of issue: 2020-05-14\nDate of expiry: 2030-05-14"
    result = classify_pages([OCRPageInput(text=text, confidence=0.62)])
    _assert_content_free_invariants(result)
    assert result.category == "passport"
    assert result.expiry_date == "2030-05-14"
    assert "low_ocr_confidence" in result.reasons
    assert result.needs_review is True
    assert result.confirmations == FieldConfirmations(False, False, False, False)


def test_multipage_single_degraded_page_triggers_low_ocr_confidence() -> None:
    result = classify_pages(
        [
            _FakePageOCR(
                1,
                "vision",
                "RESIDENTIAL TENANCY AGREEMENT\nLandlord\nTenant",
                0.98,
                12.0,
            ),
            _FakePageOCR(
                2,
                "vision",
                "Monthly Rent: $2000\nLease End Date: 2028-04-30",
                0.55,
                14.0,
            ),
        ]
    )
    _assert_content_free_invariants(result)
    assert result.category == "lease"
    assert result.expiry_date == "2028-04-30"
    assert "low_ocr_confidence" in result.reasons
    assert result.needs_review is True
    assert result.confirmations == FieldConfirmations(False, False, False, False)


def test_missing_ocr_confidence_fails_closed() -> None:
    text = "PASSPORT\nNationality: CAN\nDate of expiry: 2030-05-14"
    result = classify_pages([OCRPageInput(text=text, confidence=None)])
    _assert_content_free_invariants(result)
    assert result.ocr_confidence is None
    assert "missing_ocr_confidence" in result.reasons
    assert result.needs_review is True
    assert result.confirmations == FieldConfirmations(False, False, False, False)


# ---------------------------------------------------------------------------
# 8. Tax year rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text", "expected_year", "expected_confirmed", "expected_reason"),
    [
        (
            "forward_label_with_following_dollar_amount",
            (
                "Official Donation Receipt\nCanada Revenue Agency\n"
                "Tax Year: 2025\n"
                "Amount Paid: $1500\n"
            ),
            2025,
            True,
            "tax_year_label_match",
        ),
        (
            "backward_year_before_label",
            (
                "Notice of Assessment\nCanada Revenue Agency\n"
                "For the 2024 taxation year\n"
                "Date of assessment: 2025-05-02\n"
            ),
            2024,
            True,
            "tax_year_label_match",
        ),
        (
            "french_tax_year_diacritics",
            ("Avis de cotisation\nRevenu Québec\nAnnée d'imposition : 2025\n"),
            2025,
            True,
            "tax_year_label_match",
        ),
        (
            "unlabeled_year_ignored",
            "Official Donation Receipt\nCanada Revenue Agency\nThank you for giving in 2025.",
            None,
            False,
            "category_anchor_match",
        ),
        (
            "conflicting_tax_year_range",
            "Official Donation Receipt\nCanada Revenue Agency\nTax Year: 2024-2025",
            None,
            False,
            "conflicting_tax_years",
        ),
        (
            "out_of_range_tax_year",
            "Official Donation Receipt\nCanada Revenue Agency\nTax Year: 1850",
            None,
            False,
            "impossible_date",
        ),
        (
            "tax_year_on_non_tax_document_unconfirmed",
            (
                "Certificate of Insurance\nHome Insurance Policy\n"
                "Tax Year: 2025\n"
                "Policy Expires: 2027-06-01\n"
            ),
            2025,
            False,
            "category_tax_year_mismatch",
        ),
    ],
)
def test_tax_year_extraction(
    name: str,
    text: str,
    expected_year: int | None,
    expected_confirmed: bool,
    expected_reason: str,
) -> None:
    result = classify_pages([OCRPageInput(text=text, confidence=0.97)])
    _assert_content_free_invariants(result)
    assert result.tax_year == expected_year, name
    assert result.confirmations.tax_year is expected_confirmed, name
    assert expected_reason in result.reasons, name


# ---------------------------------------------------------------------------
# 9. Unicode, case, diacritics, fullwidth, smart quotes, invisible chars
# ---------------------------------------------------------------------------


def test_unicode_case_diacritics_and_fullwidth() -> None:
    # Mix NFD decomposed accents, fullwidth ASCII, smart apostrophes, en-dash, ZWSP.
    text = (
        "ＰＥＲＭＩＳ\u200b DE CONDUIRE\n"
        "SAAQ\n"
        "Date de de\u0301livrance\ufeff : ２０２４–０２–０１\n"
        "Date d’expiration : 14 aou\u0302t 2029\n"
    )
    result = classify_pages([OCRPageInput(text=text, confidence=0.95)], locale="fr_ca")
    _assert_content_free_invariants(result)
    assert result.category == "driver_licence"
    assert result.issue_date == "2024-02-01"
    assert result.expiry_date == "2029-08-14"
    assert result.needs_review is False
    assert result.confirmations == FieldConfirmations(True, True, True, False)


# ---------------------------------------------------------------------------
# 10. Document-number non-extraction & content-free guarantees
# ---------------------------------------------------------------------------


def test_document_numbers_never_extracted_or_leaked() -> None:
    canaries = (
        "AB987654",
        "P<CANEXAMPLE<<JANE",
        "S9876-54321-01234",
        "987-654-321",
        "POL-20280514-XYZ",
        "88888 7777 RR0001",
    )
    text = (
        "PASSPORT / PASSEPORT\n"
        f"Passport No: {canaries[0]}\n"
        f"{canaries[1]}<<<<<<<<<<<<<<<<<<<<<<\n"
        f"{canaries[0]}<4CAN9001015F3005142<<<<<<<<<<<<<<04\n"
        f"Licence Number: {canaries[2]}\n"
        f"SIN: {canaries[3]}\n"
        f"Policy Number: {canaries[4]}\n"
        f"Charitable BN: {canaries[5]}\n"
        "Date of issue: 2020-05-14\n"
        "Date of expiry: 2030-05-14\n"
    )
    page = OCRPageInput(text=text, confidence=0.97)
    for canary in canaries:
        assert canary not in repr(page)

    result = classify_pages([page])
    _assert_content_free_invariants(result, forbidden=canaries)
    meta = result.to_metadata()
    assert "document_number" not in meta
    assert "passport_number" not in meta
    assert "mrz" not in meta
    assert json.dumps(meta)  # strictly serializable


@pytest.mark.parametrize(
    ("pages", "locale", "expected_code"),
    [
        ("CANARY_RAW_STRING", "en-CA", "invalid_pages"),
        (None, "en-CA", "invalid_pages"),
        ([OCRPageInput(text=12345, confidence=0.9)], "en-CA", "invalid_page_text"),  # type: ignore[arg-type]
        ([OCRPageInput(text="ok", confidence=True)], "en-CA", "invalid_confidence"),  # type: ignore[arg-type]
        (
            [OCRPageInput(text="ok", confidence=float("nan"))],
            "en-CA",
            "invalid_confidence",
        ),
        (
            [OCRPageInput(text="ok", confidence=float("inf"))],
            "en-CA",
            "invalid_confidence",
        ),
        ([OCRPageInput(text="ok", confidence=1.5)], "en-CA", "invalid_confidence"),
        ([OCRPageInput(text="ok", confidence=-0.1)], "en-CA", "invalid_confidence"),
        ([OCRPageInput(text="ok", confidence="0.9")], "en-CA", "invalid_confidence"),  # type: ignore[arg-type]
        (
            [OCRPageInput(text="ok", confidence=0.9)],
            "CANARY_BAD_LOCALE",
            "invalid_locale",
        ),
    ],
)
def test_invalid_inputs_raise_content_free_error(
    pages, locale: str, expected_code: str
) -> None:
    with pytest.raises(RulesInputError) as exc_info:
        classify_pages(pages, locale=locale)
    exc = exc_info.value
    assert exc.code == expected_code
    assert exc.code in RULES_ERROR_CODES
    assert str(exc) == expected_code
    assert exc.args == (expected_code,)
    assert exc.__cause__ is None
    assert "CANARY" not in str(exc)


# ---------------------------------------------------------------------------
# 11. Huge / adversarial / bad Unicode bounded behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "pages", "expected_reason"),
    [
        ("empty_pages", [], "empty_text"),
        (
            "whitespace_only",
            [OCRPageInput(text="   \n\t  ", confidence=0.95)],
            "empty_text",
        ),
        (
            "lone_surrogate",
            [
                OCRPageInput(
                    text="Passport\nNationality: CAN\n\ud800Date of expiry: 2030-05-14",
                    confidence=0.95,
                )
            ],
            "malformed_text",
        ),
        (
            "nul_and_control_chars",
            [
                OCRPageInput(
                    text="Passport\x00\x07\nNationality: CAN\nDate of expiry: 2030-05-14",
                    confidence=0.95,
                )
            ],
            "malformed_text",
        ),
        (
            "replacement_char",
            [
                OCRPageInput(
                    text="Passport \ufffd\nNationality: CAN\nDate of expiry: 2030-05-14",
                    confidence=0.95,
                )
            ],
            "malformed_text",
        ),
        (
            "combining_mark_storm",
            [
                OCRPageInput(
                    text="e" + ("\u0301" * 20_000) + "\nPassport\nNationality: CAN",
                    confidence=0.95,
                )
            ],
            "malformed_text",
        ),
        (
            "huge_single_page_truncated",
            [
                OCRPageInput(
                    text="Passport\nNationality: CAN\n"
                    + ("x " * (MAX_ANALYZED_CHARS // 2 + 5000)),
                    confidence=0.95,
                )
            ],
            "input_truncated",
        ),
        (
            "too_many_pages_truncated",
            [OCRPageInput(text="Passport\nNationality: CAN", confidence=0.95)]
            * (MAX_ANALYZED_PAGES + 15),
            "input_truncated",
        ),
        (
            "adversarial_repeated_labels_bounded",
            [OCRPageInput(text="expiry " * 25_000, confidence=0.95)],
            "input_truncated",
        ),
    ],
)
def test_huge_and_bad_unicode_bounded_and_review_required(
    name: str,
    pages: list[OCRPageInput],
    expected_reason: str,
) -> None:
    start = time.monotonic()
    result = classify_pages(pages)
    elapsed = time.monotonic() - start
    assert elapsed < 2.0, f"{name} took {elapsed:.2f}s"
    _assert_content_free_invariants(result)
    assert expected_reason in result.reasons, name
    assert result.needs_review is True, name
    assert result.confirmations == FieldConfirmations(False, False, False, False), name


def test_tax_receipt_with_expiry_label_never_auto_confirms_expiry() -> None:
    text = (
        "Official Donation Receipt\nCanada Revenue Agency\n"
        "Tax Year: 2025\n"
        "Receipt Date: 2025-12-01\n"
        "Promo coupon valid until: 2026-02-28\n"
    )
    result = classify_pages([OCRPageInput(text=text, confidence=0.97)])
    _assert_content_free_invariants(result)
    assert result.category == "tax_receipt"
    assert result.tax_year == 2025
    assert result.expiry_date == "2026-02-28"
    assert "category_expiry_mismatch" in result.reasons
    assert result.confirmations.expiry_date is False
    assert result.needs_review is True


# ---------------------------------------------------------------------------
# 12. Label-window candidate resolution table (all candidate result classes)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "labels", "value", "reasons", "confirmed", "review"),
    [
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14",
            "2028-05-14",
            ("expiry_label_match",),
            True,
            False,
            id="iso-valid",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 14 May / Mai 2028",
            "2028-05-14",
            ("expiry_label_match",),
            True,
            False,
            id="named-dmy-valid-repeat",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / May 14, 2028",
            "2028-05-14",
            ("expiry_label_match",),
            True,
            False,
            id="named-mdy-valid-repeat",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 2028 May 14",
            "2028-05-14",
            ("expiry_label_match",),
            True,
            False,
            id="named-ymd-valid-repeat",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 14/05/2028",
            "2028-05-14",
            ("expiry_label_match",),
            True,
            False,
            id="numeric-valid-repeat",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 2030-05-14",
            None,
            ("conflicting_dates",),
            False,
            True,
            id="distinct-valid",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 2028-13-14",
            "2028-05-14",
            ("expiry_label_match", "impossible_date"),
            False,
            True,
            id="valid-plus-impossible-iso",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 31/02/2028",
            "2028-05-14",
            ("expiry_label_match", "impossible_date"),
            False,
            True,
            id="valid-plus-impossible-numeric",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 31 April 2028",
            "2028-05-14",
            ("expiry_label_match", "impossible_date"),
            False,
            True,
            id="valid-plus-impossible-named-dmy",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / May / Juin 14, 2028",
            "2028-05-14",
            ("expiry_label_match", "impossible_date"),
            False,
            True,
            id="valid-plus-impossible-named-mdy",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 2028 May 99",
            "2028-05-14",
            ("expiry_label_match", "impossible_date"),
            False,
            True,
            id="valid-plus-impossible-named-ymd",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 99/99",
            "2028-05-14",
            ("expiry_label_match", "impossible_date"),
            False,
            True,
            id="valid-plus-impossible-short-out-of-range",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 00/13",
            "2028-05-14",
            ("expiry_label_match", "impossible_date"),
            False,
            True,
            id="valid-plus-impossible-short-zero",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 25/25",
            "2028-05-14",
            ("expiry_label_match", "impossible_date"),
            False,
            True,
            id="valid-plus-impossible-short-invalid-month",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 12/9",
            "2028-05-14",
            ("expiry_label_match", "impossible_date"),
            False,
            True,
            id="valid-plus-impossible-short-one-digit-tail",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 25/25/28",
            "2028-05-14",
            ("expiry_label_match", "impossible_date"),
            False,
            True,
            id="valid-plus-impossible-two-digit-year-impossible",
        ),
        pytest.param(
            "issue_date",
            "Issue Date: 99/99\nIssue Date: 2028-05-14",
            "2028-05-14",
            ("issue_label_match", "impossible_date"),
            False,
            True,
            id="impossible-first-across-labels",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 03/07/2028",
            None,
            ("ambiguous_date", "conflicting_dates"),
            False,
            True,
            id="valid-plus-ambiguous-conflict",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-07-03 / 03/07/2028",
            "2028-07-03",
            ("expiry_label_match", "ambiguous_date"),
            False,
            True,
            id="valid-plus-ambiguous-agreement",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 05/28",
            "2028-05-14",
            ("expiry_label_match", "ambiguous_date"),
            False,
            True,
            id="valid-plus-ambiguous-short",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 14/05/28",
            "2028-05-14",
            ("expiry_label_match", "ambiguous_date"),
            False,
            True,
            id="valid-plus-ambiguous-two-digit-year",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / 2O28-O5-14",
            "2028-05-14",
            ("expiry_label_match", "ocr_digit_drift"),
            False,
            True,
            id="valid-plus-drifted-agreement",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 14 0CT / OCT 2028",
            "2028-10-14",
            ("expiry_label_match", "ocr_digit_drift"),
            False,
            True,
            id="named-drifted-valid",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 14 N0V / OCT 2028",
            None,
            ("impossible_date", "ocr_digit_drift"),
            False,
            True,
            id="named-drifted-mismatch",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: O3/O7/2O28",
            "2028-07-03",
            ("expiry_label_match", "ambiguous_date", "ocr_digit_drift"),
            False,
            True,
            id="numeric-drifted-ambiguous",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 1O/28",
            None,
            ("ambiguous_date", "ocr_digit_drift"),
            False,
            True,
            id="short-drifted-ambiguous",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: OOOO-OO-OO",
            None,
            ("impossible_date", "ocr_digit_drift"),
            False,
            True,
            id="all-o-iso",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2O3O-OO-14",
            None,
            ("impossible_date", "ocr_digit_drift"),
            False,
            True,
            id="all-o-iso-month",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: OO/OO/2O3O",
            None,
            ("impossible_date", "ocr_digit_drift"),
            False,
            True,
            id="all-o-numeric-day-month",
        ),
        pytest.param(
            "expiry_date",
            "Expiry: 2028-05-14 / O/O",
            "2028-05-14",
            ("expiry_label_match", "impossible_date", "ocr_digit_drift"),
            False,
            True,
            id="valid-plus-all-o-short",
        ),
        pytest.param(
            "tax_year",
            "Tax Year: 2025 / 2025",
            2025,
            ("tax_year_label_match",),
            True,
            False,
            id="tax-repeated-agreement",
        ),
        pytest.param(
            "tax_year",
            "Tax Year: 2025 and 2025 and 2024",
            None,
            ("conflicting_tax_years",),
            False,
            True,
            id="tax-conflict-later-list-item",
        ),
        pytest.param(
            "tax_year",
            "2024 Taxation Year: 2025",
            None,
            ("conflicting_tax_years",),
            False,
            True,
            id="tax-backward-conflicts-with-forward",
        ),
        pytest.param(
            "tax_year",
            "Tax Year: 2025 / 1850",
            2025,
            ("tax_year_label_match", "impossible_date"),
            False,
            True,
            id="tax-valid-plus-impossible",
        ),
        pytest.param(
            "tax_year",
            "Tax Year: 2025 / OOOO",
            2025,
            ("tax_year_label_match", "impossible_date", "ocr_digit_drift"),
            False,
            True,
            id="tax-valid-plus-all-o",
        ),
        pytest.param(
            "tax_year",
            "Tax Year: OOOO",
            None,
            ("impossible_date", "ocr_digit_drift"),
            False,
            True,
            id="tax-all-o",
        ),
        pytest.param(
            "tax_year",
            "Tax Year: 2O25",
            2025,
            ("tax_year_label_match", "ocr_digit_drift"),
            False,
            True,
            id="tax-drifted-valid",
        ),
        pytest.param(
            "tax_year",
            "Tax Year: GOOD\nExpires: SOON",
            None,
            (),
            False,
            False,
            id="ordinary-words-are-not-matches",
        ),
    ],
)
def test_label_window_candidate_resolution_table(
    field: str,
    labels: str,
    value: str | int | None,
    reasons: tuple[str, ...],
    confirmed: bool,
    review: bool,
) -> None:
    header = (
        "Official Donation Receipt\nCanada Revenue Agency"
        if field == "tax_year"
        else "Passport\nNationality: CAN"
    )
    result = classify_pages([OCRPageInput(text=f"{header}\n{labels}", confidence=0.97)])
    _assert_content_free_invariants(result)
    assert (result.issue_date, result.expiry_date, result.tax_year) == tuple(
        value if name == field else None
        for name in ("issue_date", "expiry_date", "tax_year")
    )
    assert result.reasons == ("category_anchor_match", *reasons)
    assert result.confirmations == FieldConfirmations(
        True,
        field == "issue_date" and confirmed,
        field == "expiry_date" and confirmed,
        field == "tax_year" and confirmed,
    )
    assert result.needs_review is review
