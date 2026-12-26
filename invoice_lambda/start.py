import os
from time import time
from typing import Any
from urllib.parse import unquote_plus

from jobs import SUBMISSION_WINDOW, Jobs, RetryDelivery, digest, error_code, log

INITIATOR_LEASE = 60  # Longer than the initiator invocation timeout.
PERMANENT_START_ERRORS = {
    "BadDocumentException", "DocumentTooLargeException", "UnsupportedDocumentException",
}


def submit(
    jobs: Jobs, item: dict, textract: Any, channel: dict[str, str], *, lease_seconds: int,
) -> None:
    """Resume one attempt with exactly the same Textract request parameters."""
    if item["status"] != "SUBMITTING":
        return
    # Persist channel parameters before calling Start, so a later deployment cannot
    # change the arguments of an uncertain attempt that must reuse its token.
    channel = item.get("channel") or channel
    claimed = jobs.claim(item, lease_seconds, channel=channel)
    if int(time()) - claimed["attempt_started_at"] >= int(os.environ.get("SUBMISSION_WINDOW_SECONDS", SUBMISSION_WINDOW)):
        jobs.change(claimed, status="FAILED", lease_until=0, error="SubmissionWindowExpired")
        return
    doc_id = claimed["doc_id"]
    try:
        response = textract.start_expense_analysis(
            DocumentLocation={"S3Object": {
                "Bucket": claimed["bucket"], "Name": claimed["key"], "Version": claimed["version"],
            }},
            NotificationChannel=channel,
            JobTag=doc_id,
            ClientRequestToken=digest(doc_id, str(claimed["attempt"])),
        )
    except Exception as error:
        code = error_code(error)
        if code in PERMANENT_START_ERRORS:
            jobs.change(claimed, status="FAILED", lease_until=0, error=code)
            return
        jobs.change(claimed, lease_until=0, error=code)
        raise RetryDelivery("Textract start failed") from None

    # If persistence fails, delivery will reclaim the lease and repeat Start with
    # the original token rather than create a new job.
    jobs.change(claimed, status="SUBMITTED", job_id=response["JobId"], lease_until=0, error=None)


def process_uploads(event: dict, input_bucket: str, jobs: Jobs, textract: Any, channel: dict) -> None:
    if event.get("Event") == "s3:TestEvent":
        return
    failures = 0
    for index, record in enumerate(event["Records"]):
        try:
            source = record["s3"]
            bucket = source["bucket"]["name"]
            key = unquote_plus(source["object"]["key"], errors="strict")
            version = source["object"].get("versionId")
            if bucket != input_bucket or not key.endswith(".pdf"):
                raise ValueError("Unexpected S3 event")
            if not version or version == "null":
                raise ValueError("Upload must have a version ID")
            doc_id = digest(bucket, key, version)
            item = jobs.get(doc_id) or jobs.register(doc_id, bucket, key, version)
            # Resubmissions are owned by the completion delivery, not duplicate uploads.
            if item["attempt"] == 1:
                submit(jobs, item, textract, channel, lease_seconds=int(os.environ.get("PROCESSING_LEASE_SECONDS", INITIATOR_LEASE)))
        except Exception as error:
            failures += 1
            log("upload_error", record_index=index, error=error_code(error))
    if failures:
        raise RetryDelivery(f"Failed to process {failures} upload event(s)")


def runtime() -> tuple[Any, Jobs, Any]:
    import boto3
    from botocore.config import Config

    config = Config(
        retries={"mode": "standard", "total_max_attempts": int(os.environ["SDK_MAX_ATTEMPTS"])},
        connect_timeout=int(os.environ["SDK_CONNECT_TIMEOUT_SECONDS"]),
        read_timeout=int(os.environ["SDK_READ_TIMEOUT_SECONDS"]),
    )
    session = boto3.session.Session()
    table = session.resource("dynamodb", config=config).Table(os.environ["JOB_TABLE"])
    return session, Jobs(table), config


def notification_channel() -> dict[str, str]:
    return {"SNSTopicArn": os.environ["TOPIC_ARN"], "RoleArn": os.environ["NOTIFICATION_ROLE_ARN"]}


def lambda_handler(event: dict, context: object) -> None:
    session, jobs, config = runtime()
    process_uploads(event, os.environ["INPUT_BUCKET"], jobs,
                    session.client("textract", config=config), notification_channel())
