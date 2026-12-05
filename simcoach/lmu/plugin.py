"""Install and enable the rF2 Shared Memory Map Plugin in Le Mans Ultimate.

Nestor ships `rFactor2SharedMemoryMapPlugin64.dll` (GPL-3.0, see
simcoach/lmu/plugin/LICENSE and THIRD_PARTY_NOTICES.md) as a standalone game
plugin — Nestor never links or loads the DLL; LMU loads it and Nestor reads
the resulting shared memory read-only.
"""
from __future__ import annotations

import ctypes.util
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

from .install import lmu_game_dir
from .smm import _lmu_process_running

PLUGIN_DLL_NAME = "rFactor2SharedMemoryMapPlugin64.dll"
# CrewChief 4.19.4.0+ ships a renamed copy of the same plugin (LMU.3.8.SharedMemoryMapPlugin.dll).
# Recognize either as already installed so we don't install a duplicate alongside CrewChief's copy.
KNOWN_PLUGIN_DLLS = (
    PLUGIN_DLL_NAME,
    "LMU.3.8.SharedMemoryMapPlugin.dll",
)
BUNDLED_DLL = Path(__file__).resolve().parent / "plugin" / PLUGIN_DLL_NAME

_DEFAULT_PLUGIN_VARS = {
    " Enabled": 1,
    "DebugISIInternals": 0,
    "DebugOutputLevel": 0,
    "DedicatedServerMapGlobally": 0,
    "EnableDirectMemoryAccess": 0,
}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _find_custom_plugin_vars(player_dir: Path) -> Path:
    """Return an existing CustomPluginVariables.JSON (case-insensitive) or the
    canonical uppercase-extension path."""
    if player_dir.is_dir():
        for name in ("CustomPluginVariables.JSON", "CustomPluginVariables.json"):
            cand = player_dir / name
            if cand.is_file():
                return cand
    return player_dir / "CustomPluginVariables.JSON"


def _find_plugin_key(data: dict, dll_name: str = PLUGIN_DLL_NAME) -> str | None:
    target = dll_name.lower()
    for key in data:
        if isinstance(key, str) and key.lower() == target:
            return key
    return None


def _installed_dlls(root: Path) -> list[str]:
    plugins_dir = root / "Plugins"
    return [name for name in KNOWN_PLUGIN_DLLS if (plugins_dir / name).is_file()]


def _read_plugin_enabled(player_dir: Path, dll_names: list[str] | tuple[str, ...] = KNOWN_PLUGIN_DLLS) -> bool | None:
    """True if CustomPluginVariables.JSON enables any of `dll_names`, False if
    absent or disabled, None if the file exists but cannot be parsed."""
    vars_path = _find_custom_plugin_vars(player_dir)
    if not vars_path.is_file():
        return False
    try:
        data = json.loads(vars_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for dll_name in dll_names:
        key = _find_plugin_key(data, dll_name)
        if key is None:
            continue
        entry = data.get(key)
        if isinstance(entry, dict) and entry.get(" Enabled") == 1:
            return True
    return False


def _vc_runtime_present() -> bool:
    """The rF2 plugin DLL depends on the VC++ 2013 runtime (msvcr120.dll).
    Best-effort check; never raises."""
    if sys.platform != "win32":
        return True
    try:
        return ctypes.util.find_library("msvcr120") is not None
    except Exception:
        return True


def _is_lmu_running() -> bool:
    try:
        return _lmu_process_running()
    except Exception:
        return False


def plugin_status(
    game_dir: Path | None = None,
    bundled_dll: Path | None = None,
) -> dict:
    """Inspect whether LMU is found and the shared-memory plugin is installed
    and enabled. Never raises."""
    root = game_dir if game_dir is not None else lmu_game_dir()
    src = bundled_dll if bundled_dll is not None else BUNDLED_DLL
    bundled = src.is_file()
    lmu_running = _is_lmu_running()
    vc_runtime_found = _vc_runtime_present()

    if root is None:
        return {
            "state": "lmu_not_found",
            "lmu_dir": None,
            "dll_installed": False,
            "enabled": False,
            "bundled": bundled,
            "lmu_running": lmu_running,
            "vc_runtime_found": vc_runtime_found,
        }

    present = _installed_dlls(root)
    dll_installed = bool(present)
    enabled_raw = _read_plugin_enabled(root / "UserData" / "player", present or KNOWN_PLUGIN_DLLS)
    enabled = enabled_raw is True

    if dll_installed and enabled:
        state = "ready"
    elif dll_installed:
        state = "disabled"
    else:
        state = "missing"

    return {
        "state": state,
        "lmu_dir": str(root),
        "dll_installed": dll_installed,
        "enabled": enabled,
        "bundled": bundled,
        "lmu_running": lmu_running,
        "vc_runtime_found": vc_runtime_found,
    }


def install_plugin(
    game_dir: Path | None = None,
    bundled_dll: Path | None = None,
) -> dict:
    """Copy the bundled rF2 Shared Memory Map Plugin DLL into <LMU>\\Plugins\\
    and enable it in UserData\\player\\CustomPluginVariables.JSON."""
    root = game_dir if game_dir is not None else lmu_game_dir()
    if root is None:
        raise FileNotFoundError(
            "Could not locate your Le Mans Ultimate folder. Set the LMU directory in Settings first."
        )

    src = bundled_dll if bundled_dll is not None else BUNDLED_DLL
    if not src.is_file():
        raise FileNotFoundError(
            "The telemetry plugin DLL isn't bundled in this Nestor build."
        )

    plugins_dir = root / "Plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    dest = plugins_dir / PLUGIN_DLL_NAME

    need_copy = True
    if dest.is_file():
        try:
            need_copy = _sha256(dest) != _sha256(src)
        except OSError:
            need_copy = True

    if need_copy:
        try:
            shutil.copy2(src, dest)
        except PermissionError as exc:
            raise RuntimeError(
                "Close Le Mans Ultimate before installing the plugin (the existing DLL is in use)."
            ) from exc

    player_dir = root / "UserData" / "player"
    player_dir.mkdir(parents=True, exist_ok=True)
    vars_path = _find_custom_plugin_vars(player_dir)

    if vars_path.is_file():
        try:
            data = json.loads(vars_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                f"{vars_path.name} isn't valid JSON — fix it before enabling the plugin."
            ) from exc
        if not isinstance(data, dict):
            raise RuntimeError(
                f"{vars_path.name} has an unexpected format — expected a JSON object."
            )
    else:
        data = {}

    key = _find_plugin_key(data) or PLUGIN_DLL_NAME
    existing = data.get(key)
    if isinstance(existing, dict):
        merged = dict(existing)
        merged[" Enabled"] = 1
        data[key] = merged
    else:
        data[key] = dict(_DEFAULT_PLUGIN_VARS)

    tmp = vars_path.with_suffix(vars_path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, vars_path)

    st = plugin_status(game_dir=root, bundled_dll=src)
    return {**st, "restart_required": st["lmu_running"]}
