"""
AgentCore Runtime deployment and configuration management.

This module provides functions to build agent artifacts, deploy and manage
AgentCore Runtime agents, manage secrets via AWS Secrets Manager, and
store large configuration values in S3.
"""

import logging
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.services.redaction import CallerSafeError

logger = logging.getLogger(__name__)


class ArtifactBuildError(CallerSafeError, RuntimeError):
    """The agent artifact's dependency install failed.

    Caller-safe: the message is pip's own `ERROR:` lines (which name the
    package and version that could not be installed), recorded in
    `agents.status_reason` so the user can see why a deploy failed.
    """

_AGENTS_DIR = Path(__file__).resolve().parents[3] / "agents"
AGENT_SOURCE_DIR = _AGENTS_DIR / "strands_agent"  # kept for existing imports/tests; strands is the default framework
AGENT_SOURCE_DIRS: dict[str, Path] = {
    "strands": _AGENTS_DIR / "strands_agent",
    "adk": _AGENTS_DIR / "adk_agent",
}

# Wheel platforms the agent artifact installs for. The PYTHON_3_13 direct
# code runtime runs on Amazon Linux 2023 (glibc 2.34), so manylinux_2_28
# wheels load. Releases that publish only manylinux_2_28 for aarch64, as
# Pillow >= 12.3 and litellm >= 1.93 do, carry security fixes that
# manylinux2014 alone could not install. pip matches --platform exactly, so
# manylinux2014 stays in the list for the many packages that publish only
# that tag. Keep in step with each agent's `make lock` target.
ARTIFACT_PLATFORMS: tuple[str, ...] = ("manylinux_2_28_aarch64", "manylinux2014_aarch64")


def _merge_tags(
    tag_policies: list[dict[str, Any]] | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a merged tag dict from tag policies and extra overrides.

    Args:
        tag_policies: List of dicts with keys: key, default_value.
            If None, returns only extra tags (backwards-compatible fallback).
        extra: Additional tag key-value pairs that override policy defaults.
    """
    tags: dict[str, str] = {}
    if tag_policies:
        for policy in tag_policies:
            val = policy.get("default_value")
            if val:
                tags[policy["key"]] = val
    if extra:
        tags.update(extra)
    return tags


_KNOWN_CONSOLE_SCRIPTS: dict[str, tuple[str, str]] = {
    "opentelemetry-instrument": (
        "opentelemetry.instrumentation.auto_instrumentation",
        "run",
    ),
    "opentelemetry-bootstrap": (
        "opentelemetry.instrumentation.bootstrap",
        "run",
    ),
}


def _fix_console_script_shebangs(target_dir: str) -> None:
    """Rewrite known console scripts with a portable shebang.

    ``pip install --target`` generates scripts whose shebang points to the
    local Python interpreter (e.g. ``#!/usr/local/bin/python3.12``).  On a
    Linux-based AgentCore Runtime container this path does not exist, so the
    script fails to execute.  This function regenerates the known OTEL
    console scripts with ``#!/usr/bin/env python3``.
    """
    bin_dir = os.path.join(target_dir, "bin")
    if not os.path.isdir(bin_dir):
        return

    for script_name, (module_path, func_name) in _KNOWN_CONSOLE_SCRIPTS.items():
        script_path = os.path.join(bin_dir, script_name)
        if not os.path.exists(script_path):
            continue

        content = (
            "#!/usr/bin/env python3\n"
            "# -*- coding: utf-8 -*-\n"
            "import re\n"
            "import sys\n"
            f"from {module_path} import {func_name}\n"
            "if __name__ == '__main__':\n"
            "    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n"
            f"    sys.exit({func_name}())\n"
        )
        with open(script_path, "w") as f:
            f.write(content)
        os.chmod(script_path, 0o700)
        logger.info("Fixed shebang for %s", script_name)


def _pip_error_summary(stderr: str | None, max_lines: int = 3) -> str:
    """Return the meaningful ERROR lines from pip's stderr (last few only).

    pip's "Could not find a version ... (from versions: ...)" line lists every
    release ever published, so it's truncated rather than dropped.
    """
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip().startswith("ERROR:")]
    lines = [ln if len(ln) <= 300 else ln[:300] + "…" for ln in lines]
    return " | ".join(lines[-max_lines:]) or "pip exited with an error (no ERROR lines in its output)"


def build_agent_artifact(region: str, agent_framework: str = "strands") -> tuple[str, str]:
    """
    Build and upload the custom-code agent artifact to S3.

    Copies agents/{strands_agent,adk_agent}/src/ (selected by agent_framework)
    and pip-installs requirements.txt into a temp directory, zips the
    contents, and uploads to S3.

    Args:
        region: AWS region name
        agent_framework: Which custom-code framework built this agent
            ('strands' or 'adk'); selects the source directory and S3 prefix.

    Returns:
        Tuple of (bucket, s3_key) for the uploaded artifact
    """
    import boto3

    bucket = os.environ.get("LOOM_ARTIFACT_BUCKET")
    if not bucket:
        raise ValueError("LOOM_ARTIFACT_BUCKET environment variable is not set")

    agent_source_dir = AGENT_SOURCE_DIRS.get(agent_framework, AGENT_SOURCE_DIRS["strands"])
    src_dir = agent_source_dir / "src"
    requirements = agent_source_dir / "requirements.txt"

    if not src_dir.is_dir():
        raise FileNotFoundError(f"Agent source directory not found: {src_dir}")
    if not requirements.is_file():
        raise FileNotFoundError(f"Requirements file not found: {requirements}")

    tmp_dir = tempfile.mkdtemp(prefix="loom-build-")
    try:
        # Copy source
        shutil.copytree(str(src_dir), os.path.join(tmp_dir, "src"))

        # Install dependencies targeting linux/arm64 for AgentCore Runtime
        pip_cmd = [
            "pip", "install",
            "-r", str(requirements),
            "-t", tmp_dir,
            "--quiet",
            *(arg for platform in ARTIFACT_PLATFORMS for arg in ("--platform", platform)),
            "--only-binary=:all:",
            "--python-version", "3.13",
            "--implementation", "cp",
        ]
        try:
            subprocess.run(pip_cmd, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:
            # pip's own error lines (e.g. "No matching distribution found for
            # X==1.2.3" when a pin has no wheel for ARTIFACT_PLATFORMS) are the
            # only useful part of a failure; without them the deploy log just
            # says "returned non-zero exit status 1".
            raise ArtifactBuildError(
                f"Dependency install for the {agent_framework} agent artifact failed: "
                f"{_pip_error_summary(exc.stderr)}"
            ) from exc

        # Fix console script shebangs for Linux deployment.
        # pip generates scripts with the local Python path (e.g.
        # #!/Library/Frameworks/.../python3.12) which won't work on
        # the Linux-based AgentCore Runtime.  Rewrite known OTEL
        # scripts with a portable #!/usr/bin/env python3 shebang.
        _fix_console_script_shebangs(tmp_dir)

        # Create zip
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        zip_path = os.path.join(tmp_dir, "agent.zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, _dirs, files in os.walk(tmp_dir):
                for fname in files:
                    if fname == "agent.zip":
                        continue
                    full_path = os.path.join(root, fname)
                    arcname = os.path.relpath(full_path, tmp_dir)
                    if arcname.endswith(".pyc") or "__pycache__" in arcname:
                        continue
                    zf.write(full_path, arcname)

        # Upload to S3
        s3_key = f"loom-artifacts/{agent_source_dir.name}/{timestamp}/agent.zip"
        s3 = boto3.client("s3", region_name=region)
        s3.upload_file(zip_path, bucket, s3_key)
        logger.info("Uploaded artifact to s3://%s/%s", bucket, s3_key)

        return (bucket, s3_key)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# CreateAgentRuntime/UpdateAgentRuntime's environmentVariables has two
# separate caps that both matter here:
#   - Per-value: 5000 characters (the API shape's declared max; applies to
#     any platform version).
#   - Total payload: 4000 bytes across every key and value combined, for
#     direct-code and container runtimes on either platform version. A live
#     call confirmed it (issue #139): "Environment variables exceed the
#     maximum size of 4000 bytes. Current size: 5014 bytes." AWS counts the
#     way env_vars_total_bytes() does. V2 was 1536 bytes for direct code
#     before AWS raised it.
# AGENT_CONFIG_JSON (system prompt + integrations) goes inline only if the
# total fits under this limit, with 10% headroom; otherwise it's baked into
# the artifact as agent_config.json (bake_config_into_artifact). So the
# system prompt itself needs no size limit.
MAX_ENV_VARS_TOTAL_BYTES = 3600
BAKED_CONFIG_FILENAME = "agent_config.json"


def env_vars_total_bytes(env_vars: dict[str, str]) -> int:
    """The size AgentCore counts against the environmentVariables payload
    limit: every key's and value's UTF-8 byte length, summed."""
    return sum(len(k.encode("utf-8")) + len(v.encode("utf-8")) for k, v in env_vars.items())


def bake_config_into_artifact(bucket: str, key: str, config_json: str, region: str) -> None:
    """Inject agent_config.json into an already-uploaded artifact zip in place.

    Used when config_json is too large for an environmentVariables map value —
    the runtime's config.py already falls back to reading AGENT_CONFIG_PATH
    (a file path, relative to the artifact root, which is the process's CWD
    since entryPoint runs `src/handler.py` relative to it) when
    AGENT_CONFIG_JSON isn't set, so no runtime code changes are needed.
    """
    import io
    import boto3

    s3 = boto3.client("s3", region_name=region)
    obj = s3.get_object(Bucket=bucket, Key=key)
    buf = io.BytesIO(obj["Body"].read())
    with zipfile.ZipFile(buf, "a") as zf:
        zf.writestr(BAKED_CONFIG_FILENAME, config_json)
    buf.seek(0)
    s3.put_object(Bucket=bucket, Key=key, Body=buf.getvalue())
    logger.info("Baked %d-byte agent_config.json into s3://%s/%s", len(config_json), bucket, key)


def create_runtime(
    name: str,
    description: str,
    role_arn: str,
    env_vars: dict[str, str],
    network_mode: str = "PUBLIC",
    vpc_subnet_ids: list[str] | None = None,
    vpc_security_group_ids: list[str] | None = None,
    protocol: str = "HTTP",
    lifecycle_config: dict | None = None,
    authorizer_config: dict | None = None,
    artifact_bucket: str = "",
    artifact_prefix: str = "",
    tags: dict[str, str] | None = None,
    region: str = "us-east-1",
) -> dict[str, Any]:
    """
    Create a new AgentCore agent runtime.

    Args:
        name: Name for the agent runtime
        description: Description of the agent
        role_arn: IAM role ARN for execution
        env_vars: Environment variables to inject
        network_mode: Network mode (PUBLIC or VPC)
        vpc_subnet_ids: Subnet IDs for VPC network mode
        vpc_security_group_ids: Security group IDs for VPC network mode
        protocol: Server protocol (HTTP or MCP)
        lifecycle_config: Optional lifecycle configuration
        authorizer_config: Optional authorizer configuration
        artifact_bucket: S3 bucket containing the artifact
        artifact_prefix: S3 key/prefix for the artifact
        tags: Additional tags to merge with defaults
        region: AWS region name

    Note:
        The entryPoint/runtime below is the same regardless of which
        custom-code framework (strands or adk) built the artifact at
        artifact_bucket/artifact_prefix — both frameworks' handler.py
        implement the same BedrockAgentCoreApp entrypoint contract at
        src/handler.py, so no agent_framework parameter is needed here.

        platformVersion is always set to "V2" so every runtime gets
        AgentCore Runtime v2's snapshot-restore cold starts with no
        caller-supplied flag; requires boto3>=1.43.95 for the field to
        exist on CreateAgentRuntime.

    Returns:
        create_agent_runtime API response
    """
    import boto3

    client = boto3.client("bedrock-agentcore-control", region_name=region)

    params: dict[str, Any] = {
        "agentRuntimeName": name,
        "description": description,
        "agentRuntimeArtifact": {
            "codeConfiguration": {
                "code": {
                    "s3": {
                        "bucket": artifact_bucket,
                        "prefix": artifact_prefix,
                    }
                },
                "runtime": "PYTHON_3_13",
                "entryPoint": ["opentelemetry-instrument", "src/handler.py"],
            }
        },
        "roleArn": role_arn,
        "protocolConfiguration": {"serverProtocol": protocol},
        "environmentVariables": env_vars,
        "tags": _merge_tags(extra=tags),
        "platformVersion": "V2",
    }

    network_config: dict[str, Any] = {"networkMode": network_mode}
    if network_mode == "VPC" and (vpc_subnet_ids or vpc_security_group_ids):
        network_config["networkModeConfig"] = {
            "subnets": vpc_subnet_ids or [],
            "securityGroups": vpc_security_group_ids or [],
        }
    params["networkConfiguration"] = network_config

    if lifecycle_config is not None:
        params["lifecycleConfiguration"] = lifecycle_config
    if authorizer_config is not None:
        params["authorizerConfiguration"] = authorizer_config

    response = client.create_agent_runtime(**params)
    return response


def create_runtime_endpoint(
    runtime_id: str,
    name: str,
    description: str = "",
    tags: dict[str, str] | None = None,
    region: str = "us-east-1",
) -> dict[str, Any]:
    """
    Create an endpoint for an existing agent runtime.

    Args:
        runtime_id: AgentCore Runtime ID
        name: Name for the endpoint
        description: Optional endpoint description
        tags: Additional tags to merge with defaults
        region: AWS region name

    Returns:
        create_agent_runtime_endpoint API response
    """
    import boto3

    client = boto3.client("bedrock-agentcore-control", region_name=region)

    response = client.create_agent_runtime_endpoint(
        agentRuntimeId=runtime_id,
        name=name,
        description=description,
        tags=_merge_tags(extra=tags),
    )
    return response


def get_runtime(runtime_id: str, region: str) -> dict[str, Any]:
    """
    Get the full details of an agent runtime.

    Args:
        runtime_id: AgentCore Runtime ID
        region: AWS region name

    Returns:
        Full get_agent_runtime API response
    """
    import boto3

    client = boto3.client("bedrock-agentcore-control", region_name=region)
    return client.get_agent_runtime(agentRuntimeId=runtime_id)


def get_runtime_endpoint(
    runtime_id: str, endpoint_name: str, region: str
) -> dict[str, Any]:
    """
    Get the full details of a runtime endpoint.

    Args:
        runtime_id: AgentCore Runtime ID
        endpoint_name: Name of the endpoint
        region: AWS region name

    Returns:
        Full get_agent_runtime_endpoint API response
    """
    import boto3

    client = boto3.client("bedrock-agentcore-control", region_name=region)
    return client.get_agent_runtime_endpoint(
        agentRuntimeId=runtime_id, endpointName=endpoint_name
    )


def delete_runtime_endpoint(
    runtime_id: str, endpoint_name: str, region: str
) -> None:
    """
    Delete a runtime endpoint.

    Args:
        runtime_id: AgentCore Runtime ID
        endpoint_name: Name of the endpoint to delete
        region: AWS region name
    """
    import boto3

    client = boto3.client("bedrock-agentcore-control", region_name=region)
    client.delete_agent_runtime_endpoint(
        agentRuntimeId=runtime_id, endpointName=endpoint_name
    )


def delete_runtime(runtime_id: str, region: str) -> None:
    """
    Delete an agent runtime.

    Args:
        runtime_id: AgentCore Runtime ID to delete
        region: AWS region name
    """
    import boto3

    client = boto3.client("bedrock-agentcore-control", region_name=region)
    client.delete_agent_runtime(agentRuntimeId=runtime_id)


class _Unset:
    """Type of UNSET: an update_runtime() argument the caller didn't pass."""

    def __repr__(self) -> str:
        return "UNSET"


UNSET = _Unset()

# Fields UpdateAgentRuntime accepts that GetAgentRuntime also returns.
# UpdateAgentRuntime replaces the whole configuration: a field it isn't given
# is cleared or reset to its default (a live probe in issue #141 lost the
# description, protocol, env vars and lifecycle that way), so update_runtime()
# starts from the runtime's current values for all of them.
_RUNTIME_UPDATE_FIELDS: tuple[str, ...] = (
    "agentRuntimeArtifact",
    "roleArn",
    "networkConfiguration",
    "description",
    "authorizerConfiguration",
    "requestHeaderConfiguration",
    "protocolConfiguration",
    "lifecycleConfiguration",
    "metadataConfiguration",
    "environmentVariables",
    "filesystemConfigurations",
    "capacityProviderConfiguration",
)


def update_runtime(
    runtime_id: str,
    description: str | None | _Unset = UNSET,
    env_vars: dict[str, str] | None | _Unset = UNSET,
    role_arn: str | None = None,
    authorizer_config: dict[str, Any] | None | _Unset = UNSET,
    artifact_bucket: str | None = None,
    artifact_prefix: str | None = None,
    network_mode: str | None = None,
    vpc_subnet_ids: list[str] | None = None,
    vpc_security_group_ids: list[str] | None = None,
    lifecycle_config: dict | None | _Unset = UNSET,
    region: str = "us-east-1",
) -> dict[str, Any]:
    """
    Update an existing agent runtime, keeping whatever the caller doesn't change.

    UpdateAgentRuntime replaces the runtime's whole configuration, so this reads
    the current one with GetAgentRuntime, applies the caller's changes on top,
    and sends the result. An argument left out keeps its current value:

    - ``description``, ``env_vars``, ``authorizer_config``, ``lifecycle_config``:
      leave out (``UNSET``) to keep, pass ``None`` to remove (the runtime then
      has no description/env vars/authorizer, or the default lifecycle).
    - ``role_arn``, ``network_mode``: ``None`` keeps the current value; both
      are required by the API and can't be removed.
    - The artifact is replaced only when both ``artifact_bucket`` and
      ``artifact_prefix`` are given.

    Args:
        runtime_id: AgentCore Runtime ID to update
        description: Updated description
        env_vars: Updated environment variables (replaces the whole map)
        role_arn: Updated role ARN
        authorizer_config: Authorizer configuration (e.g., {"customJWTAuthorizer": {...}})
        artifact_bucket: S3 bucket for an updated artifact
        artifact_prefix: S3 key for an updated artifact
        network_mode: Updated network mode
        vpc_subnet_ids: Subnets, when network_mode is VPC
        vpc_security_group_ids: Security groups, when network_mode is VPC
        lifecycle_config: Lifecycle configuration
        region: AWS region name

    Note:
        platformVersion is always set to "V2" so every redeploy moves the
        runtime onto AgentCore Runtime v2 as a side effect of the existing
        in-place update, with no caller-supplied flag; requires
        boto3>=1.43.95 for the field to exist on UpdateAgentRuntime.

    Returns:
        update_agent_runtime API response
    """
    import boto3

    client = boto3.client("bedrock-agentcore-control", region_name=region)
    current = client.get_agent_runtime(agentRuntimeId=runtime_id)

    params: dict[str, Any] = {
        field: current[field] for field in _RUNTIME_UPDATE_FIELDS if current.get(field) not in (None, "", {}, [])
    }

    def apply(field: str, value: Any) -> None:
        if isinstance(value, _Unset):
            return
        if value is None:
            params.pop(field, None)
        else:
            params[field] = value

    apply("description", description)
    apply("environmentVariables", env_vars)
    apply("authorizerConfiguration", authorizer_config)
    apply("lifecycleConfiguration", lifecycle_config)
    if role_arn is not None:
        params["roleArn"] = role_arn
    if artifact_bucket and artifact_prefix:
        params["agentRuntimeArtifact"] = {
            "codeConfiguration": {
                "code": {
                    "s3": {
                        "bucket": artifact_bucket,
                        "prefix": artifact_prefix,
                    }
                },
                "runtime": "PYTHON_3_13",
                "entryPoint": ["opentelemetry-instrument", "src/handler.py"],
            }
        }
    if network_mode is not None:
        network_config: dict[str, Any] = {"networkMode": network_mode}
        if network_mode == "VPC" and (vpc_subnet_ids or vpc_security_group_ids):
            network_config["networkModeConfig"] = {
                "subnets": vpc_subnet_ids or [],
                "securityGroups": vpc_security_group_ids or [],
            }
        params["networkConfiguration"] = network_config

    params["agentRuntimeId"] = runtime_id
    params["platformVersion"] = "V2"
    return client.update_agent_runtime(**params)


# Patterns that indicate a value may contain a secret
_SECRET_PATTERNS = [
    re.compile(r"^sk-[a-zA-Z0-9]{20,}"),       # OpenAI-style API keys
    re.compile(r"^AKIA[A-Z0-9]{16}"),            # AWS access key IDs
    re.compile(r"^ghp_[a-zA-Z0-9]{36,}"),        # GitHub personal access tokens
    re.compile(r"^gho_[a-zA-Z0-9]{36,}"),        # GitHub OAuth tokens
    re.compile(r"^xox[bpsar]-"),                  # Slack tokens
    re.compile(r"^eyJ[a-zA-Z0-9_-]{10,}\."),     # JWT tokens
]

_SECRET_KEYWORDS = ["password", "secret", "token", "api_key", "apikey", "private_key"]


def validate_config_values(config: dict[str, str]) -> list[str]:
    """
    Validate that configuration values do not appear to contain secrets.

    Args:
        config: Dictionary of configuration key-value pairs

    Returns:
        List of warning messages for suspicious values
    """
    warnings: list[str] = []

    for key, value in config.items():
        key_lower = key.lower()

        for keyword in _SECRET_KEYWORDS:
            if keyword in key_lower:
                warnings.append(
                    f"Key '{key}' appears to be a secret based on its name. "
                    f"Consider using Secrets Manager instead."
                )
                break

        for pattern in _SECRET_PATTERNS:
            if pattern.match(value):
                warnings.append(
                    f"Value for key '{key}' matches a known secret pattern. "
                    f"Use Secrets Manager to store this value securely."
                )
                break

    return warnings


def store_secret(name: str, value: str, region: str) -> str:
    """
    Store a secret in AWS Secrets Manager.

    Args:
        name: Name for the secret
        value: Secret value to store
        region: AWS region name

    Returns:
        The ARN of the created secret
    """
    import boto3

    client = boto3.client("secretsmanager", region_name=region)
    response = client.create_secret(Name=name, SecretString=value)
    return response["ARN"]


def update_secret(secret_arn: str, value: str, region: str) -> None:
    """
    Update an existing secret value in Secrets Manager.

    Args:
        secret_arn: ARN of the secret to update
        value: New secret value
        region: AWS region name
    """
    import boto3

    client = boto3.client("secretsmanager", region_name=region)
    client.put_secret_value(SecretId=secret_arn, SecretString=value)


def delete_secret(secret_arn: str, region: str) -> None:
    """
    Delete a secret from Secrets Manager.

    Args:
        secret_arn: ARN of the secret to delete
        region: AWS region name
    """
    import boto3

    client = boto3.client("secretsmanager", region_name=region)
    client.delete_secret(SecretId=secret_arn, ForceDeleteWithoutRecovery=True)


def store_large_config(
    agent_name: str,
    key: str,
    value: str,
    bucket: str,
    region: str,
) -> str:
    """
    Store a large configuration value in S3.

    Args:
        agent_name: Name of the agent (used as S3 key prefix)
        key: Configuration key name
        value: Configuration value to store
        bucket: S3 bucket name
        region: AWS region name

    Returns:
        S3 URI in the format s3://{bucket}/{agent_name}/config/{key}
    """
    import boto3

    client = boto3.client("s3", region_name=region)
    s3_key = f"{agent_name}/config/{key}"

    client.put_object(
        Bucket=bucket,
        Key=s3_key,
        Body=value.encode("utf-8"),
        ContentType="text/plain",
    )

    return f"s3://{bucket}/{s3_key}"
