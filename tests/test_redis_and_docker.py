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
    compose_project_name_from_dir,
    selected_compose_files,
)
from app.installers.melodi import MelodiInstaller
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
        if command.startswith("docker ps -a --filter"):
            return (0, "", "")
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
    assert "docker compose -p melodi -f docker-compose-postgres.yml -f docker-compose-redis.yml -f docker-compose.yml up -d" in joined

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
    assert wiz.next_btn.isEnabled() is False  # confirmation manquante
    wiz.native_db_password_confirm_edit.setText("native_pg_pwd")
    wiz.native_redis_password_edit.setText("native_redis_pwd")
    assert wiz.next_btn.isEnabled() is False  # confirmation Redis manquante
    wiz.native_redis_password_confirm_edit.setText("native_redis_pwd")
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

    # Cas 2 : MELODI + PostgreSQL -> DB_PASSWORD + confirmation requis
    wiz.chk_pg.setChecked(True)
    assert wiz.docker_pg_group.isHidden() is False
    assert wiz.next_btn.isEnabled() is False
    wiz.docker_db_password_edit.setText("super_pg_pwd")
    assert wiz.next_btn.isEnabled() is False
    wiz.docker_db_password_confirm_edit.setText("super_pg_pwd")
    assert wiz.next_btn.isEnabled() is True

    # Cas 3 : MELODI + PostgreSQL + Redis -> REDIS_PASSWORD + confirmation requis
    wiz.chk_redis.setChecked(True)
    assert wiz.docker_redis_group.isHidden() is False
    assert wiz.next_btn.isEnabled() is False
    wiz.docker_redis_password_edit.setText("super_redis_pwd")
    assert wiz.next_btn.isEnabled() is False
    wiz.docker_redis_password_confirm_edit.setText("super_redis_pwd")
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


@pytest.mark.asyncio
async def test_wizard_checks_all_ports_native_and_docker(qtbot, tmp_path):
    class PortBusyExecutor(DummyDockerExecutor):
        def __init__(self, busy_ports: set[int]):
            super().__init__(docker_available=True, container_status="not_installed")
            self.busy_ports = busy_ports

        async def run(self, command: str, timeout=None, on_output=None):
            self.commands.append(command)
            if "ss -tlnH sport =" in command:
                for p in self.busy_ports:
                    if f":{p} " in command:
                        return (0, "used\n", "")
                return (0, "free\n", "")
            if command.startswith("systemctl list-unit-files"):
                return (0, "", "")
            return await super().run(command, timeout=timeout, on_output=on_output)

    sm = ServerManager(os.path.join(tmp_path, "servers.json"))
    im = InstanceManager(os.path.join(tmp_path, "instances.json"))
    ex = PortBusyExecutor(busy_ports={5432, 6379})
    sm._executors["local"] = ex

    ctx = AppContext(server_manager=sm, instance_manager=im)
    win = MainWindow(ctx=ctx)
    qtbot.addWidget(win)

    wiz = win.pages["install"]
    wiz._step = 2
    wiz._set_docker_availability(True, "v27.3.1")
    wiz.chk_melodi.setChecked(True)
    wiz.chk_pg.setChecked(True)
    wiz.chk_redis.setChecked(True)

    # 1. Mode natif : port PostgreSQL 5432 occupé -> refusé
    wiz.rb_mode_native.setChecked(True)
    wiz.port_spin.setValue(5010)
    wiz.pg_port_spin.setValue(5432)
    wiz.redis_port_spin.setValue(6380)
    assert await wiz._check_target_availability() is False
    assert "5432" in wiz.comp_hint.text()

    # 2. Mode natif : port Redis 6379 occupé -> refusé
    wiz.pg_port_spin.setValue(5433)
    wiz.redis_port_spin.setValue(6379)
    assert await wiz._check_target_availability() is False
    assert "6379" in wiz.comp_hint.text()

    # 3. Mode natif : tous les ports libres -> OK
    wiz.redis_port_spin.setValue(6380)
    assert await wiz._check_target_availability() is True

    # 4. Mode Docker : port Redis 6379 occupé -> refusé
    wiz.rb_mode_docker.setChecked(True)
    wiz.docker_melodi_port_spin.setValue(5010)
    wiz.docker_pg_port_spin.setValue(5433)
    wiz.docker_redis_port_spin.setValue(6379)
    wiz.docker_db_password_edit.setText("pg_pwd")
    wiz.docker_db_password_confirm_edit.setText("pg_pwd")
    wiz.docker_redis_password_edit.setText("r_pwd")
    wiz.docker_redis_password_confirm_edit.setText("r_pwd")
    assert await wiz._check_target_availability() is False
    assert "6379" in wiz.comp_hint.text()

    # 5. Mode Docker : tous les ports libres -> OK
    wiz.docker_redis_port_spin.setValue(6380)
    assert await wiz._check_target_availability() is True

    # 6. Validation synchrone : ports identiques entre deux composants -> bloqué
    wiz.docker_pg_port_spin.setValue(5010)
    assert wiz._validate_current_step() is False
    assert "5010" in wiz.comp_hint.text()


@pytest.mark.asyncio
async def test_docker_project_name_from_dir_and_duplicate_project_block(qtbot, tmp_path):
    assert compose_project_name_from_dir("/opt/byt3lab_melodi") == "byt3lab_melodi"
    assert compose_project_name_from_dir("/opt/MELODI-Prod 2/") == "melodi-prod_2"
    assert compose_project_name_from_dir("C:\\byt3lab_melodi") == "byt3lab_melodi"

    env_txt = build_env_content(True, False, False, {"COMPOSE_PROJECT_NAME": "byt3lab_melodi", "MELODI_PORT": 5005})
    assert "COMPOSE_PROJECT_NAME=byt3lab_melodi" in env_txt

    class ExistingProjectExecutor(DummyDockerExecutor):
        async def run(self, command: str, timeout=None, on_output=None):
            self.commands.append(command)
            if "label=com.docker.compose.project=byt3lab_melodi" in command:
                return (0, "byt3lab_melodi_app\n", "")
            if "label=com.docker.compose.project=" in command:
                return (0, "", "")
            if "ss -tlnH sport =" in command:
                return (0, "free\n", "")
            return await super().run(command, timeout=timeout, on_output=on_output)

    ex = ExistingProjectExecutor(docker_available=True, container_status="not_installed")
    assert await DockerManager.project_exists(ex, "byt3lab_melodi") is True
    assert await DockerManager.project_exists(ex, "melodi_new") is False

    sm = ServerManager(os.path.join(tmp_path, "servers.json"))
    im = InstanceManager(os.path.join(tmp_path, "instances.json"))
    sm._executors["local"] = ex
    ctx = AppContext(server_manager=sm, instance_manager=im)
    win = MainWindow(ctx=ctx)
    qtbot.addWidget(win)

    wiz = win.pages["install"]
    wiz._step = 2
    wiz._set_docker_availability(True, "v27.3.1")
    wiz.rb_mode_docker.setChecked(True)
    wiz.chk_melodi.setChecked(True)
    wiz.chk_pg.setChecked(False)
    wiz.chk_redis.setChecked(False)
    wiz.docker_melodi_port_spin.setValue(5015)

    # Projet existant -> bloqué
    wiz.dest_edit.setText("/opt/byt3lab_melodi")
    assert await wiz._check_target_availability() is False
    assert "byt3lab_melodi" in wiz.comp_hint.text()

    # Nouveau dossier / projet -> autorisé
    wiz.dest_edit.setText("/opt/melodi_new")
    assert await wiz._check_target_availability() is True


@pytest.mark.asyncio
async def test_deploy_archive_flattens_melodi_wrapper_dir(tmp_path):
    import zipfile

    zip_file = tmp_path / "melodi_wrapped.zip"
    with zipfile.ZipFile(zip_file, "w") as zf:
        zf.writestr("melodi/main.py", "print('ok')")
        zf.writestr("melodi/docker-compose.yml", "services: {}")
        zf.writestr("melodi/.env_example", "MELODI_PORT=5000")

    dest_dir = tmp_path / "byt3lab_melodi"
    ex = DummyDockerExecutor()
    task = TaskProgress("flat1", "Flatten zip", ex.name)
    res_dir = await MelodiInstaller().deploy_archive(
        ex, task, zip_path=str(zip_file), destination_dir=str(dest_dir), delete_zip=False
    )
    assert res_dir == str(dest_dir)
    joined = "\n".join(ex.commands)
    assert f"cp -a {dest_dir}/melodi/. {dest_dir}/" in joined
    assert f"rm -rf {dest_dir}/melodi" in joined


def test_secure_password_generator_and_deployment_json_export(qtbot, tmp_path):
    from app.ui.pages.install_wizard import generate_secure_password

    pwd = generate_secure_password(24)
    assert len(pwd) == 24
    assert any(c.isupper() for c in pwd)
    assert any(c.islower() for c in pwd)
    assert any(c.isdigit() for c in pwd)
    assert not any(c in " '\"$\n\r" for c in pwd)

    sm = ServerManager(os.path.join(tmp_path, "servers.json"))
    im = InstanceManager(os.path.join(tmp_path, "instances.json"))
    ctx = AppContext(server_manager=sm, instance_manager=im)
    win = MainWindow(ctx=ctx)
    qtbot.addWidget(win)

    wiz = win.pages["install"]
    wiz._step = 2
    wiz._set_docker_availability(True, "v27.3.1")
    wiz.dest_edit.setText("/opt/byt3lab_melodi")
    wiz.rb_mode_docker.setChecked(True)
    wiz.chk_melodi.setChecked(True)
    wiz.chk_pg.setChecked(True)
    wiz.chk_redis.setChecked(True)
    wiz.docker_melodi_port_spin.setValue(5020)
    wiz.docker_pg_port_spin.setValue(5455)
    wiz.docker_redis_port_spin.setValue(6390)
    wiz.docker_network_edit.setText("melodi_prod_net")

    # Clic sur "Générer" remplit mot de passe + confirmation automatiquement
    wiz.docker_db_gen_btn.click()
    wiz.docker_redis_gen_btn.click()
    assert len(wiz.docker_db_password_edit.text()) >= 16
    assert wiz.docker_db_password_edit.text() == wiz.docker_db_password_confirm_edit.text()
    assert wiz.docker_redis_password_edit.text() == wiz.docker_redis_password_confirm_edit.text()
    assert wiz._validate_current_step() is True

    # Vérifier le contenu du JSON exporté
    export = wiz.build_deployment_export_data()
    assert export["application"]["deployment_mode"] == "docker"
    assert export["application"]["url"] == "http://localhost:5020"
    assert export["application"]["install_dir"] == "/opt/byt3lab_melodi"
    assert export["application"]["docker_project_name"] == "byt3lab_melodi"
    assert export["application"]["docker_network"] == "melodi_prod_net"
    assert export["postgresql"]["port"] == 5455
    assert export["postgresql"]["password"] == wiz.docker_db_password_edit.text()
    assert export["redis"]["port"] == 6390
    assert export["redis"]["password"] == wiz.docker_redis_password_edit.text()
    assert export["application"]["force_rebuild"] is False


@pytest.mark.asyncio
async def test_update_flows_docker_and_native(qtbot, tmp_path):
    from app.system.package_manager import PackageManager
    from app.ui.pages.services import UpdateMelodiDialog

    # 1. Docker pull + force-recreate & build + force-recreate
    ex = DummyDockerExecutor(docker_available=True)
    res_pull = await DockerManager.compose_pull_and_up(
        ex, "/opt/melodi-hub", ["docker-compose-postgres.yml"], build=False, project_name="melodi-hub"
    )
    assert res_pull["success"] is True
    assert any(
        "docker compose -p melodi-hub -f docker-compose-postgres.yml pull && docker compose -p melodi-hub -f docker-compose-postgres.yml up -d --force-recreate" in c
        for c in ex.commands
    )

    res_build = await DockerManager.compose_pull_and_up(
        ex, "/opt/melodi-hub", ["docker-compose.yml"], build=True, project_name="melodi-hub"
    )
    assert res_build["success"] is True
    assert any(
        "docker compose -p melodi-hub -f docker-compose.yml up -d --build --force-recreate" in c
        for c in ex.commands
    )

    # 2. Native Linux updates (MELODI, PostgreSQL, Redis)
    ex_lin = DummyDockerExecutor()
    t_pg = TaskProgress("upg_pg", "Upgrade PG", ex_lin.name)
    await PostgreSQLInstaller().update_native(ex_lin, t_pg, service_name="postgresql")
    assert not t_pg.is_failed()
    joined_pg = "\n".join(ex_lin.commands)
    assert "apt-get install --only-upgrade -y postgresql" in joined_pg
    assert "systemctl restart postgresql" in joined_pg

    ex_r = DummyDockerExecutor()
    t_r = TaskProgress("upg_r", "Upgrade Redis", ex_r.name)
    await RedisInstaller().update_native(ex_r, t_r, service_name="redis-server")
    assert not t_r.is_failed()
    joined_r = "\n".join(ex_r.commands)
    assert "apt-get install --only-upgrade -y redis-server" in joined_r
    assert "systemctl restart redis-server" in joined_r

    ex_m = DummyDockerExecutor()
    t_m = TaskProgress("upg_m", "Upgrade MELODI", ex_m.name)
    await MelodiInstaller().update_native(ex_m, t_m, app_dir="/opt/melodi", service_name="melodi")
    assert not t_m.is_failed()
    joined_m = "\n".join(ex_m.commands)
    assert "/opt/melodi/venv/bin/pip install --upgrade -r /opt/melodi/requirements.txt" in joined_m
    assert "systemctl restart melodi" in joined_m

    # 3. PackageManager.upgrade on macOS and Windows
    ex_mac = DummyDockerExecutor()
    ex_mac._os_family = "darwin"
    res_mac = await PackageManager.upgrade(ex_mac, "redis-server")
    assert res_mac["success"] is True
    assert any("brew upgrade redis" in c for c in ex_mac.commands)

    ex_win = DummyDockerExecutor()
    ex_win._os_family = "windows"
    res_win = await PackageManager.upgrade(ex_win, "postgresql")
    assert res_win["success"] is True
    assert any("winget upgrade --id PostgreSQL.PostgreSQL" in c for c in ex_win.commands)

    # 4. UpdateMelodiDialog (Docker & Native) + act_update on ServicesPage
    dlg_d = UpdateMelodiDialog({"name": "MELODI Hub", "install_dir": "/opt/melodi-hub", "deployment_mode": "docker"})
    qtbot.addWidget(dlg_d)
    assert dlg_d.get_update_options() == {"use_source": False, "source_path": "", "build_docker": False}
    dlg_d.rb_source.setChecked(True)
    assert dlg_d.update_btn.isEnabled() is False
    dlg_d.source_edit.setText("https://example.com/melodi-v2.zip")
    assert dlg_d.update_btn.isEnabled() is True
    assert dlg_d.get_update_options() == {
        "use_source": True,
        "source_path": "https://example.com/melodi-v2.zip",
        "build_docker": True,
    }

    sm = ServerManager(os.path.join(tmp_path, "servers.json"))
    im = InstanceManager(os.path.join(tmp_path, "instances.json"))
    ctx = AppContext(server_manager=sm, instance_manager=im)
    win = MainWindow(ctx=ctx)
    qtbot.addWidget(win)
    assert win.pages["services"]._cards["postgresql"]["act_update"] is not None
    assert win.pages["services"]._cards["redis-server"]["act_update"] is not None


def test_docker_manager_image_exists_and_compose_build():
    """Vérifie image_exists, get_compose_images et compose_build --no-cache."""
    import asyncio
    from app.system.docker_manager import DockerManager

    executed: list[str] = []

    class _FakeExec:
        name = "test"

        async def is_windows(self):
            return False

        async def is_macos(self):
            return False

        async def run(self, cmd, timeout=30.0, on_output=None):
            executed.append(cmd)
            if "docker compose version" in cmd:
                return 0, "Docker Compose version v2.27.0", ""
            if "config --images" in cmd:
                return 0, "byt3lab/melodi:1.0.0\n", ""
            if "docker image inspect" in cmd:
                return (0, "", "") if "1.0.0" in cmd else (1, "", "No such image")
            if " build --no-cache" in cmd:
                return 0, "Built successfully", ""
            return 0, "", ""

        async def run_sudo(self, cmd, timeout=30.0, on_output=None):
            return await self.run(cmd, timeout=timeout, on_output=on_output)

    ex = _FakeExec()
    assert asyncio.run(DockerManager.image_exists(ex, "byt3lab/melodi:1.0.0")) is True
    assert asyncio.run(DockerManager.image_exists(ex, "byt3lab/melodi:9.9.9")) is False

    images = asyncio.run(
        DockerManager.get_compose_images(ex, "/opt/melodi", ["docker-compose.yml"], project_name="melodi")
    )
    assert images == ["byt3lab/melodi:1.0.0"]

    res = asyncio.run(
        DockerManager.compose_build(
            ex, "/opt/melodi", ["docker-compose.yml"], no_cache=True, services=["melodi"], project_name="melodi"
        )
    )
    assert res["success"] is True
    assert any("build --no-cache melodi" in c for c in executed)


def test_docker_compose_installer_force_rebuild_vs_cached(monkeypatch):
    """Vérifie que force_rebuild=True reconstruit avec --no-cache même si l'image existe déjà."""
    import asyncio
    from app.core.task_manager import TaskProgress
    from app.installers.docker_compose import DockerComposeInstaller
    from app.system.docker_manager import DockerManager

    calls: list[tuple[str, dict]] = []

    async def _fake_avail(_ex):
        return {"available": True, "version": "27.0"}

    async def _fake_verify(_ex, _dir, _files):
        return True, []

    async def _fake_write_env(_ex, _dir, _content, on_output=None):
        return True, ""

    async def _fake_images(_ex, _dir, _files, project_name=None):
        return ["byt3lab/melodi:1.0.0"]

    async def _fake_img_exists(_ex, _ref):
        return True

    async def _fake_build(_ex, _dir, _files, no_cache=False, services=None, project_name=None, on_output=None):
        calls.append(("build", {"no_cache": no_cache, "services": services}))
        return {"success": True, "message": "ok"}

    async def _fake_up(_ex, _dir, _files, build=False, project_name=None, on_output=None):
        calls.append(("up", {"build": build}))
        return {"success": True, "message": "ok"}

    monkeypatch.setattr(DockerManager, "is_available", staticmethod(_fake_avail))
    monkeypatch.setattr(DockerComposeInstaller, "verify_compose_files", staticmethod(_fake_verify))
    monkeypatch.setattr(DockerComposeInstaller, "write_env_file", staticmethod(_fake_write_env))
    monkeypatch.setattr(DockerManager, "get_compose_images", staticmethod(_fake_images))
    monkeypatch.setattr(DockerManager, "image_exists", staticmethod(_fake_img_exists))
    monkeypatch.setattr(DockerManager, "compose_build", staticmethod(_fake_build))
    monkeypatch.setattr(DockerManager, "compose_up", staticmethod(_fake_up))

    # 1. force_rebuild=True -> build --no-cache puis up -d (sans --build)
    task1 = TaskProgress("t1", "Docker", "local")
    asyncio.run(
        DockerComposeInstaller().install(
            object(), task1, app_dir="/opt/melodi", install_melodi=True, force_rebuild=True
        )
    )
    assert not task1.is_failed()
    assert calls == [("build", {"no_cache": True, "services": ["melodi"]}), ("up", {"build": False})]

    # 2. force_rebuild=False avec image déjà existante -> pas de build, up -d direct
    calls.clear()
    task2 = TaskProgress("t2", "Docker", "local")
    asyncio.run(
        DockerComposeInstaller().install(
            object(), task2, app_dir="/opt/melodi", install_melodi=True, force_rebuild=False
        )
    )
    assert not task2.is_failed()
    assert calls == [("up", {"build": False})]

