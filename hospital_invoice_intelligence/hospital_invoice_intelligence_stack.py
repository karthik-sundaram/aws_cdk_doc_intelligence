from pathlib import Path

from aws_cdk import Aws, CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_destinations as destinations
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_notifications as notifications
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from aws_cdk import aws_sqs as sqs
from constructs import Construct


class HospitalInvoiceIntelligenceStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        bucket_options = {
            "encryption": s3.BucketEncryption.S3_MANAGED,
            "block_public_access": s3.BlockPublicAccess.BLOCK_ALL,
            "enforce_ssl": True,
            "removal_policy": RemovalPolicy.DESTROY,
        }
        input_bucket = s3.Bucket(self, "InputBucket", versioned=True, **bucket_options)
        output_bucket = s3.Bucket(self, "OutputBucket", **bucket_options)
        jobs = dynamodb.Table(
            self, "InvoiceJobs",
            partition_key=dynamodb.Attribute(name="doc_id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            removal_policy=RemovalPolicy.DESTROY,
        )

        topic_key = kms.Key(
            self, "TextractTopicKey", enable_key_rotation=True,
            removal_policy=RemovalPolicy.DESTROY,
        )
        suffix = self.node.addr[-12:]
        topic = sns.Topic(
            self, "TextractCompletionTopic",
            topic_name=f"AmazonTextract-Invoices-{suffix}", master_key=topic_key, enforce_ssl=True,
        )
        textract_role = iam.Role(
            self, "TextractNotificationRole",
            assumed_by=iam.ServicePrincipal("textract.amazonaws.com", conditions={
                "StringEquals": {"aws:SourceAccount": Aws.ACCOUNT_ID},
                "ArnLike": {"aws:SourceArn": f"arn:{Aws.PARTITION}:textract:{Aws.REGION}:{Aws.ACCOUNT_ID}:*"},
            }),
        )
        topic.grant_publish(textract_role)
        topic_key.grant(textract_role, "kms:Decrypt", "kms:GenerateDataKey*")

        queue_options = {"encryption": sqs.QueueEncryption.SQS_MANAGED, "enforce_ssl": True}
        failures = sqs.Queue(self, "InitiatorFailures", retention_period=Duration.days(14), **queue_options)
        dead_letters = sqs.Queue(self, "CompletionDeadLetters", retention_period=Duration.days(14), **queue_options)
        completion_timeout = Duration.seconds(120)
        queue = sqs.Queue(
            self, "CompletionQueue",
            retention_period=Duration.days(4),
            visibility_timeout=Duration.seconds(6 * completion_timeout.to_seconds()),
            dead_letter_queue=sqs.DeadLetterQueue(queue=dead_letters, max_receive_count=5),
            **queue_options,
        )
        topic.add_subscription(subscriptions.SqsSubscription(queue, raw_message_delivery=True))

        code = lambda_.Code.from_asset(
            str(Path(__file__).resolve().parents[1] / "invoice_lambda"),
            exclude=["__pycache__", "*.pyc", "handler.py"],
        )
        shared_env = {
            "JOB_TABLE": jobs.table_name,
            "TOPIC_ARN": topic.topic_arn,
            "NOTIFICATION_ROLE_ARN": textract_role.role_arn,
        }
        # Keep Phase 1's function, role, logs, and S3 notification construct identities.
        initiator_logs = self._log_group("ProcessorLogs")
        initiator_role = self._worker_role("ProcessorRole", initiator_logs, jobs)
        completion_logs = self._log_group("CompletionLogs")
        completion_role = self._worker_role("CompletionRole", completion_logs, jobs)
        for worker in (initiator_role, completion_role):
            worker.add_to_policy(iam.PolicyStatement(
                actions=["s3:GetObjectVersion"], resources=[input_bucket.arn_for_objects("*.pdf")],
            ))
            worker.add_to_policy(iam.PolicyStatement(actions=["textract:StartExpenseAnalysis"], resources=["*"]))
            worker.add_to_policy(iam.PolicyStatement(
                actions=["iam:PassRole"], resources=[textract_role.role_arn],
                conditions={"StringEquals": {"iam:PassedToService": "textract.amazonaws.com"}},
            ))
        completion_role.add_to_policy(iam.PolicyStatement(actions=["textract:GetExpenseAnalysis"], resources=["*"]))
        completion_role.add_to_policy(iam.PolicyStatement(
            actions=["s3:PutObject"], resources=[output_bucket.arn_for_objects("results/by-document/*")],
        ))

        initiator = lambda_.Function(
            self, "Processor",
            runtime=lambda_.Runtime.PYTHON_3_12, handler="start.lambda_handler", code=code,
            role=initiator_role, log_group=initiator_logs, memory_size=256, timeout=Duration.seconds(45),
            environment={**shared_env, "INPUT_BUCKET": input_bucket.bucket_name},
            retry_attempts=2, max_event_age=Duration.hours(2),
            on_failure=destinations.SqsDestination(failures),
        )
        completion = lambda_.Function(
            self, "Completion",
            runtime=lambda_.Runtime.PYTHON_3_12, handler="complete.lambda_handler", code=code,
            role=completion_role, log_group=completion_logs, memory_size=256, timeout=completion_timeout,
            environment={**shared_env, "OUTPUT_BUCKET": output_bucket.bucket_name},
        )
        input_bucket.add_event_notification(
            s3.EventType.OBJECT_CREATED, notifications.LambdaDestination(initiator),
            s3.NotificationKeyFilter(suffix=".pdf"),
        )
        completion.add_event_source(sources.SqsEventSource(queue, batch_size=1, max_concurrency=10))

        for name, value in {
            "InputBucketName": input_bucket.bucket_name,
            "OutputBucketName": output_bucket.bucket_name,
            "ProcessorFunctionName": initiator.function_name,
            "ProcessorLogGroupName": initiator_logs.log_group_name,
            "CompletionFunctionName": completion.function_name,
            "CompletionLogGroupName": completion_logs.log_group_name,
            "JobTableName": jobs.table_name,
            "CompletionQueueUrl": queue.queue_url,
            "CompletionDeadLetterQueueUrl": dead_letters.queue_url,
            "InitiatorFailureQueueUrl": failures.queue_url,
        }.items():
            CfnOutput(self, name, value=value)

    def _log_group(self, construct_id: str) -> logs.LogGroup:
        return logs.LogGroup(self, construct_id, retention=logs.RetentionDays.ONE_WEEK,
                             removal_policy=RemovalPolicy.DESTROY)

    def _worker_role(self, construct_id: str, group: logs.LogGroup, jobs: dynamodb.Table) -> iam.Role:
        role = iam.Role(self, construct_id, assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
        role.add_to_policy(iam.PolicyStatement(
            actions=["logs:CreateLogStream", "logs:PutLogEvents"], resources=[group.log_group_arn],
        ))
        role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:PutItem"], resources=[jobs.table_arn],
        ))
        return role
