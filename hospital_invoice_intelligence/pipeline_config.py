import re

import yaml

from hospital_invoice_intelligence.configuration import (
    CONFIG_DIR, ConfigLoader, ConfigurationError, _validate_shape, integer, matches, one_of,
)

SCHEMA = {
    "environment": one_of("dev"),
    "github": {
        "owner": matches(r"[A-Za-z0-9-]{1,39}"),
        "repository": matches(r"[A-Za-z0-9_.-]{1,100}"),
        "branch": one_of("main"),
        "trusted_pr_actor_ids": lambda ids: isinstance(ids, list) and bool(ids)
        and all(matches(r"[0-9]{1,20}")(value) for value in ids),
    },
    "connection": {
        "arn": lambda value: value is None or matches(
            r"arn:aws:(?:codeconnections|codestar-connections):us-east-2:[0-9]{12}:connection/[0-9a-f-]{36}"
        )(value),
        "name": matches(r"[A-Za-z0-9-]{1,32}"),
    },
    "build": {"compute": one_of("SMALL", "MEDIUM", "LARGE"), "timeout_minutes": integer(10, 120)},
    "artifact_retention_days": integer(7, 365),
    "reviewer": {
        "model_id": matches(r"[a-z0-9][a-zA-Z0-9_.:-]+"),
        "max_tokens": integer(256, 4096),
        "temperature": lambda value: type(value) in (int, float) and 0 <= value <= 1,
    },
}


def load_pipeline_config(account: str, path=CONFIG_DIR / "pipeline.yaml") -> dict:
    try:
        with path.open(encoding="utf-8-sig") as source:
            config = yaml.load(source, Loader=ConfigLoader)
    except (OSError, yaml.YAMLError) as error:
        raise ConfigurationError("Cannot load pipeline.yaml") from error
    _validate_shape(config, SCHEMA, "pipeline")
    arn = config["connection"]["arn"]
    if arn and arn.split(":")[4] != account:
        raise ConfigurationError("The GitHub connection must be in the Dev account")
    return config
