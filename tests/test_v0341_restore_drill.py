"""Phase 5 恢复演练：默认执行，验证真实备份可恢复（无 opt-in skip）。"""

from __future__ import annotations

import json
import zipfile

import pytest
from sqlalchemy import select

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture()
def session():
    from bidcraft.db import session_scope

    with session_scope() as db:
        yield db


def _make_backup(tmp_path):
    from typer.testing import CliRunner

    from bidcraft import security
    from bidcraft.cli import app
    from bidcraft.models import Project

    security.encrypt_secret("drill-secret")  # 确保 secret.key 存在
    from bidcraft.db import session_scope

    with session_scope() as db:
        db.add(Project(name="恢复演练业务数据"))
    archive = tmp_path / "drill.zip"
    result = CliRunner().invoke(app, ["backup", "--output", str(archive)])
    assert result.exit_code == 0, result.output
    return archive


def test_restore_drill_verifies_everything(tmp_path, session):
    from bidcraft.models import Project
    from bidcraft.services.restore_drill import EXPECTED_HEAD, run_restore_drill

    archive = _make_backup(tmp_path)
    report = run_restore_drill(archive)
    assert report["ok"] is True
    assert report["migration_head"] == EXPECTED_HEAD
    assert report["integrity_check"] == "ok"
    assert report["data_files_verified"] >= 0
    assert report["secret_key_ok"] is True
    assert report["api_live_ok"] is True
    assert report["users_sample"] is not None
    # 演练结束后全局状态已恢复：仍能读到源库业务数据。
    assert "恢复演练业务数据" in list(session.scalars(select(Project.name)))


def test_restore_check_cli_succeeds(tmp_path, session):
    from typer.testing import CliRunner

    from bidcraft.cli import app

    archive = _make_backup(tmp_path)
    result = CliRunner().invoke(app, ["restore-check", str(archive), "--no-api"])
    assert result.exit_code == 0, result.output
    assert "恢复演练通过" in result.output


def test_restore_drill_fails_on_bad_manifest_sha256(tmp_path, session):
    from bidcraft.services.restore_drill import DrillError, run_restore_drill

    archive = _make_backup(tmp_path)
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        data = {name: bundle.read(name) for name in names}
    manifest = json.loads(data["manifest.json"])
    entries = manifest.get("data_files") or []
    if entries:
        entries[0]["sha256"] = "0" * 64
    else:
        manifest["data_files"] = [{"path": "secret.key", "sha256": "0" * 64}]
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as bundle:
        for name, content in data.items():
            bundle.writestr(name, json.dumps(manifest) if name == "manifest.json" else content)
    with pytest.raises(DrillError, match="SHA256"):
        run_restore_drill(bad, check_api=False)
