from typing import TypedDict


class Field(TypedDict):
    text: str
    confidence: float | None


SUMMARY = {
    "VENDOR_NAME": "vendor_name",
    "INVOICE_RECEIPT_ID": "invoice_number",
    "INVOICE_RECEIPT_DATE": "invoice_date",
    "PO_NUMBER": "purchase_order_number",
    "CURRENCY": "currency",
    "SUBTOTAL": "subtotal",
    "SHIPPING_HANDLING_CHARGE": "shipping",
    "TAX": "tax",
    "TOTAL": "total",
}
LINE = {"ITEM": "description", "QUANTITY": "quantity", "UNIT_PRICE": "unit_price", "PRICE": "amount"}


def mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def entries(value: object) -> list:
    return value if isinstance(value, list) else []


def detected_field(value: object, text_key: str = "Text") -> Field | None:
    detection = mapping(value)
    text = detection.get(text_key)
    if not isinstance(text, str) or not text.strip():
        return None
    confidence = detection.get("Confidence")
    return {
        "text": text,
        "confidence": confidence if type(confidence) in (int, float) and 0 <= confidence <= 100 else None,
    }


def parse_fields(raw: object, names: dict[str, str]) -> dict[str, Field | None]:
    fields: dict[str, Field | None] = dict.fromkeys(names.values())
    currencies: dict[str, Field] = {}
    for entry in entries(raw):
        entry = mapping(entry)
        kind = mapping(entry.get("Type")).get("Text")
        field = detected_field(entry.get("ValueDetection"))
        if isinstance(kind, str) and kind in names and field is not None:
            name = names[kind]
            previous = fields[name]
            if previous is None or (field["confidence"] or 0) > (previous["confidence"] or 0):
                fields[name] = field
        currency = detected_field(entry.get("Currency"), "Code")
        if currency is not None:
            code = currency["text"]
            previous = currencies.get(code)
            if previous is None or (currency["confidence"] or 0) > (previous["confidence"] or 0):
                currencies[code] = currency
    if "currency" in fields and fields["currency"] is None and len(currencies) == 1:
        fields["currency"] = next(iter(currencies.values()))
    return fields


def parse_expense(response: object) -> tuple[dict[str, Field | None], list[dict[str, Field | None]]]:
    """Extract one invoice, without combining fields across expense documents."""
    response = mapping(response)
    documents = entries(response.get("ExpenseDocuments"))
    pages = mapping(response.get("DocumentMetadata")).get("Pages", 1)
    if len(documents) != 1 or pages != 1:
        return parse_fields(None, SUMMARY), []

    return parse_documents(documents)


def parse_async_expense(documents: list[dict]) -> tuple[dict[str, Field | None], list[dict[str, Field | None]]]:
    """Merge result fragments for one Textract expense, not distinct invoices."""
    if len(documents) > 1:
        indexes = {mapping(document).get("ExpenseIndex") for document in documents}
        if len(indexes) != 1 or None in indexes:
            return parse_documents([])
    return parse_documents(documents)


def parse_documents(documents: list[dict]) -> tuple[dict[str, Field | None], list[dict[str, Field | None]]]:
    summary_fields = []
    items = []
    for raw in documents:
        document = mapping(raw)
        summary_fields.extend(entries(document.get("SummaryFields")))
        items.extend(
            parse_fields(mapping(item).get("LineItemExpenseFields"), LINE)
            for group in entries(document.get("LineItemGroups"))
            for item in entries(mapping(group).get("LineItems"))
        )
    return parse_fields(summary_fields, SUMMARY), items
