"""Schema for the customer/invoice records in the customer JSON file."""

import re
import unicodedata
from datetime import date
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

# A record only belongs in the follow-up queue while money is still owed.
PaymentStatus = Literal["unpaid", "partially_paid", "overdue"]

# Imported values end up in the voice agent's system prompt (agent_prompt.py),
# so they are restricted to what a real name, phone number, language or invoice
# number needs: no line breaks, control or invisible characters, or markup that
# could be used to smuggle instructions into the prompt.
MAX_CUSTOMER_NAME_LENGTH = 120
# Numeric(14, 2) in the database.
MAX_AMOUNT_DUE = 999_999_999_999.99
_NAME_FORBIDDEN = set("<>{}`\\")
_PHONE = re.compile(r"^\+?[0-9(][0-9 ().-]*$")
_LANGUAGE = re.compile(r"^[A-Za-z][A-Za-z ()-]*$")
_INVOICE_NUMBER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 /_.#-]*$")


def has_control_characters(value: str) -> bool:
    """Line breaks, tabs, zero-width and bidi-override characters (Unicode category C)."""
    return any(unicodedata.category(ch).startswith("C") for ch in value)


def _customer_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("must not be empty")
    if has_control_characters(value):
        raise ValueError("must not contain line breaks or control characters")
    if _NAME_FORBIDDEN.intersection(value):
        raise ValueError("must not contain any of < > { } ` \\")
    if not any(ch.isalpha() for ch in value):
        raise ValueError("must contain at least one letter")
    return " ".join(value.split())


def _phone_number(value: str) -> str:
    value = value.strip()
    if not _PHONE.match(value):
        raise ValueError(
            "must be a phone number: digits, spaces, ( ) . - and an optional leading +"
        )
    digits = sum(ch.isdigit() for ch in value)
    if not 7 <= digits <= 15:
        raise ValueError("must have 7 to 15 digits")
    return value


def _language(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if not _LANGUAGE.match(value):
        raise ValueError(
            "must be a language name or code such as English or en-IN (letters, spaces, - and parentheses)"
        )
    return value


def _invoice_number(value: str) -> str:
    value = value.strip()
    if not _INVOICE_NUMBER.match(value):
        raise ValueError(
            "must start with a letter or digit and contain only letters, digits, spaces and / _ . # -"
        )
    return value


CustomerName = Annotated[
    str,
    Field(min_length=1, max_length=MAX_CUSTOMER_NAME_LENGTH),
    AfterValidator(_customer_name),
]
PhoneNumber = Annotated[
    str, Field(min_length=7, max_length=32), AfterValidator(_phone_number)
]
LanguageName = Annotated[str | None, Field(max_length=50), AfterValidator(_language)]
InvoiceNumber = Annotated[
    str, Field(min_length=1, max_length=100), AfterValidator(_invoice_number)
]


class Invoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    invoice_id: str = Field(min_length=1)
    invoice_number: str = Field(min_length=1)
    amount_due: float = Field(gt=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$", description="ISO 4217 code, e.g. INR")
    due_date: date
    payment_status: PaymentStatus


class Customer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # Used in transcript blob paths, so restricted to path-safe characters.
    customer_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    customer_name: str = Field(min_length=1)
    # Display/demo data only. It is never used to place a call in this PoC.
    phone_number: str = Field(min_length=1)
    preferred_language: str = Field(min_length=1)
    invoice: Invoice


class PendingInvoiceImport(BaseModel):
    """One customer with a pending invoice, as sent by the caller."""

    model_config = ConfigDict(extra="forbid")

    customer_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    customer_name: CustomerName
    phone_number: PhoneNumber
    preferred_language: LanguageName = None
    invoice_number: InvoiceNumber
    amount_due: float = Field(gt=0, le=MAX_AMOUNT_DUE)
    due_date: date = Field(ge=date(2000, 1, 1), le=date(2100, 12, 31))
    payment_status: PaymentStatus


class PendingInvoiceImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customers: list[PendingInvoiceImport] = Field(min_length=1, max_length=500)


class PendingInvoiceImportItem(BaseModel):
    customer_id: str
    client_id: str
    invoice_number: str
    client_created: bool
    task_queued: bool


class PendingInvoiceImportResponse(BaseModel):
    total: int
    clients_created: int
    calls_queued: int
    results: list[PendingInvoiceImportItem]


class CustomerListResponse(BaseModel):
    total: int
    customers: list[Customer]
