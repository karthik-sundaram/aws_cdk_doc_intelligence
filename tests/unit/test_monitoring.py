import json

import pytest
from aws_cdk import App
from aws_cdk.assertions import Match, Template

from hospital_invoice_intelligence.configuration import ConfigurationError, load_config, validate_config
from hospital_invoice_intelligence.hospital_invoice_intelligence_stack import HospitalInvoiceIntelligenceStack
from tests.unit.test_hospital_invoice_intelligence_stack import stack_template


def test_dashboard_and_alarms_use_existing_metrics():
    template = stack_template()
    template.resource_count_is("AWS::CloudWatch::Dashboard", 1)
    dashboard, = template.find_resources("AWS::CloudWatch::Dashboard").values()
    dashboard_body = json.dumps(dashboard["Properties"]["DashboardBody"])
    for value in (
        "Infrastructure health", "Processing health", "AI health", "ConcurrentExecutions",
        "ApproximateAgeOfOldestMessage", "ConsumedReadCapacityUnits", "ConsumedWriteCapacityUnits",
        "ReadThrottleEvents", "WriteThrottleEvents", "InputTokens", "OutputTokens", "InferenceLatency",
        "Interventions", "Fallbacks", "ServiceFailures", "Throttles", "IF(calls >= 1, 100 * failed / calls, 0)",
    ):
        assert value in dashboard_body

    alarms = template.find_resources("AWS::CloudWatch::Alarm")
    assert len(alarms) == 9
    topic, = template.find_resources("AWS::SNS::Topic", {"Properties": {"DisplayName": "Invoice operations"}})
    for alarm in alarms.values():
        assert alarm["Properties"]["AlarmActions"] == [{"Ref": topic}]
        assert alarm["Properties"]["TreatMissingData"] == "notBreaching"
    for metric, count, threshold, period, evaluations, statistic, comparison in (
        ("Errors", 2, 3, 300, 1, "Sum", "GreaterThanOrEqualToThreshold"),
        ("Throttles", 2, 1, 60, 3, "Sum", "GreaterThanOrEqualToThreshold"),
        ("ApproximateAgeOfOldestMessage", 1, 300, 60, 1, "Maximum", "GreaterThanThreshold"),
        ("InferenceLatency", 1, 5000, 60, 3, "Average", "GreaterThanThreshold"),
    ):
        template.resource_properties_count_is("AWS::CloudWatch::Alarm", {
            "MetricName": metric, "Threshold": threshold, "Period": period,
            "EvaluationPeriods": evaluations, "DatapointsToAlarm": evaluations,
            "Statistic": statistic, "ComparisonOperator": comparison,
        }, count)
    # CDK renders labeled queue metrics as MetricStat queries.
    template.resource_properties_count_is("AWS::CloudWatch::Alarm", {
        "Threshold": 1, "EvaluationPeriods": 1, "DatapointsToAlarm": 1,
        "ComparisonOperator": "GreaterThanOrEqualToThreshold",
        "Metrics": [Match.object_like({"MetricStat": {
            "Period": 60, "Stat": "Maximum",
            "Metric": Match.object_like({"Namespace": "AWS/SQS",
                                        "MetricName": "ApproximateNumberOfMessagesVisible"}),
        }})],
    }, 2)

    template.has_resource_properties("AWS::SNS::TopicPolicy", {
        "Topics": [{"Ref": topic}], "PolicyDocument": {"Statement": Match.array_with([Match.object_like({
            "Principal": {"Service": "cloudwatch.amazonaws.com"}, "Action": "sns:Publish",
            "Condition": Match.object_like({"StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}}}),
        })])},
    })
    # Dev starts without email; the one subscription is the existing Textract SQS subscription.
    template.resource_count_is("AWS::SNS::Subscription", 1)


def test_inference_fallback_math_counts_compatible_events():
    template = stack_template()
    log_group, = [name for name in template.find_resources("AWS::Logs::LogGroup") if name.startswith("CompletionLogs")]
    template.has_resource_properties("AWS::Logs::MetricFilter", {
        "LogGroupName": {"Ref": log_group},
        "FilterPattern": "{ ($.Invocations = 1) && ($.Fallbacks = 1) }",
        "MetricTransformations": [{
            "MetricNamespace": "HospitalInvoiceIntelligence/Bedrock", "MetricName": "InferenceFallbacks",
            "MetricValue": "1", "DefaultValue": 0,
        }],
    })
    alarm, = template.find_resources("AWS::CloudWatch::Alarm", {"Properties": {"Threshold": 10}}).values()
    props = alarm["Properties"]
    assert props["ComparisonOperator"] == "GreaterThanThreshold"
    assert props["EvaluationPeriods"] == 1
    metrics = {entry["Id"]: entry for entry in props["Metrics"]}
    expression, = (entry for entry in metrics.values() if "Expression" in entry)
    assert expression["Expression"] == "IF(calls >= 20, 100 * failed / calls, 0)"
    for key, name in (("calls", "Invocations"), ("failed", "InferenceFallbacks")):
        stat = metrics[key]["MetricStat"]
        assert (stat["Period"], stat["Stat"]) == (300, "Sum")
        assert stat["Metric"] == {"MetricName": name, "Namespace": "HospitalInvoiceIntelligence/Bedrock"}


def test_monitoring_disabled():
    config = load_config("dev")
    config["monitoring"]["enabled"] = False
    template = Template.from_stack(HospitalInvoiceIntelligenceStack(App(), "NoMonitoring", config=config))
    for kind in ("AWS::CloudWatch::Dashboard", "AWS::CloudWatch::Alarm", "AWS::Logs::MetricFilter"):
        template.resource_count_is(kind, 0)
    template.resource_count_is("AWS::SNS::Topic", 1)


def test_optional_email_and_no_ai_monitoring():
    config = load_config("dev")
    config["monitoring"]["alert_email"] = "alerts@example.com"
    config["ai"]["enabled"] = config["vpc"]["endpoints"]["bedrock_runtime"] = False
    validate_config(config)
    template = Template.from_stack(HospitalInvoiceIntelligenceStack(App(), "OpsEmail", config=config))
    template.has_resource_properties("AWS::SNS::Subscription", {
        "Protocol": "email", "Endpoint": "alerts@example.com",
    })
    template.resource_count_is("AWS::Logs::MetricFilter", 0)
    template.resource_count_is("AWS::CloudWatch::Alarm", 7)


@pytest.mark.parametrize(("path", "value", "error"), [
    (("alert_email",), "not-an-email", "alert_email"),
    (("enabled",), "yes", "enabled"),
    (("alarms", "ai_fallback_rate", "min_invocations"), 0, "min_invocations"),
    (("alarms", "lambda_errors", "period_minutes"), 0, "period_minutes"),
    (("alarms", "lambda_throttles", "evaluation_periods"), 0, "evaluation_periods"),
])
def test_monitoring_config_rejects_invalid_values(path, value, error):
    config = load_config("dev")
    settings = config["monitoring"]
    for name in path[:-1]:
        settings = settings[name]
    settings[path[-1]] = value
    with pytest.raises(ConfigurationError, match=error):
        validate_config(config)
