import json
from unittest.mock import Mock, patch

import pytest

from extraction import parse_expense
from handler import lambda_handler, output_key, process_event
from validation import validate


def field(kind, text, confidence=99, **extra):
    return {"Type": {"Text": kind}, "ValueDetection": {"Text": text, "Confidence": confidence}, **extra}


def expense(subtotal, shipping, total, lines):
    summary = [
        field("VENDOR_NAME", "Fieldstone Medical Supply"),
        field("INVOICE_RECEIPT_ID", "example"),
        field("INVOICE_RECEIPT_DATE", "December 11, 2026"),
        field("PO_NUMBER", "PO-9001"),
        field("SUBTOTAL", subtotal, Currency={"Code": "USD", "Confidence": 98}),
        field("SHIPPING_HANDLING_CHARGE", shipping),
    ]
    if total is not None:
        summary.append(field("TOTAL", total))
    return {"DocumentMetadata": {"Pages": 1}, "ExpenseDocuments": [{
        "SummaryFields": summary,
        "LineItemGroups": [{"LineItems": [
            {"LineItemExpenseFields": [
                field("ITEM", "Supply"),
                field("QUANTITY", quantity),
                field("UNIT_PRICE", price),
                field("PRICE", amount),
            ]} for quantity, price, amount in lines
        ]}],
    }]}


@pytest.mark.parametrize(("subtotal", "shipping", "total", "lines", "expected", "calculated"), [
    ("134.00", "7.25", "141.25", [("6", "12.50", "75.00"), ("3", "14.00", "42.00"),
                                  ("2", "8.50", "17.00")], "PASS", "141.25"),
    ("194.00", "6.75", "210.75", [("18", "6.50", "117.00"), ("4", "19.25", "77.00")],
     "FAIL", "200.75"),
    ("114.00", "9.50", None, [("5", "18.90", "94.50"), ("3", "2.50", "7.50"),
                              ("1", "12.00", "12.00")], "REVIEW", "123.50"),
    ("$1,302.40", "$0.00", "$1,302.40", [("100", "10.55", "$1,055.00"), ("20", "12.37", "247.40")],
     "PASS", "1302.40"),
], ids=["INV-101", "INV-102", "INV-103", "INV-104"])
def test_sample_ground_truth(subtotal, shipping, total, lines, expected, calculated):
    summary, items = parse_expense(expense(subtotal, shipping, total, lines))
    result = validate(summary, items)
    assert result["validation_status"] == expected
    assert result["calculated_total"] == calculated
    assert summary["tax"] is None
    if expected == "FAIL":
        assert result["checks"][-1]["discrepancy"] == "10.00"


def test_preserve_discrepancies_and_missing_values():
    summary, items = parse_expense(expense("12", "unreadable", None, [("2", "5", "11")]))
    result = validate(summary, items)
    assert result["validation_status"] == "FAIL"
    assert [check["status"] for check in result["checks"]] == ["FAIL", "FAIL", "REVIEW"]
    assert result["checks"][0]["discrepancy"] == "1"
    assert result["checks"][1]["discrepancy"] == "1.00"
    assert result["calculated_total"] is None


@pytest.mark.parametrize("response", [None, {}, {"ExpenseDocuments": [None]},
                                     {"ExpenseDocuments": [{}, {}]},
                                     {"ExpenseDocuments": [{}], "DocumentMetadata": {"Pages": 2}}])
def test_malformed_or_unsupported_extraction(response):
    assert validate(*parse_expense(response))["validation_status"] == "REVIEW"


def test_explicit_zero_and_tolerance():
    response = expense("0", "0", "0.01", [("0", "1.00", "0")])
    response["ExpenseDocuments"][0]["SummaryFields"].append(field("TAX", "0"))
    summary, items = parse_expense(response)
    assert summary["tax"]["text"] == "0"
    assert validate(summary, items)["validation_status"] == "PASS"


def event(*keys):
    return {"Records": [{"s3": {"bucket": {"name": "input"}, "object": {"key": key}}} for key in keys]}


def test_handler_processes_decoded_records(monkeypatch):
    textract, s3 = Mock(), Mock()
    textract.analyze_expense.return_value = expense("1", "0", "1", [("1", "1", "1")])
    monkeypatch.setenv("INPUT_BUCKET", "input")
    monkeypatch.setenv("OUTPUT_BUCKET", "output")
    with patch.dict("sys.modules", {"boto3": Mock(client=Mock(side_effect=[textract, s3]))}):
        assert lambda_handler(event("floor%2Fone+%2B+two.pdf", "other.pdf"), None) == {"processed": 2}
    assert textract.analyze_expense.call_count == s3.put_object.call_count == 2
    assert textract.analyze_expense.call_args_list[0].kwargs == {
        "Document": {"S3Object": {"Bucket": "input", "Name": "floor/one + two.pdf"}},
    }
    write = s3.put_object.call_args_list[0].kwargs
    assert (write["Bucket"], write["Key"], write["ContentType"]) == (
        "output", "results/by-key/floor/one + two.pdf.json", "application/json",
    )
    result = json.loads(write["Body"])
    assert result["source"] == {"bucket": "input", "key": "floor/one + two.pdf"}
    assert result["invoice_fields"]["currency"] == {"text": "USD", "confidence": 98}
    assert result["line_items"][0]["description"]["text"] == "Supply"
    assert result["processed_at"].endswith("+00:00")
    assert result["validation_status"] == "PASS"


@pytest.mark.parametrize("failure", ["textract", "output"])
def test_service_failure_continues_batch_and_raises(failure, caplog):
    textract, s3 = Mock(), Mock()
    response = expense("1", "0", "1", [("1", "1", "1")])
    error = RuntimeError("sensitive invoice information")
    textract.analyze_expense.return_value = response
    if failure == "textract":
        textract.analyze_expense.side_effect = [error, response]
    else:
        s3.put_object.side_effect = [error, {}]
    with pytest.raises(RuntimeError, match="failed for 1 record"):
        process_event(event("first.pdf", "second.pdf"), "input", "output", textract, s3)
    assert s3.put_object.call_args.kwargs["Key"] == "results/by-key/second.pdf.json"
    assert "record_failed" in caplog.text
    assert "sensitive invoice information" not in caplog.text


def test_predictable_keys_and_long_s3_keys():
    assert output_key("a.pdf") == "results/by-key/a.pdf.json"
    assert output_key("b/a.pdf") != output_key("a.pdf")
    long_key = "x" * 1020 + ".pdf"
    assert output_key(long_key).startswith("results/by-hash/")
    assert output_key(long_key) == output_key(long_key)
