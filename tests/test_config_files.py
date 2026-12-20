"""The shipped configuration files: complete (every setting listed, with the value in force),
valid, and the local (src/) and container (docker/) copies alike but for chosen values."""

import re
import tomllib
import typing
from pathlib import Path

import pytest
from pydantic import BaseModel

from backends import AnyProcessingConfig
from config.settings import Settings

ROOT = Path(__file__).resolve().parent.parent
SERVER_CONFIGS = {
    "src": ROOT / "src/markgate/config/server_config.toml",
    "docker": ROOT / "docker/mounts_config/markgate/config/server_config.toml",
}
SECRET_EXAMPLES = {
    "src": ROOT / "src/markgate/config/.env.secret.example",
    "docker": ROOT / "docker/mounts_config/markgate/config/.env.secret.example",
}
BACKEND_CONFIGS = {
    ROOT / "src/markgate/config/backend_config.toml": SECRET_EXAMPLES["src"],
    ROOT / "docker/mounts_config/markgate/config/backend_config.toml": SECRET_EXAMPLES[
        "docker"
    ],
    ROOT
    / "docker/mounts_config_dev/markgate/config/backend_config.toml": SECRET_EXAMPLES[
        "docker"
    ],
}
SECRETS = {
    "aws_access_key_id",
    "aws_secret_access_key",
    "client_api_key_admin",
    "client_api_key_auto",
    "client_api_key_images",
}
"""Settings that go in .env.secret, never in server_config.toml."""
CHOSEN_DIFFERENCES = {"admin_listen_port", "verbose_errors", "auto_route_enabled"}
"""Local development (src/) vs container (docker/): own admin listener in the container,
verbose errors on the shared dev/main stack, the demo auto selector only locally."""


def load(path: Path) -> dict:
    with path.open("rb") as f:
        return tomllib.load(f)


def variables(path: Path) -> set[str]:
    return set(re.findall(r"^([A-Z0-9_.]+)=", path.read_text(), re.MULTILINE))


@pytest.mark.parametrize("name", SERVER_CONFIGS)
def test_server_config_lists_every_setting_but_the_secrets(name):
    keys = list(load(SERVER_CONFIGS[name]))
    assert set(keys) == set(Settings.model_fields) - SECRETS
    assert len(keys) == len(set(keys))


@pytest.mark.parametrize("name", SERVER_CONFIGS)
def test_server_config_is_valid(name):
    Settings.model_validate(load(SERVER_CONFIGS[name]))


def test_src_and_docker_server_configs_differ_only_by_choice():
    src, docker = load(SERVER_CONFIGS["src"]), load(SERVER_CONFIGS["docker"])
    assert list(src) == list(docker)  # same keys, same order
    assert {k for k in src if src[k] != docker[k]} == CHOSEN_DIFFERENCES


def test_secret_examples_alike_and_complete():
    src, docker = (variables(path) for path in SECRET_EXAMPLES.values())
    assert src == docker
    assert {name.upper() for name in SECRETS} <= src


@pytest.mark.parametrize(
    "backend_config", BACKEND_CONFIGS, ids=lambda p: str(p.relative_to(ROOT))
)
def test_backend_config_secrets_are_in_the_example(backend_config):
    text = "\n".join(
        line
        for line in backend_config.read_text().splitlines()
        if not line.lstrip().startswith("#")
    )
    referenced = set(re.findall(r"\$\{([A-Z0-9_.]+)\}", text))
    assert referenced <= variables(BACKEND_CONFIGS[backend_config])


SUBTABLES = ("query_params", "custom_headers", "aliases")
MODELS = {
    typing.get_args(model.model_fields["backend_type"].annotation)[0]: model
    for model in typing.get_args(typing.get_args(AnyProcessingConfig)[0])
}


def backend_regions(text: str) -> dict[str, str]:
    """Each backend's lines: its tables (set or commented), up to the next backend's."""
    regions: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        if header := re.match(
            r'^\s*(?:#\s*)?\[\[?backends\.("[^"]+"|[A-Za-z0-9_-]+)', line
        ):
            current = header.group(1).strip('"')
        if current:
            regions[current] = regions.get(current, "") + line + "\n"
    return regions


def mentioned(region: str, key: str) -> bool:
    """Set or commented, as a key (`key =`) or a table (`[backends.<name>.key]`)."""
    return bool(
        re.search(rf"^\s*(#\s*)?{key}\s*=", region, re.MULTILINE)
        or re.search(
            rf"^\s*(#\s*)?\[\[?backends\.[^\]]+\.{key}\]", region, re.MULTILINE
        )
    )


@pytest.mark.parametrize(
    "backend_config", BACKEND_CONFIGS, ids=lambda p: str(p.relative_to(ROOT))
)
def test_backend_config_lists_every_key_of_each_backend(backend_config):
    """Every field and query param of a backend's type is there, set or commented."""
    text = backend_config.read_text()
    regions = backend_regions(text)
    missing = []
    for name, entry in tomllib.loads(text)["backends"].items():
        model = MODELS[entry["backend_type"]]
        keys = list(model.model_fields)
        query_params = model.model_fields.get("query_params")
        if query_params and isinstance(query_params.annotation, type):
            assert issubclass(query_params.annotation, BaseModel)
            keys += list(query_params.annotation.model_fields)
        missing += [
            f"{name}.{key}" for key in keys if not mentioned(regions[name], key)
        ]
    assert missing == []
