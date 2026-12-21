"""Every model cache of the images that run Docling lives in the mounted model volume (#1611).

The deployments mount ``/app/model_weights`` (Compose ``MODEL_WEIGHTS_VOLUME``,
the chart's model PVC). A cache outside it is downloaded again by every new
container, and can't be downloaded at all by one without internet access.
EasyOCR's, which Docling's OCR uses, is not in the Hugging Face cache.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
IMAGES = ("api.Dockerfile", "ray.Dockerfile")
MODEL_VOLUME = "/app/model_weights"


def _env(dockerfile: str) -> dict[str, str]:
    """The image's ``ENV NAME=${NAME:-default}`` or ``ENV NAME=value`` lines, the default kept; the last one wins."""
    values: dict[str, str] = {}
    for name, value in re.findall(r"^ENV (\w+)=(\S+)", (ROOT / "infra" / "docker" / dockerfile).read_text(), re.M):
        default = re.fullmatch(r"\$\{\w+:-(.+)\}", value)
        values[name] = default.group(1) if default else value
    return values


@pytest.mark.parametrize("dockerfile", IMAGES)
@pytest.mark.parametrize("variable", ["HF_HOME", "HF_HUB_CACHE", "EASYOCR_MODULE_PATH"])
def test_the_image_keeps_its_model_cache_in_the_model_volume(dockerfile, variable):
    value = _env(dockerfile).get(variable)
    assert value is not None, f"{dockerfile} doesn't set {variable}"
    assert value == MODEL_VOLUME or value.startswith(MODEL_VOLUME + "/")
