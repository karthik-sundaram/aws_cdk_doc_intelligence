from aws_cdk import App
from aws_cdk.assertions import Match, Template

from hospital_invoice_intelligence.hospital_invoice_intelligence_stack import HospitalInvoiceIntelligenceStack


def test_invoice_stack():
    template = Template.from_stack(HospitalInvoiceIntelligenceStack(App(), "TestStack"))
    buckets = template.find_resources("AWS::S3::Bucket")
    assert len(buckets) == 2
    input_id = next(name for name in buckets if name.startswith("InputBucket"))
    output_id = next(name for name in buckets if name.startswith("OutputBucket"))
    for bucket in buckets.values():
        properties = bucket["Properties"]
        assert all(properties["PublicAccessBlockConfiguration"].values())
        assert properties["BucketEncryption"]["ServerSideEncryptionConfiguration"] == [
            {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}},
        ]

    functions = template.find_resources("AWS::Lambda::Function", {"Properties": {"Runtime": "python3.12"}})
    processor_id, = functions
    template.has_resource_properties("AWS::Lambda::Function", {
        "Runtime": "python3.12", "Handler": "handler.lambda_handler", "MemorySize": 256, "Timeout": 120,
        "Environment": {"Variables": {"INPUT_BUCKET": {"Ref": input_id}, "OUTPUT_BUCKET": {"Ref": output_id}}},
        "LoggingConfig": {"LogGroup": Match.any_value()},
    })
    template.has_resource_properties("Custom::S3BucketNotifications", {
        "BucketName": {"Ref": input_id},
        "NotificationConfiguration": {"LambdaFunctionConfigurations": [{
            "Events": ["s3:ObjectCreated:*"],
            "Filter": {"Key": {"FilterRules": [{"Name": "suffix", "Value": ".pdf"}]}},
            "LambdaFunctionArn": {"Fn::GetAtt": [processor_id, "Arn"]},
        }]},
    })
    template.has_resource_properties("AWS::Lambda::Permission", {
        "Action": "lambda:InvokeFunction", "Principal": "s3.amazonaws.com",
        "SourceAccount": {"Ref": "AWS::AccountId"},
        "SourceArn": {"Fn::GetAtt": [input_id, "Arn"]},
        "FunctionName": {"Fn::GetAtt": [processor_id, "Arn"]},
    })
    template.has_resource_properties("AWS::Logs::LogGroup", {"RetentionInDays": 7})
    log_group_id, = template.find_resources('AWS::Logs::LogGroup')
    role_id = functions[processor_id]["Properties"]["Role"]["Fn::GetAtt"][0]
    role = template.find_resources("AWS::IAM::Role")[role_id]["Properties"]
    assert "ManagedPolicyArns" not in role
    assert role["AssumeRolePolicyDocument"]["Statement"] == [{
        "Action": "sts:AssumeRole", "Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
    }]
    policy, = template.find_resources("AWS::IAM::Policy", {"Properties": {"Roles": [{"Ref": role_id}]}}).values()
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    by_action = {action: statement["Resource"] for statement in statements
                 for action in ([statement["Action"]] if isinstance(statement["Action"], str) else statement["Action"])}
    assert by_action == {
        "s3:GetObject": {"Fn::Join": ["", [{"Fn::GetAtt": [input_id, "Arn"]}, "/*.pdf"]]},
        "s3:PutObject": {"Fn::Join": ["", [{"Fn::GetAtt": [output_id, "Arn"]}, "/results/*"]]},
        "textract:AnalyzeExpense": "*",
        "logs:CreateLogStream": {"Fn::GetAtt": [log_group_id, "Arn"]},
        "logs:PutLogEvents": {"Fn::GetAtt": [log_group_id, "Arn"]},
    }
