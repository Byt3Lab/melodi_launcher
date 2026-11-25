"""
Tests de la prise en charge Redis (multi-instances natif) et du déploiement Docker Compose (.env adaptatif).
"""

import os
import pytest
from app.core.instance_manager import InstanceManager, slugify_redis_service_name
from app.core.server_manager import ServerManager
from app.core.task_manager import TaskProgress
from app.installers.docker_compose import (
    COMPOSE_FILES,
    DockerComposeInstaller,
    build_env_content,
    selected_compose_files,
)
from app.installers.postgresql import PostgreSQLInstaller
from app.installers.redis import RedisInstaller
from app.remote.executor import Executor
from app.system.docker_manager import DockerManager
from app.ui.app_context import AppContext
from app.ui.main_window import MainWindow


class DummyDockerExecutor(Executor):
    def __init__(self, docker_available: bool = True, missing_files: set[str] | None = None, container_status: str = "running"):
        super().__init__(name="SSH (root@docker-host:22)")
        self._os_family = "linux"
        self.docker_available = docker_available
        self.missing_files = missing_files or set()
        self.container_status = container_status
        self.commands: list[str] = []

    async def connect(self) -> bool:
        return True

    async def disconnect(self) -> None:
        pass

    async def is_connected(self) -> bool:
        return True

    async def run(self, command: str, timeout=None, on_output=None):
        self.commands.append(command)
        if command == "whoami":
            return (0, "root", "")
        if command == "docker --version":
            return (0, "Docker version 27.3.1, build ce12230", "") if self.docker_available else (127, "", "not found")
        if command.startswith("docker info"):
            return (0, "27.3.1", "") if self.docker_available else (1, "", "Cannot connect to Docker daemon")
        if command == "docker compose version":
            return (0, "Docker Compose version v2.29.7", "") if self.docker_available else (1, "", "not found")
        if command.startswith("docker inspect"):
            if self.container_status == "not_installed":
                return (1, "", "No such object")
            return (0, self.container_status, "")
        if command.startswith("test -f "):
            for mf in self.missing_files:
                if mf in command:
                    return (1, "", "")
            return (0, "", "")
        if command == "which redis-server":
            return (0, "/usr/bin/redis-server", "")
        return (0, "ok", "")

    async def test_connection(self):
        return {"success": True}

    async def upload_file(self, local_path: str, remote_path: str):
        return (True, "")

    async def download_file(self, url: str, destination_path: str, on_output=None):
        return (True, "")


def test_redis_slugify_and_instance_manager(tmp_path):
    assert slugify_redis_service_name(6379) == "redis-server"
    assert slugify_redis_service_name(6380) == "redis-6380"

    im = InstanceManager(os.path.join(tmp_path, "instances.json"))
    assert im.suggest_next_port("local", 6379, kind="redis") == 6379

    r1 = im.add_or_update_instance("local", "Redis 6379", 6379, "/var/lib/redis", kind="redis")
    assert r1["success"] is True
    assert r1["instance"]["service_name"] == "redis-server"
    assert im.suggest_next_port("local", 6379, kind="redis") == 6380

    r2 = im.add_or_update_instance(
        "local",
        "Redis Docker",
        6390,
        "/opt/melodi",
        service_name="melodi_redis",
        kind="redis",
        deployment_mode="docker",
        container_name="melodi_redis",
        docker_compose_file=COMPOSE_FILES["redis"],
    )
    assert r2["success"] is True
    assert r2["instance"]["deployment_mode"] == "docker"
    assert r2["instance"]["container_name"] == "melodi_redis"
    assert len(im.get_redis_instances("local")) == 2


@pytest.mark.asyncio
async def test_redis_installer_default_and_isolated():
    # Default port 6379 -> redis-server
    ex1 = DummyDockerExecutor()
    task1 = TaskProgress("r1", "Redis 6379", ex1.name)
    await RedisInstaller().install(ex1, task1, port=6379, service_name="redis-server")
    assert not task1.is_failed()
    assert any("systemctl start redis-server" in c for c in ex1.commands)

    # Isolated port 6380 -> redis-6380 avec mot de passe requirepass
    ex2 = DummyDockerExecutor()
    task2 = TaskProgress("r2", "Redis 6380", ex2.name)
    await RedisInstaller().install(
        ex2, task2, port=6380, service_name="redis-6380",
        data_dir="/var/lib/redis/melodi-6380", redis_password="secret_redis_pwd",
    )
    assert not task2.is_failed()
    joined = "\n".join(ex2.commands)
    assert "/etc/redis/redis-6380.conf" in joined
    assert "/etc/systemd/system/redis-6380.service" in joined
    assert "systemctl enable --now redis-6380" in joined
    assert "chmod 640 /etc/redis/redis-6380.conf" in joined

    # Default port 6379 avec mot de passe -> configure /etc/redis/redis.conf et restart
    ex3 = DummyDockerExecutor()
    task3 = TaskProgress("r3", "Redis 6379 auth", ex3.name)
    await RedisInstaller().install(ex3, task3, port=6379, service_name="redis-server", redis_password="my_redis_pwd")
    assert not task3.is_failed()
    joined3 = "\n".join(ex3.commands)
    assert "/etc/redis/redis.conf" in joined3
    assert "systemctl restart redis-server" in joined3


@pytest.mark.asyncio
async def test_postgresql_native_db_user_and_password_config():
    ex = DummyDockerExecutor()
    task = TaskProgress("pg_auth", "PG Auth", ex.name)
    await PostgreSQLInstaller().install(
        ex, task, port=5432, service_name="postgresql",
        db_name="melodi_prod", db_user="melodi_admin", db_password="pg_password_123",
    )
    assert not task.is_failed()
    joined = "\n".join(ex.commands)
    assert "psql -p 5432 -v ON_ERROR_STOP=1" in joined
    assert "datname='melodi_prod'" in joined


def test_docker_env_builder_all_combinations():
    # 1. MELODI seul
    assert selected_compose_files(True, False, False) == ["docker-compose.yml"]
    env1 = build_env_content(True, False, False, {"MELODI_CONTAINER_NAME": "melodi_app", "MELODI_PORT": 5050})
    assert "MELODI_CONTAINER_NAME=melodi_app" in env1
    assert "MELODI_PORT=5050" in env1
    assert "MELODI_NETWORK=" not in env1
    assert "DB_PASSWORD" not in env1
    assert "REDIS_PASSWORD" not in env1

    # Avec MELODI_NETWORK personnalisé
    env1_net = build_env_content(
        True, False, False,
        {"MELODI_NETWORK": "custom_melodi_net", "MELODI_CONTAINER_NAME": "melodi_app", "MELODI_PORT": 5050},
    )
    assert "MELODI_NETWORK=custom_melodi_net" in env1_net

    # 2. MELODI + PostgreSQL
    assert selected_compose_files(True, True, False) == ["docker-compose-postgres.yml", "docker-compose.yml"]
    env2 = build_env_content(
        True, True, False,
        {"MELODI_PORT": 5000, "POSTGRES_PORT": 5450, "DB_NAME": "erp", "DB_USER": "admin", "DB_PASSWORD": "secret"},
    )
    assert "POSTGRES_PORT=5450" in env2
    assert "DB_NAME=erp" in env2
    assert "DB_USER=admin" in env2
    assert "DB_PASSWORD=secret" in env2
    assert "REDIS_PASSWORD" not in env2

    # 3. MELODI + Redis
    assert selected_compose_files(True, False, True) == ["docker-compose-redis.yml", "docker-compose.yml"]
    env3 = build_env_content(
        True, False, True,
        {"REDIS_CONTAINER_NAME": "my_redis", "REDIS_PORT": 6390, "REDIS_PASSWORD": "rpass"},
    )
    assert "REDIS_CONTAINER_NAME=my_redis" in env3
    assert "REDIS_PORT=6390" in env3
    assert "REDIS_PASSWORD=rpass" in env3
    assert "DB_PASSWORD" not in env3

    # 4. Les trois (MELODI + PostgreSQL + Redis)
    assert selected_compose_files(True, True, True) == [
        "docker-compose-postgres.yml",
        "docker-compose-redis.yml",
        "docker-compose.yml",
    ]


@pytest.mark.asyncio
async def test_docker_manager_and_compose_installer():
    ex = DummyDockerExecutor(docker_available=True)
    info = await DockerManager.is_available(ex)
    assert info["available"] is True
    assert info["compose_cmd"] == "docker compose"

    assert await DockerManager.get_container_status(ex, "melodi") == "active"

    task = TaskProgress("dc1", "Docker Compose", ex.name)
    await DockerComposeInstaller().install(
        ex,
        task,
        app_dir="/opt/melodi",
        install_melodi=True,
        install_pg=True,
        install_redis=True,
        env_config={
            "MELODI_CONTAINER_NAME": "melodi",
            "MELODI_PORT": 5000,
            "POSTGRES_CONTAINER_NAME": "melodi_postgres",
            "POSTGRES_PORT": 5432,
            "DB_NAME": "melodi",
            "DB_USER": "melodi",
            "DB_PASSWORD": "pg_secret",
            "REDIS_CONTAINER_NAME": "melodi_redis",
            "REDIS_PORT": 6379,
            "REDIS_PASSWORD": "redis_secret",
        },
    )
    assert not task.is_failed()
    joined = "\n".join(ex.commands)
    assert "chmod 600 /opt/melodi/.env" in joined
    assert "docker compose -f docker-compose-postgres.yml -f docker-compose-redis.yml -f docker-compose.yml up -d" in joined

    # Échec propre si un fichier compose manque
    ex_missing = DummyDockerExecutor(docker_available=True, missing_files={"docker-compose-redis.yml"})
    task_missing = TaskProgress("dc2", "Docker Compose Missing", ex_missing.name)
    await DockerComposeInstaller().install(
        ex_missing,
        task_missing,
        app_dir="/opt/melodi",
        install_melodi=True,
        install_pg=False,
        install_redis=True,
        env_config={"REDIS_PASSWORD": "x"},
    )
    assert task_missing.is_failed()
    assert "docker-compose-redis.yml" in (task_missing.error or "")


def test_wizard_adaptive_forms_native_and_docker(qtbot, tmp_path):
    sm = ServerManager(os.path.join(tmp_path, "servers.json"))
    im = InstanceManager(os.path.join(tmp_path, "instances.json"))
    ctx = AppContext(server_manager=sm, instance_manager=im)
    win = MainWindow(ctx=ctx)
    qtbot.addWidget(win)
    win.sidebar.select_page("install")

    wiz = win.pages["install"]
    src = tmp_path / "melodi_src"
    src.mkdir()
    wiz.source_edit.setText(str(src))

    # Passer à l'étape 2 (Options)
    wiz._step = 2
    wiz._update_step_ui()

    # Par défaut : mode natif, Docker désactivé tant que non détecté
    assert wiz.rb_mode_native.isChecked() is True
    assert wiz.rb_mode_docker.isEnabled() is False
    assert wiz.docker_env_card.isHidden() is True
    assert wiz.pg_port_widget.isHidden() is False
    assert wiz.redis_port_widget.isHidden() is True

    # Cocher Redis en mode natif affiche le champ port & mot de passe Redis
    wiz.chk_redis.setChecked(True)
    assert wiz.redis_port_widget.isHidden() is False
    assert wiz.native_db_name_edit.text() == "melodi"
    assert wiz.native_db_user_edit.text() == "melodi"
    wiz.native_db_name_edit.setText("bad db name!")
    assert wiz.next_btn.isEnabled() is False
    wiz.native_db_name_edit.setText("melodi_native")
    wiz.native_db_password_edit.setText("native_pg_pwd")
    wiz.native_redis_password_edit.setText("native_redis_pwd")
    assert wiz.next_btn.isEnabled() is True

    # Simuler Docker disponible sur la machine cible
    wiz._set_docker_availability(True, "v27.3.1")
    assert wiz.rb_mode_docker.isEnabled() is True

    # Basculer en mode Docker : masque les options natives, affiche le formulaire .env adaptatif
    wiz.rb_mode_docker.setChecked(True)
    assert wiz.native_options_widget.isHidden() is True
    assert wiz.docker_env_card.isHidden() is False
    assert wiz.docker_melodi_group.isHidden() is False
    assert wiz.docker_pg_group.isHidden() is False
    assert wiz.docker_redis_group.isHidden() is False

    # Validation : bloqué tant que DB_PASSWORD et REDIS_PASSWORD ne sont pas renseignés
    assert wiz.next_btn.isEnabled() is False

    # Cas 1 : MELODI seul -> plus besoin de DB_PASSWORD ni REDIS_PASSWORD
    wiz.chk_pg.setChecked(False)
    wiz.chk_redis.setChecked(False)
    assert wiz.docker_pg_group.isHidden() is True
    assert wiz.docker_redis_group.isHidden() is True
    assert wiz.next_btn.isEnabled() is True

    # Cas 2 : MELODI + PostgreSQL -> DB_PASSWORD requis
    wiz.chk_pg.setChecked(True)
    assert wiz.docker_pg_group.isHidden() is False
    assert wiz.next_btn.isEnabled() is False
    wiz.docker_db_password_edit.setText("super_pg_pwd")
    assert wiz.next_btn.isEnabled() is True

    # Cas 3 : MELODI + PostgreSQL + Redis -> REDIS_PASSWORD requis
    wiz.chk_redis.setChecked(True)
    assert wiz.docker_redis_group.isHidden() is False
    assert wiz.next_btn.isEnabled() is False
    wiz.docker_redis_password_edit.setText("super_redis_pwd")
    assert wiz.next_btn.isEnabled() is True

    # Validation MELODI_NETWORK optionnel
    wiz.docker_network_edit.setText("bad network!")
    assert wiz.next_btn.isEnabled() is False
    wiz.docker_network_edit.setText("melodi_shared_net")
    assert wiz.next_btn.isEnabled() is True

    # Récapitulatif Docker ne doit pas exposer les mots de passe
    wiz._go_next()
    assert wiz._step == 3
    summary = wiz.summary_label.text()
    assert "Docker Compose" in summary
    assert "melodi_shared_net" in summary
    assert "super_pg_pwd" not in summary
    assert "super_redis_pwd" not in summary


def test_services_and_dashboard_show_docker_and_redis(qtbot, tmp_path):
    sm = ServerManager(os.path.join(tmp_path, "servers.json"))
    im = InstanceManager(os.path.join(tmp_path, "instances.json"))
    im.add_or_update_instance(
        "local", "MELODI Docker", 5000, "/opt/melodi",
        service_name="melodi", kind="melodi",
        deployment_mode="docker", container_name="melodi",
        docker_compose_file="docker-compose.yml",
    )
    im.add_or_update_instance(
        "local", "PostgreSQL (melodi_postgres)", 5488, "/opt/melodi",
        service_name="melodi_postgres", kind="postgresql",
        deployment_mode="docker", container_name="melodi_postgres",
        docker_compose_file="docker-compose-postgres.yml",
    )
    im.add_or_update_instance(
        "local", "Redis (melodi_redis)", 6390, "/opt/melodi",
        service_name="melodi_redis", kind="redis",
        deployment_mode="docker", container_name="melodi_redis",
        docker_compose_file="docker-compose-redis.yml",
    )

    ctx = AppContext(server_manager=sm, instance_manager=im)
    win = MainWindow(ctx=ctx)
    qtbot.addWidget(win)

    assert "melodi" in win.pages["services"]._cards
    assert win.pages["services"]._cards["melodi"]["meta"]["deployment_mode"] == "docker"
    # Les instances Docker ET les services natifs de l'hôte doivent tous apparaître
    assert "postgresql" in win.pages["services"]._cards
    assert "melodi_postgres" in win.pages["services"]._cards
    assert "redis-server" in win.pages["services"]._cards
    assert "melodi_redis" in win.pages["services"]._cards
    assert win.pages["services"]._cards["melodi_redis"]["meta"]["deployment_mode"] == "docker"

    assert "postgresql" in win.pages["dashboard"]._service_rows
    assert "melodi_postgres" in win.pages["dashboard"]._service_rows
    assert "redis-server" in win.pages["dashboard"]._service_rows
    assert "melodi_redis" in win.pages["dashboard"]._service_rows
