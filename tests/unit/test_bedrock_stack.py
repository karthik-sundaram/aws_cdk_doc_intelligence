from aws_cdk.assertions import Match

from tests.unit.test_hospital_invoice_intelligence_stack import stack_template


def test_bedrock_resources_network_and_permissions():
    template = stack_template()
    subnets = template.find_resources("AWS::EC2::Subnet")
    groups = template.find_resources("AWS::EC2::SecurityGroup")
    bedrock_group = next(key for key in groups if "BedrockSecurityGroup" in key)
    worker_group = next(key for key in groups if "LambdaSecurityGroup" in key)
    assert groups[bedrock_group]["Properties"]["SecurityGroupEgress"][0]["CidrIp"] == "255.255.255.255/32"
    template.has_resource_properties("AWS::EC2::SecurityGroupIngress", {
        "GroupId": {"Fn::GetAtt": [bedrock_group, "GroupId"]},
        "SourceSecurityGroupId": {"Fn::GetAtt": [worker_group, "GroupId"]},
        "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
    })
    template.has_resource_properties("AWS::EC2::VPCEndpoint", {
        "VpcEndpointType": "Interface", "PrivateDnsEnabled": True,
        "ServiceName": {"Fn::Join": ["", ["com.amazonaws.", {"Ref": "AWS::Region"}, ".bedrock-runtime"]]},
        "SubnetIds": [{"Ref": subnet} for subnet in subnets],
        "SecurityGroupIds": [{"Fn::GetAtt": [bedrock_group, "GroupId"]}],
    })
    profile, = template.find_resources("AWS::Bedrock::ApplicationInferenceProfile")
    guardrail, = template.find_resources("AWS::Bedrock::Guardrail")
    version, = template.find_resources("AWS::Bedrock::GuardrailVersion")
    template.has_resource_properties("AWS::Bedrock::GuardrailVersion", {
        "GuardrailIdentifier": {"Fn::GetAtt": [guardrail, "GuardrailId"]},
    })
    template.has_resource_properties("AWS::Bedrock::Guardrail", {
        "ContentPolicyConfig": {"FiltersConfig": Match.array_with([Match.object_like({"Type": "PROMPT_ATTACK"})])},
        "SensitiveInformationPolicyConfig": {"PiiEntitiesConfig": Match.array_with([
            Match.object_like({"Type": "EMAIL", "Action": "BLOCK"}),
            Match.object_like({"Type": "PHONE", "Action": "BLOCK"}),
        ])},
    })
    arn = {"Fn::GetAtt": [profile, "InferenceProfileArn"]}
    template.has_resource_properties("AWS::Lambda::Function", {
        "Handler": "complete.lambda_handler", "Timeout": 180,
        "Environment": {"Variables": {
            "REVIEW_PROFILE_ARN": arn, "REVIEW_GUARDRAIL_VERSION": {"Fn::GetAtt": [version, "Version"]},
        }},
    })
    policies = template.find_resources("AWS::IAM::Policy")
    for name, policy in policies.items():
        statements = policy["Properties"]["PolicyDocument"]["Statement"]
        ai = [statement for statement in statements if "bedrock:" in str(statement["Action"])]
        if "CompletionRole" not in name:
            assert not ai
            continue
        assert len(ai) == 3
        assert {"Effect": "Allow", "Action": "bedrock:ApplyGuardrail",
                "Resource": {"Fn::GetAtt": [guardrail, "GuardrailArn"]}} in ai
        assert {"Effect": "Allow", "Action": "bedrock:InvokeModel", "Resource": arn} in ai
        scoped, = (statement for statement in ai if "Condition" in statement)
        assert scoped["Condition"] == {"ArnEquals": {"bedrock:InferenceProfileArn": arn}}
        assert scoped["Resource"] != "*"
