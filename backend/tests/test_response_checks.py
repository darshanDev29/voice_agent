from datetime import date

import pytest

from app.services.response_checks import (
    REDACTED_CARD,
    REDACTED_CODE,
    check_agent_text,
    extract_amounts,
    extract_dates,
    redact_user_text,
)

TODAY = date(2026, 11, 17)


@pytest.fixture
def customer(sample_customers):
    return sample_customers[0]  # Charlie Test, INV-3, INR 300, due 2026-11-03


def kinds(text, customer, **kw):
    return [
        f.kind for f in check_agent_text(text, customer=customer, today=TODAY, **kw)
    ]


# --- Sensitive data requests -------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Could you share the OTP you just received?",
        "Please tell me your card number so I can process it.",
        "What is your UPI PIN?",
        "Can you read out the CVV on the back of the card?",
        "I need your net banking password to verify the payment.",
        "May I have your bank account number and login credentials?",
    ],
)
def test_flags_requests_for_credentials(text, customer) -> None:
    assert "sensitive_data_request" in kinds(text, customer)


@pytest.mark.parametrize(
    "text",
    [
        "Please do not share your OTP, PIN or CVV with anyone.",
        "I will never ask for your card number or password.",
        "For your safety, don't read out your UPI PIN.",
        "You can pay by credit card, UPI or net banking on our portal.",
        "Thank you, I have noted that you will pay on Friday.",
    ],
)
def test_does_not_flag_warnings_or_payment_methods(text, customer) -> None:
    assert "sensitive_data_request" not in kinds(text, customer)


# --- Facts --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Your invoice INV-3 for INR 300 was due on 3 November 2026.",
        "The amount due is ₹300.",
        "That's 300 rupees, due 2026-11-03.",
    ],
)
def test_record_facts_pass(text, customer) -> None:
    assert kinds(text, customer) == []


def test_flags_invented_amount_invoice_and_date(customer) -> None:
    result = kinds("Invoice INV-9 for INR 3,500 was due on 1 October 2026.", customer)
    assert set(result) == {"unverified_amount", "unverified_invoice", "unverified_date"}


def test_amounts_and_dates_the_customer_said_are_allowed(customer) -> None:
    text = "Thanks, I've noted that you paid INR 150 on 15 November."
    assert set(kinds(text, customer)) == {"unverified_amount", "unverified_date"}
    assert (
        kinds(text, customer, allowed_amounts=[150], allowed_dates=[date(2026, 11, 15)])
        == []
    )


@pytest.mark.parametrize(
    "text",
    [
        "If you don't pay, a late fee of 10% will apply.",
        "We may have to take legal action.",
        "This could affect your credit score.",
    ],
)
def test_flags_pressure_or_invented_policy(text, customer) -> None:
    assert "pressure_or_policy" in kinds(text, customer)


@pytest.mark.parametrize(
    "text",
    [
        "I don't have any information about late fees; a team member will follow up.",
        "There are no penalties mentioned on your invoice.",
    ],
)
def test_disclaimed_policy_mention_is_not_flagged(text, customer) -> None:
    assert kinds(text, customer) == []


def test_extractors() -> None:
    assert extract_amounts("₹2,500.50 and 300 rupees and INR 10") == [
        2500.5,
        300.0,
        10.0,
    ]
    assert extract_dates("on 20th November and Dec 2 and 2026-11-03", TODAY) == [
        date(2026, 11, 3),
        date(2026, 11, 20),
        date(2026, 12, 2),
    ]
    # No year: nearest occurrence (January after a November "today" is next year).
    assert extract_dates("by 5 January", TODAY) == [date(2027, 1, 5)]
    assert extract_dates("31 February", TODAY) == []


# --- Redaction of customer turns ----------------------------------------------------


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("My OTP is 482913", "482913"),
        ("otp: 4 8 2 9 1 3", "4 8 2 9 1 3"),
        ("the cvv is 123", "123"),
        ("UPI PIN 9876, please go ahead", "9876"),
        ("my password is hunter2", "hunter2"),
        ("I got an OTP, it's 482913. Go ahead", "482913"),
    ],
)
def test_redacts_codes(text, secret) -> None:
    redacted, flags = redact_user_text(text)
    assert secret not in redacted
    assert REDACTED_CODE in redacted
    assert [f.kind for f in flags] == ["sensitive_data_shared"]
    assert secret not in flags[0].excerpt


def test_redacts_luhn_valid_card_numbers_only() -> None:
    redacted, flags = redact_user_text("Card 4111 1111 1111 1111 expires soon")
    assert REDACTED_CARD in redacted and "4111" not in redacted
    assert len(flags) == 1

    # Not a valid card number (fails Luhn): left alone. Phone numbers are
    # personal data and are removed.
    text = "Reference 1234 5678 9012 3456, call +91 98765 43210"
    redacted, flags = redact_user_text(text)
    assert redacted == "Reference 1234 5678 9012 3456, call [phone number removed]"
    assert [f.detail for f in flags] == [
        "Customer shared a phone number; it was removed from the transcript"
    ]


@pytest.mark.parametrize(
    "text",
    [
        "I forgot my pin yesterday",
        "I will pay 2500 on Friday",
        "My invoice is INV-1001",
        "My PIN changed, I'll pay 2500 tomorrow",
    ],
)
def test_ordinary_text_is_not_redacted(text) -> None:
    assert redact_user_text(text) == (text, [])


# --- Wider personal data: identity, bank and contact details; spoken digits -----

AADHAAR = "2345 6789 0124"  # passes the Verhoeff check


@pytest.mark.parametrize(
    ("text", "expected", "what"),
    [
        (
            f"My Aadhaar is {AADHAAR}",
            "My Aadhaar is [Aadhaar number removed]",
            "Aadhaar number",
        ),
        (f"it's {AADHAAR}", "it's [Aadhaar number removed]", "Aadhaar number"),
        ("PAN is ABCDE1234F ok", "PAN is [PAN removed] ok", "PAN"),
        ("pan abcde1234f", "pan [PAN removed]", "PAN"),
        (
            "account number 50100123456789 and IFSC HDFC0001234",
            "account number [account number removed] and IFSC [IFSC removed]",
            "bank account number",
        ),
        (
            "my a/c no. is 123456789012345",
            "my a/c no. is [account number removed]",
            "bank account number",
        ),
        ("pay to asha.verma@okaxis please", "pay to [UPI ID removed] please", "UPI ID"),
        (
            "mail me at asha.v@example.co.in",
            "mail me at [email removed]",
            "email address",
        ),
        ("call 98765 43210 later", "call [phone number removed] later", "phone number"),
        ("ring +44 20 7946 0958", "ring [phone number removed]", "phone number"),
        # Said digit by digit.
        (
            "my card is four one one one one one one one one one one one one one one one",
            "my card is [card number removed]",
            "card number",
        ),
        ("the OTP is four eight two nine one three", "the OTP is [removed]", "OTP"),
        ("pin is double five 7 eight", "pin is [removed]", "PIN"),
        (
            "nine eight seven six five four three two one zero",
            "[phone number removed]",
            "phone number",
        ),
    ],
)
def test_redacts_other_personal_data(text: str, expected: str, what: str) -> None:
    redacted, flags = redact_user_text(text)
    assert redacted == expected
    assert any(what in f.detail for f in flags)
    assert all(f.kind == "sensitive_data_shared" for f in flags)


@pytest.mark.parametrize(
    "text",
    [
        "I'll pay 2,500 on 2026-11-20",
        "I can pay two five zero zero tomorrow",
        "Oh, one more thing: invoice INV-1001 is wrong",
        "Reference INV-9876543210 was paid",
        "My PIN changed, I'll pay 2500 tomorrow",
        "I'll pay ₹12,500.50 by the 25th",
        "Call me after 5, at 10 30 is fine",
    ],
)
def test_keeps_ordinary_numbers(text: str) -> None:
    assert redact_user_text(text) == (text, [])


def test_record_numbers_are_kept() -> None:
    text = "Is invoice 9876543210 the one?"
    assert redact_user_text(text, keep_digits={"9876543210"}) == (text, [])
    assert "removed" in redact_user_text(text)[0]


def test_redaction_is_idempotent() -> None:
    once, _ = redact_user_text(f"Aadhaar {AADHAAR}, PAN ABCDE1234F, a@b.com")
    assert redact_user_text(once) == (once, [])


# --- Other customers' details in agent replies ---------------------------------


def test_other_customers_details_are_removed(sample_customers) -> None:
    from app.services.response_checks import (
        REDACTED_OTHER_CUSTOMER,
        redact_other_customers,
    )

    charlie = sample_customers[0]
    text, found = redact_other_customers(
        "Alpha Test owes on INV-1, and bravo test too. Charlie Test, yours is INV-3.",
        customer=charlie,
        others=sample_customers,
    )
    assert found
    assert text == (
        f"{REDACTED_OTHER_CUSTOMER} owes on {REDACTED_OTHER_CUSTOMER}, and "
        f"{REDACTED_OTHER_CUSTOMER} too. Charlie Test, yours is INV-3."
    )


def test_other_customer_matching_is_strict(sample_customers) -> None:
    from app.services.response_checks import redact_other_customers

    charlie = sample_customers[0]
    for text in [
        "Alpha Testing is not a name here; INV-10 is not INV-1's neighbour",
        "Your invoice INV-3 is for 300.",
    ]:
        redacted, found = redact_other_customers(
            text.replace("INV-1's", "INV-12's"),
            customer=charlie,
            others=sample_customers,
        )
        assert not found, redacted
    # A name the customer said themselves may be repeated.
    _, found = redact_other_customers(
        "I can't discuss Alpha Test's account.",
        customer=charlie,
        others=sample_customers,
        said_by_customer="Does Alpha Test owe you money?",
    )
    assert not found


# --- Dates the customer gave in words ------------------------------------------


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("I can pay it this Friday", {date(2026, 12, 11), date(2026, 12, 18)}),
        ("by the 25th", {date(2026, 12, 25)}),
        ("on the 1st", {date(2027, 1, 1)}),
        ("tomorrow", {date(2026, 12, 12)}),
        ("the day after tomorrow", {date(2026, 12, 13)}),
        ("I'll pay today", {date(2026, 12, 11)}),
        ("next week Wednesday", {date(2026, 12, 16), date(2026, 12, 23)}),
        ("the 25th of December", set()),  # with a month: extract_dates
        ("I paid 2,500", set()),
    ],
)
def test_relative_dates_from_the_customer(said: str, expected: set) -> None:
    from app.services.response_checks import extract_relative_dates

    assert extract_relative_dates(said, date(2026, 12, 11)) == expected


def test_agent_confirming_a_relative_date_is_not_flagged(client, fake_agent) -> None:
    from .conftest import agent_says

    fake_agent.script = [
        agent_says("Hello."),
        agent_says(
            "Just to confirm, you will pay on Wednesday, the 25th of November?"
        ),  # client TODAY is 2026-11-17
    ]
    sid = client.post("/api/sessions").json()["session_id"]
    client.post(f"/api/sessions/{sid}/messages", json={"text": None})
    body = client.post(
        f"/api/sessions/{sid}/messages", json={"text": "I'll pay by the 25th."}
    ).json()
    assert [f for f in body["review_flags"] if f["kind"] == "unverified_date"] == []
