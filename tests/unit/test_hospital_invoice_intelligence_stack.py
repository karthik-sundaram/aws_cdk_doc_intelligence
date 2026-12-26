from aws_cdk import App
from aws_cdk.assertions import Match, Template

from hospital_invoice_intelligence.hospital_invoice_intelligence_stack import HospitalInvoiceIntelligenceStack


def stack_template():
    return Template.from_stack(HospitalInvoiceIntelligenceStack(App(), "TestStack"))


def test_storage_and_upload_trigger():
    template = stack_template()
    buckets = template.find_resources("AWS::S3::Bucket")
    assert len(buckets) == 2
    input_id = next(name for name in buckets if name.startswith("InputBucket"))
    assert buckets[input_id]["Properties"]["VersioningConfiguration"] == {"Status": "Enabled"}
    for bucket in buckets.values():
        assert all(bucket["Properties"]["PublicAccessBlockConfiguration"].values())
        assert bucket["Properties"]["BucketEncryption"]["ServerSideEncryptionConfiguration"] == [
            {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}},
        ]

    template.has_resource_properties("AWS::DynamoDB::Table", {
        "BillingMode": "PAY_PER_REQUEST", "KeySchema": [{"AttributeName": "doc_id", "KeyType": "HASH"}],
        "GlobalSecondaryIndexes": Match.absent(), "SSESpecification": {"SSEEnabled": True},
    })
    for handler, timeout in [("start.lambda_handler", 45), ("complete.lambda_handler", 180)]:
        template.has_resource_properties("AWS::Lambda::Function", {
            "Runtime": "python3.12", "Handler": handler, "MemorySize": 256, "Timeout": timeout,
            "LoggingConfig": {"LogGroup": Match.any_value()},
        })
    initiator, = template.find_resources("AWS::Lambda::Function", {"Properties": {"Handler": "start.lambda_handler"}})
    template.has_resource_properties("Custom::S3BucketNotifications", {
        "BucketName": {"Ref": input_id},
        "NotificationConfiguration": {"LambdaFunctionConfigurations": [{
            "Events": ["s3:ObjectCreated:*"],
            "Filter": {"Key": {"FilterRules": [{"Name": "suffix", "Value": ".pdf"}]}},
            "LambdaFunctionArn": {"Fn::GetAtt": [initiator, "Arn"]},
        }]},
    })
    template.has_resource_properties("AWS::Lambda::Permission", {
        "Action": "lambda:InvokeFunction", "Principal": "s3.amazonaws.com",
        "SourceAccount": {"Ref": "AWS::AccountId"}, "SourceArn": {"Fn::GetAtt": [input_id, "Arn"]},
        "FunctionName": {"Fn::GetAtt": [initiator, "Arn"]},
    })
    template.resource_properties_count_is("AWS::Logs::LogGroup", {"RetentionInDays": 7}, 2)


def test_queue_failure_routes_and_event_source():
    template = stack_template()
    queues = template.find_resources("AWS::SQS::Queue")
    assert len(queues) == 3
    assert all(queue["Properties"]["SqsManagedSseEnabled"] for queue in queues.values())
    dlq_id = next(name for name in queues if name.startswith("CompletionDeadLetters"))
    queue_id = next(name for name in queues if name.startswith("CompletionQueue"))
    failure_id = next(name for name in queues if name.startswith("InitiatorFailures"))
    assert all(queues[name]["Properties"]["MessageRetentionPeriod"] == 1209600 for name in [dlq_id, failure_id])
    template.has_resource_properties("AWS::SQS::Queue", {
        "VisibilityTimeout": 1080, "MessageRetentionPeriod": 345600,
        "RedrivePolicy": {"maxReceiveCount": 5, "deadLetterTargetArn": {"Fn::GetAtt": [dlq_id, "Arn"]}},
    })
    template.has_resource_properties("AWS::Lambda::EventSourceMapping", {
        "BatchSize": 1, "ScalingConfig": {"MaximumConcurrency": 10},
        "EventSourceArn": {"Fn::GetAtt": [queue_id, "Arn"]},
    })
    template.has_resource_properties("AWS::Lambda::EventInvokeConfig", {
        "MaximumRetryAttempts": 2, "MaximumEventAgeInSeconds": 7200,
        "DestinationConfig": {"OnFailure": {"Destination": {"Fn::GetAtt": [failure_id, "Arn"]}}},
    })
    template.has_resource_properties("AWS::SNS::Topic", {
        "TopicName": Match.string_like_regexp("^AmazonTextract"), "KmsMasterKeyId": Match.any_value(),
    })
    topic_id, = template.find_resources("AWS::SNS::Topic", {
        "Properties": {"TopicName": Match.string_like_regexp("^AmazonTextract")},
    })
    template.has_resource_properties("AWS::SNS::Subscription", {
        "Protocol": "sqs", "RawMessageDelivery": True, "TopicArn": {"Ref": topic_id},
        "Endpoint": {"Fn::GetAtt": [queue_id, "Arn"]},
    })
    template.has_resource_properties("AWS::SQS::QueuePolicy", {
        "Queues": [{"Ref": queue_id}],
        "PolicyDocument": {"Statement": Match.array_with([Match.object_like({
            "Effect": "Allow", "Action": "sqs:SendMessage",
            "Principal": {"Service": "sns.amazonaws.com"},
            "Condition": {"ArnEquals": {"aws:SourceArn": {"Ref": topic_id}}},
        })])},
    })


def test_role_scopes():
    template = stack_template()
    roles = template.find_resources("AWS::IAM::Role")
    notification = next(name for name in roles if name.startswith("TextractNotificationRole"))
    statements = roles[notification]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    trust, = statements
    assert trust["Principal"] == {"Service": "textract.amazonaws.com"}
    assert trust["Condition"]["StringEquals"] == {"aws:SourceAccount": {"Ref": "AWS::AccountId"}}
    assert "aws:SourceArn" in trust["Condition"]["ArnLike"]

    topic_id, = template.find_resources("AWS::SNS::Topic", {
        "Properties": {"TopicName": Match.string_like_regexp("^AmazonTextract")},
    })
    table_id, = template.find_resources("AWS::DynamoDB::Table")
    buckets = template.find_resources("AWS::S3::Bucket")
    input_id = next(name for name in buckets if name.startswith("InputBucket"))
    output_id = next(name for name in buckets if name.startswith("OutputBucket"))

    def actions(construct):
        role = next(name for name in roles if name.startswith(construct))
        policy, = template.find_resources("AWS::IAM::Policy", {"Properties": {"Roles": [{"Ref": role}]}}).values()
        return {
            action: statement for statement in policy["Properties"]["PolicyDocument"]["Statement"]
            for action in ([statement["Action"]] if isinstance(statement["Action"], str) else statement["Action"])
        }

    assert actions("TextractNotificationRole")["sns:Publish"]["Resource"] == {"Ref": topic_id}
    initiator = actions("ProcessorRole")
    completion = actions("CompletionRole")
    for worker in [initiator, completion]:
        assert worker["textract:StartExpenseAnalysis"]["Resource"] == "*"
        assert worker["iam:PassRole"]["Resource"] == {"Fn::GetAtt": [notification, "Arn"]}
        assert worker["iam:PassRole"]["Condition"] == {
            "StringEquals": {"iam:PassedToService": "textract.amazonaws.com"},
        }
        assert worker["dynamodb:PutItem"]["Resource"] == {"Fn::GetAtt": [table_id, "Arn"]}
        assert worker["s3:GetObjectVersion"]["Resource"] == {
            "Fn::Join": ["", [{"Fn::GetAtt": [input_id, "Arn"]}, "/*.pdf"]],
        }
        assert "textract:AnalyzeExpense" not in worker
        assert "dynamodb:Scan" not in worker
    assert "textract:GetExpenseAnalysis" not in initiator
    assert "s3:PutObject" not in initiator
    assert "sqs:SendMessage" in initiator
    assert completion["textract:GetExpenseAnalysis"]["Resource"] == "*"
    assert completion["s3:PutObject"]["Resource"] == {
        "Fn::Join": ["", [{"Fn::GetAtt": [output_id, "Arn"]}, "/results/by-document/*"]],
    }
    assert {"sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"} <= completion.keys()
