"""values-linagora.yaml's Ingress sends each URL to the same path on the API.

ingress-nginx's ``rewrite-target`` replaces the matched path: ``/$1`` takes
``$1`` from a capture group the chart's OpenRAG paths (``/`` and ``/app/``)
don't have, and ``/`` drops the path outright. Either way every request
reached the API as ``/``.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
CHART_DIR = ROOT / "infra" / "charts" / "openrag-stack"


def test_the_overlay_rewrites_no_path() -> None:
    overlay = yaml.safe_load((CHART_DIR / "values-linagora.yaml").read_text(encoding="utf-8"))
    annotations = overlay["openrag"]["ingress"].get("annotations") or {}
    assert "nginx.ingress.kubernetes.io/rewrite-target" not in annotations
    assert "nginx.ingress.kubernetes.io/use-regex" not in annotations
