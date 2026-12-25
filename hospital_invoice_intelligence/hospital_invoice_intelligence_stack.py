from pathlib import Path

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_notifications as notifications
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
        input_bucket = s3.Bucket(self, "InputBucket", **bucket_options)
        output_bucket = s3.Bucket(self, "OutputBucket", **bucket_options)
        log_group = logs.LogGroup(
            self, "ProcessorLogs",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )

        role = iam.Role(
            self, "ProcessorRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
        )
        for actions, resource in [
            (["s3:GetObject"], input_bucket.arn_for_objects("*.pdf")),
            (["s3:PutObject"], output_bucket.arn_for_objects("results/*")),
            (["textract:AnalyzeExpense"], "*"),
            (["logs:CreateLogStream", "logs:PutLogEvents"], log_group.log_group_arn),
        ]:
            role.add_to_policy(iam.PolicyStatement(actions=actions, resources=[resource]))

        processor = lambda_.Function(
            self, "Processor",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset(
                str(Path(__file__).resolve().parents[1] / "invoice_lambda"),
                exclude=["__pycache__", "*.pyc"],
            ),
            role=role,
            log_group=log_group,
            timeout=Duration.seconds(120),
            memory_size=256,
            environment={
                "INPUT_BUCKET": input_bucket.bucket_name,
                "OUTPUT_BUCKET": output_bucket.bucket_name,
            },
        )
        input_bucket.add_event_notification(
            s3.EventType.OBJECT_CREATED,
            notifications.LambdaDestination(processor),
            s3.NotificationKeyFilter(suffix=".pdf"),
        )

        for name, value in {
            "InputBucketName": input_bucket.bucket_name,
            "OutputBucketName": output_bucket.bucket_name,
            "ProcessorFunctionName": processor.function_name,
            "ProcessorLogGroupName": log_group.log_group_name,
        }.items():
            CfnOutput(self, name, value=value)
