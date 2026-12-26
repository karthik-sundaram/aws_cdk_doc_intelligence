import json
import os
import re
from datetime import UTC, datetime
from time import time
from typing import Any

from bedrock_client import BedrockReviewer
from extraction import parse_async_expense
from jobs import MAX_ATTEMPTS, Jobs, RetryDelivery, error_code, log
from start import notification_channel, runtime, submit
from validation import validate

COMPLETION_LEASE = 210  # Longer than the 180-second completion invocation timeout.
TERMINAL = {"COMPLETED", "FAILED"}
# Retry only recognized transient errors, never arbitrary document failure text.
RETRYABLE_JOB_ERRORS = {
    "INTERNALSERVERERROR", "INTERNALSERVERERROREXCEPTION", "THROTTLINGEXCEPTION",
    "PROVISIONEDTHROUGHPUTEXCEEDEDEXCEPTION", "SERVICEUNAVAILABLE",
}
TRANSIENT_MESSAGES = RETRYABLE_JOB_ERRORS | {
    "INTERNALSERVERERROROCCURRED", "INTERNALSERVICEERROR", "SERVICEUNAVAILABLEEXCEPTION",
}


def normalized_status(value: str) -> str:
    return re.sub(r"[^A-Z]", "", value.upper())


def job_failure(response: dict) -> tuple[str, bool]:
    status = response["JobStatus"]
    if status == "PARTIAL_SUCCESS":
        return "PartialSuccess", False
    warning_codes = {normalized_status(warning.get("ErrorCode", "")) for warning in response.get("Warnings", [])}
    message = normalized_status(response.get("StatusMessage", ""))
    transient = (bool(warning_codes) and warning_codes <= RETRYABLE_JOB_ERRORS) or (
        not warning_codes and message in TRANSIENT_MESSAGES
    )
    return ("TransientTextractFailure", True) if transient else ("TextractJobFailed", False)


def get_expenses(textract: Any, response: dict, job_id: str) -> list[dict]:
    documents = []
    seen = set()
    while True:
        page = response.get("ExpenseDocuments", [])
        if response.get("JobStatus") != "SUCCEEDED" or not isinstance(page, list):
            raise RetryDelivery("Incomplete Textract result page")
        documents.extend(page)
        token = response.get("NextToken")
        if not token:
            return documents
        if token in seen:
            raise RetryDelivery("Repeated Textract pagination token")
        seen.add(token)
        response = textract.get_expense_analysis(JobId=job_id, NextToken=token)


def persist_result(
    s3: Any, item: dict, output_bucket: str, documents: list[dict], reviewer: BedrockReviewer | None = None,
) -> str:
    fields, lines = parse_async_expense(documents)
    arithmetic = validate(fields, lines)
    output_key = f"results/by-document/{item['doc_id']}.json"
    result = {
        "source": {"bucket": item["bucket"], "key": item["key"], "version_id": item["version"]},
        "document_id": item["doc_id"],
        "textract_job_id": item["job_id"],
        "invoice_fields": fields,
        "line_items": lines,
        **arithmetic,
        "processed_at": datetime.now(UTC).isoformat(),
    }
    if reviewer is not None:
        result["ai_review"] = reviewer.review(documents, fields, arithmetic)
    try:
        s3.put_object(
            Bucket=output_bucket, Key=output_key, IfNoneMatch="*",
            Body=json.dumps(result).encode("utf-8"), ContentType="application/json",
        )
    except Exception as error:
        if error_code(error) not in {"PreconditionFailed", "412"}:
            raise
        # A prior delivery wrote this same document's output before recording COMPLETED.
    return output_key


def complete(
    notice: dict, jobs: Jobs, textract: Any, s3: Any, output_bucket: str, channel: dict,
    reviewer: BedrockReviewer | None = None,
) -> None:
    doc_id, job_id = notice.get("JobTag"), notice.get("JobId")
    if notice.get("API") != "StartExpenseAnalysis" or not isinstance(doc_id, str) or not re.fullmatch(
        r"[a-f0-9]{64}", doc_id
    ) or not isinstance(job_id, str) or not job_id:
        raise RetryDelivery("Invalid Textract notification")

    item = jobs.get(doc_id)
    if item is None:
        raise RetryDelivery("Unknown Textract document")
    if item["status"] in TERMINAL:
        return
    lease_seconds = int(os.environ.get("PROCESSING_LEASE_SECONDS", COMPLETION_LEASE))
    if item["status"] == "SUBMITTING":
        # The original S3 delivery or a retry driver may have timed out after
        # Start accepted the job. Reclaim an expired lease with the same token.
        previous_job_id = item.get("job_id")
        submit(jobs, item, textract, channel, lease_seconds=lease_seconds)
        if previous_job_id == job_id:
            return  # This notice drove the resubmission; await the new job's notice.
        item = jobs.get(doc_id)
        if item is None or item["status"] == "SUBMITTING":
            raise RetryDelivery("Textract job ID has not been persisted")
        if item["status"] in TERMINAL:
            return
    if item["job_id"] != job_id:
        return  # Notification from an earlier attempt.
    claimed = jobs.claim(item, lease_seconds, status="PROCESSING")

    try:
        response = textract.get_expense_analysis(JobId=job_id)
        status = response.get("JobStatus")
        if status in {"FAILED", "PARTIAL_SUCCESS"}:
            code, retry = job_failure(response)
        elif status == "SUCCEEDED":
            output_key = persist_result(s3, claimed, output_bucket, get_expenses(textract, response, job_id), reviewer)
        else:
            raise RetryDelivery("Textract result is not ready")
    except Exception as error:
        jobs.change(claimed, status="SUBMITTED", lease_until=0, error=error_code(error))
        raise

    if status == "SUCCEEDED":
        jobs.change(claimed, status="COMPLETED", lease_until=0, error=None,
                    output_bucket=output_bucket, output_key=output_key)
    elif retry and claimed["attempt"] < int(os.environ.get("MAX_TEXTRACT_ATTEMPTS", MAX_ATTEMPTS)):
        next_attempt = jobs.change(
            claimed, status="SUBMITTING", lease_until=0, attempt=claimed["attempt"] + 1,
            retry_count=claimed["retry_count"] + 1, attempt_started_at=int(time()), error=code,
        )
        submit(jobs, next_attempt, textract, channel, lease_seconds=lease_seconds)
    else:
        jobs.change(claimed, status="FAILED", lease_until=0,
                    error="TextractRetriesExhausted" if retry else code)


def lambda_handler(event: dict, context: Any) -> None:
    session, jobs, config = runtime()
    textract = session.client("textract", config=config)
    s3 = session.client("s3", config=config)
    reviewer = (
        BedrockReviewer.from_session(session, context.get_remaining_time_in_millis)
        if os.environ["AI_ENABLED"] == "true" else None
    )
    for record in event["Records"]:
        try:
            complete(json.loads(record["body"]), jobs, textract, s3,
                     os.environ["OUTPUT_BUCKET"], notification_channel(), reviewer)
        except Exception as error:
            log("completion_error", message_id=record.get("messageId"), error=error_code(error))
            raise RetryDelivery("Completion delivery failed") from None
