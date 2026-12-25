import re
from decimal import Decimal

from extraction import Field

TOLERANCE = Decimal("0.01")
NUMBER = re.compile(r"(?P<sign>[+-]?)(?:USD\s*|\$\s*)?(?P<amount>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)")


def decimal_value(field: Field | None) -> Decimal | None:
    if field is None:
        return None
    text = field["text"].strip()
    accounting = text.startswith("(") and text.endswith(")")
    match = NUMBER.fullmatch(text[1:-1].strip() if accounting else text)
    if not match or (accounting and match["sign"]):
        return None
    sign = "-" if accounting else match["sign"]
    return Decimal(sign + match["amount"].replace(",", ""))


def decimal_text(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def check(name: str, stated: Decimal | None, calculated: Decimal | None, missing: list[str]) -> dict:
    discrepancy = stated - calculated if stated is not None and calculated is not None else None
    if discrepancy is None:
        status = "REVIEW"
        reason = "Missing or unreadable: " + ", ".join(missing)
    elif abs(discrepancy) > TOLERANCE:
        status = "FAIL"
        reason = "Stated minus calculated exceeds the 0.01 tolerance."
    else:
        status = "PASS"
        reason = "Within the 0.01 tolerance."
    return {
        "check": name,
        "status": status,
        "stated": decimal_text(stated),
        "calculated": decimal_text(calculated),
        "discrepancy": decimal_text(discrepancy),
        "reason": reason,
    }


def validate(summary: dict[str, Field | None], items: list[dict[str, Field | None]]) -> dict:
    """Validate arithmetic independently of extraction confidence."""
    checks = []
    amounts = []
    missing_amounts = []
    for index, item in enumerate(items, start=1):
        numbers = {name: decimal_value(item.get(name)) for name in ("quantity", "unit_price", "amount")}
        quantity, price, amount = numbers.values()
        expected = quantity * price if quantity is not None and price is not None else None
        missing = [name for name, number in numbers.items() if number is None]
        checks.append(check(f"line_{index}_amount", amount, expected, missing))
        if amount is None:
            missing_amounts.append(f"line_{index}_amount")
        else:
            amounts.append(amount)

    subtotal = decimal_value(summary.get("subtotal"))
    missing_lines = missing_amounts if items else ["line items"]
    calculated_subtotal = sum(amounts, Decimal("0.00")) if not missing_lines else None
    subtotal_missing = missing_lines + (["subtotal"] if subtotal is None else [])
    checks.append(check("subtotal", subtotal, calculated_subtotal, subtotal_missing))

    # Use the stated subtotal to test the total independently of the line sum.
    tax = Decimal("0.00") if summary.get("tax") is None else decimal_value(summary["tax"])
    total = decimal_value(summary.get("total"))
    components = {"subtotal": subtotal, "shipping": decimal_value(summary.get("shipping")), "tax": tax}
    missing = [name for name, value in components.items() if value is None]
    calculated_total = None if missing else sum(components.values(), Decimal("0.00"))
    checks.append(check("total", total, calculated_total, missing + (["total"] if total is None else [])))

    statuses = {result["status"] for result in checks}
    return {
        "calculated_subtotal": decimal_text(calculated_subtotal),
        "calculated_total": decimal_text(calculated_total),
        "validation_status": "FAIL" if "FAIL" in statuses else "REVIEW" if "REVIEW" in statuses else "PASS",
        "checks": checks,
    }
