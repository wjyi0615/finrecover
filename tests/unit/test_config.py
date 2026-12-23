"""Exercise the configuration boundary with synthetic, non-production inputs."""

import copy
import os
import stat

import pytest
import yaml

from finrecover.config import (
    MAX_CONFIG_BYTES,
    TEMPLATE,
    ConfigError,
    create_config,
    load_config,
    parse_config,
    validate_environment,
)

CANARY = "synthetic-sensitive-marker"


@pytest.fixture
def data():
    return yaml.safe_load(TEMPLATE)


def test_template_and_environment():
    config = parse_config(TEMPLATE)
    assert config.services[0].name == "example-postgres"
    assert config.storage.type == "restic"
    environ = dict.fromkeys(["DATABASE_URL", "RESTIC_REPOSITORY", "RESTIC_PASSWORD"], CANARY)
    validate_environment(config, environ)
    assert CANARY not in config.model_dump_json()


@pytest.mark.parametrize("value", [None, "", "  \t\n"])
def test_missing_or_blank_environment(value):
    env = dict.fromkeys(["DATABASE_URL", "RESTIC_REPOSITORY"], CANARY)
    if value is not None:
        env["RESTIC_PASSWORD"] = value
    with pytest.raises(ConfigError) as error:
        validate_environment(parse_config(TEMPLATE), env)
    assert "storage.password_env" in str(error.value)
    assert CANARY not in str(error.value)


@pytest.mark.parametrize("value", [True, 1.0, "1", 0, 2, None])
def test_version_is_strict(data, value):
    data["version"] = value
    with pytest.raises(ConfigError, match="version"):
        parse_config(yaml.safe_dump(data))


@pytest.mark.parametrize("field", ["version", "services", "storage"])
def test_required_root_fields(data, field):
    del data[field]
    with pytest.raises(ConfigError, match="Required setting"):
        parse_config(yaml.safe_dump(data))


@pytest.mark.parametrize("section", ["root", "service", "recovery", "storage"])
def test_unknown_fields_and_plaintext_credentials_never_echo(data, section):
    target = {
        "root": data,
        "service": data["services"][0],
        "recovery": data["services"][0].setdefault("recovery", {"target_env": "TARGET"}),
        "storage": data["storage"],
    }[section]
    target[CANARY] = {"password": CANARY}
    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(data))
    assert "Unsupported setting" in str(error.value)
    assert CANARY not in str(error.value)


@pytest.mark.parametrize(
    "section,field",
    [
        ("service", "name"),
        ("service", "type"),
        ("service", "connection_env"),
        ("recovery", "target_env"),
        ("storage", "type"),
        ("storage", "repository_env"),
        ("storage", "password_env"),
    ],
)
def test_required_nested_fields(data, section, field):
    target = {
        "service": data["services"][0],
        "recovery": data["services"][0].setdefault("recovery", {"target_env": "TARGET"}),
        "storage": data["storage"],
    }[section]
    del target[field]
    with pytest.raises(ConfigError, match="Required setting"):
        parse_config(yaml.safe_dump(data))


@pytest.mark.parametrize("name", ["", "Upper", "../escape", "x/y", "-option", "a b", "a" * 64, 123])
def test_invalid_service_names(data, name):
    data["services"][0]["name"] = name
    with pytest.raises(ConfigError, match="name"):
        parse_config(yaml.safe_dump(data))


def test_duplicate_services(data):
    data["services"].append(copy.deepcopy(data["services"][0]))
    with pytest.raises(ConfigError, match="unique"):
        parse_config(yaml.safe_dump(data))


def test_distinct_services(data):
    second = copy.deepcopy(data["services"][0])
    second["name"] = "second_service"
    data["services"].append(second)
    assert len(parse_config(yaml.safe_dump(data)).services) == 2


@pytest.mark.parametrize("value", [[], {}, None, "service"])
def test_services_must_be_nonempty_list(data, value):
    data["services"] = value
    with pytest.raises(ConfigError):
        parse_config(yaml.safe_dump(data))


@pytest.mark.parametrize("section", ["services", "storage"])
def test_unsupported_engine(data, section):
    target = data[section][0] if section == "services" else data[section]
    target["type"] = CANARY
    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(data))
    assert "Unsupported type" in str(error.value)
    assert CANARY not in str(error.value)


@pytest.mark.parametrize(
    "reference",
    [
        "postgresql://user:secret@localhost/db",
        "${DATABASE_URL}",
        "bad-name",
        "lowercase",
        "",
        "X" * 129,
        1,
    ],
)
def test_environment_references_are_names(data, reference):
    data["services"][0]["connection_env"] = reference
    with pytest.raises(ConfigError, match="connection_env"):
        parse_config(yaml.safe_dump(data))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "null",
        "[]",
        "version: [",
        "version: 1\nversion: 1",
        "{a: 1, a: 2}",
        "x: {y: 1, y: 2}",
        "!!python/object/apply:os.system ['not-executed']",
        "x: &x [*x]",
        "x: &x {name: x}\ny: {<<: *x}",
        "{1: x}",
        "{[x]: y}",
        "version: 1\n---\nversion: 1",
        "[" * 17 + "]" * 17,
    ],
)
def test_unsafe_invalid_or_ambiguous_yaml(text):
    with pytest.raises(ConfigError):
        parse_config(text)


def test_yaml_error_hides_source():
    with pytest.raises(ConfigError) as error:
        parse_config(f"password: [{CANARY}")
    assert "line" in str(error.value)
    assert CANARY not in str(error.value)


@pytest.mark.parametrize(
    "value", [f"!!int {CANARY}", f"!!bool {CANARY}", f"!!float {CANARY}", "2026-99-99"]
)
def test_scalar_constructor_errors_are_safe(value):
    with pytest.raises(ConfigError, match="Invalid or unsupported YAML") as error:
        parse_config(f"version: {value}")
    assert CANARY not in str(error.value)


def test_size_limit(tmp_path):
    text = "#" + "x" * MAX_CONFIG_BYTES
    with pytest.raises(ConfigError, match="64 KiB"):
        parse_config(text)
    path = tmp_path / "large.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError, match="64 KiB"):
        load_config(path)


def test_load_errors_hide_local_paths(tmp_path):
    path = tmp_path / CANARY
    with pytest.raises(ConfigError) as error:
        load_config(path)
    assert CANARY not in str(error.value)
    path.write_bytes(b"\xff")
    with pytest.raises(ConfigError, match="UTF-8"):
        load_config(path)


def test_create_private_template_and_refuse_overwrite(tmp_path):
    path = tmp_path / "finrecover.yaml"
    create_config(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_config(path).version == 1
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        create_config(path)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("dangling", [True, False])
def test_no_symlink_following(tmp_path, dangling):
    target = tmp_path / "target"
    if not dangling:
        target.write_text(CANARY)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(FileExistsError):
        create_config(link)
    with pytest.raises(ConfigError):
        load_config(link)
    assert link.is_symlink()
    assert not target.exists() if dangling else target.read_text() == CANARY


def test_special_files_are_not_read(tmp_path):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    with pytest.raises(ConfigError, match="regular file"):
        load_config(fifo)
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_publish_failure_cleans_temporary_file(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError("synthetic failure")

    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(OSError):
        create_config(tmp_path / "config.yaml")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("error_type", [IndexError, AttributeError, RuntimeError])
def test_non_constructor_program_errors_propagate(monkeypatch, error_type):
    def fail(*args, **kwargs):
        raise error_type("program defect")

    monkeypatch.setattr(yaml, "parse", fail)
    with pytest.raises(error_type, match="program defect"):
        parse_config(TEMPLATE)


def test_recovery_reference_is_optional_but_checked(data):
    environ = dict.fromkeys(["DATABASE_URL", "RESTIC_REPOSITORY", "RESTIC_PASSWORD"], CANARY)
    data["services"][0]["recovery"] = {"target_env": "TARGET"}
    with pytest.raises(ConfigError, match="recovery.target_env"):
        validate_environment(parse_config(yaml.safe_dump(data)), environ)
