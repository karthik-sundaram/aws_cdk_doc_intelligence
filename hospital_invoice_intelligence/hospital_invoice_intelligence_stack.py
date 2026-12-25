from pathlib import Path

from aws_cdk import Aws, CfnMapping, CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_ec2 as ec2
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


ENI_ACTIONS = [
    "ec2:CreateNetworkInterface",
    "ec2:DescribeNetworkInterfaces",
    "ec2:DescribeSubnets",
    "ec2:DeleteNetworkInterface",
    "ec2:AssignPrivateIpAddresses",
    "ec2:UnassignPrivateIpAddresses",
]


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

        vpc, isolated_subnets, worker_security_group = self._private_network()
        initiator = lambda_.Function(
            self, "Processor",
            runtime=lambda_.Runtime.PYTHON_3_12, handler="start.lambda_handler", code=code,
            role=initiator_role, log_group=initiator_logs, memory_size=256, timeout=Duration.seconds(45),
            environment={**shared_env, "INPUT_BUCKET": input_bucket.bucket_name},
            vpc=vpc, vpc_subnets=isolated_subnets, security_groups=[worker_security_group],
            retry_attempts=2, max_event_age=Duration.hours(2),
            on_failure=destinations.SqsDestination(failures),
        )
        completion = lambda_.Function(
            self, "Completion",
            runtime=lambda_.Runtime.PYTHON_3_12, handler="complete.lambda_handler", code=code,
            role=completion_role, log_group=completion_logs, memory_size=256, timeout=completion_timeout,
            environment={**shared_env, "OUTPUT_BUCKET": output_bucket.bucket_name},
            vpc=vpc, vpc_subnets=isolated_subnets, security_groups=[worker_security_group],
        )
        for function, role in ((initiator, initiator_role), (completion, completion_role)):
            # Apply the ENI grant and endpoint routes before updating each function.
            function.node.add_dependency(vpc, role)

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
            "InvoiceVpcId": vpc.vpc_id,
        }.items():
            CfnOutput(self, name, value=value)

    def _private_network(self) -> tuple[ec2.Vpc, ec2.SubnetSelection, ec2.ISecurityGroup]:
        vpc = ec2.Vpc(
            self, "InvoiceVpc",
            ip_addresses=ec2.IpAddresses.cidr("10.0.0.0/16"),
            max_azs=2, nat_gateways=0, create_internet_gateway=False,
            enable_dns_support=True, enable_dns_hostnames=True,
            restrict_default_security_group=False,
            subnet_configuration=[
                ec2.SubnetConfiguration(name="Workers", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED,
                                        cidr_mask=24),
            ],
        )
        isolated = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED)
        textract_sg = ec2.SecurityGroup(
            vpc, "TextractSecurityGroup", vpc=vpc, allow_all_outbound=False,
        )
        # IDs identify AWS-managed lists (not their changing CIDRs). Region-keying
        # prevents accidentally using an Ohio prefix list in another region.
        prefix_lists = CfnMapping(self, "GatewayPrefixLists", mapping={
            "us-east-2": {"S3": "pl-7ba54012", "DynamoDB": "pl-4ca54025"},
        })
        gateway_services = (
            ("S3", ec2.GatewayVpcEndpointAwsService.S3),
            ("DynamoDB", ec2.GatewayVpcEndpointAwsService.DYNAMODB),
        )
        for service, endpoint_service in gateway_services:
            vpc.add_gateway_endpoint(f"{service}Endpoint", service=endpoint_service, subnets=[isolated])

        # CDK's L2 renders prefix-list rules separately. Declare the egress
        # inline at creation so EC2 never applies its default allow-all rule.
        egress = ec2.CfnSecurityGroup.EgressProperty
        worker_group = ec2.CfnSecurityGroup(
            vpc, "LambdaSecurityGroup", vpc_id=vpc.vpc_id, group_description="Invoice worker HTTPS egress",
            security_group_egress=[
                egress(ip_protocol="tcp", from_port=443, to_port=443,
                       destination_security_group_id=textract_sg.security_group_id),
                *[
                    egress(ip_protocol="tcp", from_port=443, to_port=443,
                           destination_prefix_list_id=prefix_lists.find_in_map(Aws.REGION, service))
                    for service, _ in gateway_services
                ],
            ],
        )
        # A separate ingress resource avoids an SG cross-reference cycle.
        ec2.CfnSecurityGroupIngress(
            vpc, "TextractIngress", group_id=textract_sg.security_group_id,
            source_security_group_id=worker_group.attr_group_id,
            ip_protocol="tcp", from_port=443, to_port=443, description="HTTPS from invoice Lambdas",
        )
        vpc.add_interface_endpoint(
            "TextractEndpoint", service=ec2.InterfaceVpcEndpointAwsService.TEXTRACT,
            subnets=isolated, security_groups=[textract_sg], private_dns_enabled=True, open=False,
        )
        worker_sg = ec2.SecurityGroup.from_security_group_id(
            vpc, "LambdaConnections", worker_group.attr_group_id, mutable=False, allow_all_outbound=False,
        )
        return vpc, isolated, worker_sg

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
        role.add_to_policy(iam.PolicyStatement(actions=ENI_ACTIONS, resources=["*"]))
        # Lambda's service-side ENI operations do not carry a source function ARN.
        role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.DENY, actions=ENI_ACTIONS, resources=["*"],
            conditions={"Null": {"lambda:SourceFunctionArn": "false"}},
        ))
        return role
