"""Strict financial contract. No LLM output is authoritative before these checks."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import json
import re


class InvalidDocument(ValueError):
    pass


def exact_keys(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise InvalidDocument("SCHEMA_KEYS")


def text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise InvalidDocument("SCHEMA_TEXT")
    return value.strip()


def number(value, digits=2):
    if not isinstance(value, str) or not re.fullmatch(rf"\d{{1,10}}(?:\.\d{{1,{digits}}})?", value):
        raise InvalidDocument("SCHEMA_DECIMAL")
    return Decimal(value)


def minor(value):
    return int(value * 100)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise InvalidDocument("DUPLICATE_JSON_KEY")
        obj[key] = value
    return obj


def parse_candidate(raw):
    if not isinstance(raw, str) or len(raw) > 20_000:
        raise InvalidDocument("MODEL_OUTPUT_INVALID")
    raw = raw.strip()
    # Tolerate an otherwise exact outer Markdown fence, not explanatory prose.
    match = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", raw, flags=re.DOTALL | re.I)
    if match:
        raw = match.group(1)
    try:
        value = json.loads(raw, object_pairs_hook=unique_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(InvalidDocument("NONFINITE_JSON")))
    except (json.JSONDecodeError, RecursionError) as exc:
        raise InvalidDocument("MODEL_OUTPUT_INVALID") from exc
    if not isinstance(value, dict):
        raise InvalidDocument("MODEL_OUTPUT_INVALID")
    return value


def require_source_currency(currency, source_text):
    """Fail closed unless an explicit, consistent ISO code supports the model.

    Only a standalone Currency label or an ISO code adjacent to a printed
    subtotal/tax/total is recognized. A vendor name, arbitrary note, currency
    symbol, or a model default is not evidence. Ambiguous layouts require review.
    """
    codes = set(re.findall(r"(?im)^[ \t]*currency[ \t]*:?[ \t]*([A-Z]{3})[ \t]*$", source_text))
    amounts = re.findall(r"(?im)^[ \t]*(?:subtotal|tax|total)[ \t]*:?[ \t]*"
                         r"(?:([A-Z]{3})[ \t]*)?\d+(?:\.\d{1,2})?"
                         r"[ \t]*([A-Z]{3})?[ \t]*$", source_text)
    codes.update(code for pair in amounts for code in pair if code)
    if {code.upper() for code in codes} != {currency}:
        raise InvalidDocument("SCHEMA_CURRENCY")


def validate_invoice(value, source_text):
    exact_keys(value, ["vendor", "invoice_number", "invoice_date", "currency",
                       "line_items", "subtotal", "tax", "total"])
    vendor, invoice = text(value["vendor"]), text(value["invoice_number"])
    day = value["invoice_date"]
    try:
        if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError
        date.fromisoformat(day)
    except ValueError as exc:
        raise InvalidDocument("SCHEMA_DATE") from exc
    currency = value["currency"]
    if not isinstance(currency, str) or currency not in {"USD", "EUR", "GBP", "INR", "CAD", "AUD"}:
        raise InvalidDocument("SCHEMA_CURRENCY")
    require_source_currency(currency, source_text)
    items = value["line_items"]
    if not isinstance(items, list) or not 1 <= len(items) <= 30:
        raise InvalidDocument("SCHEMA_ITEMS")
    lines, summed = [], Decimal(0)
    for row in items:
        exact_keys(row, ["description", "quantity", "unit_price", "amount"])
        qty, price, amount = number(row["quantity"], 6), number(row["unit_price"]), number(row["amount"])
        if qty <= 0 or (qty * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) != amount:
            raise InvalidDocument("LINE_ARITHMETIC")
        summed += amount
        lines.append({"description": text(row["description"]), "quantity": format(qty, "f"),
                      "unit_price_minor": minor(price), "amount_minor": minor(amount)})
    subtotal, tax, total = (number(value[k]) for k in ("subtotal", "tax", "total"))
    # Label-based evidence when exact printed monetary labels are available.
    # This catches silent model correction of inconsistent printed totals.
    for label, expected in (("subtotal", subtotal), ("tax", tax), ("total", total)):
        matches = re.findall(rf"(?im)^\s*{label}\s*:?\s*(?:[A-Z]{{3}}\s*)?(\d+(?:\.\d{{1,2}})?)\s*(?:[A-Z]{{3}})?[ \t]*$", source_text)
        if any(Decimal(m) != expected for m in matches):
            raise InvalidDocument("SOURCE_AMOUNT_MISMATCH")
    if summed != subtotal or subtotal + tax != total:
        raise InvalidDocument("TOTAL_ARITHMETIC")
    return {"vendor": vendor, "invoice_number": invoice, "invoice_date": day, "currency": currency,
            "line_items": lines, "subtotal_minor": minor(subtotal), "tax_minor": minor(tax),
            "total_minor": minor(total)}
