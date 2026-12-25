from copy import deepcopy
from threading import Event, Lock, Thread
from unittest.mock import Mock

import pytest

import complete as completion_module
import jobs as job_module
import start as start_module
from complete import complete
from jobs import Jobs, RetryDelivery, digest
from start import process_uploads
from tests.unit.test_invoice_processing import expense

CHANNEL = {"SNSTopicArn": "topic", "RoleArn": "role"}
DOC_ID = digest("input", "test +.pdf", "v1")


class AwsError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class Interrupted(BaseException):
    pass


class ConditionalTable:
    def __init__(self):
        self.items = {}
        self.lock = Lock()

    def get_item(self, Key, ConsistentRead):
        assert ConsistentRead
        with self.lock:
            return {"Item": deepcopy(self.items.get(Key["doc_id"]))}

    def put_item(self, Item, ConditionExpression, ExpressionAttributeValues=None):
        with self.lock:
            current = self.items.get(Item["doc_id"])
            if ConditionExpression == "attribute_not_exists(doc_id)":
                matches = current is None
            else:
                assert ConditionExpression == "revision = :revision"
                matches = current is not None and current["revision"] == ExpressionAttributeValues[":revision"]
            if not matches:
                raise AwsError("ConditionalCheckFailedException")
            self.items[Item["doc_id"]] = deepcopy(Item)


@pytest.fixture
def pipeline(monkeypatch):
    now = Mock(return_value=1000)
    for module in (job_module, start_module, completion_module):
        monkeypatch.setattr(module, "time", now)
    textract = Mock()
    textract.start_expense_analysis.return_value = {"JobId": "job-1"}
    return Jobs(ConditionalTable()), textract, Mock(), now


def upload(pipeline, version="v1"):
    jobs, textract, _, _ = pipeline
    process_uploads({"Records": [{"s3": {"bucket": {"name": "input"},
                                       "object": {"key": "test+%2B.pdf", "versionId": version}}}]},
                    "input", jobs, textract, CHANNEL)


def finish(pipeline, job_id="job-1"):
    jobs, textract, s3, _ = pipeline
    complete({"JobTag": DOC_ID, "JobId": job_id, "API": "StartExpenseAnalysis"},
             jobs, textract, s3, "output", CHANNEL)


def test_submits_once_per_version(pipeline):
    jobs, textract, _, _ = pipeline
    upload(pipeline)
    upload(pipeline)
    upload(pipeline, "v2")
    calls = [call.kwargs for call in textract.start_expense_analysis.call_args_list]
    assert len(calls) == 2
    assert calls[0] == {
        "DocumentLocation": {"S3Object": {"Bucket": "input", "Name": "test +.pdf", "Version": "v1"}},
        "JobTag": DOC_ID, "ClientRequestToken": digest(DOC_ID, "1"), "NotificationChannel": CHANNEL,
    }
    assert calls[1]["JobTag"] != DOC_ID
    assert jobs.get(DOC_ID)["status"] == "SUBMITTED"


def test_unversioned_event_never_submits_latest_object(pipeline):
    with pytest.raises(RetryDelivery):
        upload(pipeline, "null")
    pipeline[1].start_expense_analysis.assert_not_called()


def test_concurrent_claim_and_duplicate_registration(pipeline):
    jobs, textract, _, _ = pipeline
    entered, release = Event(), Event()
    errors = []

    def start_job(**kwargs):
        entered.set()
        assert release.wait(5)
        return {"JobId": "job-1"}

    def worker():
        try:
            upload(pipeline)
        except Exception as error:
            errors.append(error)

    textract.start_expense_analysis.side_effect = start_job
    thread = Thread(target=worker)
    thread.start()
    try:
        assert entered.wait(5)
        duplicate = jobs.register(DOC_ID, "input", "test +.pdf", "v1")
        assert duplicate["lease_until"] > 1000
        with pytest.raises(RetryDelivery):
            upload(pipeline)
        with pytest.raises(RetryDelivery):
            jobs.change({**duplicate, "revision": 0}, status="SUBMITTED")
    finally:
        release.set()
        thread.join()
    assert errors == []
    textract.start_expense_analysis.assert_called_once()


def test_reclaims_submission_after_job_id_persistence_crash(pipeline, monkeypatch):
    jobs, textract, _, now = pipeline
    original = jobs.change

    def crash(item, **updates):
        if updates.get("status") == "SUBMITTED":
            raise Interrupted
        return original(item, **updates)

    with monkeypatch.context() as scoped:
        scoped.setattr(jobs, "change", crash)
        with pytest.raises(Interrupted):
            upload(pipeline)
    with pytest.raises(RetryDelivery, match="already claimed"):
        finish(pipeline)
    now.return_value = 1070
    upload(pipeline)
    first, second = textract.start_expense_analysis.call_args_list
    assert first == second
    assert jobs.get(DOC_ID)["job_id"] == "job-1"


def successful_result():
    response = expense("2.00", "0.00", "2.00", [("2", "1.00", "2.00")])
    response["ExpenseDocuments"][0]["ExpenseIndex"] = 1
    return {**response, "JobStatus": "SUCCEEDED"}


def test_pagination_and_duplicate_notifications(pipeline):
    import json

    jobs, textract, s3, _ = pipeline
    upload(pipeline)
    second = successful_result()
    lines = second["ExpenseDocuments"][0].pop("LineItemGroups")
    textract.get_expense_analysis.side_effect = [
        {**second, "NextToken": "next"},
        {"JobStatus": "SUCCEEDED", "ExpenseDocuments": [{"ExpenseIndex": 1, "LineItemGroups": lines}]},
    ]
    finish(pipeline)
    finish(pipeline)
    assert textract.get_expense_analysis.call_args_list[1].kwargs == {"JobId": "job-1", "NextToken": "next"}
    s3.put_object.assert_called_once()
    kwargs = s3.put_object.call_args.kwargs
    entry = jobs.get(DOC_ID)
    assert kwargs["IfNoneMatch"] == "*"
    assert kwargs["Key"] == entry["output_key"] == f"results/by-document/{DOC_ID}.json"
    result = json.loads(kwargs["Body"])
    assert result["validation_status"] == "PASS"
    assert result["source"]["version_id"] == "v1"
    assert entry["status"] == "COMPLETED"


@pytest.mark.parametrize(("status", "message", "expected"), [
    ("FAILED", "Bad document", "TextractJobFailed"),
    ("PARTIAL_SUCCESS", "Internal Server Error", "PartialSuccess"),
])
def test_permanent_and_partial_are_not_business_failures(pipeline, status, message, expected):
    jobs, textract, s3, _ = pipeline
    upload(pipeline)
    textract.get_expense_analysis.return_value = {"JobStatus": status, "StatusMessage": message}
    finish(pipeline)
    assert jobs.get(DOC_ID)["error"] == expected
    assert jobs.get(DOC_ID)["status"] == "FAILED"
    s3.put_object.assert_not_called()
    textract.start_expense_analysis.assert_called_once()


def test_transient_retry_limit_and_stale_notification(pipeline):
    jobs, textract, s3, _ = pipeline
    textract.start_expense_analysis.side_effect = [{"JobId": f"job-{i}"} for i in range(1, 4)]
    textract.get_expense_analysis.return_value = {"JobStatus": "FAILED", "StatusMessage": "Internal Server Error"}
    upload(pipeline)
    finish(pipeline)
    finish(pipeline)  # job-1 is stale; don't consume another attempt.
    finish(pipeline, "job-2")
    finish(pipeline, "job-3")
    finish(pipeline, "job-3")
    assert [call.kwargs["ClientRequestToken"] for call in textract.start_expense_analysis.call_args_list] == [
        digest(DOC_ID, str(i)) for i in range(1, 4)
    ]
    entry = jobs.get(DOC_ID)
    assert (entry["status"], entry["retry_count"], entry["error"]) == ("FAILED", 2, "TextractRetriesExhausted")
    assert textract.get_expense_analysis.call_count == 3
    s3.put_object.assert_not_called()


def test_interrupted_resubmission_recovers_from_previous_notification(pipeline):
    jobs, textract, _, now = pipeline
    upload(pipeline)
    textract.get_expense_analysis.return_value = {"JobStatus": "FAILED", "StatusMessage": "Internal Server Error"}
    textract.start_expense_analysis.side_effect = [Interrupted, {"JobId": "job-2"}]
    with pytest.raises(Interrupted):
        finish(pipeline)
    assert jobs.get(DOC_ID)["status"] == "SUBMITTING"
    now.return_value = 1200
    finish(pipeline)
    assert jobs.get(DOC_ID)["job_id"] == "job-2"
    assert textract.start_expense_analysis.call_args_list[1] == textract.start_expense_analysis.call_args_list[2]


def test_output_failure_does_not_commit_job(pipeline):
    jobs, textract, s3, _ = pipeline
    upload(pipeline)
    textract.get_expense_analysis.return_value = successful_result()
    s3.put_object.side_effect = [AwsError("ServiceUnavailable"), {}]
    with pytest.raises(AwsError):
        finish(pipeline)
    assert jobs.get(DOC_ID)["status"] == "SUBMITTED"
    finish(pipeline)
    assert jobs.get(DOC_ID)["status"] == "COMPLETED"


def test_recovers_after_output_written_before_completion_checkpoint(pipeline, monkeypatch):
    jobs, textract, s3, now = pipeline
    upload(pipeline)
    textract.get_expense_analysis.return_value = successful_result()
    s3.put_object.side_effect = [{}, AwsError("PreconditionFailed")]
    original = jobs.change

    def crash(item, **updates):
        if updates.get("status") == "COMPLETED":
            raise Interrupted
        return original(item, **updates)

    with monkeypatch.context() as scoped:
        scoped.setattr(jobs, "change", crash)
        with pytest.raises(Interrupted):
            finish(pipeline)
    with pytest.raises(RetryDelivery, match="already claimed"):
        finish(pipeline)
    now.return_value = 1200
    finish(pipeline)
    assert jobs.get(DOC_ID)["status"] == "COMPLETED"
    assert s3.put_object.call_count == 2


def test_notification_can_recover_if_original_delivery_is_lost(pipeline, monkeypatch):
    jobs, textract, _, now = pipeline
    original = jobs.change

    def crash(item, **updates):
        if updates.get("status") == "SUBMITTED":
            raise Interrupted
        return original(item, **updates)

    with monkeypatch.context() as scoped:
        scoped.setattr(jobs, "change", crash)
        with pytest.raises(Interrupted):
            upload(pipeline)
    now.return_value = 1080
    textract.get_expense_analysis.return_value = successful_result()
    finish(pipeline)
    assert jobs.get(DOC_ID)["status"] == "COMPLETED"
    assert textract.start_expense_analysis.call_args_list[0] == textract.start_expense_analysis.call_args_list[1]


def test_expired_submission_is_not_restarted_with_forgotten_token(pipeline):
    jobs, textract, _, now = pipeline
    jobs.register(DOC_ID, "input", "test +.pdf", "v1")
    now.return_value += job_module.SUBMISSION_WINDOW
    upload(pipeline)
    textract.start_expense_analysis.assert_not_called()
    assert jobs.get(DOC_ID)["error"] == "SubmissionWindowExpired"


@pytest.mark.parametrize("documents", [[], [{"ExpenseIndex": 1}, {"ExpenseIndex": 2}]])
def test_empty_or_multiple_expenses_require_business_review(pipeline, documents):
    import json

    jobs, textract, s3, _ = pipeline
    upload(pipeline)
    textract.get_expense_analysis.return_value = {"JobStatus": "SUCCEEDED", "ExpenseDocuments": documents}
    finish(pipeline)
    assert jobs.get(DOC_ID)["status"] == "COMPLETED"
    assert json.loads(s3.put_object.call_args.kwargs["Body"])["validation_status"] == "REVIEW"
