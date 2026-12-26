from tests.unit.test_hospital_invoice_intelligence_stack import stack_template


def test_isolated_vpc_and_endpoints():
    template = stack_template()
    vpc_id, = template.find_resources("AWS::EC2::VPC")
    template.has_resource_properties("AWS::EC2::VPC", {
        "CidrBlock": "10.0.0.0/16", "EnableDnsSupport": True, "EnableDnsHostnames": True,
    })
    for resource in ("NatGateway", "InternetGateway", "VPCGatewayAttachment", "Route",
                     "NetworkAcl", "NetworkAclEntry", "SubnetNetworkAclAssociation"):
        template.resource_count_is(f"AWS::EC2::{resource}", 0)

    subnets = template.find_resources("AWS::EC2::Subnet")
    assert len(subnets) == 2
    assert {subnet["Properties"]["CidrBlock"] for subnet in subnets.values()} == {
        "10.0.0.0/24", "10.0.1.0/24",
    }
    assert {subnet["Properties"]["AvailabilityZone"]["Fn::Select"][0]
            for subnet in subnets.values()} == {0, 1}
    for subnet in subnets.values():
        assert subnet["Properties"]["VpcId"] == {"Ref": vpc_id}
        assert not subnet["Properties"].get("MapPublicIpOnLaunch", False)

    routes = template.find_resources("AWS::EC2::RouteTable")
    assert len(routes) == 2
    associations = template.find_resources("AWS::EC2::SubnetRouteTableAssociation")
    assert {association["Properties"]["SubnetId"]["Ref"] for association in associations.values()} == set(subnets)
    assert {association["Properties"]["RouteTableId"]["Ref"]
            for association in associations.values()} == set(routes)

    template.resource_count_is("AWS::EC2::VPCEndpoint", 4)
    for service in ["s3", "dynamodb"]:
        template.has_resource_properties("AWS::EC2::VPCEndpoint", {
            "VpcEndpointType": "Gateway", "VpcId": {"Ref": vpc_id},
            "ServiceName": {"Fn::Join": ["", ["com.amazonaws.", {"Ref": "AWS::Region"}, f".{service}"]]},
            "RouteTableIds": [{"Ref": route} for route in routes],
        })
    endpoint_group = next(name for name in template.find_resources("AWS::EC2::SecurityGroup")
                          if "TextractSecurityGroup" in name)
    template.has_resource_properties("AWS::EC2::VPCEndpoint", {
        "VpcEndpointType": "Interface", "VpcId": {"Ref": vpc_id},
        "ServiceName": {"Fn::Join": ["", ["com.amazonaws.", {"Ref": "AWS::Region"}, ".textract"]]},
        "PrivateDnsEnabled": True, "SubnetIds": [{"Ref": subnet} for subnet in subnets],
        "SecurityGroupIds": [{"Fn::GetAtt": [endpoint_group, "GroupId"]}],
    })


def test_worker_network_access_and_eni_permissions():
    template = stack_template()
    groups = template.find_resources("AWS::EC2::SecurityGroup")
    assert len(groups) == 3
    worker_group = next(name for name in groups if "LambdaSecurityGroup" in name)
    endpoint_group = next(name for name in groups if "TextractSecurityGroup" in name)
    worker_group_ref = {"Fn::GetAtt": [worker_group, "GroupId"]}
    endpoint_group_ref = {"Fn::GetAtt": [endpoint_group, "GroupId"]}
    assert all(not group["Properties"].get("SecurityGroupIngress") for group in groups.values())
    # CDK uses a non-routable placeholder to suppress EC2's default egress.
    placeholder, = groups[endpoint_group]["Properties"]["SecurityGroupEgress"]
    assert placeholder["CidrIp"] == "255.255.255.255/32"
    assert placeholder["IpProtocol"] == "icmp"
    https = {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443}
    template.resource_count_is("AWS::EC2::SecurityGroupIngress", 2)
    template.has_resource_properties("AWS::EC2::SecurityGroupIngress", {
        **https, "GroupId": endpoint_group_ref, "SourceSecurityGroupId": worker_group_ref,
    })
    template.resource_count_is("AWS::EC2::SecurityGroupEgress", 0)
    assert template.to_json()["Mappings"]["GatewayPrefixLists"] == {
        "us-east-2": {"S3": "pl-7ba54012", "DynamoDB": "pl-4ca54025"},
    }
    worker_egress = groups[worker_group]["Properties"]["SecurityGroupEgress"]
    assert [{key: value for key, value in rule.items() if key != "Description"} for rule in worker_egress] == [
        {**https, "DestinationSecurityGroupId": endpoint_group_ref},
        {**https, "DestinationSecurityGroupId": {"Fn::GetAtt": [next(name for name in groups if "BedrockSecurityGroup" in name), "GroupId"]}},
        *[
            {**https, "DestinationPrefixListId": {
                "Fn::FindInMap": ["GatewayPrefixLists", {"Ref": "AWS::Region"}, service],
            }}
            for service in ("S3", "DynamoDB")
        ],
    ]

    subnets = template.find_resources("AWS::EC2::Subnet")
    for handler in ("start.lambda_handler", "complete.lambda_handler"):
        matches = template.find_resources("AWS::Lambda::Function", {"Properties": {"Handler": handler}})
        function, = matches.values()
        assert function["Properties"]["VpcConfig"] == {
            "SecurityGroupIds": [worker_group_ref], "SubnetIds": [{"Ref": subnet} for subnet in subnets],
        }
        role_id = function["Properties"]["Role"]["Fn::GetAtt"][0]
        role = template.find_resources("AWS::IAM::Role")[role_id]
        assert "ManagedPolicyArns" not in role["Properties"]
        eni_actions = {
            "ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces", "ec2:DescribeSubnets",
            "ec2:DeleteNetworkInterface", "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
        }
        policies = template.find_resources("AWS::IAM::Policy", {"Properties": {"Roles": [{"Ref": role_id}]}})
        policy, = policies.values()
        permissions = {"Allow": set(), "Deny": set()}
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            action = statement["Action"]
            ec2_actions = {name for name in ([action] if isinstance(action, str) else action)
                           if name.startswith("ec2:")}
            if ec2_actions:
                permissions[statement["Effect"]].update(ec2_actions)
                assert statement["Resource"] == "*"
                if statement["Effect"] == "Deny":
                    assert statement["Condition"] == {"Null": {"lambda:SourceFunctionArn": "false"}}
                else:
                    assert "Condition" not in statement
        assert permissions == {"Allow": eni_actions, "Deny": eni_actions}
