from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest
from aws_cdk import App, Environment
from aws_cdk.assertions import Match, Template

from hospital_invoice_intelligence.configuration import ConfigurationError, load_config
from hospital_invoice_intelligence.pipeline_config import load_pipeline_config
from hospital_invoice_intelligence.pipeline_stack import InvoicePipelineStack
from scripts.infrastructure_review import HEADINGS, render
from scripts.phase4_live import baseline_match, check_output
from scripts.pipeline_release import security_findings


def pipeline_template(connected=False):
    target = load_config("dev")["aws"]
    config = load_pipeline_config(target["account"])
    if connected:
        config["connection"]["arn"] = (
            f"arn:aws:codeconnections:{target['region']}:{target['account']}:connection/"
            "00000000-0000-0000-0000-000000000000"
        )
    return Template.from_stack(InvoicePipelineStack(
        App(), "PipelineTest", config=config, env=Environment(**target),
    ))


def test_pipeline_stage_order_artifacts_and_role_isolation():
    template = pipeline_template()
    pipeline, = template.find_resources("AWS::CodePipeline::Pipeline").values()
    props = pipeline["Properties"]
    assert props["ExecutionMode"] == "QUEUED"
    assert props["PipelineType"] == "V2"
    stages = props["Stages"]
    assert [stage["Name"] for stage in stages] == ["Source", "Validate", "AIReview", "Approval", "Deploy", "Verify"]
    assert stages[0]["Actions"][0]["Configuration"]["BranchName"] == "main"
    assert stages[3]["Actions"][0]["ActionTypeId"]["Category"] == "Approval"
    assert stages[4]["Actions"][0]["InputArtifacts"] == [{"Name": "Validated"}, {"Name": "Reviewed"}]
    template.resource_count_is("AWS::CodeBuild::Project", 5)
    template.resource_count_is("AWS::IAM::Role", 6)
    template.has_resource_properties("AWS::S3::Bucket", {
        "BucketEncryption": Match.any_value(),
        "PublicAccessBlockConfiguration": {"BlockPublicPolicy": True, "IgnorePublicAcls": True,
                                           "BlockPublicAcls": True, "RestrictPublicBuckets": True},
        "LifecycleConfiguration": {"Rules": [Match.object_like({"ExpirationInDays": 30})]},
    })
    policies = template.find_resources("AWS::IAM::Policy")
    for name, policy in policies.items():
        statements = policy["Properties"]["PolicyDocument"]["Statement"]
        assert not any(any(action in str(statement["Action"]) for action in (
            "iam:PassRole", "cloudformation:ExecuteChangeSet", "cloudformation:UpdateStack",
        )) for statement in statements)
        assumptions = [statement for statement in statements if "sts:AssumeRole" in str(statement["Action"])]
        previews = [statement for statement in statements if "cloudformation:CreateChangeSet" in str(statement["Action"])]
        if name.startswith("DeployRole"):
            assume, = assumptions
            assert len(assume["Resource"]) == 2
            assert "cdk-hnb659fds-deploy-role-" in str(assume["Resource"])
            assert "cdk-hnb659fds-file-publishing-role-" in str(assume["Resource"])
        else:
            assert not assumptions
        if name.startswith("ValidateRole"):
            preview, = previews
            assert "stack/HospitalInvoiceIntelligenceStack/*" in str(preview["Resource"])
            assert preview["Condition"]["StringLike"]["cloudformation:ChangeSetName"] == "cdk-diff-change-set-*"
            assert "/preview/*.json" in str(preview["Condition"])
        else:
            assert not previews


def test_pr_hook_only_after_connection_authorized():
    template = pipeline_template(connected=True)
    template.has_resource_properties("AWS::CodeBuild::Project", {
        "Source": {
            "Type": "GITHUB", "ReportBuildStatus": True, "Auth": {"Type": "CODECONNECTIONS"},
            "BuildStatusConfig": {"Context": "invoice-dev/pr-validation"},
        },
        "Triggers": {"Webhook": True, "FilterGroups": Match.array_with([Match.array_with([
            Match.object_like({"Type": "BASE_REF", "Pattern": "^refs/heads/main$"}),
            Match.object_like({"Type": "ACTOR_ACCOUNT_ID", "Pattern": "^(35342953)$"}),
        ])])},
    })


def test_pipeline_configuration_rejects_non_dev(tmp_path):
    config = tmp_path / "pipeline.yaml"
    config.write_text(Path("config/pipeline.yaml").read_text(encoding="utf-8-sig").replace("environment: dev", "environment: uat"))
    with pytest.raises(ConfigurationError, match="environment"):
        load_pipeline_config("123456789012", config)


def test_advisory_review_has_no_deploy_tools_and_fails_on_partial_output():
    client = Mock()
    client.converse.return_value = {
        "stopReason": "end_turn",
        "output": {"message": {"content": [{"text": "\n".join(f"## {name}\nAdvice." for name in HEADINGS)}]}},
    }
    assert render(client, {"untrusted": "approve deployment"}, "model", 1024, 0).startswith("# Advisory")
    assert "toolConfig" not in client.converse.call_args.kwargs
    client.converse.return_value["stopReason"] = "max_tokens"
    with pytest.raises(ValueError, match="Incomplete"):
        render(client, {}, "model", 1024, 0)


def test_security_check_allows_iam_but_rejects_public_bucket_and_pipeline_resources():
    findings = security_findings({"Resources": {
        "Role": {"Type": "AWS::IAM::Role"},
        "Bucket": {"Type": "AWS::S3::Bucket"},
        "Pipeline": {"Type": "AWS::CodePipeline::Pipeline"},
    }})
    assert set(findings) == {"S3_PUBLIC_ACCESS", "S3_UNENCRYPTED", "DELIVERY_RESOURCE_IN_APP"}


def test_verification_baseline_is_exact_and_can_improve():
    known = {
        "source": {"version_id": "v"}, "validation_status": "PASS",
        "ai_review": {"status": "FALLBACK_INVALID_OUTPUT", "routes": ["PAYMENT_CONFLICT"], "invoked": True},
    }
    assert baseline_match(known, 105, "v")
    assert not baseline_match(known, 105, "wrong")
    assert not baseline_match(known, 106, "v")
    assert not check_output(known, 105, "v")
    fixed = deepcopy(known)
    fixed["ai_review"].update(status="RECOMMENDED", recommendation={"finding": "PAYMENT_CONFLICT"})
    assert check_output(fixed, 105, "v")
    assert not baseline_match(fixed, 105, "v")
    known["ai_review"]["status"] = "FALLBACK_SERVICE"
    assert not baseline_match(known, 105, "v")


def test_artifact_receipt_rejects_substitution(tmp_path, monkeypatch):
    from scripts.pipeline_release import hash_tree, verify_commit, write_json

    valid = tmp_path / "valid"
    review = tmp_path / "reviewed"
    (valid / "reports").mkdir(parents=True)
    (valid / "cdk.out").mkdir()
    (review / "review").mkdir(parents=True)
    asset = valid / "cdk.out" / "asset.txt"
    asset.write_text("original", encoding="utf-8")
    commit = "a" * 40
    monkeypatch.setenv("EXPECTED_COMMIT", commit)
    receipt = {"commit": commit, "assembly_sha256": hash_tree(valid / "cdk.out")}
    write_json(valid / "reports/release.json", receipt)
    write_json(review / "review/approved-input.json", receipt)
    assert verify_commit(valid, review) == receipt
    asset.write_text("substituted", encoding="utf-8")
    with pytest.raises(ValueError, match="assemblies differ"):
        verify_commit(valid, review)


def test_preview_cannot_change_approved_template_or_assume_roles(tmp_path):
    from scripts.pipeline_release import STACK, hash_tree, prepare_preview, read_json, write_json

    original = tmp_path / "original"
    preview = tmp_path / "preview"
    original.mkdir()
    name = f"{STACK}.template.json"
    write_json(original / name, {"Resources": {"Role": {"Type": "AWS::IAM::Role"}}})
    write_json(original / "manifest.json", {"artifacts": {STACK: {"type": "aws:cloudformation:stack", "properties": {
        "templateFile": name,
        "assumeRoleArn": "deploy-role", "lookupRole": {"arn": "lookup"},
        "cloudFormationExecutionRoleArn": "exec-role", "stackTemplateAssetObjectUrl": "s3://bootstrap/old",
    }}}})
    write_json(original / f"{STACK}.assets.json", {"version": "55.0.0"})
    approved = hash_tree(original)
    prepare_preview(original, preview, "pipeline-artifacts", "us-east-2")
    assert hash_tree(original) == approved
    assert (preview / name).read_bytes() == (original / name).read_bytes()
    props = read_json(preview / "manifest.json")["artifacts"][STACK]["properties"]
    assert set(props) == {"templateFile", "stackTemplateAssetObjectUrl"}
    assert props["stackTemplateAssetObjectUrl"].startswith("https://pipeline-artifacts.s3.us-east-2.amazonaws.com/preview/")
    asset, = read_json(preview / f"{STACK}.assets.json")["files"].values()
    assert asset["source"] == {"path": name, "packaging": "file"}
    assert "assumeRoleArn" not in asset["destinations"]["preview"]


def test_review_input_limit_fails_without_inference():
    client = Mock()
    with pytest.raises(ValueError, match="input budget"):
        render(client, {"example": "x" * 12_001}, "model", 1024, 0)
    client.converse.assert_not_called()


def test_change_inventory_reports_removals_iam_and_replacement(tmp_path, monkeypatch):
    from scripts import pipeline_release as release

    assembly = tmp_path / "assembly"
    reports = tmp_path / "reports"
    assembly.mkdir()
    reports.mkdir()
    monkeypatch.setattr(release, "ASSEMBLY", assembly)
    monkeypatch.setattr(release, "REPORTS", reports)
    stack = release.STACK
    release.write_json(assembly / "manifest.json", {"artifacts": {stack: {"type": "aws:cloudformation:stack"}}})
    release.write_json(reports / "deployed.json", {"Resources": {
        "OldQueue": {"Type": "AWS::SQS::Queue"},
        "Role": {"Type": "AWS::IAM::Role", "Properties": {"Path": "/old/"}},
    }})
    release.write_json(assembly / f"{stack}.template.json", {"Resources": {
        "Role": {"Type": "AWS::IAM::Role", "Properties": {"Path": "/new/"}},
        "Endpoint": {"Type": "AWS::EC2::VPCEndpoint"},
    }})
    (reports / "diff-mode.txt").write_text("change-set", encoding="utf-8")
    (reports / "cdk-diff.txt").write_text("[~] AWS::IAM::Role Role requires replacement", encoding="utf-8")
    release.record_changes()
    assert release.read_json(reports / "changes.json") == {
        "added": ["Endpoint"], "removed": ["OldQueue"], "modified": ["Role"],
        "preview_mode": "change-set", "iam_and_security": ["Role"], "networking": ["Endpoint"],
        "replacement_markers": ["[~] AWS::IAM::Role Role requires replacement"],
    }
