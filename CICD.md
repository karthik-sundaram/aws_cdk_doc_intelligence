# Dev CI/CD runbook

~~~mermaid
flowchart LR
  PR[Trusted GitHub PR] --> CI[Standalone CodeBuild validation and advisory review]
  CI --> Status[GitHub required status]
  Main[Protected GitHub main] --> Source[CodeConnections source]
  Source --> Validate[Validate and synthesize]
  Validate -->|Tests, diff, security evidence and cloud assembly| Artifacts[(Private S3 artifacts)]
  Artifacts --> Review[Bedrock advisory review]
  Review -->|Report and commit/assembly receipt| Gate[Manual approval]
  Gate --> Deploy[Publish approved assets and update Dev app stack]
  Deploy --> Verify[Ten-invoice verification]
  Verify --> Artifacts
~~~

The separate delivery stack adds one V2 queued CodePipeline, five CodeBuild projects, six roles, a private SSE-S3 artifact bucket with 30-day expiration, seven-day build logs, and an optional new GitHub connection. No application resource is added or modified by installing the delivery stack. Build specs and the pinned CI dependency set are reusable. A rejected gate does not deploy. A verification failure stops the pipeline but does not roll back a completed Dev update.

## First-time setup (only after approval)

1. Confirm Python 3.12, the CDK CLI, AWS CLI and existing Dev bootstrap are available. The build projects use CodeBuild managed Linux Standard 7.0 with Python 3.12 and Node 22. The application stack must already exist with its CloudFormation execution role.
2. In [pipeline configuration](config/pipeline.yaml), confirm repo, reviewer model, retention, trust allowlist and compute. For an existing **Available** Ohio connection, set its ARN. Otherwise leave it null: the initial deployment creates a **Pending** connection and leaves the standalone PR webhook disabled.
3. After approval, use the command below to install the delivery stack. If CDK offers security approval, review the permissions before accepting. This is not the application deployment command.

~~~powershell
$env:AWS_REGION = 'us-east-2'
$env:AWS_DEFAULT_REGION = 'us-east-2'
$env:Path = "$PWD\.venv\Scripts;$env:Path"
$stack = 'HospitalInvoiceIntelligenceStack'
$outputs = @{}
aws cloudformation describe-stacks --stack-name $stack --query 'Stacks[0].Outputs' --output json |
    ConvertFrom-Json | ForEach-Object { $outputs[$_.OutputKey] = $_.OutputValue }
cdk deploy --app 'python pipeline_app.py' HospitalInvoiceDeliveryStack --require-approval broadening --parameters "InputBucketName=$($outputs.InputBucketName)" --parameters "OutputBucketName=$($outputs.OutputBucketName)" --parameters "JobTableName=$($outputs.JobTableName)"
~~~

4. In AWS Developer Tools **Connections**, complete the pending GitHub App authorization, restricting installation to this repository. Supply its available connection ARN in the pipeline configuration and update the delivery stack to enable the webhook. Record the ARN before updating: if using the initially created connection, retain it during the transition. The pipeline may have a failed initial Source execution while authorization is pending.
5. Run an allowlisted test PR and verify GitHub actually shows the status context **invoice-dev/pr-validation**. Configure GitHub branch protection for main to require pull requests, reviews, that exact status from the authorized integration, and up-to-date branches before merging. Disallow direct pushes/bypasses for normal contributors. Do not add a deployment credential to GitHub or to the PR project.

### PR trust boundary

PR builds run repository-controlled code. Only events against main from explicitly trusted GitHub sender IDs are accepted by the webhook. That filter is not proof of commit provenance: trusted maintainers must not retrigger or use manual builds for unreviewed fork code. Untrusted PRs are reviewed manually and must be vetted and moved to a trusted branch by a maintainer before this check receives any AWS credentials. Do not broaden the allowlist to accept arbitrary contributors. PR code can use its project's logs, connection integration, the exact Dev template read, and scoped reviewer model; it cannot access post-merge artifacts, assume bootstrap roles, deploy, or get production/invoice data through its role. Restrict manual CodeBuild invocations and project edits to trusted operators.

## Permissions and artifact lineage

| Identity | Can access | Cannot deploy |
| --- | --- | --- |
| CodePipeline | CodeConnections, restricted artifact bucket, and start/read status for its projects | No application stack update or bootstrap role assumption |
| PR validation | Read the exact Dev template, invoke the configured reviewer model, write its project logs, use the repository connection | No artifact-bucket, CloudFormation write or role assumption |
| Post-merge validation | Read Dev; create, inspect and clean up CDK diff change sets for the exact application stack; write preview templates and artifacts | No execute-change-set, stack deployment, role passing or bootstrap assumptions |
| AI review | Read pipeline inputs, invoke only the configured Ohio model and write the advisory artifact | No stack writes or AWS tools from the model |
| Deployment build | Read reviewed inputs; assume the existing Ohio CDK deploy and file-publishing roles for the approved CDK deployment | No direct CloudFormation write, pipeline update or role passing grants; assumed bootstrap roles are broader |
| Verification build | Read stack outputs, write synthetic PDFs under the test prefix, read the exact jobs table and result prefix, write test artifacts | No infrastructure deployment |

PR validation reads the deployed template using the PR role and runs template-only CDK diff. PR-controlled code never receives change-set, preview upload or bootstrap role permissions. For trusted post-merge validation, the pinned CDK CLI normally uses the deploy role and publishes the template even for a diff. To avoid giving validation deploy privileges, CDK instead receives a temporary preview copy of the assembly: unchanged template bytes, no bootstrap role references or Lambda asset publication, and only the template uploaded under the delivery bucket's preview prefix. The preview role can create only CDK-named change sets for the Dev application and that template URL, describe them, and let CDK delete them. It cannot execute them or pass a role. Strict change-set mode fails instead of silently downgrading. Nested stacks, transforms and macros are outside this preview path; review any such expansion of the trust boundary separately. Preview is not a live deployment, but CloudFormation does temporarily create a change-set record.

The restricted artifact bucket holds test results, the CDK diff, exact cloud assembly and a deterministic change inventory. IAM and network changes, additions, modifications, removals and CDK replacement markers are surfaced for approval rather than blocked by category. Essential security checks still reject public infrastructure paths, unsafe buckets, workers outside the VPC, transforms/hooks and delivery resources in the app. The reviewer receives bounded, allowlisted projections of architecture, configuration, templates, test results, diff and security findings; raw strings, secrets and instructions from the repo are not forwarded. Review failure blocks approval. Open the exact execution's **Validated** and **Reviewed** artifacts at the gate and inspect the commit, diff, change inventory and advisory report.

Deployment verifies the commit and approved assembly digest and refuses stale template baselines. It then runs standard CDK deployment from that same assembly: cdk deploy with the approved app directory, explicit Dev stack, exclusive selection and noninteractive approval. CDK publishes assets and handles its own CloudFormation deployment roles. The delivery stack is not in the approved application assembly. The deploy project may assume the exact existing qualifier-specific deploy and file-publishing roles, not the lookup role or execution role directly. The deploy role can create/execute change sets and pass the bootstrap CloudFormation execution role. A read-only inspection of the existing Ohio bootstrap showed that the execution role has **AdministratorAccess**. The assumed bootstrap roles are **not** intrinsically limited to one stack: explicit selection, protected main, restricted build start/update access and human approval are the controls. Use a dedicated, constrained bootstrap setup or separate account if that blast radius is unacceptable. Queued mode serializes pipeline deployments; avoid manual app changes during promotion.

UAT and Prod remain disabled. Future promotion should add target-specific accounts, roles and approval gates, and synthesize each target's environment-specific assembly from the **same approved source commit**. Review and bind each target assembly to that commit; do not reuse Dev region/account configuration or rebuild from a mutable branch reference.

## Failure diagnosis and teardown

- **Source/webhook:** check connection status, app installation scope and trusted sender ID. Check branch protection uses the observed status context.
- **Validate/review:** open CodeBuild logs and execution artifacts. A missing or incomplete advisory report fails the review. Check model access or timeout and rerun the pipeline rather than bypassing approval.
- **Deploy:** check CloudFormation events, the template precondition, approved digest and the existing bootstrap role trust and permissions. If Dev changed since validation, start a new execution.
- **Verify:** inspect the per-invoice results artifact and Completion logs. INV-103 is known to be input-blocked; INV-105–107 are known to invoke the model but reject the output. These exact outcomes are reported separately. Different fallbacks, timeouts, arithmetic drift and any new failures fail verification; improvement to the expected recommendation passes.
- **Teardown:** stop and drain pipeline executions, then destroy only HospitalInvoiceDeliveryStack. The artifact bucket is retained; export audit evidence and empty/delete it separately if desired. If GitHub authorization is no longer needed, delete the retained connection and revoke the repository's app access only after confirming no other projects rely on it. The invoice stack and CDK bootstrap remain untouched.

Cost estimate before free-tier allowances: approximately **$0.005 per Linux small build minute** and **$0.002 per chargeable V2 action minute**, plus artifact S3, CloudWatch logs and brief Bedrock advisory calls. For example, 100 build minutes and 100 chargeable action minutes cost about **$0.70**, before integration-test Textract and existing app usage. See [CodeBuild pricing](https://aws.amazon.com/codebuild/pricing/) and [CodePipeline pricing](https://aws.amazon.com/codepipeline/pricing/).
