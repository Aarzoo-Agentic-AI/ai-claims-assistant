"""Pattern definitions for POC PII/PHI detection.

POC ONLY: regular expressions plus checksum validators. They catch well-formed
identifiers (SSN, email, phone, MBI, ...) but will miss free-text names,
misspellings and unusual formats. See ../README.md for the production approach.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Callable


class EntityType(StrEnum):
    """Kinds of sensitive data the detector can find."""

    PERSON_NAME = "PERSON_NAME"
    SSN = "SSN"
    DOB = "DOB"
    EMAIL = "EMAIL"
    PHONE = "PHONE"
    STREET_ADDRESS = "STREET_ADDRESS"
    ZIP_CODE = "ZIP_CODE"
    MEMBER_ID = "MEMBER_ID"
    MRN = "MRN"
    MBI = "MBI"  # Medicare Beneficiary Identifier
    NPI = "NPI"  # National Provider Identifier (provider, not patient)
    CREDIT_CARD = "CREDIT_CARD"
    IP_ADDRESS = "IP_ADDRESS"
    URL = "URL"


@dataclass(frozen=True)
class PiiPattern:
    """One detection rule.

    ``group`` selects the capture group holding the sensitive value, so context
    words such as "DOB:" are used for matching but not redacted.
    """

    name: str
    entity_type: EntityType
    regex: re.Pattern[str]
    confidence: float
    group: int = 0
    validator: Callable[[str], bool] | None = None
    enabled_by_default: bool = True


# --------------------------------------------------------------------------- #
# Validators: cut false positives for formats that have a checksum or rules.
# --------------------------------------------------------------------------- #


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def luhn_valid(number: str) -> bool:
    digits = _digits(number)
    if not digits:
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def ssn_valid(value: str) -> bool:
    """Reject impossible SSNs (area 000/666, group 00, serial 0000).

    Area 900-999 is accepted on purpose: it covers ITINs, which are also
    sensitive, and the never-issued range used for synthetic test data.
    """
    d = _digits(value)
    if len(d) != 9:
        return False
    return d[:3] not in ("000", "666") and d[3:5] != "00" and d[5:] != "0000"


def npi_valid(value: str) -> bool:
    """NPI check digit: Luhn over the number prefixed with 80840."""
    d = _digits(value)
    return len(d) == 10 and luhn_valid("80840" + d)


def card_valid(value: str) -> bool:
    d = _digits(value)
    return 13 <= len(d) <= 19 and luhn_valid(d)


def ipv4_valid(value: str) -> bool:
    parts = value.split(".")
    return len(parts) == 4 and all(p.isdigit() and int(p) <= 255 for p in parts)


# --------------------------------------------------------------------------- #
# Patterns
# --------------------------------------------------------------------------- #

# MBI letters exclude S, L, O, I, B, Z.
_MBI_A = "[AC-HJKMNP-RT-Y]"
_MBI_AN = "[AC-HJKMNP-RT-Y0-9]"

_US_STATES = (
    "AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|"
    "NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|PR|GU|VI|AS|MP"
)

_STREET_SUFFIX = (
    r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|Drive|Dr|Court|Ct|"
    r"Way|Place|Pl|Terrace|Ter|Circle|Cir|Parkway|Pkwy|Highway|Hwy|Square|Sq|Trail|Trl)s?"
)

DEFAULT_PATTERNS: tuple[PiiPattern, ...] = (
    # --- Government / health identifiers ---------------------------------- #
    PiiPattern(
        "ssn_formatted",
        EntityType.SSN,
        re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
        0.95,
        validator=ssn_valid,
    ),
    PiiPattern(
        "ssn_with_context",
        EntityType.SSN,
        re.compile(r"(?i)\b(?:ssn|social\s+security(?:\s+(?:number|no\.?))?)\s*[:#]?\s*(\d{9})\b"),
        0.9,
        group=1,
        validator=ssn_valid,
    ),
    PiiPattern(
        "mbi",
        EntityType.MBI,
        re.compile(
            rf"\b[1-9]{_MBI_A}{_MBI_AN}[0-9]-?{_MBI_A}{_MBI_AN}[0-9]-?{_MBI_A}{{2}}[0-9]{{2}}\b"
        ),
        0.9,
    ),
    PiiPattern(
        "mrn_with_context",
        EntityType.MRN,
        re.compile(r"(?i)\b(?:mrn|medical\s+record(?:\s+(?:number|no\.?|#))?)\s*[:#]?\s*([A-Z0-9-]{5,20})\b"),
        0.85,
        group=1,
    ),
    PiiPattern(
        # Synthetic member ID format used in this POC (data/seed).
        "member_id_poc_format",
        EntityType.MEMBER_ID,
        re.compile(r"\bM-\d{6}\b"),
        0.95,
    ),
    PiiPattern(
        "member_id_with_context",
        EntityType.MEMBER_ID,
        re.compile(r"(?i)\b(?:member|subscriber)\s*(?:id|#|number|no\.?)\s*[:#]?\s*([A-Z0-9-]{6,20})\b"),
        0.8,
        group=1,
    ),
    PiiPattern(
        # Provider NPIs are public (NPPES) and the agent needs them, so this is
        # off by default. Enable it with PiiDetector(entity_types=[...]).
        "npi",
        EntityType.NPI,
        re.compile(r"\b\d{10}\b"),
        0.6,
        validator=npi_valid,
        enabled_by_default=False,
    ),
    # --- Contact details --------------------------------------------------- #
    PiiPattern(
        "email",
        EntityType.EMAIL,
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        0.95,
    ),
    PiiPattern(
        # Requires a separator before the last 4 digits so bare 10-digit
        # numbers (NPIs, claim numbers) are not flagged as phones.
        "phone_us",
        EntityType.PHONE,
        re.compile(r"(?<!\w)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]\d{4}(?!\d)"),
        0.85,
    ),
    PiiPattern(
        "street_address",
        EntityType.STREET_ADDRESS,
        re.compile(
            rf"\b\d{{1,6}}\s+(?:[A-Z][a-z]+\.?\s+){{1,4}}{_STREET_SUFFIX}\b\.?"
            r"(?:,?\s+(?:Apt|Suite|Ste|Unit|#)\.?\s*[A-Za-z0-9-]+)?"
        ),
        0.7,
    ),
    PiiPattern(
        # ZIP in "City, ST 12345" form only. A bare "CT 78811" is a CPT code
        # after "PET-CT", not Connecticut, so the comma is required.
        "zip_after_state",
        EntityType.ZIP_CODE,
        re.compile(rf",\s*(?:{_US_STATES})\s+(\d{{5}}(?:-\d{{4}})?)\b"),
        0.75,
        group=1,
    ),
    PiiPattern(
        "zip_plus4",
        EntityType.ZIP_CODE,
        re.compile(r"\b\d{5}-\d{4}\b"),
        0.7,
    ),
    # --- Dates and names (context only) ------------------------------------ #
    PiiPattern(
        # Only dates labelled as a birth date. Service dates are needed for
        # claims checks (minimum necessary for payment), so they are not
        # redacted. A full Safe Harbor de-identification would need all dates.
        "dob_with_context",
        EntityType.DOB,
        re.compile(
            r"(?i)\b(?:dob|d\.o\.b\.?|date\s+of\s+birth|birth\s*date|born(?:\s+on)?)\s*[:#-]?\s*"
            r"(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|[A-Za-z]+\s+\d{1,2},?\s+\d{4})"
        ),
        0.9,
        group=1,
    ),
    PiiPattern(
        # Names only after a label or a title. Free-text names need NER
        # (see README) or PiiDetector.add_known_values().
        "person_name_with_context",
        EntityType.PERSON_NAME,
        re.compile(
            r"(?:\b(?i:patient|member|subscriber|insured|name)(?:\s+(?i:name))?\s*[:\-]\s*"
            r"|\b(?:Mr|Mrs|Ms|Mx)\.?\s+)"
            r"([A-Z][a-z]+(?:[ '\-][A-Z][a-z]+){0,2})"
        ),
        0.7,
        group=1,
    ),
    # --- Financial / technical --------------------------------------------- #
    PiiPattern(
        "credit_card",
        EntityType.CREDIT_CARD,
        re.compile(r"\b\d{4}([- ]?)\d{4}\1\d{4}\1\d{1,7}\b"),
        0.9,
        validator=card_valid,
    ),
    PiiPattern(
        "ipv4",
        EntityType.IP_ADDRESS,
        re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
        0.8,
        validator=ipv4_valid,
    ),
    PiiPattern(
        "url",
        EntityType.URL,
        re.compile(r"\bhttps?://[^\s<>\"']+"),
        0.8,
    ),
)
