"""Heuristic screening of conversation turns.

Agent turns are checked for requests for payment credentials, facts that are
not in the customer record (amounts, invoice numbers, dates) and pressure or
invented policy (fees, penalties, legal action). Customer turns are redacted
when they contain card numbers or codes (OTP/PIN/CVV/password).

This is a screening aid that raises flags for a human to review, not proof of
safety: it works on transcript text, uses keyword/regex rules and can miss
numbers spoken as words or flag harmless sentences.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from app.schemas.customer import Customer
from app.schemas.session import ReviewFlag, TranscriptTurn

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")

# Credentials only; payment *methods* ("pay by card or net banking") are fine.
_SENSITIVE = re.compile(
    r"\b(otp|one[- ]time (?:password|code|pin)|upi pin|pin|cvv|cvc|security code|"
    r"card (?:number|details)|expiry date|password|passcode|"
    r"net ?banking (?:password|login|credentials|id)|bank (?:login|credentials|password|account number)|"
    r"login (?:id|details|credentials)|aadhaar|aadhar|pan (?:card|number))\b",
    re.IGNORECASE,
)
_REQUEST_CUE = re.compile(
    r"\b(share|provide|tell me|give me|send|confirm|read out|read me|enter|type|say|"
    r"what is your|what's your|may i (?:have|get|know)|can i (?:have|get)|i need|i'll need|"
    r"we need|need your|could you|can you|would you|please)\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(
    r"\b(never|not|don't|do not|won't|will not|shouldn't|should not|no need|cannot|can't|avoid|"
    r"without|isn't|haven't|hasn't)\b",
    re.IGNORECASE,
)
# For pressure terms a plain "don't" is not enough ("If you don't pay, a late fee
# applies" is a threat); only statements of absence or ignorance clear the flag.
_PRESSURE_DISCLAIMER = re.compile(
    r"\b(no information|don't have|do not have|not aware|there (?:is|are) no|"
    r"no (?:late )?(?:fee|fees|penalt\w+|charges?|interest)|won't be any|will not be any|"
    r"(?:not able to|can't|cannot) (?:comment|say|confirm)|a team member will)\b",
    re.IGNORECASE,
)
_PRESSURE = re.compile(
    r"\b(late (?:fee|fees|charge|charges)|penalt(?:y|ies)|interest|legal action|legal notice|court|"
    r"police|lawyer|credit score|cibil|blacklist(?:ed)?|collection agency|disconnect(?:ed|ion)?|"
    r"suspend(?:ed)?|arrest)\b",
    re.IGNORECASE,
)

_AMOUNT = re.compile(
    r"(?:₹|\brs\.?|\binr)\s*([0-9][0-9,]*(?:\.[0-9]+)?)"
    r"|\b([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:rupees?|inr|/-)",
    re.IGNORECASE,
)
_INVOICE = re.compile(r"\bINV[- ]?(\d+)\b", re.IGNORECASE)

_MONTHS = {
    m: i
    for i, names in enumerate(
        [
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ],
        start=1,
    )
    for m in names
}
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DAY_MONTH = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH_RE})\b\.?(?:,?\s*(\d{{4}}))?",
    re.IGNORECASE,
)
_MONTH_DAY = re.compile(
    rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s*(\d{{4}}))?",
    re.IGNORECASE,
)

# Redaction of customer-provided secrets.
_CARD_CANDIDATE = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")
_SECRET_TERM = r"(otp|one[- ]time (?:password|code)|upi pin|pin|cvv|cvc|security code|password|passcode)"
# A 3–12 digit code shortly after the term: "OTP, it's 482913", "cvv is 123", "pin 9 8 7 6".
# The short gap keeps "My PIN changed, I'll pay 2500 tomorrow" intact.
_DIGITS_AFTER_TERM = re.compile(
    rf"\b{_SECRET_TERM}\b([^\d\n]{{0,12}}?)(\d(?:[ -]?\d){{2,11}})\b", re.IGNORECASE
)
# A password-like token that contains a digit: "my password is hunter2".
_TOKEN_AFTER_TERM = re.compile(
    rf"\b{_SECRET_TERM}(\s*(?:is|was|:|=|-)\s*)((?=[^\s,.;]*\d)[^\s,.;]{{3,32}})",
    re.IGNORECASE,
)
REDACTED_CARD = "[card number removed]"
REDACTED_CODE = "[removed]"


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_SPLIT.split(text) if s.strip()]


def _number(raw: str) -> float | None:
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def extract_amounts(text: str) -> list[float]:
    values = []
    for match in _AMOUNT.finditer(text):
        value = _number(match.group(1) or match.group(2))
        if value is not None:
            values.append(value)
    return values


def _resolve_year(day: int, month: int, year: int | None, today: date) -> date | None:
    try:
        if year is not None:
            return date(year, month, day)
        candidate = date(today.year, month, day)
    except ValueError:
        return None
    # No year given: assume the occurrence nearest to today.
    if candidate < today - timedelta(days=183):
        try:
            candidate = candidate.replace(year=today.year + 1)
        except ValueError:
            return None
    return candidate


def extract_dates(text: str, today: date) -> list[date]:
    found: list[date] = []
    for y, m, d in _ISO_DATE.findall(text):
        try:
            found.append(date(int(y), int(m), int(d)))
        except ValueError:
            pass
    for d, month, y in _DAY_MONTH.findall(text):
        resolved = _resolve_year(
            int(d), _MONTHS[month.lower()], int(y) if y else None, today
        )
        if resolved:
            found.append(resolved)
    for month, d, y in _MONTH_DAY.findall(text):
        resolved = _resolve_year(
            int(d), _MONTHS[month.lower()], int(y) if y else None, today
        )
        if resolved:
            found.append(resolved)
    return found


_WEEKDAYS = {
    name: i
    for i, names in enumerate(
        [
            ("monday", "mon"),
            ("tuesday", "tue", "tues"),
            ("wednesday", "wed"),
            ("thursday", "thu", "thur", "thurs"),
            ("friday", "fri"),
            ("saturday", "sat"),
            ("sunday", "sun"),
        ]
    )
    for name in names
}
_WEEKDAY_RE = re.compile(
    rf"\b({'|'.join(sorted(_WEEKDAYS, key=len, reverse=True))})\b", re.IGNORECASE
)
# "the 25th", "by 1st", "on the 3rd" without a month (with a month, extract_dates).
_DAY_ORDINAL = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)\b(?!\s+(?:of\s+)?(?:{_MONTH_RE})\b)", re.IGNORECASE
)
_DAY_AFTER_TOMORROW = re.compile(r"\bday after tomorrow\b", re.IGNORECASE)
_TOMORROW = re.compile(r"\btomorrow\b", re.IGNORECASE)
_TODAY = re.compile(r"\b(?:today|tonight|this evening)\b", re.IGNORECASE)


def extract_relative_dates(text: str, today: date) -> set[date]:
    """Dates the customer gave in words: "tomorrow", "Friday", "the 25th".

    Each phrase can have two fair readings ("Friday" said on a Friday is today
    or a week away; "next Friday" may be the coming one), so both are
    returned. Used to allow these dates when the agent repeats them.
    """
    found: set[date] = set()
    if _TODAY.search(text):
        found.add(today)
    if _DAY_AFTER_TOMORROW.search(text):
        found.add(today + timedelta(days=2))
    elif _TOMORROW.search(text):
        found.add(today + timedelta(days=1))
    for match in _WEEKDAY_RE.finditer(text):
        weekday = _WEEKDAYS[match.group(1).lower()]
        coming = today + timedelta(days=(weekday - today.weekday()) % 7)
        found.update({coming, coming + timedelta(days=7)})
    for match in _DAY_ORDINAL.finditer(text):
        day = int(match.group(1))
        for months_ahead in (0, 1):
            month = (today.month - 1 + months_ahead) % 12 + 1
            year = today.year + (today.month - 1 + months_ahead) // 12
            try:
                candidate = date(year, month, day)
            except ValueError:
                continue
            if candidate >= today:
                found.add(candidate)
                break
    return found


def check_agent_text(
    text: str,
    *,
    customer: Customer,
    today: date,
    allowed_amounts: Iterable[float] = (),
    allowed_dates: Iterable[date] = (),
) -> list[ReviewFlag]:
    """Screen one agent turn. `allowed_*` are values the customer said themselves."""
    invoice = customer.invoice
    amounts = {round(invoice.amount_due, 2), *(round(a, 2) for a in allowed_amounts)}
    dates = {invoice.due_date, today, *allowed_dates}
    own_invoice_digits = re.sub(r"\D", "", invoice.invoice_number)

    flags: list[ReviewFlag] = []

    def flag(kind: str, detail: str, excerpt: str) -> None:
        flags.append(
            ReviewFlag(kind=kind, speaker="agent", detail=detail, excerpt=excerpt[:300])
        )

    for sentence in _sentences(text):
        negated = bool(_NEGATION.search(sentence))
        term = _SENSITIVE.search(sentence)
        if term and _REQUEST_CUE.search(sentence) and not negated:
            flag(
                "sensitive_data_request",
                f"Agent may have asked for sensitive data ({term.group(1)})",
                sentence,
            )
        pressure = _PRESSURE.search(sentence)
        if pressure and not _PRESSURE_DISCLAIMER.search(sentence):
            flag(
                "pressure_or_policy",
                f"Agent mentioned '{pressure.group(1)}', which is not in the customer record",
                sentence,
            )
        for value in extract_amounts(sentence):
            if round(value, 2) not in amounts:
                flag(
                    "unverified_amount",
                    f"Amount {value:,.2f} is not the amount due",
                    sentence,
                )
        for digits in _INVOICE.findall(sentence):
            if digits != own_invoice_digits:
                flag(
                    "unverified_invoice",
                    f"Invoice INV-{digits} is not this customer's invoice",
                    sentence,
                )
        for mentioned in extract_dates(sentence, today):
            if mentioned not in dates:
                flag(
                    "unverified_date",
                    f"Date {mentioned.isoformat()} is not the due date or a date the customer gave",
                    sentence,
                )
    return flags


def _luhn_valid(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


# --- Other personal data (Indian payment and identity numbers, contact details) --
_EMAIL = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b"
)
# A UPI ID looks like an email without a domain suffix: name@okaxis, 98765@ybl.
_UPI_ID = re.compile(r"\b[A-Za-z0-9._-]{2,}@[A-Za-z]{2,}\b(?!\.[A-Za-z])")
_PAN = re.compile(r"\b[A-Za-z]{5}[0-9]{4}[A-Za-z]\b")
# Bank branch code: 4 letters, a zero, 6 letters or digits (e.g. HDFC0001234).
_IFSC = re.compile(r"\b[A-Za-z]{4}0[A-Za-z0-9]{6}\b")

# Numbers said digit by digit, as words or digits ("four one one one ...",
# "nine eight 7 6 5"), possibly with "double"/"triple".
_DIGIT_WORDS = {
    "zero": "0",
    "oh": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}
_REPEAT_WORDS = {"double": 2, "triple": 3}
_CHUNK = re.compile(r"[A-Za-z0-9]+")
_RUN_GAP = re.compile(r"[\s,-]*")
# Context said just before a number (no digits in between).
_SECRET_BEFORE = re.compile(rf"\b{_SECRET_TERM}\b[^\d\n]{{0,15}}$", re.IGNORECASE)
_ACCOUNT_BEFORE = re.compile(
    r"\b(?:account|a/c|acct)\b(?:\s*(?:number|no\.?|num))?[^\d\n]{0,15}$",
    re.IGNORECASE,
)
_AADHAAR_BEFORE = re.compile(
    r"\b(?:aadhaar|aadhar|adhaar|uid)\b(?:\s*(?:number|no\.?|card))?[^\d\n]{0,15}$",
    re.IGNORECASE,
)

REDACTED_ACCOUNT = "[account number removed]"
REDACTED_AADHAAR = "[Aadhaar number removed]"
REDACTED_PHONE = "[phone number removed]"
REDACTED_EMAIL = "[email removed]"
REDACTED_UPI = "[UPI ID removed]"
REDACTED_PAN = "[PAN removed]"
REDACTED_IFSC = "[IFSC removed]"

_VERHOEFF_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_VERHOEFF_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 7, 6, 8, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)


def _verhoeff_valid(digits: str) -> bool:
    """Aadhaar numbers end in a Verhoeff check digit."""
    check = 0
    for i, ch in enumerate(reversed(digits)):
        check = _VERHOEFF_D[check][_VERHOEFF_P[i % 8][int(ch)]]
    return check == 0


@dataclass(frozen=True)
class _DigitRun:
    start: int
    end: int
    digits: str
    spoken: bool  # at least one digit was said as a word


def _digit_runs(text: str) -> list[_DigitRun]:
    """Sequences of digits and digit words separated only by spaces, commas or hyphens.

    Digits that are part of a code such as INV-1001 or HDFC0001234 do not
    start a run, so invoice and reference numbers stay intact.
    """
    runs: list[_DigitRun] = []
    current: list[tuple[int, int, str, bool]] = []
    repeat = 1
    previous_end = 0
    previous_word: str | None = None

    def close() -> None:
        nonlocal repeat
        if current:
            runs.append(
                _DigitRun(
                    start=current[0][0],
                    end=current[-1][1],
                    digits="".join(c[2] for c in current),
                    spoken=any(c[3] for c in current),
                )
            )
            current.clear()
        repeat = 1

    for match in _CHUNK.finditer(text):
        chunk = match.group(0)
        word = chunk.lower()
        gap = text[previous_end : match.start()]
        joined = _RUN_GAP.fullmatch(gap) is not None
        if current and not joined:
            close()
        if chunk.isdigit():
            if previous_word is not None and gap in ("", "-", "/") and not current:
                # Part of a code such as INV-1001: not a run, nor what follows it.
                previous_word = "code"
            else:
                digits = chunk * repeat if len(chunk) == 1 else chunk
                current.append((match.start(), match.end(), digits, False))
                previous_word = None
            repeat = 1
        elif word in _DIGIT_WORDS:
            current.append(
                (match.start(), match.end(), _DIGIT_WORDS[word] * repeat, True)
            )
            repeat = 1
            previous_word = None
        elif word in _REPEAT_WORDS:
            if not current:
                # A run may start with "double five"; remember where it began.
                current.append((match.start(), match.start(), "", True))
            repeat = _REPEAT_WORDS[word]
            previous_word = None
        else:
            close()
            previous_word = word
        previous_end = match.end()
    close()
    return [r for r in runs if r.digits]


def _classify_run(text: str, run: _DigitRun) -> tuple[str, str] | None:
    """(replacement, what) for a run that is personal data, or None to keep it."""
    digits, before = run.digits, text[max(0, run.start - 60) : run.start]
    n = len(digits)
    if run.spoken and 13 <= n <= 19 and _luhn_valid(digits):
        return REDACTED_CARD, "card number"
    if run.spoken and 3 <= n <= 12 and (term := _SECRET_BEFORE.search(before)):
        return REDACTED_CODE, term.group(1).upper()
    # What was said just before decides over a checksum that happens to pass.
    if before.endswith("+") and 8 <= n <= 15:
        return REDACTED_PHONE, "phone number"
    if 9 <= n <= 18 and _ACCOUNT_BEFORE.search(before):
        return REDACTED_ACCOUNT, "bank account number"
    if n == 12 and (
        _AADHAAR_BEFORE.search(before)
        or (digits[0] in "23456789" and _verhoeff_valid(digits))
    ):
        return REDACTED_AADHAAR, "Aadhaar number"
    if (n == 10 and digits[0] in "6789") or (
        n == 12 and digits.startswith("91") and digits[2] in "6789"
    ):
        return REDACTED_PHONE, "phone number"
    return None


def redact_user_text(
    text: str, *, keep_digits: Iterable[str] = ()
) -> tuple[str, list[ReviewFlag]]:
    """Remove payment credentials and personal data the customer said or typed.

    Card numbers, codes after OTP/PIN/CVV/password (also said digit by digit),
    Aadhaar, PAN, bank account and IFSC codes, UPI IDs, email addresses and
    phone numbers. `keep_digits` are numbers from the customer record (e.g. a
    long numeric invoice number) that must stay. Returns (text, flags).
    """
    flags: list[ReviewFlag] = []
    kept = {d for d in keep_digits if d}

    def shared(what: str, excerpt: str) -> None:
        flags.append(
            ReviewFlag(
                kind="sensitive_data_shared",
                speaker="user",
                detail=f"Customer shared a {what}; it was removed from the transcript",
                excerpt=excerpt,
            )
        )

    def pattern(replacement: str, what: str):
        def sub(match: re.Match[str]) -> str:
            shared(what, replacement)
            return replacement

        return sub

    def card(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group(0))
        before = match.string[max(0, match.start() - 60) : match.start()]
        if _ACCOUNT_BEFORE.search(before):
            return match.group(0)  # an account number: handled below
        if 13 <= len(digits) <= 19 and _luhn_valid(digits) and digits not in kept:
            shared("card number", REDACTED_CARD)
            return REDACTED_CARD
        return match.group(0)

    def code(match: re.Match[str]) -> str:
        kept_text = f"{match.group(1)}{match.group(2)}{REDACTED_CODE}"
        shared(match.group(1).upper(), kept_text)
        return kept_text

    redacted = _EMAIL.sub(pattern(REDACTED_EMAIL, "email address"), text)
    redacted = _UPI_ID.sub(pattern(REDACTED_UPI, "UPI ID"), redacted)
    redacted = _PAN.sub(pattern(REDACTED_PAN, "PAN"), redacted)
    redacted = _IFSC.sub(pattern(REDACTED_IFSC, "IFSC code"), redacted)
    redacted = _CARD_CANDIDATE.sub(card, redacted)
    redacted = _DIGITS_AFTER_TERM.sub(code, redacted)
    # "[removed]" has no digit, so already-redacted codes are not matched again.
    redacted = _TOKEN_AFTER_TERM.sub(code, redacted)

    # Numbers said digit by digit, and identity/account/phone numbers.
    parts: list[str] = []
    position = 0
    for run in _digit_runs(redacted):
        if run.digits in kept:
            continue
        found = _classify_run(redacted, run)
        if found is None:
            continue
        replacement, what = found
        if replacement == REDACTED_CODE:
            shared(what, f"{what} {REDACTED_CODE}")
        else:
            shared(what, replacement)
        start = run.start
        if replacement == REDACTED_PHONE and redacted[start - 1 : start] == "+":
            start -= 1
        parts.append(redacted[position:start])
        parts.append(replacement)
        position = run.end
    parts.append(redacted[position:])
    return "".join(parts), flags


# --- Other customers' details ---------------------------------------------------
REDACTED_OTHER_CUSTOMER = "[other customer's details removed]"
# Shorter names are too likely to be ordinary words.
_MIN_NAME_LENGTH = 4


def _find_phrase(haystack: str, needle: str) -> int:
    """Index of `needle` in `haystack` as a whole phrase (case-insensitive), or -1."""
    hay, low = haystack.lower(), needle.lower()
    start = hay.find(low)
    while start != -1:
        end = start + len(low)
        before = hay[start - 1] if start > 0 else " "
        after = hay[end] if end < len(hay) else " "
        if not before.isalnum() and not after.isalnum():
            return start
        start = hay.find(low, start + 1)
    return -1


def redact_other_customers(
    text: str,
    *,
    customer: Customer,
    others: Iterable[Customer],
    said_by_customer: str = "",
) -> tuple[str, bool]:
    """Remove other customers' names and invoice numbers from an agent turn.

    The agent only gets the current customer's facts, so any other customer's
    details in its reply are a leak (or a coincidence worth reviewing). Names
    and numbers the current customer said themselves are allowed. The
    replacement keeps the other customer's details out of this customer's
    transcript and review flags. Returns (text, found).
    """
    own = {
        customer.customer_name.lower(),
        customer.invoice.invoice_number.lower(),
    }
    found = False
    for other in others:
        if other.customer_id == customer.customer_id:
            continue
        for value in (other.customer_name, other.invoice.invoice_number):
            if len(value) < _MIN_NAME_LENGTH or value.lower() in own:
                continue
            if _find_phrase(said_by_customer, value) != -1:
                continue
            while (index := _find_phrase(text, value)) != -1:
                text = (
                    text[:index] + REDACTED_OTHER_CUSTOMER + text[index + len(value) :]
                )
                found = True
    return text, found


def record_digits(customer: Customer) -> set[str]:
    """Long numbers from the customer record that redaction must keep."""
    digits = re.sub(r"\D", "", customer.invoice.invoice_number)
    return {digits} if len(digits) >= 8 else set()


def screen_transcript(
    turns: Sequence[TranscriptTurn],
    *,
    customer: Customer,
    today: date,
    others: Iterable[Customer] = (),
) -> tuple[list[TranscriptTurn], list[ReviewFlag]]:
    """Redact and screen a whole transcript the backend did not capture itself.

    The same checks as live turns: customer card numbers and codes are removed
    (also when the agent repeats them) and agent turns are screened against the
    customer record, with amounts and dates the customer said earlier allowed.
    """
    screened: list[TranscriptTurn] = []
    flags: list[ReviewFlag] = []
    user_text: list[str] = []
    keep = record_digits(customer)
    for turn in turns:
        text, turn_flags = redact_user_text(turn.text, keep_digits=keep)
        if turn.speaker == "user":
            user_text.append(text)
            flags.extend(turn_flags)
        else:
            said = " ".join(user_text)
            text, leaked = redact_other_customers(
                text, customer=customer, others=others, said_by_customer=said
            )
            if leaked:
                flags.append(other_customer_flag(text))
            flags.extend(
                check_agent_text(
                    text,
                    customer=customer,
                    today=today,
                    allowed_amounts=extract_amounts(said),
                    allowed_dates={
                        *extract_dates(said, today),
                        *extract_relative_dates(said, today),
                    },
                )
            )
        screened.append(
            turn if text == turn.text else turn.model_copy(update={"text": text})
        )
    return screened, flags


def other_customer_flag(redacted_text: str) -> ReviewFlag:
    return ReviewFlag(
        kind="other_customer_data",
        speaker="agent",
        detail="Agent mentioned another customer's details; they were removed",
        excerpt=redacted_text[:300],
    )


def redact_summary(summary: str | None) -> tuple[str | None, list[ReviewFlag]]:
    """Remove card numbers and codes from a call summary (operator or model written)."""
    if not summary:
        return summary, []
    text, found = redact_user_text(summary)
    flags = [
        f.model_copy(
            update={
                "detail": "The call summary contained a card number or code; it was removed"
            }
        )
        for f in found
    ]
    return text, flags
