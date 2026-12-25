"""Tests for scripts/check-image-pins.py (pin-floating-container-images, design D2)."""

import importlib.util
import io
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-image-pins.py"
spec = importlib.util.spec_from_file_location("check_image_pins", SCRIPT)
assert spec is not None and spec.loader is not None
pins = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pins)

DIGEST = "sha256:" + "a" * 64


def rendered(stack, **images):
    """What `docker compose config --format json` prints, cut to what the check reads."""
    return {"name": stack, "services": {svc: {"image": image} for svc, image in images.items()}}


@pytest.mark.parametrize("image", [
    f"caddy:2-alpine@{DIGEST}",
    f"ghcr.io/org/app@{DIGEST}",
    "local-ai-llama:latest",
])
def test_pinned_and_locally_built_images_pass(image):
    assert pins.check(rendered("gpu-server", svc=image)) == []


@pytest.mark.parametrize("image", [
    "postgres:16-alpine",
    "postgres",
    "postgres:16-alpine@sha256:abc123",  # not a whole digest
    "ghcr.io/org/local-ai-llama:latest",  # the allowlist is for the start of the name
    "local-ai-evil/thing:latest",  # a registry namespace, not a local image
])
def test_unpinned_image_fails_and_names_stack_and_image(image):
    problems = pins.check(rendered("litellm", db=image, web=f"caddy@{DIGEST}"))
    assert len(problems) == 1
    assert "litellm" in problems[0] and image in problems[0]


def test_service_built_without_an_image_name_passes():
    assert pins.check({"name": "s", "services": {"a": {"build": {"context": "."}}}}) == []


def test_config_without_services_fails():
    assert len(pins.check({"name": "empty", "services": {}})) == 1


def test_main_checks_every_file(tmp_path, capsys):
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text(json.dumps(rendered("litellm", proxy=f"proxy@{DIGEST}")))
    bad.write_text(json.dumps(rendered("langfuse", cache="redis:7-alpine")))

    assert pins.main([str(good)]) == 0
    capsys.readouterr()
    assert pins.main([str(bad), str(good)]) == 1
    out = capsys.readouterr().out
    assert "langfuse" in out and "redis:7-alpine" in out


@pytest.mark.parametrize("text", ["", "services: {}", "[]"])
def test_main_rejects_input_that_is_not_a_rendered_config(text, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    with pytest.raises(SystemExit) as error:
        pins.main([])
    assert error.value.code == 2
