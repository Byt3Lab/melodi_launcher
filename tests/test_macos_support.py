"""
Tests du support complet macOS (Darwin) : détection OS, Homebrew, launchd/LaunchAgents,
lsof, Docker Compose .env sans sudo, PostgreSQL, Redis, MELODI et dossier Application Support.
"""

import os
import sys
import pytest
from app.core.task_manager import TaskProgress
from app.installers.docker_compose import DockerComposeInstaller
from app.installers.melodi import MelodiInstaller
from app.installers.postgresql import PostgreSQLInstaller
from app.installers.redis import RedisInstaller
from app.remote.executor import Executor
from app.system.docker_manager import DockerManager
from app.system.package_manager import PackageManager
from app.system.systemd_manager import SystemdManager
from app.utils.helpers import get_user_config_dir


class DummyMacOSExecutor(Executor):
    def __init__(self, installed_pkgs: set[str] | None = None):
        super().__init__(name="SSH (dev@mac-mini:22)")
        self.installed_pkgs = installed_pkgs or set()
        self.commands: list[str] = []

    async def connect(self) -> bool:
        return True

    async def disconnect(self) -> None:
        pass

    async def is_connected(self) -> bool:
        return True

    async def run(self, command: str, timeout=None, on_output=None):
        self.commands.append(command)
        if command == "uname -s":
            return (0, "Darwin\n", "")
        if command == "echo $HOME":
            return (0, "/Users/dev\n", "")
        if command.startswith("which psql"):
            return (0, "/opt/homebrew/opt/postgresql@16/bin/psql", "") if "postgresql" in self.installed_pkgs else (1, "", "")
        if command == "which redis-server":
            return (0, "/opt/homebrew/bin/redis-server", "") if "redis" in self.installed_pkgs else (1, "", "")
        if command.startswith("brew list --formula"):
            for pkg in self.installed_pkgs:
                if pkg in command:
                    return (0, pkg, "")
            return (1, "", "Error: No such keg")
        if command.startswith("brew services list"):
            if "awk '/^postgresql/" in command:
                return (0, "postgresql@16\n", "")
            return (0, "started\n", "")
        if "lsof -iTCP:" in command:
            return (0, "free\n", "")
        if "launchctl list" in command:
            return (0, "active\n", "")
        if command.startswith("test -f "):
            return (0, "yes\n", "")
        if "dirname $(ls /opt/homebrew" in command:
            return (0, "/opt/homebrew/opt/postgresql@16/bin\n", "")
        if command == "docker --version":
            return (0, "Docker version 27.3.1", "")
        if command.startswith("docker info"):
            return (0, "27.3.1", "")
        if command == "docker compose version":
            return (0, "Docker Compose version v2.29.7", "")
        return (0, "ok", "")

    async def test_connection(self):
        return {"success": True}

    async def upload_file(self, local_path: str, remote_path: str):
        return (True, "")

    async def download_file(self, url: str, destination_path: str, on_output=None):
        return (True, "")


@pytest.mark.asyncio
async def test_macos_auto_detection_and_config_dir(monkeypatch):
    ex = DummyMacOSExecutor()
    assert await ex.detect_os() == "darwin"
    assert await ex.is_macos() is True
    assert await ex.is_windows() is False

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin", raising=False)
    cfg_dir = get_user_config_dir()
    assert cfg_dir.endswith(os.path.join("Library", "Application Support", "MELODI Launcher"))


@pytest.mark.asyncio
async def test_macos_package_manager_uses_homebrew():
    ex = DummyMacOSExecutor(installed_pkgs=set())
    assert await PackageManager.is_installed(ex, "postgresql") is False
    res = await PackageManager.install(ex, "postgresql")
    assert res["success"] is True
    assert any("brew install postgresql@16" in c for c in ex.commands)

    res_r = await PackageManager.install(ex, "redis-server")
    assert res_r["success"] is True
    assert any("brew install redis" in c for c in ex.commands)


@pytest.mark.asyncio
async def test_macos_service_manager_launchctl_brew_and_lsof():
    ex = DummyMacOSExecutor(installed_pkgs={"postgresql@16", "redis"})

    assert await SystemdManager.is_active(ex, "postgresql") is True
    res_pg = await SystemdManager.restart(ex, "postgresql")
    assert res_pg["success"] is True
    assert any("brew services restart postgresql@16" in c for c in ex.commands)

    res_m = await SystemdManager.start(ex, "melodi")
    assert res_m["success"] is True
    assert any("launchctl load -w" in c and "com.melodi.melodi.plist" in c for c in ex.commands)

    avail = await SystemdManager.check_availability(ex, "melodi-new", 5005)
    assert avail["port_available"] is True
    assert any("lsof -iTCP:5005" in c for c in ex.commands)

    davail = await DockerManager.check_container_availability(ex, "melodi", 5005)
    assert davail["port_available"] is True
    assert any("lsof -iTCP:5005" in c for c in ex.commands)


@pytest.mark.asyncio
async def test_macos_melodi_pg_redis_and_docker_installers():
    # 1. MELODI LaunchAgent
    ex_m = DummyMacOSExecutor()
    task_m = TaskProgress("mac_m", "MELODI macOS", ex_m.name)
    await MelodiInstaller().install(
        ex_m, task_m,
        destination_dir="~/melodi",
        service_name="melodi",
        port=5000,
        setup_venv=True,
        setup_service=True,
    )
    assert not task_m.is_failed()
    joined_m = "\n".join(ex_m.commands)
    assert "/Users/dev/melodi/venv" in joined_m
    assert "com.melodi.melodi.plist" in joined_m
    assert "launchctl load -w" in joined_m
    assert "base64 -D" in joined_m

    # 2. PostgreSQL macOS (isolated + DB/user/password)
    ex_pg = DummyMacOSExecutor(installed_pkgs={"postgresql"})
    task_pg = TaskProgress("mac_pg", "PG macOS", ex_pg.name)
    await PostgreSQLInstaller().install(
        ex_pg, task_pg,
        port=5433, service_name="postgresql-5433",
        db_name="melodi_mac", db_user="melodi", db_password="secret",
    )
    assert not task_pg.is_failed()
    joined_pg = "\n".join(ex_pg.commands)
    assert "com.melodi.postgresql-5433.plist" in joined_pg
    assert "psql -d postgres -p 5433" in joined_pg

    # 3. Redis macOS (isolated + requirepass)
    ex_r = DummyMacOSExecutor(installed_pkgs={"redis"})
    task_r = TaskProgress("mac_r", "Redis macOS", ex_r.name)
    await RedisInstaller().install(
        ex_r, task_r,
        port=6380, service_name="redis-6380", redis_password="rpass",
    )
    assert not task_r.is_failed()
    joined_r = "\n".join(ex_r.commands)
    assert "com.melodi.redis-6380.plist" in joined_r
    assert "redis-6380.conf" in joined_r

    # 4. Docker Compose .env macOS (base64 -D sans sudo)
    ex_d = DummyMacOSExecutor()
    ok_env, _ = await DockerComposeInstaller.write_env_file(ex_d, "/Users/dev/melodi", "MELODI_PORT=5000\n")
    assert ok_env is True
    assert any("base64 -D > /Users/dev/melodi/.env" in c for c in ex_d.commands)
    assert not any("sudo" in c for c in ex_d.commands)
