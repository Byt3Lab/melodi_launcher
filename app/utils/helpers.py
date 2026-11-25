"""
Utility functions for MELODI Launcher.
"""

import os
import sys

def get_project_root() -> str:
    """Retourne le répertoire racine du projet en dev ou sous PyInstaller."""
    if getattr(sys, 'frozen', False):
        # Sous PyInstaller executable, sys.executable est le binaire
        return os.path.dirname(sys.executable)
    # En mode dev: répertoire parent de app/
    current_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.abspath(os.path.join(current_dir, "..", ".."))

def get_user_config_dir() -> str:
    """
    Retourne le dossier de configuration persistant :
    - En mode exécutable compilé (PyInstaller) :
      * macOS   : ~/Library/Application Support/MELODI Launcher
      * Windows : %APPDATA%\\MELODI Launcher
      * Linux   : $XDG_CONFIG_HOME/melodi-launcher (ou ~/.config/melodi-launcher)
    - En mode développement : <project_root>/config
    """
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "MELODI Launcher")
        if os.name == "nt":
            base = os.environ.get("APPDATA") or os.path.expanduser("~")
            return os.path.join(base, "MELODI Launcher")
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        return os.path.join(base, "melodi-launcher")
    return os.path.join(get_project_root(), "config")


def resource_path(relative_path: str) -> str:
    """
    Retourne le chemin absolu vers une ressource (templates, static, etc.),
    compatible avec le mode développement et le bundle PyInstaller (_MEIPASS).
    """
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(get_project_root(), relative_path)
