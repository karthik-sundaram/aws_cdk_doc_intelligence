"""Load and validate infrastructure configuration before constructing the stack."""
import ipaddress
import re
from pathlib import Path

import yaml

ENVIRONMENTS = ("dev", "uat", "prod")
CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


class ConfigurationError(ValueError):
    pass


class ConfigLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key) for key, _ in node.value]
        if any(not isinstance(key, str) for key in keys) or len(keys) != len(set(keys)):
            raise ConfigurationError("YAML mapping keys must be unique strings")
        return super().construct_mapping(node, deep=deep)


def integer(low, high):
    return lambda value: type(value) is int and low <= value <= high


def matches(pattern):
    return lambda value: isinstance(value, str) and re.fullmatch(pattern, value) is not None


def one_of(*choices):
    return lambda value: isinstance(value, str) and value in choices


def flag(value):
    return type(value) is bool


SDK = {
    "connect_timeout_seconds": integer(1, 60),
    "read_timeout_seconds": integer(1, 90),
    "max_attempts": integer(1, 5),
}
WORKER = {
    "memory_mb": integer(128, 10240), "timeout_seconds": integer(1, 900),
    "reserved_concurrency": lambda value: value is None or integer(1, 1000)(value),
}
ALARM = {
    "threshold": integer(1, 1_000_000),
    "period_minutes": integer(1, 60),
    "evaluation_periods": integer(1, 20),
}
PII_TYPES = {
    "ADDRESS", "AGE", "AWS_ACCESS_KEY", "AWS_SECRET_KEY", "CA_HEALTH_NUMBER",
    "CA_SOCIAL_INSURANCE_NUMBER", "CREDIT_DEBIT_CARD_CVV", "CREDIT_DEBIT_CARD_EXPIRY",
    "CREDIT_DEBIT_CARD_NUMBER", "DRIVER_ID", "EMAIL", "INTERNATIONAL_BANK_ACCOUNT_NUMBER",
    "IP_ADDRESS", "LICENSE_PLATE", "MAC_ADDRESS", "NAME", "PASSWORD", "PHONE", "PIN",
    "SWIFT_CODE", "UK_NATIONAL_HEALTH_SERVICE_NUMBER", "UK_NATIONAL_INSURANCE_NUMBER",
    "UK_UNIQUE_TAXPAYER_REFERENCE_NUMBER", "URL", "USERNAME", "US_BANK_ACCOUNT_NUMBER",
    "US_BANK_ROUTING_NUMBER", "US_INDIVIDUAL_TAX_IDENTIFICATION_NUMBER", "US_PASSPORT_NUMBER",
    "US_SOCIAL_SECURITY_NUMBER", "VEHICLE_IDENTIFICATION_NUMBER",
}
SCHEMA = {
    "monitoring": {
        "enabled": flag,
        "alert_email": lambda value: value is None or matches(r"[^\s@]+@[^\s@]+\.[^\s@]+")(value),
        "alarms": {
            **dict.fromkeys(("lambda_errors", "lambda_throttles", "failure_queue", "queue_age",
                             "bedrock_latency"), ALARM),
            "ai_fallback_rate": {
                **ALARM, "threshold": integer(1, 100), "min_invocations": integer(1, 100_000),
            },
        },
    },
    "aws": {"account": matches(r"\d{12}"), "region": matches(r"[a-z]{2}(?:-[a-z]+)+-\d+")},
    "vpc": {"cidr": matches(r"[0-9./]+"), "availability_zones": integer(2, 3),
            "subnet_prefix": integer(16, 28), "endpoints": dict.fromkeys(
                ("s3", "dynamodb", "textract", "bedrock_runtime", "private_dns"), flag)},
    "lambda": {"initiator": WORKER, "completion": WORKER},
    "sqs": {"visibility_seconds": integer(1, 43200), "retention_days": integer(1, 14),
            "failure_retention_days": integer(1, 14), "max_receive_count": integer(1, 1000),
            "batch_size": integer(1, 10), "max_concurrency": integer(2, 1000),
            "initiator_retries": integer(0, 2), "initiator_max_event_age_seconds": integer(60, 21600)},
    "processing": {"initiator_lease_seconds": integer(1, 43200),
                   "completion_lease_seconds": integer(1, 43200),
                   "submission_window_seconds": integer(1, 518400),
                   "max_textract_attempts": integer(1, 10), "sdk": SDK},
    "ai": {"enabled": flag, "model_id": matches(r"[a-z0-9][a-zA-Z0-9_.:-]+"),
           "temperature": lambda value: type(value) in (int, float) and 0 <= value <= 1,
           "max_tokens": integer(128, 2048), "native_schema": flag,
           "max_input_chars": integer(1, 10000), "min_call_budget_ms": integer(1000, 900000),
           "sdk": SDK, "guardrail": {
               "revision": integer(1, 9999), "prompt_attack_strength": one_of("LOW", "MEDIUM", "HIGH"),
               "pii_block_types": lambda value: isinstance(value, list) and bool(value)
               and all(isinstance(item, str) and item in PII_TYPES for item in value)
               and len(set(value)) == len(value),
               "blocked_input_message": matches(r"[^\r\n]{1,500}"),
               "blocked_output_message": matches(r"[^\r\n]{1,500}"),
           }},
    "logs": {"retention": one_of(
        "ONE_DAY", "THREE_DAYS", "FIVE_DAYS", "ONE_WEEK", "TWO_WEEKS", "ONE_MONTH",
        "TWO_MONTHS", "THREE_MONTHS", "FOUR_MONTHS", "FIVE_MONTHS", "SIX_MONTHS",
        "ONE_YEAR", "THIRTEEN_MONTHS", "EIGHTEEN_MONTHS", "TWO_YEARS", "THREE_YEARS",
        "FIVE_YEARS", "SIX_YEARS", "SEVEN_YEARS", "EIGHT_YEARS", "NINE_YEARS", "TEN_YEARS",
    )},
}


def _validate_shape(value, schema, path):
    if not isinstance(schema, dict):
        if not schema(value):
            raise ConfigurationError(f"Invalid value for {path}")
        return
    if not isinstance(value, dict):
        raise ConfigurationError(f"{path} must be a mapping")
    missing, extra = schema.keys() - value.keys(), value.keys() - schema.keys()
    if missing or extra:
        raise ConfigurationError(f"{path}: missing {sorted(missing)}, unknown {sorted(extra)}")
    for key, constraint in schema.items():
        _validate_shape(value[key], constraint, f"{path}.{key}")


def validate_config(config: dict) -> None:
    _validate_shape(config, SCHEMA, "config")
    vpc, queue, workers, processing, ai = (config[key] for key in ("vpc", "sqs", "lambda", "processing", "ai"))
    try:
        network = ipaddress.IPv4Network(vpc["cidr"])
    except ValueError as error:
        raise ConfigurationError("vpc.cidr must be a canonical IPv4 CIDR") from error
    prefix = vpc["subnet_prefix"]
    if not 16 <= network.prefixlen < prefix or 2 ** (prefix - network.prefixlen) < vpc["availability_zones"]:
        raise ConfigurationError("vpc.cidr cannot accommodate the requested subnets")
    endpoints = vpc["endpoints"]
    if not all(endpoints[name] for name in ("s3", "dynamodb", "textract", "private_dns")):
        raise ConfigurationError("The isolated pipeline requires S3, DynamoDB, Textract and private DNS")
    if ai["enabled"] != endpoints["bedrock_runtime"]:
        raise ConfigurationError("ai.enabled and vpc.endpoints.bedrock_runtime must match")
    for worker in ("initiator", "completion"):
        if processing[f"{worker}_lease_seconds"] <= workers[worker]["timeout_seconds"]:
            raise ConfigurationError(f"{worker} lease must exceed the Lambda timeout")
    completion = workers["completion"]
    if queue["visibility_seconds"] < 6 * completion["timeout_seconds"]:
        raise ConfigurationError("SQS visibility must be at least six times the completion timeout")
    if processing["completion_lease_seconds"] >= queue["visibility_seconds"]:
        raise ConfigurationError("Completion lease must expire before SQS makes a failed message visible")
    if queue["failure_retention_days"] < queue["retention_days"]:
        raise ConfigurationError("Failure retention must not be shorter than completion queue retention")
    if completion["reserved_concurrency"] is not None and completion["reserved_concurrency"] < queue["max_concurrency"]:
        raise ConfigurationError("Completion reserved concurrency must cover the queue maximum")
    if ai["enabled"]:
        sdk = ai["sdk"]
        call_seconds = sdk["max_attempts"] * (sdk["connect_timeout_seconds"] + sdk["read_timeout_seconds"])
        if not call_seconds * 1000 < ai["min_call_budget_ms"] < completion["timeout_seconds"] * 1000:
            raise ConfigurationError("AI call budget must cover SDK attempt time and fit within the completion timeout")


def load_config(environment: str, directory: Path = CONFIG_DIR) -> dict:
    if environment not in ENVIRONMENTS:
        raise ConfigurationError(f"Unknown environment: {environment}")
    path = directory / f"{environment}.yaml"
    try:
        with path.open(encoding="utf-8-sig") as source:
            config = yaml.load(source, Loader=ConfigLoader)
    except (OSError, yaml.YAMLError) as error:
        raise ConfigurationError(f"Cannot load {path.name}") from error
    validate_config(config)
    return config


def deployment_config(context_environment, environ, *, context_alias=None) -> dict:
    requested = [value for value in (context_environment, context_alias, environ.get("INVOICE_ENV"))
                 if value is not None]
    if any(value != "dev" for value in requested):
        raise ConfigurationError("This CDK app is pinned to dev; UAT and Prod are not deployable")
    config = load_config("dev")
    # Retain the environment-agnostic template (and Fn::GetAZs) of the live stack.
    for target, key in (("CDK_DEFAULT_ACCOUNT", "account"), ("CDK_DEFAULT_REGION", "region")):
        value = environ.get(target)
        if value and value != config["aws"][key]:
            raise ConfigurationError(f"{target} does not match the configured Dev AWS {key}")
    return config
