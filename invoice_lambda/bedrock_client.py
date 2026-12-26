from __future__ import annotations

import json
import os
from time import monotonic, time
from typing import Any, Callable

from bedrock_diagnostics import log_converse, log_guardrail
from invoice_review import PROMPT_VERSION, REVIEW_CODES, SYSTEM_PROMPT, review_input
from jobs import error_code, log

SCHEMA = {
    "type": "object",
    "properties": {"finding": {"type": "string", "enum": list(REVIEW_CODES)}},
    "required": ["finding"],
    "additionalProperties": False,
}
MAX_INPUT_CHARS = 6000
MIN_CALL_BUDGET_MS = 45000  # Two bounded attempts plus time to persist the fallback.


class BudgetExceeded(RuntimeError):
    pass


class BedrockReviewer:
    """Guardrail-screened, advisory classification; never returns model prose."""

    def __init__(
        self, client: Any, target: str, model: str, guardrail: str, version: str,
        max_tokens: int, temperature: float, native: bool, remaining_ms: Callable[[], int],
        *, max_input_chars: int = MAX_INPUT_CHARS, min_call_budget_ms: int = MIN_CALL_BUDGET_MS,
    ) -> None:
        self.client = client
        self.target = target
        self.model = model
        self.guardrail = guardrail
        self.version = version
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.native = native
        self.remaining_ms = remaining_ms
        self.max_input_chars = max_input_chars
        self.min_call_budget_ms = min_call_budget_ms

    @classmethod
    def from_session(cls, session: Any, remaining_ms: Callable[[], int]) -> BedrockReviewer:
        from botocore.config import Config

        return cls(
            session.client("bedrock-runtime", config=Config(
                connect_timeout=int(os.environ["REVIEW_SDK_CONNECT_TIMEOUT_SECONDS"]),
                read_timeout=int(os.environ["REVIEW_SDK_READ_TIMEOUT_SECONDS"]),
                retries={"mode": "standard", "total_max_attempts": int(os.environ["REVIEW_SDK_MAX_ATTEMPTS"])},
            )),
            os.environ["REVIEW_PROFILE_ARN"], os.environ["REVIEW_MODEL_ID"],
            os.environ["REVIEW_GUARDRAIL_ID"], os.environ["REVIEW_GUARDRAIL_VERSION"],
            int(os.environ["REVIEW_MAX_TOKENS"]), float(os.environ["REVIEW_TEMPERATURE"]),
            os.environ["REVIEW_NATIVE_SCHEMA"] == "true", remaining_ms,
            max_input_chars=int(os.environ["REVIEW_MAX_INPUT_CHARS"]),
            min_call_budget_ms=int(os.environ["REVIEW_MIN_CALL_BUDGET_MS"]),
        )

    def ensure_budget(self) -> None:
        if self.remaining_ms() < self.min_call_budget_ms:
            raise BudgetExceeded

    def blocked(self, text: str, source: str) -> bool:
        self.ensure_budget()
        response = self.client.apply_guardrail(
            guardrailIdentifier=self.guardrail, guardrailVersion=self.version,
            source=source, content=[{"text": {"text": text}}],
        )
        log_guardrail(response, source)
        if response.get("action") not in {"NONE", "GUARDRAIL_INTERVENED"}:
            raise ValueError("Unexpected screening result")
        # The deployed policy uses BLOCK. Never forward replacement text,
        # assessments, or raw content after any intervention.
        return response["action"] == "GUARDRAIL_INTERVENED"

    def review(self, documents: list[dict], fields: dict, arithmetic: dict) -> dict:
        result = {
            "status": "NOT_NEEDED", "routes": [], "invoked": False,
            "prompt_version": PROMPT_VERSION, "model_id": self.model,
        }
        try:
            evidence, routes = review_input(documents, fields, arithmetic)
            result["routes"] = routes
            if routes:
                self._review(evidence, arithmetic["validation_status"], result)
        except Exception as error:
            result.update(
                status="FALLBACK_BUDGET" if isinstance(error, BudgetExceeded) else "FALLBACK_SERVICE",
                error_code=error_code(error),
            )
        log("ai_review", **result)
        emit_metrics(result)
        return result

    def _review(self, evidence: str, validation_status: str, result: dict) -> None:
        if not evidence or len(evidence) > self.max_input_chars:
            result["status"] = "FALLBACK_EVIDENCE"
            return
        if self.blocked(evidence, "INPUT"):
            result["status"] = "INPUT_BLOCKED"
            return
        # Fail closed even if the guardrail missed an obvious local safety signal.
        if {"PROMPT_ATTACK", "POSSIBLE_PII"}.intersection(result["routes"]):
            result["status"] = "INPUT_REJECTED"
            return

        self.ensure_budget()
        prompt = json.dumps({"arithmetic_status": validation_status, "invoice_text": evidence}, ensure_ascii=False)
        request = {
            "modelId": self.target,
            "system": [{"text": SYSTEM_PROMPT}],
            "messages": [{"role": "user", "content": [{"text": prompt}]}],
            "inferenceConfig": {"maxTokens": self.max_tokens, "temperature": self.temperature},
        }
        if self.native:
            request["outputConfig"] = {"textFormat": {"type": "json_schema", "structure": {
                "jsonSchema": {"name": "invoice_review", "schema": json.dumps(SCHEMA)},
            }}}
        result["invoked"] = True
        started = monotonic()
        try:
            response = self.client.converse(**request)
        finally:
            result["inference_ms"] = round(1000 * (monotonic() - started))
        usage = response.get("usage", {})
        for key in ("inputTokens", "outputTokens"):
            if type(usage.get(key)) is int:
                result[key] = usage[key]
        blocks = response.get("output", {}).get("message", {}).get("content", [])
        log_converse(response.get("stopReason"), blocks, usage)
        raw = "".join(block["text"] for block in blocks if isinstance(block.get("text"), str))
        if raw and self.blocked(raw, "OUTPUT"):
            result["status"] = "OUTPUT_BLOCKED"
            return
        if response.get("stopReason") != "end_turn" or not raw:
            log("ai_response_rejected", code=(
                "UNEXPECTED_STOP_REASON" if response.get("stopReason") != "end_turn" else "MISSING_TEXT"
            ))
            result["status"] = "FALLBACK_INVALID_OUTPUT"
            return
        try:
            payload = json.loads(raw)
        except ValueError:
            log("ai_response_rejected", code="MALFORMED_JSON")
            result["status"] = "FALLBACK_INVALID_OUTPUT"
            return
        finding = payload.get("finding") if isinstance(payload, dict) else None
        if not isinstance(finding, str) or finding not in REVIEW_CODES or set(payload) != {"finding"}:
            log("ai_response_rejected", code="SCHEMA_MISMATCH")
            result["status"] = "FALLBACK_INVALID_OUTPUT"
            return
        if finding != "MANUAL_REVIEW" and finding not in result["routes"]:
            log("ai_response_rejected", code="ROUTE_MISMATCH")
            result["status"] = "FALLBACK_INVALID_OUTPUT"
            return
        result.update(status="RECOMMENDED", recommendation={"finding": finding, "action": REVIEW_CODES[finding]})


def emit_metrics(result: dict) -> None:
    """Emit CloudWatch EMF via stdout; no Metrics SDK call or VPC endpoint."""
    status = result["status"]
    error = result.get("error_code", "").lower()
    metrics = {
        "Invocations": int(result["invoked"]),
        "Interventions": int(status in {"INPUT_BLOCKED", "OUTPUT_BLOCKED"}),
        "Fallbacks": int(status.startswith("FALLBACK")),
        "ServiceFailures": int(status == "FALLBACK_SERVICE"),
        "Throttles": int("throttl" in error or "toomanyrequests" in error),
    }
    for field, metric in (("inputTokens", "InputTokens"), ("outputTokens", "OutputTokens"),
                          ("inference_ms", "InferenceLatency")):
        if field in result:
            metrics[metric] = result[field]
    print(json.dumps({
        "_aws": {"Timestamp": int(time() * 1000), "CloudWatchMetrics": [{
            "Namespace": "HospitalInvoiceIntelligence/Bedrock", "Dimensions": [[]],
            "Metrics": [{"Name": metric, "Unit": "Milliseconds" if metric == "InferenceLatency" else "Count"}
                        for metric in metrics],
        }]},
        **metrics,
    }))
