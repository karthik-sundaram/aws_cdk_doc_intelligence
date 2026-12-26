# Hospital Invoice Intelligence

The pipeline processes synthetic PDF invoices asynchronously in AWS and writes version-specific JSON results. Phase 3 puts both existing application Lambdas in isolated subnets without changing the invoice logic.

- [CDK stack](hospital_invoice_intelligence/hospital_invoice_intelligence_stack.py): infrastructure.
- [Lambda modules](invoice_lambda/): upload submission, completion, DynamoDB state, extraction and validation.
- [Tests](tests/unit/) and [sample PDFs](sample_invoices/).
- [Architecture and failure handling](ARCHITECTURE.md).
- [Phase 4 infrastructure, evaluation matrix, and costs](PHASE4.md).

## Local setup and verification

From the project directory in PowerShell with uv, Node.js, the CDK CLI, and AWS CLI installed:

~~~powershell
if (-not (Test-Path .venv)) { uv venv --python 3.12 }
$env:Path = "$PWD\.venv\Scripts;$env:Path"
uv pip install --python .venv/Scripts/python.exe -r requirements.txt -r requirements-dev.txt
python -m pytest -q
cdk synth --no-lookups
~~~

Tests mock AWS clients, including Textract; they do not require AWS credentials.

## Deploy and test only after approval

Use the existing CDK bootstrap in Ohio. Pause uploads and drain in-flight work before updating. Phase 4 adds the Bedrock Runtime endpoint, guardrail/version and application profile. Review the VPC, execution policy, queue visibility and Lambda updates in place; stop on any unexpected replacement or deletion.

~~~powershell
$env:AWS_REGION = 'us-east-2'
$env:AWS_DEFAULT_REGION = 'us-east-2'
$stack = 'HospitalInvoiceIntelligenceStack'

aws sts get-caller-identity
cdk diff $stack --no-lookups --method=template
cdk deploy $stack --require-approval broadening

$stackOutputs = @{}
aws cloudformation describe-stacks --stack-name $stack --query 'Stacks[0].Outputs' --output json |
    ConvertFrom-Json | ForEach-Object { $stackOutputs[$_.OutputKey] = $_.OutputValue }
$inputBucket = $stackOutputs.InputBucketName
$outputBucket = $stackOutputs.OutputBucketName
aws s3api get-bucket-versioning --bucket $inputBucket
~~~

The default model is Ohio-local. Override settings where needed with CDK parameters ReviewModelId, ReviewTemperature, ReviewMaxTokens, and ReviewNativeSchema; reverify model capability and availability before switching. Updating the model may replace the Phase 4 application profile.

### Verify private networking

After an approved deployment, wait for both functions to show Active/Successful. Check that they use the same VPC, two subnets, and worker security group. Verify all four endpoints are available and the gateway endpoints list both route tables.

~~~powershell
foreach ($functionName in @($stackOutputs.ProcessorFunctionName, $stackOutputs.CompletionFunctionName)) {
    aws lambda get-function-configuration --function-name $functionName --query '{State:State,Update:LastUpdateStatus,Network:VpcConfig}'
}
aws ec2 describe-vpc-endpoints --filters "Name=vpc-id,Values=$($stackOutputs.InvoiceVpcId)" --query 'VpcEndpoints[].{Service:ServiceName,State:State,Type:VpcEndpointType,PrivateDNS:PrivateDnsEnabled,Subnets:SubnetIds,RouteTables:RouteTableIds}'
~~~

### Run the ten-invoice live evaluation

This uploads synthetic PDFs under phase4-evaluation/, creates new input versions, and incurs AWS charges. Run only after deployment approval. The script prints pass/fail per invoice rather than contents.

~~~powershell
uv pip install --python .venv/Scripts/python.exe 'boto3[crt]'
$env:PYTHONPATH = "$PWD\invoice_lambda"
python scripts/phase4_live.py --run-live --stack $stack
~~~

Inspect the Completion log's ai_review events and the HospitalInvoiceIntelligence/Bedrock CloudWatch metric namespace. Guardrail or local rejections must have invoked=false. For ordinary Phase 2 checks, use the manual steps below.

### Upload and check results manually

After versioning is first enabled, [AWS recommends waiting 15 minutes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/versioning-workflows.html) before writes. Phase 1 objects with null version IDs are not processed automatically; re-upload the samples to create real versions.

~~~powershell
if ([string]::IsNullOrWhiteSpace($inputBucket)) {
    throw 'Input bucket is unset. Load the CloudFormation stack outputs above in this PowerShell session.'
}
aws s3 cp ./sample_invoices/ "s3://$inputBucket/" --recursive --exclude '*' --include 'INV-10[1-4].pdf'
aws s3 ls "s3://$outputBucket/results/by-document/" --recursive

# Paste an object key from the listing, including its results/by-document/ prefix.
$resultKey = 'results/by-document/<document-id>.json'
aws s3 cp "s3://$outputBucket/$resultKey" -
$docId = [IO.Path]::GetFileNameWithoutExtension($resultKey)
aws dynamodb get-item --table-name $stackOutputs.JobTableName --consistent-read --key "doc_id={S=$docId}"
~~~

Match results to samples using the JSON's source key (and version ID). With accurate Textract extraction: INV-101 **PASS**, INV-102 **FAIL** ($10 discrepancy), INV-103 **REVIEW**, INV-104 **PASS**. All four should be **COMPLETED** in DynamoDB, regardless of the business verdict. Phase 1 output JSON is unchanged under its original prefix. Uploading the same file again to the same key creates a **new version** and a second result; a duplicate notification for the same version does not.

## Troubleshooting

Check both log groups and failure queues after the smoke test. A runtime connection timeout can indicate a missing gateway route, a security group or prefix-list mismatch, or disabled Textract private DNS. An S3 access error returned by Textract instead points to the source version or service-side permissions.

~~~powershell
aws logs tail $stackOutputs.ProcessorLogGroupName --since 30m
aws logs tail $stackOutputs.CompletionLogGroupName --since 30m
foreach ($queueUrl in @($stackOutputs.CompletionQueueUrl, $stackOutputs.CompletionDeadLetterQueueUrl,
                        $stackOutputs.InitiatorFailureQueueUrl)) {
    aws sqs get-queue-attributes --queue-url $queueUrl --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible
}
~~~

- A stuck **SUBMITTING** record: check the initiator logs/failure queue and the submission window. Its failure destination receives a Lambda invocation envelope; use its requestPayload as the original event only after correcting the error.
- A stuck **SUBMITTED** record: check Textract's notification-role trust, permissions on the encrypted SNS topic/key, and SNS delivery to the queue. Inspect completion errors and the DLQ before replaying. The completion DLQ body is the raw Textract notice; redrive it to the completion queue after fixing the cause and while Textract results are still available. Repeated receive without successful processing can consume the message's receive budget.
- **FAILED** means no trustworthy complete extraction was available. Check the DynamoDB error code. **COMPLETED** plus JSON **FAIL** or **REVIEW** is not a pipeline failure. No invoice text or source keys are logged; correlate using the hashed document ID.

## Cleanup

Pause uploads, drain in-flight work, and save any results or DLQ messages needed for diagnosis. The application stack, table, queues, and log groups are disposable; preserve the bootstrap stack. Empty the output bucket (including older Phase 1 results if no longer needed). For the input bucket, delete **all object versions and delete markers**; a normal recursive S3 remove only adds delete markers on a versioned bucket.

~~~powershell
aws s3 rm "s3://$outputBucket/" --recursive
$entries = aws s3api list-object-versions --bucket $inputBucket --output json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'Could not list input versions' }
foreach ($entry in (@($entries.Versions) + @($entries.DeleteMarkers))) {
    if ($null -ne $entry) {
        aws s3api delete-object --bucket $inputBucket --key $entry.Key --version-id $entry.VersionId
        if ($LASTEXITCODE -ne 0) { throw 'Could not delete input version' }
    }
}
cdk destroy $stack
~~~

Destroy schedules deletion of the SNS encryption key. Use the S3 console's **Empty** action instead of the loop for bulk cleanup if preferred.

## Estimated cost

Phase 3 adds about **$14.60 per 730-hour month** for the Textract interface endpoint across two AZs at $0.01/AZ-hour, plus data processing (about $0.01/GB in the first tier). S3 and DynamoDB gateway endpoints have no endpoint fee. See [AWS PrivateLink pricing](https://aws.amazon.com/privatelink/pricing/); the interface endpoint incurs hourly charges even when the pipeline is idle.

Four single-page analyses at an assumed [$0.01/page](https://aws.amazon.com/textract/pricing/) cost about **$0.04**, before credits or retries; verify the regional price in Ohio. A [customer-managed KMS key](https://aws.amazon.com/kms/pricing/) adds about **$1/month prorated** while active, plus negligible request charges at this volume. The first two rotations can add key-version charges if the stack is kept long term. With four uploads, one completion each and small files, baseline Lambda, SNS, SQS, DynamoDB, CloudWatch and S3 usage should be cents or less; SQS idle polling, repeated analysis, retained versions and table growth can add to this. This is not a spending cap.

## Environment configuration (V1)

The [Dev YAML](config/dev.yaml) is the source for CDK defaults: AWS target, isolated VPC/subnets/endpoints, worker resources and concurrency, queue settings, processing leases and SDK retries, Bedrock settings, guardrail policy and log retention. The loader rejects missing, duplicate or unknown keys, invalid values, and unsafe timing combinations. CDK passes runtime settings as Lambda environment variables; runtime code does not read YAML. Leave secrets out of these files. IDs and ARNs created by CloudFormation continue to be resolved from CDK resource references.

This app deploys **Dev only**. Dev is the default; you can make it explicit with `cdk synth -c environment=dev --no-lookups` or PowerShell `$env:INVOICE_ENV = 'dev'`. The app rejects non-Dev selections (including the `env` context alias) and checks the AWS account and region supplied by CDK against Dev. Use the repository CDK app, not a saved assembly, for deployment so that these checks run. This is an app-level safeguard, not an account-level deployment policy.

The existing Bedrock CloudFormation parameters remain compatible; YAML supplies their defaults. Explicit parameter values on the deployed stack can take precedence. AI defaults to enabled. In a fresh isolated environment, disable both `ai.enabled` and `vpc.endpoints.bedrock_runtime` to omit Bedrock resources and keep deterministic processing. Changing these switches on a deployed AI-enabled stack would remove its Bedrock resources: review the diff before any such change. Increase the guardrail policy revision when changing its settings to publish a new version.

[UAT](config/uat.yaml) and [Prod](config/prod.yaml) are placeholders that currently mirror Dev; the loader can validate them, but the CDK app will not deploy them. When enabling those environments, use distinct accounts and stack names, bootstrap each target deliberately, and configure separate deployment roles and approvals. Typically customize account/region, ownership and subnet layout, regional endpoint support, quotas/concurrency and queue limits, log retention, model and PII policy. Provision and verify region-specific AWS-managed prefix lists before enabling a new region; their IDs are deliberately kept out of YAML. Compare each environment's template and verify the pipeline on synthetic invoices before promotion.

## Monitoring and alerts (Phase 5A)

After approved deployment, open CloudWatch **Dashboards** in Ohio and select the dashboard named by the **MonitoringDashboardName** stack output. Its three sections show Lambda health, queue and DynamoDB health, and existing Bedrock metrics. **OperationalAlertsTopicArn** identifies the separate SNS topic for alarms; Textract completion notifications are unchanged.

| Alarm | Default evaluation | What to check |
| --- | --- | --- |
| Initiator / Completion errors | Sum ≥3 in one 5-minute period, per function | Function logs and recent retry/failure events |
| Initiator / Completion throttles | Sum ≥1 in each of three consecutive 1-minute periods | Function concurrency, queue backlog, and regional limits |
| Initiator failures / Completion DLQ | Maximum ≥1 visible message in one minute, per queue | Failure metadata; investigate before redriving |
| Completion queue oldest age | Maximum >300 seconds in one minute | Completion throughput and repeated processing failures |
| AI inference fallback rate | >10% in a 5-minute period with ≥20 invocation attempts | AI diagnostics and service failures |
| Bedrock inference latency | Average >5,000 ms in each of three consecutive 1-minute periods | Bedrock latency, retries, and token counts |

Missing data is not breaching. Sustained alarms require every configured period to breach. The **Fallbacks** count still includes pre-inference failures; the rate instead uses a log-derived count of records where both **Invocations = 1** and **Fallbacks = 1**, divided by the existing EMF invocation attempts for the same period. The chart shows zero for windows with no invocations; the alarm additionally suppresses low-volume windows. The filter counts only logs arriving after deployment. Existing EMF metrics are undimensioned and should not be shared with another stack in the same account and region without revisiting metric isolation.

To opt into email, set **monitoring.alert_email** in [Dev configuration](config/dev.yaml) before deployment, then click **Confirm subscription** in the SNS email. A null address creates no subscription. Thresholds, evaluation windows, and monitoring enablement are defined in the same configuration. The chart and two AI alarms are omitted when AI is disabled.

To verify delivery after confirmation, choose a test window and confirm the Dev initiator errors alarm is **OK** and actions are enabled. Then temporarily change its state:

~~~powershell
aws cloudwatch set-alarm-state --region us-east-2 --alarm-name "$stack-InitiatorErrors" --state-value ALARM --state-reason 'Planned Dev notification test'
~~~

Check the alarm's **History** and the subscribed inbox. CloudWatch reevaluates the metric and resets this temporary state automatically. This tests CloudWatch-to-SNS delivery without submitting an invoice.

Phase 5A adds one dashboard, nine standard alarms, one log metric filter, and the operational SNS topic with its publish policy and optional subscription. No existing runtime roles or resources are changed. Budget about **$4.30/month** at [CloudWatch list rates](https://aws.amazon.com/cloudwatch/pricing/) before free-tier allowances: $3 for the dashboard, about $1 for ten alarm metric evaluations (the math alarm watches two metrics), and $0.30 for the derived metric. SNS deliveries and any dashboard/query activity are additional usage. Existing metrics and log ingestion are not new costs.

## Phase 5B: Dev CI/CD

See [the CI/CD runbook](CICD.md) for the separate pipeline stack, GitHub connection and branch protection, artifact review, Dev approval, and teardown. The invoice stack is not self-mutating. The pipeline only deploys to the existing Dev application stack and does not deploy itself.
