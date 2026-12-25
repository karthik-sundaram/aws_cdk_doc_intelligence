import hashlib
import json
import logging
from time import time
from typing import Any

LOGGER = logging.getLogger("invoice_pipeline")
LOGGER.setLevel(logging.INFO)

DAY = 86400
SUBMISSION_WINDOW = 6 * DAY  # Leave a margin before Textract forgets idempotency tokens.
MAX_ATTEMPTS = 3


def log(event: str, **metadata: object) -> None:
    LOGGER.info(json.dumps({"event": event, **metadata}))


def error_code(error: Exception) -> str:
    response = getattr(error, "response", {})
    return response.get("Error", {}).get("Code", type(error).__name__)


def digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("ascii")).hexdigest()


class RetryDelivery(RuntimeError):
    """Let the invoking service retry without exposing document content."""


class Jobs:
    """Strong reads and compare-and-swap writes on the document primary key."""

    def __init__(self, table: Any) -> None:
        self.table = table

    def get(self, doc_id: str) -> dict | None:
        return self.table.get_item(Key={"doc_id": doc_id}, ConsistentRead=True).get("Item")

    def register(self, doc_id: str, bucket: str, key: str, version: str) -> dict:
        now = int(time())
        item = {
            "doc_id": doc_id, "bucket": bucket, "key": key, "version": version,
            "status": "SUBMITTING", "attempt": 1, "retry_count": 0, "revision": 0,
            "lease_until": 0, "created_at": now, "updated_at": now, "attempt_started_at": now,
        }
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(doc_id)")
        except Exception as error:
            if error_code(error) != "ConditionalCheckFailedException":
                raise
            existing = self.get(doc_id)
            if existing is None:
                raise RetryDelivery("Job registration disappeared") from None
            return existing
        return item

    def change(self, item: dict, **updates: object) -> dict:
        revised = {
            **item, **updates, "revision": item["revision"] + 1, "updated_at": int(time()),
        }
        try:
            self.table.put_item(
                Item=revised,
                ConditionExpression="revision = :revision",
                ExpressionAttributeValues={":revision": item["revision"]},
            )
        except Exception as error:
            if error_code(error) == "ConditionalCheckFailedException":
                raise RetryDelivery("Concurrent job state change") from None
            raise
        log("job_state", doc_id=item["doc_id"], status=revised["status"],
            attempt=int(revised["attempt"]), error=revised.get("error"))
        return revised

    def claim(self, item: dict, seconds: int, **updates: object) -> dict:
        now = int(time())
        if item["lease_until"] > now:
            raise RetryDelivery("Job is already claimed")
        return self.change(item, lease_until=now + seconds, **updates)
