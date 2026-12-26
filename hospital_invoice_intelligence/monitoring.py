"""CloudWatch dashboards and alarms for the existing invoice resources."""
from aws_cdk import Aws, Duration
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as actions
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from constructs import Construct

AI_NAMESPACE = "HospitalInvoiceIntelligence/Bedrock"
INFERENCE_FALLBACKS = "InferenceFallbacks"
FALLBACK_PATTERN = "{ ($.Invocations = 1) && ($.Fallbacks = 1) }"
DASHBOARD_PERIOD = Duration.minutes(5)


class InvoiceMonitoring(Construct):
    def __init__(
        self, scope: Construct, construct_id: str, *, settings: dict, ai_enabled: bool,
        initiator, completion, completion_logs, queue, initiator_failures, completion_dlq, jobs,
    ) -> None:
        super().__init__(scope, construct_id)
        self.settings = settings["alarms"]
        self.alarm_prefix = scope.stack_name
        self.topic = sns.Topic(self, "OperationalAlerts", display_name="Invoice operations")
        self.topic.add_to_resource_policy(iam.PolicyStatement(
            principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
            actions=["sns:Publish"], resources=[self.topic.topic_arn],
            conditions={
                "StringEquals": {"aws:SourceAccount": Aws.ACCOUNT_ID},
                "ArnLike": {"aws:SourceArn":
                            f"arn:{Aws.PARTITION}:cloudwatch:{Aws.REGION}:{Aws.ACCOUNT_ID}:alarm:{self.alarm_prefix}-*"},
            },
        ))
        if settings["alert_email"] is not None:
            self.topic.add_subscription(subscriptions.EmailSubscription(settings["alert_email"]))

        self.dashboard = cw.Dashboard(self, "Dashboard")
        self.dashboard.add_widgets(cw.TextWidget(markdown="## Infrastructure health", width=24, height=1))
        for label, function in (("Initiator", initiator), ("Completion", completion)):
            self.dashboard.add_widgets(
                cw.GraphWidget(title=f"{label}: invocations, errors, throttles", width=12, left=[
                    function.metric(name, statistic="Sum", period=DASHBOARD_PERIOD)
                    for name in ("Invocations", "Errors", "Throttles")
                ]),
                cw.GraphWidget(title=f"{label}: duration and concurrency", width=12,
                               left=[function.metric("Duration", statistic="Average", period=DASHBOARD_PERIOD)],
                               right=[function.metric("ConcurrentExecutions", statistic="Maximum",
                                                      period=DASHBOARD_PERIOD)]),
            )
            self._alarm(f"{label}Errors", function.metric_errors(statistic="Sum"), "lambda_errors")
            self._alarm(f"{label}Throttles", function.metric_throttles(statistic="Sum"), "lambda_throttles")

        self.dashboard.add_widgets(cw.TextWidget(markdown="## Processing health", width=24, height=1))
        depth = queue.metric_approximate_number_of_messages_visible(statistic="Maximum", period=DASHBOARD_PERIOD)
        age = queue.metric_approximate_age_of_oldest_message(statistic="Maximum", period=DASHBOARD_PERIOD)
        failure_metrics = []
        for label, failure_queue in (("InitiatorFailures", initiator_failures), ("CompletionDLQ", completion_dlq)):
            metric = failure_queue.metric_approximate_number_of_messages_visible(
                statistic="Maximum", period=DASHBOARD_PERIOD, label=label,
            )
            failure_metrics.append(metric)
            self._alarm(label, metric, "failure_queue")
        self._alarm("CompletionQueueAge", age, "queue_age", above=True)

        self.dashboard.add_widgets(
            cw.GraphWidget(title="Completion queue depth and oldest message age", width=12, left=[depth], right=[age]),
            cw.GraphWidget(title="Visible failure messages", width=12, left=failure_metrics),
        )
        self.dashboard.add_widgets(
            cw.GraphWidget(title="DynamoDB consumed capacity", width=12, left=[
                self._table_metric(jobs.table_name, name)
                for name in ("ConsumedReadCapacityUnits", "ConsumedWriteCapacityUnits")
            ]),
            cw.GraphWidget(title="DynamoDB throttled events", width=12, left=[
                self._table_metric(jobs.table_name, name) for name in ("ReadThrottleEvents", "WriteThrottleEvents")
            ]),
        )
        if ai_enabled:
            self._ai_health(completion_logs)

    def _alarm(self, name, metric, setting, *, above=False) -> None:
        rule = self.settings[setting]
        period = Duration.minutes(rule["period_minutes"])
        if isinstance(metric, cw.Metric):
            metric = metric.with_(period=period)
        alarm = cw.Alarm(
            self, name, alarm_name=f"{self.alarm_prefix}-{name}", metric=metric, threshold=rule["threshold"],
            evaluation_periods=rule["evaluation_periods"], datapoints_to_alarm=rule["evaluation_periods"],
            comparison_operator=(cw.ComparisonOperator.GREATER_THAN_THRESHOLD if above
                                 else cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD),
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
        )
        alarm.add_alarm_action(actions.SnsAction(self.topic))

    @staticmethod
    def _table_metric(table_name, name):
        return cw.Metric(namespace="AWS/DynamoDB", metric_name=name, dimensions_map={"TableName": table_name},
                         statistic="Sum", period=DASHBOARD_PERIOD)

    @staticmethod
    def _ai_metric(name, *, statistic="Sum", period=DASHBOARD_PERIOD):
        # The producer uses EMF Dimensions: [[]], not FunctionName or ModelId.
        return cw.Metric(namespace=AI_NAMESPACE, metric_name=name, statistic=statistic, period=period)

    def _fallback_rate(self, period, min_invocations):
        return cw.MathExpression(
            expression=f"IF(calls >= {min_invocations}, 100 * failed / calls, 0)",
            using_metrics={
                "failed": self._ai_metric(INFERENCE_FALLBACKS, period=period),
                "calls": self._ai_metric("Invocations", period=period),
            },
            period=period, label="Inference fallback rate (%)",
        )

    def _ai_health(self, completion_logs) -> None:
        # Count only existing EMF records that are in both populations. The
        # original Fallbacks also counts failures that never attempt Converse.
        logs.MetricFilter(
            self, "InferenceFallbackCount", log_group=completion_logs,
            filter_pattern=logs.FilterPattern.literal(FALLBACK_PATTERN),
            metric_namespace=AI_NAMESPACE, metric_name=INFERENCE_FALLBACKS,
            metric_value="1", default_value=0,
        )
        latency = self._ai_metric("InferenceLatency", statistic="Average")
        self.dashboard.add_widgets(cw.TextWidget(markdown="## AI health", width=24, height=1))
        self.dashboard.add_widgets(
            cw.GraphWidget(title="Bedrock invocations and token usage", width=12,
                           left=[self._ai_metric("Invocations")],
                           right=[self._ai_metric(name) for name in ("InputTokens", "OutputTokens")]),
            cw.GraphWidget(title="Bedrock inference latency and fallback rate", width=12, left=[latency],
                           right=[self._fallback_rate(DASHBOARD_PERIOD, 1)]),
        )
        self.dashboard.add_widgets(cw.GraphWidget(title="AI interventions and failures", width=24, left=[
            self._ai_metric(name) for name in ("Interventions", "Fallbacks", INFERENCE_FALLBACKS,
                                               "ServiceFailures", "Throttles")
        ]))
        rule = self.settings["ai_fallback_rate"]
        self._alarm(
            "AiFallbackRate",
            self._fallback_rate(Duration.minutes(rule["period_minutes"]), rule["min_invocations"]),
            "ai_fallback_rate", above=True,
        )
        self._alarm("BedrockLatency", latency, "bedrock_latency", above=True)
