"""Where FL Studio and Awknode files live for this Windows user.

install.ps1 writes awk_paths.json next to this file with the folders it actually
installed into (so -FLHardware and OneDrive-redirected Documents both work).
Without it we ask Windows for the real Documents folder, then fall back to ~/Documents.
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))


def _windows_documents():
    try:
        import winreg
        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            val, _ = winreg.QueryValueEx(k, "Personal")
        val = os.path.expandvars(val)
        return val if os.path.isdir(val) else None
    except (ImportError, OSError):
        return None


def _load():
    try:
        with open(os.path.join(HERE, "awk_paths.json"), encoding="utf-8-sig") as f:
            cfg = json.load(f)
        if isinstance(cfg, dict):
            return cfg
    except (OSError, ValueError):
        pass
    return {}


_cfg = _load()
DOCUMENTS = (_cfg.get("documents") or _windows_documents()
             or os.path.join(os.path.expanduser("~"), "Documents"))
HARDWARE_DIR = _cfg.get("fl_hardware") or os.path.join(
    DOCUMENTS, "Image-Line", "FL Studio", "Settings", "Hardware")
FL_SETTINGS = os.path.dirname(HARDWARE_DIR)
