from pathlib import Path

from aws_cdk import Aws, CfnMapping, CfnOutput, CfnParameter, CfnTag, Duration, Fn, RemovalPolicy, Stack
from aws_cdk import aws_bedrock as bedrock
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

from hospital_invoice_intelligence.configuration import load_config
from hospital_invoice_intelligence.monitoring import InvoiceMonitoring


ENI_ACTIONS = [
    "ec2:CreateNetworkInterface",
    "ec2:DescribeNetworkInterfaces",
    "ec2:DescribeSubnets",
    "ec2:DeleteNetworkInterface",
    "ec2:AssignPrivateIpAddresses",
    "ec2:UnassignPrivateIpAddresses",
]


def sdk_environment(settings: dict, prefix: str = "SDK") -> dict[str, str]:
    return {f"{prefix}_{key.upper()}": str(value) for key, value in settings.items()}


class HospitalInvoiceIntelligenceStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, config: dict | None = None, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.config = config if config is not None else load_config("dev")
        queue_config = self.config["sqs"]
        workers = self.config["lambda"]
        processing = self.config["processing"]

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
        failures = sqs.Queue(self, "InitiatorFailures", retention_period=Duration.days(queue_config["failure_retention_days"]), **queue_options)
        dead_letters = sqs.Queue(self, "CompletionDeadLetters", retention_period=Duration.days(queue_config["failure_retention_days"]), **queue_options)
        completion_timeout = Duration.seconds(workers["completion"]["timeout_seconds"])
        queue = sqs.Queue(
            self, "CompletionQueue",
            retention_period=Duration.days(queue_config["retention_days"]),
            visibility_timeout=Duration.seconds(queue_config["visibility_seconds"]),
            dead_letter_queue=sqs.DeadLetterQueue(queue=dead_letters, max_receive_count=queue_config["max_receive_count"]),
            **queue_options,
        )
        topic.add_subscription(subscriptions.SqsSubscription(queue, raw_message_delivery=True))

        code = lambda_.Code.from_asset(
            str(Path(__file__).resolve().parents[1] / "invoice_lambda"),
            exclude=["__pycache__", "*.pyc", "handler.py"],
        )
        shared_env = {
            **sdk_environment(processing["sdk"]),
            "SUBMISSION_WINDOW_SECONDS": str(processing["submission_window_seconds"]),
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

        ai_enabled = self.config["ai"]["enabled"]
        review_env = self._bedrock_review(completion_role) if ai_enabled else {}
        vpc, isolated_subnets, worker_security_group = self._private_network()
        initiator = lambda_.Function(
            self, "Processor",
            runtime=lambda_.Runtime.PYTHON_3_12, handler="start.lambda_handler", code=code,
            role=initiator_role, log_group=initiator_logs, memory_size=workers["initiator"]["memory_mb"],
            timeout=Duration.seconds(workers["initiator"]["timeout_seconds"]),
            reserved_concurrent_executions=workers["initiator"]["reserved_concurrency"],
            environment={
                **shared_env, "INPUT_BUCKET": input_bucket.bucket_name,
                "PROCESSING_LEASE_SECONDS": str(processing["initiator_lease_seconds"]),
            },
            vpc=vpc, vpc_subnets=isolated_subnets, security_groups=[worker_security_group],
            retry_attempts=queue_config["initiator_retries"],
            max_event_age=Duration.seconds(queue_config["initiator_max_event_age_seconds"]),
            on_failure=destinations.SqsDestination(failures),
        )
        completion = lambda_.Function(
            self, "Completion",
            runtime=lambda_.Runtime.PYTHON_3_12, handler="complete.lambda_handler", code=code,
            role=completion_role, log_group=completion_logs, memory_size=workers["completion"]["memory_mb"], timeout=completion_timeout,
            reserved_concurrent_executions=workers["completion"]["reserved_concurrency"],
            environment={
                **shared_env, **review_env, "OUTPUT_BUCKET": output_bucket.bucket_name,
                "AI_ENABLED": str(ai_enabled).lower(),
                "PROCESSING_LEASE_SECONDS": str(processing["completion_lease_seconds"]),
                "MAX_TEXTRACT_ATTEMPTS": str(processing["max_textract_attempts"]),
            },
            vpc=vpc, vpc_subnets=isolated_subnets, security_groups=[worker_security_group],
        )
        for function, role in ((initiator, initiator_role), (completion, completion_role)):
            # Apply the ENI grant and endpoint routes before updating each function.
            function.node.add_dependency(vpc, role)

        input_bucket.add_event_notification(
            s3.EventType.OBJECT_CREATED, notifications.LambdaDestination(initiator),
            s3.NotificationKeyFilter(suffix=".pdf"),
        )
        completion.add_event_source(sources.SqsEventSource(
            queue, batch_size=queue_config["batch_size"], max_concurrency=queue_config["max_concurrency"],
        ))

        monitoring_settings = self.config["monitoring"]
        if monitoring_settings["enabled"]:
            monitoring = InvoiceMonitoring(
                self, "Monitoring", settings=monitoring_settings, ai_enabled=ai_enabled,
                initiator=initiator, completion=completion, completion_logs=completion_logs,
                queue=queue, initiator_failures=failures, completion_dlq=dead_letters, jobs=jobs,
            )
            CfnOutput(self, "MonitoringDashboardName", value=monitoring.dashboard.dashboard_name)
            CfnOutput(self, "OperationalAlertsTopicArn", value=monitoring.topic.topic_arn)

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

    def _bedrock_review(self, role: iam.Role) -> dict[str, str]:
        ai = self.config["ai"]
        policy = ai["guardrail"]
        model = CfnParameter(self, "ReviewModelId", default=ai["model_id"],
                             allowed_pattern=r"[a-z0-9][a-zA-Z0-9_.:-]+").value_as_string
        model_arn = f"arn:{Aws.PARTITION}:bedrock:{Aws.REGION}::foundation-model/{model}"
        profile = bedrock.CfnApplicationInferenceProfile(
            self, "InvoiceReviewProfile", inference_profile_name=f"invoice-review-{self.node.addr[-12:]}",
            model_source=bedrock.CfnApplicationInferenceProfile.InferenceProfileModelSourceProperty(
                copy_from=model_arn,
            ),
            tags=[CfnTag(key="Workload", value="HospitalInvoiceIntelligence")],
        )
        guardrail = bedrock.CfnGuardrail(
            self, "InvoiceReviewGuardrail", name=f"invoice-review-{self.node.addr[-12:]}",
            blocked_input_messaging=policy["blocked_input_message"],
            blocked_outputs_messaging=policy["blocked_output_message"],
            content_policy_config=bedrock.CfnGuardrail.ContentPolicyConfigProperty(filters_config=[
                bedrock.CfnGuardrail.ContentFilterConfigProperty(
                    type="PROMPT_ATTACK", input_strength=policy["prompt_attack_strength"], output_strength="NONE",
                ),
            ]),
            sensitive_information_policy_config=bedrock.CfnGuardrail.SensitiveInformationPolicyConfigProperty(
                pii_entities_config=[
                    bedrock.CfnGuardrail.PiiEntityConfigProperty(type=entity, action="BLOCK")
                    for entity in policy["pii_block_types"]
                ],
            ),
        )
        version = bedrock.CfnGuardrailVersion(
            self, "InvoiceReviewGuardrailVersion", guardrail_identifier=guardrail.attr_guardrail_id,
            description=f"Invoice review policy v{policy['revision']}",
        )
        profile_arn = profile.attr_inference_profile_arn
        role.add_to_policy(iam.PolicyStatement(actions=["bedrock:InvokeModel"], resources=[profile_arn]))
        role.add_to_policy(iam.PolicyStatement(
            actions=["bedrock:InvokeModel"], resources=[model_arn],
            conditions={"ArnEquals": {"bedrock:InferenceProfileArn": profile_arn}},
        ))
        role.add_to_policy(iam.PolicyStatement(
            actions=["bedrock:ApplyGuardrail"], resources=[guardrail.attr_guardrail_arn],
        ))
        return {
            **sdk_environment(ai["sdk"], "REVIEW_SDK"),
            "REVIEW_MAX_INPUT_CHARS": str(ai["max_input_chars"]),
            "REVIEW_MIN_CALL_BUDGET_MS": str(ai["min_call_budget_ms"]),
            "REVIEW_PROFILE_ARN": profile_arn,
            "REVIEW_MODEL_ID": model,
            "REVIEW_GUARDRAIL_ID": guardrail.attr_guardrail_id,
            "REVIEW_GUARDRAIL_VERSION": version.attr_version,
            "REVIEW_MAX_TOKENS": CfnParameter(
                self, "ReviewMaxTokens", type="Number", default=ai["max_tokens"], min_value=128, max_value=2048,
            ).value_as_string,
            "REVIEW_TEMPERATURE": CfnParameter(
                self, "ReviewTemperature", type="Number", default=ai["temperature"], min_value=0, max_value=1,
            ).value_as_string,
            "REVIEW_NATIVE_SCHEMA": CfnParameter(
                self, "ReviewNativeSchema", default=str(ai["native_schema"]).lower(), allowed_values=["true", "false"],
            ).value_as_string,
        }

    def _private_network(self) -> tuple[ec2.Vpc, ec2.SubnetSelection, ec2.ISecurityGroup]:
        network = self.config["vpc"]
        endpoints = network["endpoints"]
        vpc = ec2.Vpc(
            self, "InvoiceVpc",
            ip_addresses=ec2.IpAddresses.cidr(network["cidr"]),
            availability_zones=[Fn.select(index, Fn.get_azs()) for index in range(network["availability_zones"])],
            nat_gateways=0, create_internet_gateway=False,
            enable_dns_support=True, enable_dns_hostnames=True,
            restrict_default_security_group=False,
            subnet_configuration=[
                ec2.SubnetConfiguration(name="Workers", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED,
                                        cidr_mask=network["subnet_prefix"]),
            ],
        )
        isolated = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED)
        textract_sg = ec2.SecurityGroup(
            vpc, "TextractSecurityGroup", vpc=vpc, allow_all_outbound=False,
        )
        bedrock_sg = ec2.SecurityGroup(
            vpc, "BedrockSecurityGroup", vpc=vpc, allow_all_outbound=False,
        ) if endpoints["bedrock_runtime"] else None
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
                *([egress(ip_protocol="tcp", from_port=443, to_port=443,
                          destination_security_group_id=bedrock_sg.security_group_id)] if bedrock_sg else []),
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
            subnets=isolated, security_groups=[textract_sg], private_dns_enabled=endpoints["private_dns"], open=False,
        )
        if bedrock_sg:
            ec2.CfnSecurityGroupIngress(
                vpc, "BedrockIngress", group_id=bedrock_sg.security_group_id,
                source_security_group_id=worker_group.attr_group_id,
                ip_protocol="tcp", from_port=443, to_port=443, description="HTTPS from invoice Lambdas",
            )
            vpc.add_interface_endpoint(
                "BedrockRuntimeEndpoint", service=ec2.InterfaceVpcEndpointAwsService.BEDROCK_RUNTIME,
                subnets=isolated, security_groups=[bedrock_sg], private_dns_enabled=endpoints["private_dns"], open=False,
            )
        worker_sg = ec2.SecurityGroup.from_security_group_id(
            vpc, "LambdaConnections", worker_group.attr_group_id, mutable=False, allow_all_outbound=False,
        )
        return vpc, isolated, worker_sg

    def _log_group(self, construct_id: str) -> logs.LogGroup:
        return logs.LogGroup(self, construct_id, retention=logs.RetentionDays[self.config["logs"]["retention"]],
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
