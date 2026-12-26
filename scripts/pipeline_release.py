"""Validate a release and bind approval to the original CDK cloud assembly."""
import hashlib
import json
import os
import re
import sys
import shutil
from pathlib import Path

ROOT = Path.cwd()
ASSEMBLY = ROOT / "cdk.out"
REPORTS = ROOT / "reports"
STACK = os.environ.get("APPLICATION_STACK", "HospitalInvoiceIntelligenceStack")
COMMIT = re.compile(r"[0-9a-f]{40}")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


def hash_tree(root):
    """Hash names and contents as well as the template (including Lambda assets)."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Symlinks are not permitted in a delivery artifact")
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def security_findings(template):
    """Block unsafe architecture, not ordinary governance changes."""
    result = []
    resources = template.get("Resources", {})
    if template.get("Transform") or template.get("Hooks"):
        result.append("TRANSFORMS_OR_HOOKS")
    for resource in resources.values():
        kind = resource["Type"]
        props = resource.get("Properties", {})
        if kind.startswith(("AWS::CodeBuild::", "AWS::CodePipeline::", "AWS::CodeConnections::",
                            "AWS::CodeStarConnections::")):
            result.append("DELIVERY_RESOURCE_IN_APP")
        if kind in {"AWS::EC2::InternetGateway", "AWS::EC2::NatGateway", "AWS::EC2::VPCGatewayAttachment"}:
            result.append("PUBLIC_NETWORK_PATH")
        if kind == "AWS::S3::Bucket":
            if not all(props.get("PublicAccessBlockConfiguration", {}).get(key) is True for key in (
                "BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets",
            )):
                result.append("S3_PUBLIC_ACCESS")
            if not props.get("BucketEncryption"):
                result.append("S3_UNENCRYPTED")
        if kind == "AWS::Lambda::Function" and props.get("Handler") in {
            "start.lambda_handler", "complete.lambda_handler",
        } and not props.get("VpcConfig"):
            result.append("WORKER_OUTSIDE_VPC")
    return sorted(set(result))


def deployed_template(cf):
    body = cf.get_template(StackName=STACK, TemplateStage="Original")["TemplateBody"]
    return json.loads(body) if isinstance(body, str) else body


def template_file():
    manifest = read_json(ASSEMBLY / "manifest.json")
    stacks = {key for key, entry in manifest["artifacts"].items() if entry["type"] == "aws:cloudformation:stack"}
    if stacks != {STACK}:
        raise ValueError("Expected exactly the Dev application stack in the cloud assembly")
    return ASSEMBLY / f"{STACK}.template.json"


def current_commit():
    commit = os.environ["CODEBUILD_RESOLVED_SOURCE_VERSION"]
    if not COMMIT.fullmatch(commit) or commit != os.environ.get("EXPECTED_COMMIT", commit):
        raise ValueError("Unexpected source revision")
    return commit


def validate():
    import boto3

    cf = boto3.client("cloudformation")
    baseline = deployed_template(cf)
    template = read_json(template_file())
    findings = security_findings(template)
    write_json(REPORTS / "deployed.json", baseline)
    write_json(REPORTS / "security.json", {"findings": findings})
    if findings:
        raise ValueError(f"Deterministic security checks failed: {findings}")
    write_json(REPORTS / "release.json", {
        "commit": current_commit(), "assembly_sha256": hash_tree(ASSEMBLY),
    })


def record_changes():
    before = read_json(REPORTS / "deployed.json")["Resources"]
    after = read_json(template_file())["Resources"]
    changes = {
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "modified": sorted(key for key in before.keys() & after.keys() if before[key] != after[key]),
    }
    touched = set().union(*changes.values())
    kinds = {key: (after[key] if key in after else before[key])["Type"] for key in touched}
    lines = (REPORTS / "cdk-diff.txt").read_text(encoding="utf-8").splitlines()
    changes.update(
        preview_mode=(REPORTS / "diff-mode.txt").read_text(encoding="utf-8").strip(),
        iam_and_security=sorted(key for key, kind in kinds.items() if kind.startswith("AWS::IAM::")
                                or kind.endswith(("Policy", "Permission", "SecurityGroup", "SecurityGroupIngress"))),
        networking=sorted(key for key, kind in kinds.items() if kind.startswith("AWS::EC2::")),
        replacement_markers=[line.strip() for line in lines
                             if re.search(r"requires replacement|may be replaced|will replace", line, re.I)],
    )
    write_json(REPORTS / "changes.json", changes)


def verify_commit(validation, reviewed):
    release = read_json(validation / "reports/release.json")
    approval_input = read_json(reviewed / "review/approved-input.json")
    if approval_input != release or release["commit"] != os.environ["EXPECTED_COMMIT"]:
        raise ValueError("Reviewed and selected source differ")
    if hash_tree(validation / "cdk.out") != release["assembly_sha256"]:
        raise ValueError("Reviewed and selected cloud assemblies differ")
    return release


def prepare_preview(source, destination, bucket, region):
    """Give CDK diff isolated template storage and no bootstrap role to assume."""
    manifest = read_json(source / "manifest.json")
    stack = manifest["artifacts"][STACK]["properties"]
    template_path = source / stack["templateFile"]
    template = read_json(template_path)
    if template.get("Transform") or template.get("Hooks") or any(
        resource["Type"] in {"AWS::CloudFormation::Stack", "AWS::CloudFormation::Macro"}
        for resource in template["Resources"].values()
    ):
        raise ValueError("Change-set preview supports only the existing non-nested, transform-free stack")
    name = f"{STACK}.assets.json"
    assets = read_json(source / name)
    asset_hash = hashlib.sha256(template_path.read_bytes()).hexdigest()
    key = f"preview/{asset_hash}.json"
    for prop in ("assumeRoleArn", "assumeRoleExternalId", "lookupRole", "cloudFormationExecutionRoleArn",
                 "requiresBootstrapStackVersion", "bootstrapStackVersionSsmParameter"):
        stack.pop(prop, None)
    for artifact in manifest["artifacts"].values():
        if artifact["type"] == "cdk:asset-manifest":
            artifact["properties"].pop("requiresBootstrapStackVersion", None)
            artifact["properties"].pop("bootstrapStackVersionSsmParameter", None)
    stack["stackTemplateAssetObjectUrl"] = f"https://{bucket}.s3.{region}.amazonaws.com/{key}"
    shutil.copytree(source, destination)
    write_json(destination / name, {
        "version": assets["version"], "files": {asset_hash: {
            "source": {"path": template_path.name, "packaging": "file"},
            "destinations": {"preview": {"bucketName": bucket, "objectKey": key, "region": region}},
        }},
    })
    write_json(destination / "manifest.json", manifest)


def check_deploy(reviewed):
    import boto3

    verify_commit(ROOT, reviewed)
    template = read_json(template_file())
    cf = boto3.client("cloudformation")
    details = cf.describe_stacks(StackName=STACK)["Stacks"][0]
    target = f":{os.environ['TARGET_REGION']}:{os.environ['TARGET_ACCOUNT']}:stack/{STACK}/"
    if target not in details["StackId"]:
        raise ValueError("Unexpected deployment account, region or stack")
    if deployed_template(cf) != read_json(REPORTS / "deployed.json"):
        raise ValueError("Deployed template changed after validation; restart for a new preview")
    if security_findings(template):
        raise ValueError("Security checks failed at deployment")


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "validate":
        validate()
    elif mode == "record-changes":
        record_changes()
    elif mode == "prepare-preview":
        prepare_preview(ASSEMBLY, ROOT / "preview.out", os.environ["PREVIEW_BUCKET"], os.environ["TARGET_REGION"])
    elif mode == "check-deploy":
        check_deploy(Path(os.environ["CODEBUILD_SRC_DIR_Reviewed"]))
    elif mode == "verify-commit":
        current_commit()
        verify_commit(Path(os.environ["CODEBUILD_SRC_DIR_Validated"]), Path(os.environ["CODEBUILD_SRC_DIR_Reviewed"]))
    else:
        raise ValueError("Unknown release command")
