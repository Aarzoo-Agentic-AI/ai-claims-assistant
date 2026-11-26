import pytest

from sanitization import EntityType, RedactionMode, Sanitizer


def test_label_mode():
    result = Sanitizer().sanitize_text("SSN 900-12-3456, email a.b@example.com")
    assert result.text == "SSN [SSN], email [EMAIL]"
    assert result.summary() == {"SSN": 1, "EMAIL": 1}


def test_mask_mode_keeps_last_four():
    sanitizer = Sanitizer(mode="mask")
    assert sanitizer.sanitize_text("SSN 900-12-3456").text == "SSN ***-**-3456"
    assert sanitizer.sanitize_text("mail jane@example.com").text == "mail j***@example.com"
    assert sanitizer.sanitize_text("DOB: 04/12/1980").text == "DOB: ****"


def test_token_mode_uses_tokenizer():
    sanitizer = Sanitizer(mode=RedactionMode.TOKEN, tokenizer=lambda v, et: f"<{et}>")
    assert sanitizer.sanitize_text("call 555-123-4567").text == "call <PHONE>"


def test_token_mode_requires_tokenizer():
    with pytest.raises(ValueError):
        Sanitizer(mode=RedactionMode.TOKEN)


def test_clean_text_unchanged():
    result = Sanitizer().sanitize_text("CPT 99213 billed $120 under PLN-GOLD-2026")
    assert result.text == "CPT 99213 billed $120 under PLN-GOLD-2026"
    assert not result.found


def test_sanitize_obj_redacts_keys_and_scans_strings():
    record = {
        "member": {
            "first_name": "Jane",
            "SSN": "900-12-3456",
            "plan_id": "PLN-GOLD-2026",
            "address": {"street": "742 Evergreen Terrace", "city": "Springfield"},
        },
        "notes": ["Member called from 555-123-4567"],
        "billed_amount": 1250,
        "in_network": True,
    }
    clean, findings = Sanitizer().sanitize_obj(record)
    assert clean == {
        "member": {
            "first_name": "[PERSON_NAME]",
            "SSN": "[SSN]",
            "plan_id": "PLN-GOLD-2026",
            "address": {"street": "[STREET_ADDRESS]", "city": "[STREET_ADDRESS]"},
        },
        "notes": ["Member called from [PHONE]"],
        "billed_amount": 1250,
        "in_network": True,
    }
    assert {f.field for f in findings if f.field} >= {"member.first_name", "member.SSN"}
    assert record["member"]["first_name"] == "Jane"  # original not modified


def test_custom_sensitive_keys():
    clean, _ = Sanitizer(sensitive_keys={"nickname": EntityType.PERSON_NAME}).sanitize_obj(
        {"nickname": "JD", "first_name": "Jane"}
    )
    assert clean == {"nickname": "[PERSON_NAME]", "first_name": "Jane"}
