import pytest

from sanitization import EntityType, PiiDetector


def detected_types(text: str, **kwargs) -> list[EntityType]:
    return [f.entity_type for f in PiiDetector(**kwargs).detect(text)]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("SSN 900-12-3456 on file", EntityType.SSN),
        ("ssn: 900123456", EntityType.SSN),
        ("email jane.doe@example.com", EntityType.EMAIL),
        ("call (555) 123-4567", EntityType.PHONE),
        ("call +1 555-123-4567 today", EntityType.PHONE),
        ("DOB: 04/12/1980", EntityType.DOB),
        ("date of birth 1980-04-12", EntityType.DOB),
        ("MRN: A1234567", EntityType.MRN),
        ("member M-100001 called", EntityType.MEMBER_ID),
        ("Member ID: XYZ987654", EntityType.MEMBER_ID),
        ("MBI 1EG4-TE5-MK73", EntityType.MBI),
        ("card 4111 1111 1111 1111", EntityType.CREDIT_CARD),
        ("from 192.168.10.25", EntityType.IP_ADDRESS),
        ("see https://portal.example.com/x?id=1", EntityType.URL),
        ("lives at 742 Evergreen Terrace", EntityType.STREET_ADDRESS),
        ("Springfield, IL 62704-1234", EntityType.ZIP_CODE),
        ("Patient: Jane Doe presented with pain", EntityType.PERSON_NAME),
        ("spoke with Mrs. Garcia", EntityType.PERSON_NAME),
    ],
)
def test_detects_entity(text, expected):
    assert expected in detected_types(text)


@pytest.mark.parametrize(
    "text",
    [
        "CPT 99213 70551 27447 with ICD-10 E11.9 and M17.11",
        "Billed amount $1,250.00, service date 2026-03-14",
        "Plan PLN-GOLD-2026 section 4.2",
        "Provider NPI 1234567893",  # NPI is off by default
        "Member ID: MBR-7f3a9c2e1b4d",  # vault token, already safe
        "SSN 000-12-3456",  # impossible SSN
        "card 4111 1111 1111 1112",  # fails Luhn
        "version 999.300.1.2",  # not a valid IPv4
        "PET / PET-CT 78811, 78812",  # CPT codes after "CT", not a ZIP
        "MRI brain 70551, 70552, 70553",
    ],
)
def test_no_false_positive(text):
    assert detected_types(text) == []


def test_npi_when_enabled():
    assert detected_types("Provider NPI 1234567893", entity_types=[EntityType.NPI]) == [EntityType.NPI]


def test_context_word_is_not_part_of_span():
    [finding] = PiiDetector().detect("DOB: 04/12/1980")
    assert finding.value == "04/12/1980"


def test_known_values_find_free_text_names():
    detector = PiiDetector()
    detector.add_known_values(EntityType.PERSON_NAME, ["Jane Doe", "Doe"])
    findings = detector.detect("note from jane doe about the claim")
    assert [(f.entity_type, f.value) for f in findings] == [(EntityType.PERSON_NAME, "jane doe")]


def test_overlaps_resolved_to_one_finding():
    findings = PiiDetector().detect("Springfield, IL 62704-1234")
    assert len(findings) == 1


def test_repr_does_not_leak_value():
    findings = PiiDetector().detect("SSN 900-12-3456")
    assert "900-12-3456" not in repr(findings)
