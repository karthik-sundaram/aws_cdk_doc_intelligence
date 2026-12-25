# Hospital Invoice Intelligence

Phase 1 is a serverless learning project: upload a synthetic, single-page PDF to S3, extract invoice data with synchronous Textract AnalyzeExpense, validate the arithmetic, and read the JSON result from a separate bucket.

## Repository layout

- [app.py](app.py) and [the CDK stack](hospital_invoice_intelligence/hospital_invoice_intelligence_stack.py): infrastructure.
- [invoice_lambda/](invoice_lambda/): Lambda handler, Textract extraction, and Decimal validation.
- [tests/unit/](tests/unit/): mocked application tests and CDK assertions.
- [sample_invoices/](sample_invoices/): four single-page synthetic PDFs.
- [ARCHITECTURE.md](ARCHITECTURE.md): data flow, IAM and trade-offs.

## Local setup and checks

From the project directory in PowerShell, with Python 3.12, uv, Node.js, the CDK CLI and AWS CLI available:

~~~powershell
# Only create the venv if the existing one is missing.
if (-not (Test-Path .venv)) { uv venv --python 3.12 }
$env:Path = "$PWD\.venv\Scripts;$env:Path"
uv pip install --python .venv/Scripts/python.exe -r requirements.txt -r requirements-dev.txt
python -m pytest -q
cdk synth --no-lookups
~~~

The tests do not use AWS credentials or make AWS API calls. The Lambda runtime supplies boto3; local tests replace the AWS clients. To compare against a deployed stack without creating a CloudFormation change set, use the diff command below.

## Deploy and exercise the stack (only after approval)

Use the existing bootstrap in us-east-2; do not re-bootstrap. Confirm the identity before deploying:

~~~powershell
$env:AWS_REGION = 'us-east-2'
$env:AWS_DEFAULT_REGION = 'us-east-2'
$stack = 'HospitalInvoiceIntelligenceStack'
aws sts get-caller-identity
cdk diff $stack --no-lookups --no-change-set
cdk deploy $stack --require-approval broadening
~~~

Read the stack outputs, then upload the four examples:

~~~powershell
$stackOutputs = @{}
aws cloudformation describe-stacks --region us-east-2 --stack-name $stack --query 'Stacks[0].Outputs' --output json |
    ConvertFrom-Json | ForEach-Object { $stackOutputs[$_.OutputKey] = $_.OutputValue }
$inputBucket = $stackOutputs.InputBucketName
$outputBucket = $stackOutputs.OutputBucketName
aws s3 cp ./sample_invoices/ "s3://$inputBucket/" --recursive --exclude '*' --include '*.pdf' --region us-east-2
~~~

S3 invokes Lambda asynchronously, so allow time for the JSON objects to appear. Inspect the results and logs:

~~~powershell
aws s3 ls "s3://$outputBucket/results/" --recursive --region us-east-2
aws s3 cp "s3://$outputBucket/results/by-key/INV-102.pdf.json" - --region us-east-2
aws logs tail $stackOutputs.ProcessorLogGroupName --since 15m --region us-east-2
~~~

Expected statuses with accurate extraction: INV-101 PASS; INV-102 FAIL (stated total $10 high); INV-103 REVIEW (missing total); INV-104 PASS (explicit zero shipping and comma-formatted amounts). Compare the extracted fields with the PDFs before interpreting the statuses. Mocked tests do not measure Textract accuracy.

## Cleanup

Stop uploads, let in-flight processing finish, and download any results you want to keep. These commands permanently delete both buckets' contents and then remove the application stack and its log group. They do not remove the existing CDKToolkit stack or bootstrap assets.

~~~powershell
aws s3 rm "s3://$inputBucket/" --recursive --region us-east-2
aws s3 rm "s3://$outputBucket/" --recursive --region us-east-2
cdk destroy $stack
~~~

## Cost

For four single-page files and one successful analysis per file, budget about **$0.04 before credits and taxes**, using $0.01/page as an estimate from [AWS's Analyze Expense pricing example](https://aws.amazon.com/textract/pricing/). Verify Ohio pricing before deployment. At 256 MiB and three seconds per Lambda invocation, four invocations use about 3 GB-seconds; with under 1 MiB of stored data and logs and a handful of requests, the other usage should be well under one cent. See [Lambda](https://aws.amazon.com/lambda/pricing/), [S3](https://aws.amazon.com/s3/pricing/), and [CloudWatch](https://aws.amazon.com/cloudwatch/pricing/) pricing. Retries/reuploads can repeat billed analyses. Do not assume the configured $20 threshold is a hard cap if it is an AWS Budget alert.
