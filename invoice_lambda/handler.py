import hashlib
import json
import logging
import os
from datetime import UTC, datetime
from urllib.parse import unquote_plus

from extraction import parse_expense
from validation import validate

LOGGER = logging.getLogger(__name__)
LOGGER.setLevel(logging.INFO)


def output_key(key: str) -> str:
    result = f"results/by-key/{key}.json"
    if len(result.encode("utf-8")) <= 1024:
        return result
    return f"results/by-hash/{hashlib.sha256(key.encode('utf-8')).hexdigest()}.json"


def process_event(event: dict, input_bucket: str, output_bucket: str, textract, s3) -> int:
    """Write one result per record; raise after the batch if any record failed."""
    if event.get("Event") == "s3:TestEvent":
        return 0
    processed = 0
    errors = []
    for index, record in enumerate(event["Records"]):
        operation = "decode_event"
        try:
            bucket = record["s3"]["bucket"]["name"]
            key = unquote_plus(record["s3"]["object"]["key"], errors="strict")
            if bucket != input_bucket or not key.endswith(".pdf"):
                raise ValueError("Unexpected source")
            operation = "analyze_expense"
            response = textract.analyze_expense(Document={"S3Object": {"Bucket": bucket, "Name": key}})
            operation = "validate"
            fields, items = parse_expense(response)
            result = {
                "source": {"bucket": bucket, "key": key},
                "invoice_fields": fields,
                "line_items": items,
                **validate(fields, items),
                "processed_at": datetime.now(UTC).isoformat(),
            }
            operation = "put_object"
            s3.put_object(
                Bucket=output_bucket,
                Key=output_key(key),
                Body=json.dumps(result).encode("utf-8"),
                ContentType="application/json",
            )
        except Exception as error:
            errors.append(error)
            LOGGER.error(json.dumps({
                "event": "record_failed", "record_index": index,
                "operation": operation, "error_type": type(error).__name__,
            }))
        else:
            processed += 1
            LOGGER.info(json.dumps({
                "event": "record_processed", "record_index": index,
                "validation_status": result["validation_status"],
            }))
    if errors:
        raise RuntimeError(f"Invoice processing failed for {len(errors)} record(s)") from None
    return processed


def lambda_handler(event: dict, context: object) -> dict[str, int]:
    import boto3

    return {"processed": process_event(
        event, os.environ["INPUT_BUCKET"], os.environ["OUTPUT_BUCKET"],
        boto3.client("textract"), boto3.client("s3"),
    )}
