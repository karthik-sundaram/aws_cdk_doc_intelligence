from copy import deepcopy

import pytest
from aws_cdk import App
from aws_cdk.assertions import Match, Template

from hospital_invoice_intelligence.configuration import (
    CONFIG_DIR,
    ConfigurationError,
    deployment_config,
    load_config,
    validate_config,
)
from hospital_invoice_intelligence.hospital_invoice_intelligence_stack import HospitalInvoiceIntelligenceStack


def test_environment_files_mirror_existing_dev():
    dev = load_config("dev")
    assert dev == load_config("uat") == load_config("prod")
    assert dev["aws"]["region"] == "us-east-2"
    assert dev["sqs"]["visibility_seconds"] == 1080
    assert dev["ai"]["model_id"] == "openai.gpt-oss-20b-1:0"


@pytest.mark.parametrize(("context", "alias", "environ"), [
    ("prod", None, {}), (None, None, {"INVOICE_ENV": "uat"}),
    ("dev", "prod", {}), ("dev", None, {"INVOICE_ENV": "prod"}),
    ("qa", None, {}), (None, None, {"CDK_DEFAULT_REGION": "us-west-2"}),
    (None, None, {"CDK_DEFAULT_ACCOUNT": "000000000001"}),
])
def test_environment_selection_rejects_non_dev(context, alias, environ):
    with pytest.raises(ConfigurationError):
        deployment_config(context, environ, context_alias=alias)


def test_environment_selection_defaults_to_dev():
    dev = load_config("dev")
    assert deployment_config(None, {}) == dev
    assert deployment_config("dev", {
        "INVOICE_ENV": "dev", "CDK_DEFAULT_ACCOUNT": dev["aws"]["account"],
        "CDK_DEFAULT_REGION": dev["aws"]["region"],
    }) == dev


@pytest.mark.parametrize(("section", "key", "value", "error"), [
    ("aws", "account", 1234, "aws.account"),
    ("sqs", "visibility_seconds", 100, "SQS visibility"),
    ("sqs", "batch_size", True, "sqs.batch_size"),
    ("processing", "completion_lease_seconds", 180, "completion lease"),
    ("vpc", "cidr", "10.0.0.1/16", "canonical IPv4"),
    ("vpc", "cidr", "10.0.0.0/24", "accommodate"),
    ("ai", "enabled", False, "bedrock_runtime"),
    ("ai", "min_call_budget_ms", 1000, "AI call budget"),
])
def test_validation_rejects_invalid_settings(section, key, value, error):
    config = load_config("dev")
    config[section][key] = value
    with pytest.raises(ConfigurationError, match=error):
        validate_config(config)


@pytest.mark.parametrize(("addition", "error"), [
    ("\naws: {}\n", "unique strings"),
    ("\nunknown_setting: true\n", "unknown_setting"),
    ("\ninvalid: [\n", "Cannot load dev.yaml"),
])
def test_yaml_is_strict(tmp_path, addition, error):
    source = (CONFIG_DIR / "dev.yaml").read_text(encoding="utf-8-sig")
    (tmp_path / "dev.yaml").write_text(source + addition, encoding="utf-8")
    with pytest.raises(ConfigurationError, match=error):
        load_config("dev", tmp_path)


def test_optional_ai_and_runtime_environment():
    config = deepcopy(load_config("dev"))
    config["ai"]["enabled"] = False
    config["vpc"]["endpoints"]["bedrock_runtime"] = False
    config["processing"]["completion_lease_seconds"] = 220
    validate_config(config)
    template = Template.from_stack(HospitalInvoiceIntelligenceStack(App(), "NoAI", config=config))
    template.resource_count_is("AWS::Bedrock::Guardrail", 0)
    template.resource_count_is("AWS::Bedrock::GuardrailVersion", 0)
    template.resource_count_is("AWS::Bedrock::ApplicationInferenceProfile", 0)
    template.resource_count_is("AWS::EC2::VPCEndpoint", 3)
    template.has_resource_properties("AWS::Lambda::Function", {
        "Handler": "complete.lambda_handler",
        "Environment": {"Variables": {
            "AI_ENABLED": "false", "PROCESSING_LEASE_SECONDS": "220",
            "SDK_MAX_ATTEMPTS": "3", "REVIEW_PROFILE_ARN": Match.absent(),
        }},
    })
