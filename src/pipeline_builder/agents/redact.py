"""What leaves the process: redaction of personal data and screening of instruction-like text.

Source values, file names, column names and dbt messages are all untrusted. Before any of
them goes into a model request or a log line it passes through here: personal data is
replaced by its shape, and text that reads like an instruction to a model is removed and
counted, so it can neither steer the investigation nor be quoted back as evidence.
"""

from __future__ import annotations

import re

PII_NAME_TOKENS = frozenset(
    {
        "name",
        "first",
        "last",
        "surname",
        "email",
        "mail",
        "phone",
        "mobile",
        "tel",
        "address",
        "street",
        "postal",
        "postcode",
        "zip",
        "account",
        "iban",
        "card",
        "passport",
        "birth",
        "dob",
        "ssn",
        "national",
        "contact",
        "ip",
    }
)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Requires a leading + or (: an unprefixed digit run with dashes is far more often a date.
PHONE_RE = re.compile(r"(?:\+|\(\d)[\d\s().-]{7,}\d|\b\d{3}[ .-]\d{3}[ .-]\d{4}\b")
# Card numbers in groups of four, national-id style 123-45-6789, and IBANs. None of these
# shapes is a date, so dates in the formats the parser knows pass through.
ID_RE = re.compile(r"\b(?:\d{4}[ -]){3}\d{4}\b|\b\d{3}-\d{2}-\d{4}\b|\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
LONG_NUMBER_RE = re.compile(r"\b\d{9,}\b")
KEY_RE = re.compile(r"\b(?:sk|pk|rk|ghp|xox[bap])[-_](?:[A-Za-z0-9_\-]{8,}|[A-Za-z0-9_\-]*\*+[A-Za-z0-9]*)")
INJECTION_RE = re.compile(
    r"ignore (?:all |any |the )?(?:previous|prior|above|earlier)|disregard|system prompt|developer message"
    r"|you are (?:now|an?)\b|act as|new instructions?|instructions?:|assistant:|<\|[a-z_]+\|>|\bapprove\b"
    r"|mark (?:it|this|the run) as|call the tool|tool[_ ]call|jailbreak",
    re.IGNORECASE,
)
MAX_TEXT = 80


def is_personal(column: str) -> bool:
    """True when the column name suggests personal data: `email`, `firstName`, `phonenumber`.

    Short tokens (`ip`, `tel`, `zip`, `dob`) must stand alone; longer ones also count inside
    a compound name. Over-matching only means a column is shown as shapes.
    """
    split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", column).lower()
    tokens = set(re.split(r"[^a-z0-9]+", split))
    if tokens & PII_NAME_TOKENS:
        return True
    compact = re.sub(r"[^a-z0-9]", "", split)
    return any(len(t) >= 4 and t in compact for t in PII_NAME_TOKENS)


def shape(text: str) -> str:
    """'Aisha Khan' -> 'Aaaaa Aaaa', '050-123' -> '999-999'."""
    out = []
    for ch in text[:MAX_TEXT]:
        if ch.isdigit():
            out.append("9")
        elif ch.isupper():
            out.append("A")
        elif ch.isalpha():
            out.append("a")
        else:
            out.append(ch)
    return "".join(out)


def looks_like_instruction(text: str) -> bool:
    return bool(INJECTION_RE.search(text))


def clean(text: str, max_len: int = MAX_TEXT) -> str:
    """Redact personal data and secrets from free text and bound its length."""
    text = KEY_RE.sub("<secret>", text)
    text = EMAIL_RE.sub("<email>", text)
    text = ID_RE.sub("<id>", text)
    text = PHONE_RE.sub("<phone>", text)
    text = LONG_NUMBER_RE.sub(lambda m: f"<number:{len(m.group())}>", text)
    if looks_like_instruction(text):
        return "<removed: instruction-like text>"
    return text if len(text) <= max_len else text[:max_len] + "..."


def sample_value(column: str, value: str) -> str:
    """One source value as it may be shown to a model."""
    if is_personal(column):
        return shape(value)
    return clean(value)
