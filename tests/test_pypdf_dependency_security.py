"""pypdf CVE-2026-150312 dependency evidence (offline, no network)."""

from __future__ import annotations

import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_pins_official_fixed_pypdf_version() -> None:
    data = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = [str(item) for item in data["project"]["dependencies"]]
    pypdf_deps = [item for item in deps if item.lower().startswith("pypdf")]
    assert pypdf_deps == ["pypdf==7.2.0"]


def test_uv_lock_resolves_pypdf_7_2_0_only() -> None:
    data = tomllib.loads((PROJECT_ROOT / "uv.lock").read_text(encoding="utf-8"))
    matches = [
        item
        for item in data["package"]
        if isinstance(item, dict) and str(item.get("name", "")).lower() == "pypdf"
    ]
    assert len(matches) == 1
    assert matches[0]["version"] == "7.2.0"
    assert matches[0]["sdist"]["url"].endswith("pypdf-7.2.0.tar.gz")
    assert matches[0]["wheels"][0]["url"].endswith("pypdf-7.2.0-py3-none-any.whl")


def test_installed_pypdf_matches_lock_and_fixed_release() -> None:
    import pypdf

    assert pypdf.__version__ == "7.2.0"


def test_no_pip_audit_ignore_or_allowlist_for_pypdf_cve() -> None:
    checked = [
        PROJECT_ROOT / "pyproject.toml",
        PROJECT_ROOT / ".github" / "workflows" / "ci.yml",
    ]
    for path in checked:
        text = path.read_text(encoding="utf-8")
        assert "CVE-2026-150312" not in text
        assert "--ignore-vuln" not in text
        assert "ignore-vulns" not in text
