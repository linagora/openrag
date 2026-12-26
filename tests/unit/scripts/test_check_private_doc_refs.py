from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "check_private_doc_refs", Path(__file__).parents[3] / "scripts/check_private_doc_refs.py"
)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)

# Built, so that this file cites nothing itself.
SPEC = "IDX" + "_03B_SPEC"


def _repo(tmp_path: Path, files: dict[str, str | bytes]) -> Path:
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    return tmp_path


def test_the_repository_cites_no_more_than_its_known_references():
    assert guard.main() == 0


@pytest.mark.parametrize(
    ("text", "cites"),
    [
        (f"see {SPEC} section 6", True),
        ("see " + "IDX" + "_07", True),
        ("see " + "IDX" + "_PLAN_INTERNAL.md", True),
        ("_VALID_" + "IDX" + "_CONFIG = {}", False),
        ("IDX" + "_CONFIG", False),
        ("RETRY" + "_IDX" + "_1 = 3", False),
        ("#1599, the backend switch", False),
    ],
)
def test_what_counts_as_a_citation(text, cites):
    assert bool(guard.REFERENCE.search(text)) is cites


def test_a_new_citation_fails_with_what_to_cite_instead(tmp_path, monkeypatch, capsys):
    root = _repo(tmp_path, {"a.py": f"# {SPEC}\n", "b.md": "nothing\n"})
    monkeypatch.setattr(guard, "KNOWN_REFERENCES", {})

    assert guard.main(root) == 1

    out = capsys.readouterr().out
    assert out.startswith("a.py: 1 citation(s)") and "Cite the public issue instead" in out
    assert "b.md" not in out


def test_a_known_file_may_not_cite_more_than_its_entry(tmp_path, monkeypatch, capsys):
    root = _repo(tmp_path, {"a.py": f"# {SPEC}\n# {SPEC}\n"})
    monkeypatch.setattr(guard, "KNOWN_REFERENCES", {"a.py": 1})

    assert guard.main(root) == 1
    assert "2 citation(s) of a design document that is not public, 1 allowed" in capsys.readouterr().out


@pytest.mark.parametrize("files", [{"a.py": "# cleaned up\n"}, {}], ids=["fewer citations", "file removed"])
def test_an_entry_above_what_the_file_cites_must_be_lowered(tmp_path, monkeypatch, capsys, files):
    root = _repo(tmp_path, {"other.txt": "x\n", **files})
    monkeypatch.setattr(guard, "KNOWN_REFERENCES", {"a.py": 1})

    assert guard.main(root) == 1
    assert "a.py: 0 citation(s), 1 listed. Lower its entry" in capsys.readouterr().out


def test_known_citations_pass(tmp_path, monkeypatch, capsys):
    root = _repo(tmp_path, {"a.py": f"# {SPEC}\n"})
    monkeypatch.setattr(guard, "KNOWN_REFERENCES", {"a.py": 1})

    assert guard.main(root) == 0
    assert capsys.readouterr().out == "private doc references: OK\n"


def test_untracked_binary_and_exempt_files_are_not_read(tmp_path, monkeypatch):
    root = _repo(
        tmp_path,
        {"logo.png": b"\xff\xd8" + SPEC.encode(), "scripts/check_private_doc_refs.py": f"# {SPEC}\n"},
    )
    (root / "untracked.py").write_text(f"# {SPEC}\n", encoding="utf-8")
    monkeypatch.setattr(guard, "KNOWN_REFERENCES", {})

    assert guard.main(root) == 0
