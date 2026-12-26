"""Log only allowlisted metadata from Bedrock responses, never payloads."""
from jobs import log

STOP_REASONS = {
    "end_turn", "tool_use", "max_tokens", "stop_sequence", "guardrail_intervened",
    "content_filtered", "malformed_model_output", "malformed_tool_use", "model_context_window_exceeded",
}
BLOCK_TYPES = {
    "text", "image", "document", "video", "audio", "toolUse", "toolResult", "guardContent", "cachePoint",
    "reasoningContent", "citationsContent", "searchResult", "toolAddition", "toolRemoval",
}
TOKEN_FIELDS = ("inputTokens", "outputTokens", "totalTokens", "cacheReadInputTokens", "cacheWriteInputTokens")
PII_TYPES = {
    "ADDRESS", "AGE", "AWS_ACCESS_KEY", "AWS_SECRET_KEY", "CA_HEALTH_NUMBER", "CA_SOCIAL_INSURANCE_NUMBER",
    "CREDIT_DEBIT_CARD_CVV", "CREDIT_DEBIT_CARD_EXPIRY", "CREDIT_DEBIT_CARD_NUMBER", "DRIVER_ID", "EMAIL",
    "INTERNATIONAL_BANK_ACCOUNT_NUMBER", "IP_ADDRESS", "LICENSE_PLATE", "MAC_ADDRESS", "NAME", "PASSWORD",
    "PHONE", "PIN", "SWIFT_CODE", "UK_NATIONAL_HEALTH_SERVICE_NUMBER", "UK_NATIONAL_INSURANCE_NUMBER",
    "UK_UNIQUE_TAXPAYER_REFERENCE_NUMBER", "URL", "USERNAME", "US_BANK_ACCOUNT_NUMBER", "US_BANK_ROUTING_NUMBER",
    "US_INDIVIDUAL_TAX_IDENTIFICATION_NUMBER", "US_PASSPORT_NUMBER", "US_SOCIAL_SECURITY_NUMBER",
    "VEHICLE_IDENTIFICATION_NUMBER",
}
POLICIES = {
    "contentPolicy": {"filters": {"INSULTS", "HATE", "SEXUAL", "VIOLENCE", "MISCONDUCT", "PROMPT_ATTACK"}},
    "sensitiveInformationPolicy": {"piiEntities": PII_TYPES, "regexes": set()},
    "topicPolicy": {"topics": {"DENY"}},
    "wordPolicy": {"customWords": set(), "managedWordLists": {"PROFANITY"}},
    "contextualGroundingPolicy": {"filters": {"GROUNDING", "RELEVANCE"}},
    "automatedReasoningPolicy": {},
}


def safe_enum(value: object, allowed: set[str]) -> str:
    return value if isinstance(value, str) and value in allowed else "UNKNOWN"


def objects(value: object):
    if isinstance(value, list):
        for entry in value:
            if isinstance(entry, dict):
                yield entry


def log_guardrail(response: dict, source: str) -> None:
    policies = set()
    findings = set()
    for assessment in objects(response.get("assessments")):
        for policy, groups in POLICIES.items():
            details = assessment.get(policy)
            if not isinstance(details, dict):
                continue
            policies.add(policy)
            for group, entity_types in groups.items():
                for item in objects(details.get(group)):
                    entity = safe_enum(item.get("type"), entity_types) if entity_types else "NOT_APPLICABLE"
                    action = safe_enum(item.get("action"), {"ANONYMIZED", "BLOCKED", "NONE"})
                    findings.add((policy, group, entity, action))
    log(
        "ai_guardrail_diagnostic",
        source=safe_enum(source, {"INPUT", "OUTPUT"}),
        action=safe_enum(response.get("action"), {"NONE", "GUARDRAIL_INTERVENED"}),
        policies=sorted(policies),
        findings=[{"policy": policy, "category": group, "entity_type": entity, "action": action}
                  for policy, group, entity, action in sorted(findings)],
    )


def log_converse(stop_reason: object, blocks: object, usage: object) -> None:
    block_types = []
    for block in objects(blocks):
        known = sorted(BLOCK_TYPES.intersection(block))
        block_types.extend(known or ["UNKNOWN"])
    token_usage = {}
    if isinstance(usage, dict):
        token_usage = {key: usage[key] for key in TOKEN_FIELDS
                       if type(usage.get(key)) is int and usage[key] >= 0}
    log("ai_converse_diagnostic", stop_reason=safe_enum(stop_reason, STOP_REASONS),
        content_block_types=block_types, token_usage=token_usage)
