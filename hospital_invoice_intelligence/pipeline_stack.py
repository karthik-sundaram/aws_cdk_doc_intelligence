from urllib.parse import quote

from aws_cdk import Aws, CfnOutput, CfnParameter, Duration, RemovalPolicy, Stack
from aws_cdk import aws_codebuild as cb, aws_codeconnections as connections, aws_codepipeline as cp
from aws_cdk import aws_codepipeline_actions as actions, aws_iam as iam, aws_logs as logs, aws_s3 as s3

APP_STACK = "HospitalInvoiceIntelligenceStack"
CHECK_CONTEXT = "invoice-dev/pr-validation"


class InvoicePipelineStack(Stack):
    def __init__(self, scope, construct_id, *, config, **kwargs):
        super().__init__(scope, construct_id, **kwargs)
        repo = config["github"]
        connection_settings = config["connection"]
        existing_connection = connection_settings["arn"]
        if existing_connection:
            connection = existing_connection
        else:
            resource = connections.CfnConnection(
                self, "GitHubConnection", connection_name=connection_settings["name"], provider_type="GitHub",
            )
            resource.apply_removal_policy(RemovalPolicy.RETAIN)
            connection = resource.attr_connection_arn
        CfnOutput(self, "ConnectionArn", value=connection)
        artifact_bucket = s3.Bucket(
            self, "Artifacts", encryption=s3.BucketEncryption.S3_MANAGED, enforce_ssl=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            lifecycle_rules=[s3.LifecycleRule(expiration=Duration.days(config["artifact_retention_days"]))],
            removal_policy=RemovalPolicy.RETAIN,
        )
        self.application = self.format_arn(service="cloudformation", resource="stack",
                                           resource_name=f"{APP_STACK}/*")
        self.build = config["build"]
        reviewer = config["reviewer"]
        model_arn = self.format_arn(
            service="bedrock", account="", resource="foundation-model", resource_name=reviewer["model_id"],
        )
        review_env = {
            "REVIEWER_MODEL": reviewer["model_id"], "REVIEWER_MAX_TOKENS": str(reviewer["max_tokens"]),
            "REVIEWER_TEMPERATURE": str(reviewer["temperature"]),
        }
        common = {"APPLICATION_STACK": APP_STACK,
                  "TARGET_ACCOUNT": self.account, "TARGET_REGION": self.region}
        build_opts = {**common, **review_env}
        actors = "|".join(repo["trusted_pr_actor_ids"])
        webhook = cb.FilterGroup.in_event_of(
            cb.EventAction.PULL_REQUEST_CREATED, cb.EventAction.PULL_REQUEST_UPDATED,
            cb.EventAction.PULL_REQUEST_REOPENED,
        ).and_base_ref_is("^refs/heads/main$").and_actor_account_is(f"^({actors})$")

        pr_role = self._role("PullRequestRole")
        self._allow(pr_role, ["cloudformation:GetTemplate", "cloudformation:DescribeStacks"], [self.application])
        self._allow(pr_role, ["bedrock:InvokeModel"], [model_arn])
        pr_connection_policy = iam.Policy(self, "PullRequestConnectionAccess", roles=[pr_role], statements=[
            iam.PolicyStatement(actions=[
                f"{prefix}:{action}"
                for prefix in ("codeconnections", "codestar-connections")
                for action in ("GetConnection", "GetConnectionToken", "UseConnection")
            ], resources=[connection]),
        ])
        # A new connection is PENDING until authorized. Enable the webhook only
        # on the second pass, using the now-active ARN in configuration.
        pr = cb.Project(
            self, "PullRequestValidation", project_name="invoice-dev-pr-validation",
            source=cb.Source.git_hub(owner=repo["owner"], repo=repo["repository"],
                                    webhook=bool(existing_connection),
                                    webhook_filters=[webhook] if existing_connection else None,
                                    report_build_status=True),
            role=pr_role, **self._project_options("PullRequest", {**build_opts, "PR_REVIEW": "true"}),
            build_spec=cb.BuildSpec.from_source_filename("buildspecs/validate.yml"),
        )
        pr_resource = pr.node.default_child
        pr_resource.add_property_override("Source.Auth", {"Type": "CODECONNECTIONS", "Resource": connection})
        pr_resource.add_property_override("Source.BuildStatusConfig", {"Context": CHECK_CONTEXT})
        pr.node.add_dependency(pr_connection_policy)

        pipeline_role = self._role("OrchestrationRole", "codepipeline.amazonaws.com")
        pipeline = cp.Pipeline(
            self, "Delivery", role=pipeline_role, artifact_bucket=artifact_bucket,
            pipeline_type=cp.PipelineType.V2, execution_mode=cp.ExecutionMode.QUEUED,
            use_pipeline_role_for_actions=True, restart_execution_on_update=False,
        )
        self._connection(pipeline_role, connection)
        source = cp.Artifact("Source")
        validated = cp.Artifact("Validated")
        reviewed = cp.Artifact("Reviewed")
        verification = cp.Artifact("Verification")
        pipeline.add_stage(stage_name="Source", actions=[actions.CodeStarConnectionsSourceAction(
            action_name="Main", owner=repo["owner"], repo=repo["repository"], branch=repo["branch"],
            connection_arn=connection, output=source, variables_namespace="Revision",
        )])

        validate = self._project("Validate", "validate", {**common, "PREVIEW_BUCKET": artifact_bucket.bucket_name})
        self._allow(validate.role, ["cloudformation:GetTemplate", "cloudformation:DescribeStacks"], [self.application])
        self._allow(validate.role, ["cloudformation:CreateChangeSet"], [self.application], conditions={
            "StringLike": {
                "cloudformation:ChangeSetName": "cdk-diff-change-set-*",
                "cloudformation:TemplateUrl":
                    f"https://{artifact_bucket.bucket_name}.s3.{self.region}.amazonaws.com/preview/*.json",
            },
        })
        self._allow(validate.role, ["cloudformation:DescribeChangeSet", "cloudformation:DeleteChangeSet",
                                    "cloudformation:DescribeStackEvents"], [self.application])
        review = self._project("Review", "review", review_env)
        self._allow(review.role, ["bedrock:InvokeModel"], [model_arn])
        deploy = self._project("Deploy", "deploy", common)
        self._allow(deploy.role, ["cloudformation:DescribeStacks", "cloudformation:GetTemplate"], [self.application])
        self._allow(deploy.role, ["sts:AssumeRole"], [
            self.format_arn(service="iam", region="", resource="role",
                            resource_name=f"cdk-hnb659fds-{kind}-role-{self.account}-{self.region}")
            for kind in ("deploy", "file-publishing")
        ])

        verify = self._project("Verify", "verify", common)
        self._allow(verify.role, ["cloudformation:DescribeStacks"], [self.application])
        targets = {name: CfnParameter(self, name, allowed_pattern=r"[a-zA-Z0-9._-]+").value_as_string
                   for name in ("InputBucketName", "OutputBucketName", "JobTableName")}
        self._allow(verify.role, ["s3:PutObject"], [
            f"arn:{Aws.PARTITION}:s3:::{targets['InputBucketName']}/phase4-evaluation/INV-*.pdf",
        ])
        self._allow(verify.role, ["s3:GetObject"], [
            f"arn:{Aws.PARTITION}:s3:::{targets['OutputBucketName']}/results/by-document/*",
        ])
        self._allow(verify.role, ["dynamodb:GetItem"], [
            self.format_arn(service="dynamodb", resource="table", resource_name=targets["JobTableName"]),
        ])

        revision = {"EXPECTED_COMMIT": cb.BuildEnvironmentVariable(value="#{Revision.CommitId}")}
        for stage, project, primary, secondary, out in (
            ("Validate", validate, source, [], [validated]),
            ("AIReview", review, source, [validated], [reviewed]),
        ):
            pipeline.add_stage(stage_name=stage, actions=[actions.CodeBuildAction(
                action_name=stage, project=project, input=primary, extra_inputs=secondary,
                outputs=out, environment_variables=revision,
            )])
        pipeline.add_stage(stage_name="Approval", actions=[actions.ManualApprovalAction(
            action_name="ApproveExactCommit",
            additional_information="Review commit #{Revision.CommitId}, the Validated diff/security/tests "
                                   "and the Reviewed advisory report, then approve this execution.",
        )])
        for stage, project, primary, secondary, out in (
            ("Deploy", deploy, validated, [reviewed], []),
            ("Verify", verify, source, [validated, reviewed], [verification]),
        ):
            pipeline.add_stage(stage_name=stage, actions=[actions.CodeBuildAction(
                action_name=stage, project=project, input=primary, extra_inputs=secondary,
                outputs=out, environment_variables=revision,
            )])
        CfnOutput(self, "PipelineName", value=pipeline.pipeline_name)
        CfnOutput(self, "PullRequestProjectName", value=pr.project_name)
        CfnOutput(self, "ArtifactBucketName", value=artifact_bucket.bucket_name)

    def _role(self, name, service="codebuild.amazonaws.com"):
        return iam.Role(self, name, assumed_by=iam.ServicePrincipal(service))

    @staticmethod
    def _allow(role, permissions, resources, **kwargs):
        role.add_to_principal_policy(iam.PolicyStatement(actions=permissions, resources=resources, **kwargs))

    def _connection(self, role, connection):
        self._allow(role, ["codeconnections:UseConnection", "codestar-connections:UseConnection"], [connection])
        self._allow(role, ["codeconnections:GetConnection", "codestar-connections:GetConnection"], [connection])

    def _project_options(self, name, values):
        log_group = logs.LogGroup(self, f"{name}Logs", retention=logs.RetentionDays.ONE_WEEK,
                                  removal_policy=RemovalPolicy.DESTROY)
        return {
            "environment": cb.BuildEnvironment(build_image=cb.LinuxBuildImage.STANDARD_7_0,
                compute_type=cb.ComputeType[self.build["compute"]], privileged=False),
            "timeout": Duration.minutes(self.build["timeout_minutes"]),
            "logging": cb.LoggingOptions(cloud_watch=cb.CloudWatchLoggingOptions(log_group=log_group)),
            "environment_variables": {key: cb.BuildEnvironmentVariable(value=value) for key, value in values.items()},
        }

    def _project(self, name, spec, values):
        prefix = "reports/" if spec == "deploy" else ""
        return cb.PipelineProject(
            self, name, role=self._role(f"{name}Role"), **self._project_options(name, values),
            build_spec=cb.BuildSpec.from_source_filename(f"{prefix}buildspecs/{spec}.yml"),
        )
