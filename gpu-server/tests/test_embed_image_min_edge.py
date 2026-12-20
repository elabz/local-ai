"""Degenerate images are rejected as bad input before they reach the GPU.

On 2026-12-20 a 1x1-pixel image (shape (1, 1, 3), read as channels-first by
the HF processor) broke the CUDA context of both vision-embed replicas. Both
image services share the same input parser, so both are checked here.
"""

import base64
import importlib.util
import io
import sys
import types
from pathlib import Path

import pytest

Image = pytest.importorskip("PIL.Image")

GPU_SERVER = Path(__file__).resolve().parents[1]


def _load_image_input(service: str, monkeypatch):
    settings = types.SimpleNamespace(
        max_image_edge=1024,
        min_image_edge=8,
        max_image_bytes=10 * 1024 * 1024,
        max_input_items=64,
        allow_image_urls=False,
        image_fetch_timeout=10,
    )
    monkeypatch.setitem(sys.modules, "config", types.SimpleNamespace(settings=settings))
    spec = importlib.util.spec_from_file_location(
        f"{service.replace('-', '_')}_image_input", GPU_SERVER / service / "image_input.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _data_uri(width: int, height: int) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 100, 50)).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


@pytest.mark.parametrize("service", ["vision-embed", "dino-embed"])
@pytest.mark.parametrize(
    "size",
    [(1, 1), (3, 200), (200, 3), (4000, 3)],  # the last one is 1024x0.77 -> 1px tall after downscaling
)
def test_degenerate_image_is_rejected_as_input_error(service, size, monkeypatch):
    image_input = _load_image_input(service, monkeypatch)
    with pytest.raises(image_input.ImageInputError, match="at least 8 pixels"):
        image_input.parse_input([{"image": _data_uri(*size)}])


@pytest.mark.parametrize("service", ["vision-embed", "dino-embed"])
def test_small_but_valid_image_is_accepted(service, monkeypatch):
    image_input = _load_image_input(service, monkeypatch)
    [item] = image_input.parse_input([_data_uri(8, 8)])
    assert item.modality == "image" and item.image.size == (8, 8)
