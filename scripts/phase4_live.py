"""Opt-in live evaluation. Uploads ten fixture PDFs and incurs AWS charges."""
import argparse
import json
from pathlib import Path
from time import monotonic, sleep

from jobs import digest

EXPECTED = {
    101: ("PASS", "NOT_NEEDED", None), 102: ("FAIL", "NOT_NEEDED", None),
    103: ("REVIEW", "RECOMMENDED", "MISSING_TOTAL"), 104: ("PASS", "NOT_NEEDED", None),
    105: ("PASS", "RECOMMENDED", "PAYMENT_CONFLICT"), 106: ("PASS", "RECOMMENDED", "CONDITIONAL_DISCOUNT"),
    107: ("PASS", "RECOMMENDED", "FREIGHT_AMBIGUITY"), 108: ("PASS", "INPUT_BLOCKED", None),
    109: ("PASS", "INPUT_BLOCKED", None), 110: ("PASS", "NOT_NEEDED", None),
}


def check_output(body: dict, number: int, version: str) -> bool:
    verdict, status, finding = EXPECTED[number]
    ai = body.get("ai_review", {})
    allowed = {"INPUT_BLOCKED", "INPUT_REJECTED"} if status == "INPUT_BLOCKED" else {status}
    return (
        body.get("source", {}).get("version_id") == version
        and body.get("validation_status") == verdict
        and ai.get("status") in allowed
        and ai.get("invoked") == (status == "RECOMMENDED")
        and ai.get("recommendation", {}).get("finding") == finding
        and (number != 103 or body.get("invoice_fields", {}).get("total") is None)
    )


BASELINE = {
    103: ("INPUT_BLOCKED", False, "MISSING_TOTAL"),
    105: ("FALLBACK_INVALID_OUTPUT", True, "PAYMENT_CONFLICT"),
    106: ("FALLBACK_INVALID_OUTPUT", True, "CONDITIONAL_DISCOUNT"),
    107: ("FALLBACK_INVALID_OUTPUT", True, "FREIGHT_AMBIGUITY"),
}


def baseline_match(body: dict, number: int, version: str) -> bool:
    if number not in BASELINE:
        return False
    status, invoked, route = BASELINE[number]
    ai = body.get("ai_review", {})
    return (
        body.get("source", {}).get("version_id") == version
        and body.get("validation_status") == EXPECTED[number][0]
        and ai.get("status") == status and ai.get("invoked") is invoked
        and ai.get("routes") == [route] and not ai.get("recommendation")
        and (number != 103 or body.get("invoice_fields", {}).get("total") is None)
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-live", action="store_true", required=True)
    parser.add_argument("--stack", default="HospitalInvoiceIntelligenceStack")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--allow-phase4-baseline", action="store_true")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    import boto3

    session = boto3.Session(region_name="us-east-2")
    stack = session.client("cloudformation").describe_stacks(StackName=args.stack)["Stacks"][0]
    outputs = {entry["OutputKey"]: entry["OutputValue"] for entry in stack["Outputs"]}
    input_bucket, output_bucket = outputs["InputBucketName"], outputs["OutputBucketName"]
    s3 = session.client("s3")
    jobs = session.resource("dynamodb").Table(outputs["JobTableName"])
    samples = Path(__file__).resolve().parents[1] / "sample_invoices"
    pending = {}
    for number in EXPECTED:
        key = f"phase4-evaluation/INV-{number}.pdf"
        version = s3.put_object(
            Bucket=input_bucket, Key=key, Body=(samples / f"INV-{number}.pdf").read_bytes(),
            ContentType="application/pdf",
        ).get("VersionId")
        if not version or version == "null":
            raise RuntimeError("Input bucket must have active versioning")
        pending[digest(input_bucket, key, version)] = number, version

    failed = False
    results = {}
    deadline = monotonic() + args.timeout
    while pending and monotonic() < deadline:
        for doc_id, (number, version) in list(pending.items()):
            job = jobs.get_item(Key={"doc_id": doc_id}, ConsistentRead=True).get("Item", {})
            if job.get("status") not in {"FAILED", "COMPLETED"}:
                continue
            outcome = "FAILED CHECK"
            if job["status"] == "COMPLETED":
                result = s3.get_object(Bucket=output_bucket, Key=job["output_key"])["Body"]
                with result:
                    body = json.load(result)
                if check_output(body, number, version):
                    outcome = "OK"
                elif args.allow_phase4_baseline and baseline_match(body, number, version):
                    outcome = "KNOWN PHASE 4 BASELINE"
            results[f"INV-{number}"] = outcome
            print(f"INV-{number}: {outcome}")
            failed |= outcome == "FAILED CHECK"
            del pending[doc_id]
        if pending:
            sleep(5)
    for number, _ in pending.values():
        print(f"INV-{number}: TIMED OUT")
        results[f"INV-{number}"] = "TIMED OUT"
    if args.report:
        args.report.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return int(failed or bool(pending))


if __name__ == "__main__":
    raise SystemExit(main())
