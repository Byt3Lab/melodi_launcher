"""
Tests for SettingsManager
"""

import os
import json
import pytest
from app.config.settings import SettingsManager

def test_settings_default_fallback(tmp_path):
    config_file = os.path.join(tmp_path, "config.json")
    sm = SettingsManager(config_file)
    cfg = sm.get_all()
    
    assert cfg["server"]["host"] == "127.0.0.1"
    assert cfg["server"]["port"] == 8080
    assert cfg["melodi"]["port"] == 5000
    assert os.path.exists(config_file)

def test_settings_update(tmp_path):
    config_file = os.path.join(tmp_path, "config.json")
    sm = SettingsManager(config_file)
    
    success = sm.update({
        "server": {"port": 9090},
        "melodi": {"name": "Test ERP"}
    })
    
    assert success is True
    assert sm.get("server", "port") == 9090
    assert sm.get("melodi", "name") == "Test ERP"
    
    # Reload from disk
    sm2 = SettingsManager(config_file)
    assert sm2.get("server", "port") == 9090


def test_user_config_dir_and_pyinstaller_spec_no_personal_config(monkeypatch, tmp_path):
    import sys
    from app.utils.helpers import get_project_root, get_user_config_dir

    # En dev : pointe vers <project_root>/config
    root = get_project_root()
    assert get_user_config_dir() == os.path.join(root, "config")

    # En mode PyInstaller (frozen) : pointe vers XDG_CONFIG_HOME/melodi-launcher
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert get_user_config_dir() == os.path.join(str(tmp_path), "melodi-launcher")

    # launcher.spec ne doit pas embarquer le dossier config/ personnel
    spec_path = os.path.join(root, "launcher.spec")
    with open(spec_path, "r", encoding="utf-8") as f:
        spec_text = f.read()
    assert "('config', 'config')" not in spec_text
    assert "'shiboken6'" in spec_text
