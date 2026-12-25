# Phase 2 architecture

~~~mermaid
flowchart LR
    Upload[Upload PDF version] --> Input[(Existing input S3)]
    Input -->|ObjectCreated .pdf| Start[Initiator Lambda]
    Start -->|StartExpenseAnalysis| Textract[Asynchronous Textract]
    Start -->|Exhausted async delivery| StartDLQ[Initiator failure queue]
    Textract -->|Assumed publish role| SNS[Encrypted AmazonTextract SNS topic]
    SNS -->|Raw notification| Queue[Completion SQS]
    Queue --> End[Completion Lambda]
    Queue -->|5 receives| DLQ[Completion DLQ]
    End -->|GetExpenseAnalysis; Start on bounded retry| Textract
    End -->|Conditional JSON write| Output[(Existing output S3)]
    Start <--> Jobs[(DynamoDB job state)]
    End <--> Jobs
~~~

## Phase 3: isolated worker network

Both existing Lambda functions share a security group and two isolated /24 subnets in separate Ohio availability zones in a 10.0.0.0/16 VPC. DNS resolution and hostnames are enabled. There is no NAT, internet gateway, public subnet, default route, or custom network ACL.

| Caller or flow | Network path |
| --- | --- |
| Initiator and completion: Textract StartExpenseAnalysis; completion: GetExpenseAnalysis | The regional Textract hostname resolves to the interface endpoint through private DNS. The endpoint has an interface in each worker subnet and accepts HTTPS only from the worker security group. |
| Both workers: DynamoDB GetItem and PutItem | DynamoDB gateway endpoint on both route tables; worker HTTPS egress targets the AWS-managed DynamoDB prefix list. |
| Completion: S3 PutObject | S3 gateway endpoint on both route tables; worker HTTPS egress targets the AWS-managed S3 prefix list. |
| Textract reads the source S3 version and publishes through SNS/KMS | Service-side traffic, not through the worker VPC. Bucket policies do not require a source VPC endpoint. |
| S3 invokes Lambda; SNS delivers to SQS; Lambda polls SQS, routes async failures, and captures standard logs | AWS-managed operations, not SDK calls from worker code. No SQS, SNS, KMS, CloudWatch Logs, Lambda, or STS endpoint is required. |

Neither application security group has unrestricted outbound access. The worker group has no inbound rules. Security groups are stateful, so Textract replies require no endpoint egress rule. DNS uses the Amazon-provided VPC resolver.

The function IDs and application grants are unchanged. Each existing worker role gains only the [six EC2 permissions Lambda needs for Hyperplane ENIs](https://docs.aws.amazon.com/lambda/latest/dg/configuration-vpc.html), with the AWS-documented wildcard resource scope. A conditional deny blocks these actions when called by the function code. The scoped CloudWatch logging policy remains intact.

This network targets Ohio: the stack maps the region to its AWS-managed prefix-list IDs, not fixed CIDRs. EC2 advertised the Textract interface service and regional private DNS name in all three Ohio AZs; the installed CDK supports the Textract endpoint construct. Live processing still needs an integration test. Pause uploads and drain pending work before updating; initial Lambda VPC attachment can take several minutes. Future cross-region calls, public internet access, and new SDK services need a separate connectivity review.

At an assumed [PrivateLink rate](https://aws.amazon.com/privatelink/pricing/) of $0.01 per AZ-hour, two Textract endpoint interfaces add about **$14.60 per 730-hour month**, even when idle, plus $0.01/GB in the first data tier. Gateway endpoints have no additional endpoint charge. Existing Textract, KMS, and other service charges are separate.

## Resource inventory

| Resource | Design |
| --- | --- |
| Existing S3 buckets and trigger | Keep construct IDs and data. Enable input versioning in place; keep SSE-S3, HTTPS-only policies and public-access blocks. The existing S3 notification custom resource and invocation permission target the original Lambda, now the initiator. |
| Initiator Lambda | Existing function, role and log group IDs. Python 3.12, 256 MiB, 45-second timeout, two async retries, two-hour maximum event age and SQS failure destination. |
| Textract notification | Topic name begins with AmazonTextract, encrypted with a customer-managed KMS key; raw SNS delivery to SQS. |
| SQS | Standard completion queue (SSE-SQS, four-day retention, 720-second visibility = six times completion timeout); two separate encrypted failure queues with 14-day retention. |
| Completion Lambda | Python 3.12, 256 MiB, 120-second timeout; event-source batch size 1 and maximum concurrency 10. Both worker log groups retain logs seven days. |
| DynamoDB | On-demand, encrypted, single partition key doc_id, no GSI or scans. The table stores the source version, status, current/previous job ID during transition, attempt, retry count, revision, lease, timestamps, error code, and output location. |

## IAM relationships

| Caller | Permissions |
| --- | --- |
| CDK operator/bootstrap roles | File publishing and CloudFormation execution stay in existing CDK bootstrap roles. The notification custom-resource provider retains its separate deployment-time role. |
| S3 | Lambda resource policy allows invocation only from the input bucket ARN and stack account. |
| Initiator role | Reads input PDF versions, calls StartExpenseAnalysis, passes only the designated role to Textract, reads and conditionally puts items in the job table, writes to its log group, and sends to the initiation failure queue. |
| Textract publish role | Trusted by Textract with source account and regional Textract ARN conditions. Publishes only to the completion topic and can generate data keys/decrypt only with that topic's key. |
| SNS | Completion queue policy allows SendMessage from the designated topic ARN. SQS uses service-managed SSE, so the publisher and consumer need no SQS KMS grants. |
| Completion role | Consumes only the completion queue; reads and conditionally puts job records; calls GetExpenseAnalysis; writes only new result objects under results/by-document/ and to its own logs. On explicit transient failure it can also read the source PDF version, call StartExpenseAnalysis, and pass the same notification role. |

Textract Start/Get do not support resource-level permissions, so only these action names use Resource "*". The publish role's source ARN wildcard covers Textract job resources from the same region/account; job IDs do not exist when configuring the role.

## Identity and state transitions

1. Hash the input bucket, decoded object key, and exact S3 VersionId into doc_id. Textract receives that exact version and uses doc_id as JobTag. The worker uses a strongly consistent primary-key read and checks the stored JobId to reject stale notifications; no reverse lookup or eventually consistent index is required.
2. Register **SUBMITTING** with a conditional create. Every state update is a conditional write against the record's revision. The submission claim uses a lease longer than its invocation budget. Persist the notification channel, and derive ClientRequestToken from doc_id plus attempt number. Reclaim an expired lease and retry the same parameters/token when interrupted; the same token returns the original JobId within Textract's seven-day window. The application stops uncertain submission recovery at six days rather than risk a new job.
3. Persist JobId as **SUBMITTED** before returning. A completion notification that races this write retries an active lease; if the lease expires, it can also recover the original JobId via the same token.
4. Claim **PROCESSING** with a 150-second lease. Read authoritative Textract status and paginate with NextToken. Reuse extraction mapping and Decimal arithmetic. Merge fragments only for the same ExpenseIndex; do not combine distinct expenses into one invoice. Output retains the source version, job ID, raw extracted values/confidence, and arithmetic findings. PASS/FAIL/REVIEW are independent of pipeline state.
5. Write output with S3 If-None-Match: * to results/by-document/<doc_id>.json, then commit **COMPLETED**. If an earlier delivery already wrote the same object's result, a precondition failure allows the checkpoint without overwriting it. A crashed PROCESSING worker can be reclaimed after lease expiry. Keep the output prefix exclusive to this pipeline.
6. A recognized transient failed job moves back to **SUBMITTING** with a new attempt token (at most two resubmissions). The prior job ID remains available so its SQS message can resume an interrupted resubmission. Ignore stale notices after the next JobId is persisted. Partial, permanent, unclassified, or exhausted job failures are **FAILED**, with no business JSON.

## Retry and failure handling

| Situation | Behavior |
| --- | --- |
| Duplicate S3 event or concurrent claim | Conditional create/CAS permits one claim. Already submitted/terminal events are no-ops. Active claim conflicts retry instead of acknowledging a possibly interrupted delivery. |
| AWS throttling or transient SDK/API transport error | Standard SDK mode with exponential backoff/jitter and up to three attempts per request. Failed S3 async deliveries retry through Lambda then reach the initiator failure queue; failed completion deliveries reappear after visibility timeout and eventually reach the completion DLQ. |
| Completion or output write interrupted | Redelivery reclaims an expired lease. API failures are not business FAIL; the job remains retryable. An already committed S3 result is not replaced on replay. |
| Textract FAILED with explicitly transient error code/message | New Textract attempt, at most three submissions total; unknown messages are not presumed transient. |
| Textract PARTIAL_SUCCESS or unsupported document | Terminal pipeline failure; partial extraction is not silently validated. S3 access or configuration errors are diagnosable via failure queues rather than assumed to be permanent document failures. |
| Unversioned or malformed event | Reject through normal delivery retries/DLQ. Do not read a mutable latest object. |

## Limitations and operations

Delivery is at least once, not exactly once. One original version may make multiple Get calls or start a new Textract job after an explicit transient failure. Processing one version cannot overwrite another version's result. A missing notification or exhausted delivery needs operator investigation/replay; there is no scheduled reconciler. Textract JobIds/results expire after seven days; redrive promptly. Persisted state and object versions are not expired automatically. Large paginated responses must fit in the completion function's memory and runtime, and documents with multiple Textract expense indices are sent to business REVIEW instead of attempting per-invoice outputs. The samples are synthetic; live extraction accuracy and the semantics of multi-page invoices require deployment testing.
