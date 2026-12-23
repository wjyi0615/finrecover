"""Version-1 configuration boundary. Environment values never enter the model."""

import os
import stat
from collections.abc import Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from yaml.events import AliasEvent, CollectionEndEvent, CollectionStartEvent
from yaml.nodes import MappingNode, ScalarNode

MAX_CONFIG_BYTES = 65_536
MAX_DEPTH = 16
ENV_NAME = Annotated[str, Field(pattern=r"^[A-Z_][A-Z0-9_]*$", max_length=128)]
SERVICE_NAME = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]*$", max_length=63)]

TEMPLATE = """# Store credentials in environment variables, never in this file.
version: 1

services:
  - name: example-postgres
    type: postgresql
    connection_env: DATABASE_URL

storage:
  type: restic
  repository_env: RESTIC_REPOSITORY
  password_env: RESTIC_PASSWORD
"""


class ConfigError(ValueError):
    """Contains only diagnostics safe for public output."""

    def __init__(self, messages: list[str]):
        self.messages = messages
        super().__init__("; ".join(messages))


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class Recovery(Settings):
    target_env: ENV_NAME


class Service(Settings):
    name: SERVICE_NAME
    type: Literal["postgresql"]
    connection_env: ENV_NAME
    # Only for enrolled recovery trials. verify always creates its own target.
    recovery: Recovery | None = None


class Storage(Settings):
    type: Literal["restic"]
    repository_env: ENV_NAME
    password_env: ENV_NAME


class Config(Settings):
    version: Annotated[int, Field(ge=1, le=1)]
    services: Annotated[list[Service], Field(min_length=1, max_length=100)]
    storage: Storage

    @model_validator(mode="after")
    def unique_services(self) -> "Config":
        names = [service.name for service in self.services]
        if len(names) != len(set(names)):
            raise ValueError("Service names must be unique.")
        return self


class ConfigLoader(yaml.SafeLoader):
    """SafeLoader with duplicate keys rejected before they can overwrite values."""

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict:
        keys = set()
        for key, _ in node.value:
            if not isinstance(key, ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                raise ConfigError(
                    ["YAML mapping keys must be strings; merge keys are unsupported."]
                )
            if key.value in keys:
                raise ConfigError([f"Duplicate YAML key at line {key.start_mark.line + 1}."])
            keys.add(key.value)
        return super().construct_mapping(node, deep=deep)


def construct_checked_scalar(loader: ConfigLoader, node: ScalarNode):
    # Catch only documented/reproduced failures inside PyYAML's scalar constructors.
    constructor, errors = SCALAR_CONSTRUCTORS[node.tag]
    try:
        return constructor(loader, node)
    except errors:
        raise ConfigError(["Invalid or unsupported YAML."]) from None


SCALAR_CONSTRUCTORS = {
    "tag:yaml.org,2002:int": (yaml.SafeLoader.construct_yaml_int, (ValueError, IndexError)),
    "tag:yaml.org,2002:float": (yaml.SafeLoader.construct_yaml_float, (ValueError, IndexError)),
    "tag:yaml.org,2002:bool": (yaml.SafeLoader.construct_yaml_bool, (KeyError,)),
    "tag:yaml.org,2002:timestamp": (
        yaml.SafeLoader.construct_yaml_timestamp,
        (ValueError, OverflowError, AttributeError),
    ),
}
for scalar_tag in SCALAR_CONSTRUCTORS:
    ConfigLoader.add_constructor(scalar_tag, construct_checked_scalar)


def parse_config(text: str) -> Config:
    """Parse a bounded, single YAML document without echoing input on errors."""
    if len(text.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise ConfigError(["Configuration exceeds the 64 KiB limit."])
    try:
        depth = 0
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, AliasEvent):
                raise ConfigError(["YAML aliases are unsupported; use explicit settings."])
            if isinstance(event, CollectionStartEvent):
                depth += 1
                if depth > MAX_DEPTH:
                    raise ConfigError(["YAML nesting exceeds the 16-level limit."])
            elif isinstance(event, CollectionEndEvent):
                depth -= 1
        data = yaml.load(text, Loader=ConfigLoader)
    except ConfigError:
        raise
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ConfigError([f"Invalid or unsupported YAML{location}."]) from None
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        # Unknown keys and even Pydantic's context/message can contain user secrets.
        fields = {
            "version",
            "services",
            "storage",
            "name",
            "type",
            "connection_env",
            "recovery",
            "target_env",
            "repository_env",
            "password_env",
        }
        reasons = {
            "missing": "Required setting is missing.",
            "extra_forbidden": "Unsupported setting; plaintext credentials are not accepted.",
            "literal_error": "Unsupported type; services use postgresql and storage uses restic.",
            "string_pattern_mismatch": "Invalid name; use the documented service/env naming rules.",
            "string_too_long": "Name exceeds the documented length limit.",
            "too_short": "At least one service is required.",
            "too_long": "At most 100 services are supported.",
            "greater_than_equal": "Only configuration version 1 is supported.",
            "less_than_equal": "Only configuration version 1 is supported.",
            "value_error": "Service names must be unique.",
        }
        messages = []
        for error in exc.errors(include_input=False, include_context=False, include_url=False):
            location = (
                ".".join(
                    str(part) if isinstance(part, int) or part in fields else "<unknown>"
                    for part in error["loc"]
                )
                or "config"
            )
            reason = reasons.get(
                error["type"], "Wrong value type; consult the configuration schema."
            )
            messages.append(f"{location}: {reason}")
        raise ConfigError(messages) from None


def load_config(path: Path) -> Config:
    """Read only a regular UTF-8 file; reject a final symlink or special file."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ConfigError(["Configuration must be a regular file."])
            raw = stream.read(MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        raise ConfigError(
            ["Configuration not found; run finrecover init or select --config."]
        ) from None
    except OSError:
        raise ConfigError(
            ["Cannot read configuration; check permissions and avoid symlinks."]
        ) from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise ConfigError(["Configuration exceeds the 64 KiB limit."])
    try:
        return parse_config(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise ConfigError(["Configuration must be UTF-8 text."]) from None


def validate_environment(config: Config, environ: Mapping[str, str]) -> None:
    references = [
        ("storage.repository_env", config.storage.repository_env),
        ("storage.password_env", config.storage.password_env),
    ]
    for index, service in enumerate(config.services):
        references.append((f"services.{index}.connection_env", service.connection_env))
        if service.recovery is not None:
            references.append(
                (f"services.{index}.recovery.target_env", service.recovery.target_env)
            )
    messages = [
        f"{field}: Referenced environment variable is missing or blank."
        for field, name in references
        if not environ.get(name, "").strip()
    ]
    if messages:
        raise ConfigError(messages)


def create_config(path: Path) -> None:
    """Publish a complete private template with an atomic, no-clobber hard link."""
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".finrecover-"
    ) as stream:
        stream.write(TEMPLATE)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, path)
