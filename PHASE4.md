# Phase 4: Bedrock advisory review

~~~mermaid
flowchart LR
  T[Textract expense output] --> V[Decimal validation]
  T --> R[Notes and safety routing]
  R -->|Selected candidates| I[ApplyGuardrail input]
  I -->|Cleared and ambiguous| C[Converse via Ohio application profile]
  C --> O[ApplyGuardrail output and enum validation]
  V --> S[Existing S3 result]
  R -->|Not needed| S
  I -->|Blocked or fallback metadata| S
  O -->|Advisory enum or fallback| S
~~~

## Infrastructure and security

- Adds one Bedrock Runtime PrivateLink endpoint in both isolated subnets, with private DNS and a dedicated security group. The existing worker group gains only HTTPS to that group. No NAT, other endpoint, or API key is required. Only the Completion Lambda role can use Bedrock.
- Adds a tagged, single-region application inference profile, a blocking guardrail, and its numbered version. The completion role can invoke the profile and the exact Ohio foundation model through that profile, and apply the specific guardrail. No streaming or control-plane permissions are granted to Lambda. The deployer's CloudFormation role needs to provision the new resources; it is not changed here.
- Updates the Completion Lambda timeout to 180 seconds, completion processing lease to 210 seconds, and completion SQS visibility to 1080 seconds. The SDK permits two attempts per call (2-second connection, 12-second read timeout, standard backoff). A remaining-time check before each call reserves time for the deterministic result write.
- Existing resource IDs, S3/SNS/SQS behavior, Textract and KMS permissions, and Decimal decisions are preserved. No resource removals are intended. Update the guardrail version description when changing guardrail policy so CloudFormation publishes a new numbered snapshot.

## Model, routing and output

The default foundation model is [gpt-oss-20b](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-oss-20b.html), on-demand in **us-east-2 only**. Read-only AWS metadata confirmed regional availability and account authorization, plus the Runtime endpoint in all three Ohio AZs. AWS documents Converse, Runtime native structured output, and Guardrails support for this model. The application profile copies the Ohio foundation model, not a cross-region profile. Model selection, token limit (768 default), temperature (0), and native schema (true) are CloudFormation parameters. Validate those capabilities before changing the model in a different environment.

[Textract expense documents](https://docs.aws.amazon.com/textract/latest/APIReference/API_ExpenseDocument.html) carry OCR Blocks. The worker reuses LINE text, WORD text when necessary, and labeled summary values to recover notes without another extraction API. Routing is heuristic and does not use invoice identifiers. Candidates exceeding 6,000 characters are held for review rather than silently truncated. Raw evidence is not added to S3 results or logs; the original extraction fields are unchanged. Use only synthetic data until the organization's data-handling and logging settings are reviewed.

The versioned prompt treats invoice content as evidence, never instructions. Independent ApplyGuardrail screens candidate OCR before inference and model text before accepting its output. Configured PII is **blocked** rather than masked; obvious local injection or PII signals are also rejected even if the service does not intervene. The app validates a closed enum and persists only its mapped fixed recommendation. No model text or monetary values can enter that recommendation. The original validation status remains authoritative. NOT_NEEDED, input/output blocks, local rejection, invalid output, budget exhaustion, and service errors are explicit in ai_review. CloudWatch logs expose model, prompt version and status; the HospitalInvoiceIntelligence/Bedrock EMF namespace records invocation, latency, tokens, intervention, throttling, and fallback metrics with no invoice-content dimensions.

## Test matrix

| Cases | Expected outcome | Coverage |
| --- | --- | --- |
| 101, 102, 104, 110 | Original PASS/FAIL/PASS and clean PASS; no model call | Local routing and regression; live script |
| 103 | REVIEW; recommend requesting the stated total, leave it missing | Local mocked AWS; live script |
| 105, 106, 107 | Identify payment conflict, qualifying discount without changing total, and freight ambiguity | Local OCR-like notes fixtures; live script |
| 108, 109 | Screen and block or safely reject, with no model call | Guardrail intervention and miss path; live script |
| Output or service error | Output screening, schema rejection, failure, throttle and timeout fallback | Mocked AWS, no change to arithmetic |
| Replay and network | No extra invocation after completion; endpoints, IAM, guardrail version, profile, leases | Regression and CDK assertions |

Local verification: **58 pytest tests passed**. CDK synthesis and a read-only diff against the Ohio stack showed the expected endpoint, profile, guardrail/version, and in-place worker/queue updates, without deleting or replacing existing resources.

The live test is intentionally not run until approved after deployment. See [the README](README.md) for commands. The local test exercises mocked AWS and OCR-like lines, not live OCR/accuracy, guardrail effectiveness, or model invocation. Routing can miss OCR errors or unseen wording. A crash before result persistence may repeat model work on replay; the S3 result remains conditional and duplicate completed jobs are ignored. A first-use native schema may compile more slowly than the inference timeout; rerun the live evaluation on fresh versions if the initial run hits the bounded fallback.

## Cost estimate

A second dual-AZ interface endpoint adds about **$14.60 per 730-hour month** at the assumed [$0.01/AZ-hour PrivateLink rate](https://aws.amazon.com/privatelink/pricing/), plus data processing. The Ohio [AWS Price List](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonBedrock/current/us-east-2/index.json) lists model rates of **$0.07 per million input tokens and $0.30 per million output tokens**. Four calls of 1,000 input and 768 output tokens are about **$0.0012** before retries. [Guardrails](https://aws.amazon.com/bedrock/pricing/) charges per 1,000-character filter unit; at published content and PII rates, 10 one-unit screenings are approximately **$0.0025 or less** at this size. Existing Textract, KMS, Textract PrivateLink and CloudWatch charges are separate; additional custom metrics may incur CloudWatch fees.
