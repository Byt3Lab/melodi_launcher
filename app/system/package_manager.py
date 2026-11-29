"""
PackageManager: Cross-platform package management (apt on Linux, winget on Windows, Homebrew on macOS).
"""

from typing import Dict, Any, Optional, Callable
from app.i18n import t
from app.remote.executor import Executor

WINDOWS_WINGET_MAP = {
    "postgresql": "PostgreSQL.PostgreSQL",
    "postgresql postgresql-contrib": "PostgreSQL.PostgreSQL",
    "redis-server": "Memurai.MemuraiDeveloper",
    "redis": "Memurai.MemuraiDeveloper",
    "python3": "Python.Python.3.12",
    "git": "Git.Git",
}

MACOS_BREW_MAP = {
    "postgresql": "postgresql@16",
    "postgresql postgresql-contrib": "postgresql@16",
    "redis-server": "redis",
    "redis": "redis",
    "python3": "python@3.12",
    "python3 python3-venv unzip curl wget git": "python@3.12 git wget",
    "unzip curl wget": "wget",
    "git": "git",
}


class PackageManager:
    @staticmethod
    async def is_installed(executor: Executor, package_name: str) -> bool:
        """Vérifie si un paquet OS est installé (dpkg sous Linux, winget sous Windows, brew sous macOS)."""
        if await executor.is_windows():
            if "postgresql" in package_name.lower():
                code, stdout, _ = await executor.run(
                    'powershell -NoProfile -Command "(Get-Service -Name \'postgresql*\' -ErrorAction SilentlyContinue).Count"'
                )
                if code == 0 and stdout.strip().isdigit() and int(stdout.strip()) > 0:
                    return True
                code_p, _, _ = await executor.run("where psql")
                return code_p == 0
            if "redis" in package_name.lower():
                code, stdout, _ = await executor.run(
                    'powershell -NoProfile -Command "(Get-Service -Name \'*redis*\',\'Memurai*\' -ErrorAction SilentlyContinue).Count"'
                )
                if code == 0 and stdout.strip().isdigit() and int(stdout.strip()) > 0:
                    return True
                code_r, _, _ = await executor.run("where redis-server")
                return code_r == 0
            if "python" in package_name.lower():
                code, _, _ = await executor.run("where python")
                return code == 0
            winget_id = WINDOWS_WINGET_MAP.get(package_name, package_name)
            code, stdout, _ = await executor.run(f"winget list --id {winget_id} --exact")
            return code == 0 and winget_id.lower() in stdout.lower()

        if await executor.is_macos():
            low = package_name.lower()
            if "postgresql" in low:
                c1, _, _ = await executor.run("which psql || ls /opt/homebrew/opt/postgresql*/bin/psql /usr/local/opt/postgresql*/bin/psql 2>/dev/null")
                if c1 == 0:
                    return True
            if "redis" in low:
                c2, _, _ = await executor.run("which redis-server")
                if c2 == 0:
                    return True
            if "python" in low:
                c3, _, _ = await executor.run("which python3")
                if c3 == 0:
                    return True
            formula = MACOS_BREW_MAP.get(package_name, package_name).split()[0]
            code, _, _ = await executor.run(f"brew list --formula {formula}")
            return code == 0

        code, stdout, _ = await executor.run(f"dpkg -s {package_name}")
        return code == 0 and "Status: install ok installed" in stdout

    @staticmethod
    async def install(
        executor: Executor,
        package_name: str,
        on_output: Optional[Callable[[str], None]] = None
    ) -> Dict[str, Any]:
        """Installe un paquet via apt-get (Linux), winget (Windows) ou Homebrew (macOS)."""
        if await executor.is_windows():
            winget_id = WINDOWS_WINGET_MAP.get(package_name, package_name)
            cmd = (
                f"winget install --id {winget_id} --exact --silent "
                f"--accept-package-agreements --accept-source-agreements"
            )
            code, stdout, stderr = await executor.run(cmd, timeout=600.0, on_output=on_output)
            return {
                "success": code == 0,
                "stdout": stdout,
                "stderr": stderr,
                "message": t("package.installed", name=package_name) if code == 0 else t("package.install_failed", name=package_name, error=stderr.strip() or stdout.strip())
            }

        if await executor.is_macos():
            formula = MACOS_BREW_MAP.get(package_name, package_name)
            code, stdout, stderr = await executor.run(f"brew install {formula}", timeout=600.0, on_output=on_output)
            return {
                "success": code == 0,
                "stdout": stdout,
                "stderr": stderr,
                "message": t("package.installed", name=package_name) if code == 0 else t("package.install_failed", name=package_name, error=stderr.strip() or stdout.strip())
            }

        cmd = f"DEBIAN_FRONTEND=noninteractive apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y {package_name}"
        code, stdout, stderr = await executor.run_sudo(cmd, timeout=300.0, on_output=on_output)
        return {
            "success": code == 0,
            "stdout": stdout,
            "stderr": stderr,
            "message": t("package.installed", name=package_name) if code == 0 else t("package.install_failed", name=package_name, error=stderr.strip())
        }

    @staticmethod
    async def upgrade(
        executor: Executor,
        package_name: str,
        on_output: Optional[Callable[[str], None]] = None
    ) -> Dict[str, Any]:
        """Met à jour un paquet via apt-get (Linux), winget (Windows) ou Homebrew (macOS)."""
        if await executor.is_windows():
            winget_id = WINDOWS_WINGET_MAP.get(package_name, package_name)
            cmd = (
                f"winget upgrade --id {winget_id} --exact --silent "
                f"--accept-package-agreements --accept-source-agreements"
            )
            code, stdout, stderr = await executor.run(cmd, timeout=600.0, on_output=on_output)
            # winget renvoie parfois un code non-nul quand aucun upgrade n'est disponible
            already_latest = "no applicable update" in (stdout + stderr).lower() or "no newer package" in (stdout + stderr).lower()
            ok = code == 0 or already_latest
            return {
                "success": ok,
                "stdout": stdout,
                "stderr": stderr,
                "message": t("package.upgraded", name=package_name) if ok else t("package.upgrade_failed", name=package_name, error=stderr.strip() or stdout.strip())
            }

        if await executor.is_macos():
            formula = MACOS_BREW_MAP.get(package_name, package_name)
            code, stdout, stderr = await executor.run(f"brew upgrade {formula}", timeout=600.0, on_output=on_output)
            already_latest = "already installed" in (stdout + stderr).lower()
            ok = code == 0 or already_latest
            return {
                "success": ok,
                "stdout": stdout,
                "stderr": stderr,
                "message": t("package.upgraded", name=package_name) if ok else t("package.upgrade_failed", name=package_name, error=stderr.strip() or stdout.strip())
            }

        cmd = f"DEBIAN_FRONTEND=noninteractive apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install --only-upgrade -y {package_name}"
        code, stdout, stderr = await executor.run_sudo(cmd, timeout=300.0, on_output=on_output)
        return {
            "success": code == 0,
            "stdout": stdout,
            "stderr": stderr,
            "message": t("package.upgraded", name=package_name) if code == 0 else t("package.upgrade_failed", name=package_name, error=stderr.strip())
        }
