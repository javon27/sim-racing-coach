"""Tests for simcoach.lmu.plugin and the /lmu/plugin/* server endpoints."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from simcoach.coach import Coach
from simcoach.lmu import plugin as lmu_plugin
from simcoach.model.fake import FakeModel
from simcoach.server.app import create_app
from simcoach.store import LapStore


@pytest.fixture
def fake_dll(tmp_path: Path) -> Path:
    dll = tmp_path / "bundled" / lmu_plugin.PLUGIN_DLL_NAME
    dll.parent.mkdir(parents=True)
    dll.write_bytes(b"MZ-fake-rf2-plugin-binary")
    return dll


@pytest.fixture
def fake_lmu(tmp_path: Path) -> Path:
    root = tmp_path / "Le Mans Ultimate"
    (root / "UserData" / "player").mkdir(parents=True)
    return root


def test_status_lmu_not_found(monkeypatch, fake_dll: Path):
    monkeypatch.setattr(lmu_plugin, "lmu_game_dir", lambda: None)
    monkeypatch.setattr(lmu_plugin, "_is_lmu_running", lambda: False)
    st = lmu_plugin.plugin_status(bundled_dll=fake_dll)
    assert st["state"] == "lmu_not_found"
    assert st["lmu_dir"] is None
    assert st["bundled"] is True


def test_status_missing_then_disabled_then_ready(monkeypatch, fake_lmu: Path, fake_dll: Path):
    monkeypatch.setattr(lmu_plugin, "_is_lmu_running", lambda: False)

    st = lmu_plugin.plugin_status(game_dir=fake_lmu, bundled_dll=fake_dll)
    assert st["state"] == "missing"
    assert st["dll_installed"] is False
    assert st["enabled"] is False

    # Copy DLL without enabling it in CustomPluginVariables.JSON
    plugins = fake_lmu / "Plugins"
    plugins.mkdir()
    (plugins / lmu_plugin.PLUGIN_DLL_NAME).write_bytes(fake_dll.read_bytes())

    st = lmu_plugin.plugin_status(game_dir=fake_lmu, bundled_dll=fake_dll)
    assert st["state"] == "disabled"
    assert st["dll_installed"] is True
    assert st["enabled"] is False

    # Enable with UTF-8 BOM and leading space in " Enabled"
    vars_path = fake_lmu / "UserData" / "player" / "CustomPluginVariables.JSON"
    vars_path.write_text(
        json.dumps({lmu_plugin.PLUGIN_DLL_NAME: {" Enabled": 1}}),
        encoding="utf-8-sig",
    )
    st = lmu_plugin.plugin_status(game_dir=fake_lmu, bundled_dll=fake_dll)
    assert st["state"] == "ready"
    assert st["enabled"] is True


def test_status_ignores_crewchief_renamed_dll(monkeypatch, fake_lmu: Path, fake_dll: Path):
    # Rig-confirmed: CrewChief's LMU.3.8.SharedMemoryMapPlugin.dll does not publish
    # $rFactor2SMMP_Telemetry$ / $rFactor2SMMP_Scoring$ by default, so Nestor must
    # still report "missing" and offer to install rFactor2SharedMemoryMapPlugin64.dll.
    monkeypatch.setattr(lmu_plugin, "_is_lmu_running", lambda: False)
    plugins = fake_lmu / "Plugins"
    plugins.mkdir()
    (plugins / "LMU.3.8.SharedMemoryMapPlugin.dll").write_bytes(fake_dll.read_bytes())
    vars_path = fake_lmu / "UserData" / "player" / "CustomPluginVariables.JSON"
    vars_path.write_text(
        json.dumps({"LMU.3.8.SharedMemoryMapPlugin.dll": {" Enabled": 1}}),
        encoding="utf-8",
    )
    st = lmu_plugin.plugin_status(game_dir=fake_lmu, bundled_dll=fake_dll)
    assert st["state"] == "missing"
    assert st["dll_installed"] is False
    assert st["enabled"] is False


def test_install_fresh_creates_dll_and_json(monkeypatch, fake_lmu: Path, fake_dll: Path):
    monkeypatch.setattr(lmu_plugin, "_is_lmu_running", lambda: False)

    res = lmu_plugin.install_plugin(game_dir=fake_lmu, bundled_dll=fake_dll)
    assert res["state"] == "ready"
    assert res["restart_required"] is False

    dest = fake_lmu / "Plugins" / lmu_plugin.PLUGIN_DLL_NAME
    assert dest.read_bytes() == fake_dll.read_bytes()

    vars_path = fake_lmu / "UserData" / "player" / "CustomPluginVariables.JSON"
    data = json.loads(vars_path.read_text(encoding="utf-8"))
    assert data[lmu_plugin.PLUGIN_DLL_NAME][" Enabled"] == 1


def test_install_preserves_other_plugins_and_existing_keys(
    monkeypatch, fake_lmu: Path, fake_dll: Path
):
    monkeypatch.setattr(lmu_plugin, "_is_lmu_running", lambda: True)

    vars_path = fake_lmu / "UserData" / "player" / "CustomPluginVariables.JSON"
    vars_path.write_text(
        json.dumps(
            {
                "OtherPlugin64.dll": {" Enabled": 1, "CustomKey": 42},
                lmu_plugin.PLUGIN_DLL_NAME: {
                    " Enabled": 0,
                    "EnableDirectMemoryAccess": 1,
                },
            }
        ),
        encoding="utf-8",
    )

    res = lmu_plugin.install_plugin(game_dir=fake_lmu, bundled_dll=fake_dll)
    assert res["state"] == "ready"
    assert res["restart_required"] is True

    data = json.loads(vars_path.read_text(encoding="utf-8"))
    assert data["OtherPlugin64.dll"] == {" Enabled": 1, "CustomKey": 42}
    assert data[lmu_plugin.PLUGIN_DLL_NAME][" Enabled"] == 1
    assert data[lmu_plugin.PLUGIN_DLL_NAME]["EnableDirectMemoryAccess"] == 1


def test_install_refuses_corrupt_json(monkeypatch, fake_lmu: Path, fake_dll: Path):
    monkeypatch.setattr(lmu_plugin, "_is_lmu_running", lambda: False)
    vars_path = fake_lmu / "UserData" / "player" / "CustomPluginVariables.JSON"
    vars_path.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(RuntimeError, match="not valid JSON|isn't valid JSON"):
        lmu_plugin.install_plugin(game_dir=fake_lmu, bundled_dll=fake_dll)


def test_install_skips_overwrite_when_identical(monkeypatch, fake_lmu: Path, fake_dll: Path):
    monkeypatch.setattr(lmu_plugin, "_is_lmu_running", lambda: True)
    plugins = fake_lmu / "Plugins"
    plugins.mkdir()
    (plugins / lmu_plugin.PLUGIN_DLL_NAME).write_bytes(fake_dll.read_bytes())

    def _boom(*_a, **_kw):
        raise PermissionError("file locked by LMU")

    monkeypatch.setattr(lmu_plugin.shutil, "copy2", _boom)

    res = lmu_plugin.install_plugin(game_dir=fake_lmu, bundled_dll=fake_dll)
    assert res["state"] == "ready"
    assert res["restart_required"] is True


def test_plugin_routes_status_and_install(monkeypatch, tmp_path: Path, fake_lmu: Path, fake_dll: Path):
    monkeypatch.setenv("SIMCOACH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(lmu_plugin, "lmu_game_dir", lambda: fake_lmu)
    monkeypatch.setattr(lmu_plugin, "BUNDLED_DLL", fake_dll)
    monkeypatch.setattr(lmu_plugin, "_is_lmu_running", lambda: False)

    store = LapStore(str(tmp_path / "c.sqlite"), str(tmp_path / "data"))
    app = create_app(store, Coach(FakeModel()))
    client = TestClient(app, base_url="http://127.0.0.1")

    r = client.get("/lmu/plugin/status")
    assert r.status_code == 200
    assert r.json()["state"] == "missing"

    # CSRF guard: empty non-JSON body rejected
    bad = client.post("/lmu/plugin/install")
    assert bad.status_code == 422

    r2 = client.post("/lmu/plugin/install", json={})
    assert r2.status_code == 200
    assert r2.json()["state"] == "ready"
    assert r2.json()["restart_required"] is False
