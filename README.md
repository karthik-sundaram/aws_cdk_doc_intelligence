# Hospital Invoice Intelligence

The pipeline processes synthetic PDF invoices asynchronously in AWS and writes version-specific JSON results. Phase 3 puts both existing application Lambdas in isolated subnets without changing the invoice logic.

- [CDK stack](hospital_invoice_intelligence/hospital_invoice_intelligence_stack.py): infrastructure.
- [Lambda modules](invoice_lambda/): upload submission, completion, DynamoDB state, extraction and validation.
- [Tests](tests/unit/) and [sample PDFs](sample_invoices/).
- [Architecture and failure handling](ARCHITECTURE.md).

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

Use the existing CDK bootstrap in Ohio. Pause uploads and drain in-flight work before updating. Phase 3 should add network resources and update the existing Lambdas and execution policies in place. Do not proceed if the diff shows an unexpected replacement or deletion.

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

### Verify Phase 3 networking

After an approved deployment, wait for both functions to show Active/Successful. Check that they use the same VPC, two subnets, and worker security group. Verify all three endpoints are available and the gateway endpoints list both route tables.

~~~powershell
foreach ($functionName in @($stackOutputs.ProcessorFunctionName, $stackOutputs.CompletionFunctionName)) {
    aws lambda get-function-configuration --function-name $functionName --query '{State:State,Update:LastUpdateStatus,Network:VpcConfig}'
}
aws ec2 describe-vpc-endpoints --filters "Name=vpc-id,Values=$($stackOutputs.InvoiceVpcId)" --query 'VpcEndpoints[].{Service:ServiceName,State:State,Type:VpcEndpointType,PrivateDNS:PrivateDnsEnabled,Subnets:SubnetIds,RouteTables:RouteTableIds}'
~~~

### Upload and check results

After versioning is first enabled, [AWS recommends waiting 15 minutes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/versioning-workflows.html) before writes. Phase 1 objects with null version IDs are not processed automatically; re-upload the samples to create real versions.

~~~powershell
aws s3 cp ./sample_invoices/ "s3://$inputBucket/" --recursive --exclude '*' --include '*.pdf'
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
