"""The web door in the estate bundle (12 December 2026).

ai-transition docs/designs/web-tools-and-sandbox-reach-2026-12-12.md: web
search and public page reading for the factory's agents, through a small door
of the factory's own at the gateway address (``web-door.py``, whose own tests
are ``test_web_door.py``). This file holds the estate's wiring of it: the
rendered service's shape, that it is off unless its profile is on, that it
listens on the gateway address and its own port only, that its image is the
pinned one, that its search key is a secret file and optional, and that the
README says how to switch it on. **Nothing is started**; only ``docker compose
config`` is run, which needs no engine.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.forge.deploy.test_the_estate_bundle import (
    _IN_IMAGE_HOMES,
    _ONLY_THESE_ARE_INHERITED,
    ESTATE,
    _lines_naming_a_home,
    _rendered,
)

EXAMPLE = ESTATE / ".env.example"


def _example_value(name: str) -> str:
    found = re.search(rf"^{name}=(.*)$", EXAMPLE.read_text(), re.M)
    assert found, f".env.example has no {name} line"
    return found.group(1)


@pytest.fixture(scope="module")
def with_the_door() -> dict:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed here, so there is nothing to render")
    return yaml.safe_load(_rendered(profiles="local-bus,web-door"))


@pytest.fixture(scope="module")
def without_the_door() -> dict:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed here, so there is nothing to render")
    return yaml.safe_load(_rendered())


def test_the_door_is_off_unless_its_profile_is_on(without_the_door, with_the_door):
    assert "web-door" not in without_the_door["services"]
    assert "web-door" in with_the_door["services"]
    assert with_the_door["services"]["web-door"].get("profiles") == ["web-door"]


def test_with_the_door_on_the_bundle_still_names_no_home(with_the_door):
    for line in _lines_naming_a_home(_rendered(profiles="local-bus,web-door")):
        assert any(home in line for home in _IN_IMAGE_HOMES), line.strip()


def test_the_door_holds_its_key_as_a_file_and_is_hardened_like_the_model_door(with_the_door):
    door = with_the_door["services"]["web-door"]
    declared = door.get("environment") or {}
    assert set(declared) == {"WEB_DOOR_BIND", "WEB_DOOR_SEARCH_KEY_FILE", "WEB_DOOR_SEARCHES_PER_DAY"}
    assert declared["WEB_DOOR_SEARCH_KEY_FILE"] == "/run/secrets/web_door_search_key"
    assert all("WEB_DOOR_SEARCH_KEY" not in str(v) for v in declared.values())
    assert [(s["source"], s["target"]) for s in door.get("secrets") or []] == [
        ("web-door-search-key", "web_door_search_key")
    ]
    assert with_the_door["secrets"]["web-door-search-key"]["environment"] == "WEB_DOOR_SEARCH_KEY"

    assert door.get("cap_drop") == ["ALL"]
    assert not door.get("cap_add")
    assert "no-new-privileges:true" in (door.get("security_opt") or [])
    assert not door.get("privileged")
    # The Python image runs as root by default; the door runs as nobody.
    user = str(door.get("user") or "")
    assert re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", user), user
    assert door.get("network_mode") == "host"
    assert "ports" not in door
    assert door.get("restart") == "unless-stopped"
    assert "@sha256:" in door["image"]
    assert door.get("command") == ["python3", "-I", "/usr/local/etc/web-door/web-door.py"]

    binds = [v for v in door.get("volumes") or [] if v.get("type") == "bind"]
    assert len(binds) == 1, binds
    assert binds[0]["target"] == "/usr/local/etc/web-door/web-door.py"
    assert binds[0].get("read_only") is True
    assert Path(binds[0]["source"]).resolve() == (ESTATE / "web-door.py").resolve()


def test_the_door_listens_only_on_the_gateway_address_and_its_own_port(with_the_door):
    gateway = _example_value("FACTORY_GATEWAY_ADDRESS")
    port = _example_value("WEB_DOOR_PORT")
    door = with_the_door["services"]["web-door"]
    assert door["environment"]["WEB_DOOR_BIND"] == f"{gateway}:{port}"
    assert port == "31826"
    others = {
        _example_value(name)
        for name in ("MODEL_DOOR_PORT", "FLEET_MEMORY_SANDBOX_PORT", "FLEET_MEMORY_PORT")
    }
    assert port not in others, "the web door has a gateway port of its own"
    assert port not in _example_value("GIT_DOOR_PORTS").split(",")
    assert "\nWEB_DOOR_BIND=" not in EXAMPLE.read_text()
    compose = (ESTATE / "compose.yaml").read_text()
    assert "WEB_DOOR_BIND: ${FACTORY_GATEWAY_ADDRESS:?" in compose


def test_an_env_file_without_the_door_s_lines_still_renders(tmp_path):
    """A machine's env file from before this door has none of its lines. With
    the profile off the estate must render exactly as before, so the door's
    image and port use ':-', as the Git door's do."""
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed here, so there is nothing to render")
    import hashlib
    import os

    older = tmp_path / "older.env"
    older.write_text("".join(
        line + "\n" for line in EXAMPLE.read_text().splitlines()
        if not line.startswith(("FACTORY_WEB_DOOR_IMAGE=", "WEB_DOOR_", "FACTORY_WEB_DOOR_URL="))
    ))
    bare = {name: os.environ[name] for name in _ONLY_THESE_ARE_INHERITED if name in os.environ}
    bare["FORGE_PUBLISHER_BRIDGE"] = "fpb" + hashlib.sha256(b"forge-estate-bundle-check").hexdigest()[:12]
    done = subprocess.run(
        ["docker", "compose", "--project-name", "forge-estate-bundle-check",
         "--env-file", str(older), "--file", "compose.yaml", "config"],
        cwd=ESTATE, env=bare, capture_output=True, text=True, timeout=180,
    )
    assert done.returncode == 0, done.stderr
    assert "web-door" not in yaml.safe_load(done.stdout)["services"]


def test_the_door_image_agrees_with_the_pins_file():
    pins = (ESTATE / "estate-pins.conf").read_text()
    image = re.search(r"^WEB_DOOR_BASE_IMAGE=(\S+)$", pins, re.M).group(1)
    digest = re.search(r"^WEB_DOOR_BASE_DIGEST=(sha256:[0-9a-f]{64})$", pins, re.M).group(1)
    assert image.startswith("python:")
    assert f"\nFACTORY_WEB_DOOR_IMAGE={image}@{digest}\n" in EXAMPLE.read_text()


def test_the_search_key_is_optional_and_never_written_in_the_example():
    """Compose refuses to start a service whose secret reads a variable that
    is not defined at all (checked by starting a copy of the door, 12
    December 2026), so the example defines the name, empty: the door then
    starts with no key and answers search with "not configured"."""
    assert _example_value("WEB_DOOR_SEARCH_KEY") == ""


def test_the_sandbox_is_handed_the_door_s_address_built_from_the_gateway():
    assert _example_value("FACTORY_WEB_DOOR_URL") == "http://${FACTORY_GATEWAY_ADDRESS}:${WEB_DOOR_PORT}"
    names = _example_value("SANDBOX_ENV_NAMES").split()
    assert "FACTORY_WEB_DOOR_URL" in names
    assert not any(name.startswith("WEB_DOOR_") for name in names), "the key never enters a sandbox"


def test_the_estate_readme_documents_the_web_door():
    readme = (ESTATE / "README.md").read_text()
    assert "## The web door" in readme
    for needed in ("web-door", "web-door.py", "WEB_DOOR_SEARCH_KEY", "WEB_DOOR_PORT",
                   "FACTORY_WEB_DOOR_URL", "COMPOSE_PROFILES", "31826",
                   "WEB_DOOR_SEARCHES_PER_DAY", "guard"):
        assert needed in readme, needed
