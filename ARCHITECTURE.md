# Phase 1 architecture

~~~mermaid
flowchart LR
    Operator -->|Upload single-page PDF| Input[(Private input S3 bucket)]
    Input -->|ObjectCreated: .pdf| Lambda[Python 3.12 Lambda]
    Lambda -->|AnalyzeExpense with bucket and key| Textract[Amazon Textract]
    Textract -->|Read source object with caller authorization| Input
    Textract -->|Fields and confidence| Lambda
    Lambda -->|Parse and validate with Decimal| Lambda
    Lambda -->|Write JSON| Output[(Private output S3 bucket)]
    Lambda -->|Processing metadata| Logs[CloudWatch Logs]
~~~

## Infrastructure and dependencies

The Python CDK stack generates two S3 buckets with SSE-S3 and full public access blocks, plus HTTPS-only bucket policies. It packages the Lambda source as a bootstrap S3 asset and creates a function (256 MiB, 120-second timeout), an execution role and policy, and a seven-day CloudWatch log group. Stack outputs expose both bucket names, the function name and the log group.

CDK's S3 notification construct creates a bucket notification custom resource, its provider Lambda and a separate deployment-time provider role. This sets the notification after the processor's invoke permission exists and avoids a dependency cycle between the function and input bucket. No queue or database is used. Buckets are removed only when empty; the stack does not include an automatic object-deletion provider.

## IAM permission flow

| Identity | Action and authorization |
| --- | --- |
| CDK operator and bootstrap roles | In the standard CDK bootstrap, the operator assumes the deployment and file publishing roles; the latter uploads source assets to bootstrap S3. The deployment role submits the stack and passes the CloudFormation execution role. The existing CDKToolkit stack is reused. |
| CloudFormation | Assumes the bootstrap execution role via its trust policy to create/update stack resources and pass the processor/provider runtime roles to Lambda. |
| CDK notification provider | A separate Lambda role lets the provider configure S3 bucket notifications during stack operations. It does not process invoices. |
| S3 | Invokes the processor asynchronously via a Lambda resource policy restricted to the input bucket ARN and stack account. |
| Lambda service and processor | Lambda assumes the processor role via its Lambda service trust policy. The role authorizes synchronous Textract AnalyzeExpense and the input .pdf object read used by Textract, output PutObject under results/, and CloudWatch stream creation/writes only for the processor log group. AnalyzeExpense requires Resource "*" because it has no resource-level authorization; no other Textract actions are granted. |
| Operator after deployment | The operator's own identity needs the permissions to upload samples, read results and logs, and empty the buckets during cleanup. |

Trust policies identify who can assume a role. Identity policies grant API actions to the assumed role. Resource policies control access to a resource directly (for example, allowing S3 to invoke Lambda or denying insecure transport to the buckets).

## Extraction and validation

The handler URL-decodes each event key and passes the source S3 reference to Textract. The parser maps normalized summary fields and all line item groups, preserves detected text and confidence, and uses the highest-confidence detection for repeated field types. It uses explicit currency or unambiguous summary currency metadata when available and does not infer it from a dollar sign. It does not combine multiple invoices into one record.

Validation uses Decimal and an inclusive $0.01 tolerance. Calculated subtotal sums stated line amounts, and calculated total uses the stated subtotal, shipping and applicable tax so the checks can find independent discrepancies. A missing shipping charge is not treated as zero. Missing tax contributes nothing for this tax-free dataset but remains null in the extracted fields. Arithmetic inputs are required for their checks; vendor, identifiers, date, currency and descriptions are captured when available, not required for an arithmetic PASS. A confirmed discrepancy takes precedence over missing data; every check is retained. Discrepancy is stated minus calculated. Results use strings for exact decimal values.

API failures are processing errors, not invoice statuses. The handler logs safe metadata, continues processing other records in the batch and raises a sanitized error if any record failed. A retry can reprocess successful records. An empty or unusable extraction can return REVIEW, with no fabricated subtotal or total. Output keys are results/by-key/<source-key>.json, or a deterministic SHA-256 key in results/by-hash/ if the full output key exceeds the S3 key limit.

## Limits and Phase 2

- Single-page PDFs with a lowercase .pdf suffix only. Unsupported documents may be rejected by Textract; the app does not preflight PDFs or split pages.
- Synthetic USD invoices and US-style numbers only. No currency conversion, tax inference, credit memo rules, or confidence threshold. Arithmetic PASS is not proof of extraction accuracy or invoice authenticity.
- S3 events can duplicate or arrive out of order. Output overwrites prevent duplicate files, not duplicate billing. An upload that overwrites a source key before processing may make an earlier event read the newer object.
- Use synthetic inputs only for this learning phase. Outputs include extracted invoice data even though logs omit it. Production would need retention, access and data-handling decisions plus failure alarms.
- Phase 2: object versioning and event-aware idempotency, explicit retry/backpressure and failure routing, asynchronous multipage analysis, and extraction-quality monitoring based on annotated examples.
