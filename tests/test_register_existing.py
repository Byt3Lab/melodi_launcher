"""
Tests unitaires et UI (pytest-qt) pour l'ajout d'une source / d'un service existant
en mode Natif ou Docker (MELODI ERP, PostgreSQL, Redis) et le scan des conteneurs Docker.
"""

import os
import pytest
from app.core.instance_manager import InstanceManager
from app.core.server_manager import ServerManager
from app.remote.executor import Executor
from app.system.docker_manager import DockerManager
from app.ui.app_context import AppContext
from app.ui.pages.services import RegisterSourceDialog, ServicesPage


class _FakeDockerExecutor(Executor):
    def __init__(self, stdout: str = "", code: int = 0, windows: bool = False):
        self.name = "fake-docker"
        self._stdout = stdout
        self._code = code
        self._windows = windows
        self.commands: list[str] = []

    async def connect(self) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    @property
    def is_connected(self) -> bool:
        return True

    async def is_windows(self) -> bool:
        return self._windows

    async def is_macos(self) -> bool:
        return False

    async def test_connection(self):
        return True, "ok"

    async def run(self, command: str, timeout=None, on_output=None):
        self.commands.append(command)
        return self._code, self._stdout, ""

    async def run_sudo(self, command: str, timeout=None, on_output=None):
        self.commands.append(f"sudo {command}")
        return self._code, self._stdout, ""

    async def upload_file(self, local_path: str, remote_path: str):
        return True, ""

    async def download_file(self, url: str, dest_path: str):
        return True, ""


@pytest.fixture
def isolated_ctx(tmp_path):
    servers_file = os.path.join(tmp_path, "servers.json")
    instances_file = os.path.join(tmp_path, "instances.json")
    sm = ServerManager(servers_file)
    im = InstanceManager(instances_file)
    return AppContext(server_manager=sm, instance_manager=im)


def test_parse_published_port():
    assert DockerManager._parse_published_port("0.0.0.0:5001->5000/tcp, :::5001->5000/tcp") == 5001
    assert DockerManager._parse_published_port("127.0.0.1:5433->5432/tcp") == 5433
    assert DockerManager._parse_published_port("6379/tcp") is None
    assert DockerManager._parse_published_port("") is None


@pytest.mark.asyncio
async def test_list_containers_parses_compose_and_standalone():
    sample = (
        "melodi_prod\trunning\tmelodi_erp\t/opt/melodi_prod\t/opt/melodi_prod/docker-compose.yml,/opt/melodi_prod/override.yml\t0.0.0.0:5010->5000/tcp\n"
        "standalone_redis\texited\t\t\t\t127.0.0.1:6380->6379/tcp\n"
    )
    exe = _FakeDockerExecutor(stdout=sample, code=0)
    containers = await DockerManager.list_containers(exe)

    assert len(containers) == 2
    assert containers[0] == {
        "name": "melodi_prod",
        "status": "active",
        "project_name": "melodi_erp",
        "working_dir": "/opt/melodi_prod",
        "compose_file": "docker-compose.yml",
        "port": 5010,
        "ports_raw": "0.0.0.0:5010->5000/tcp",
    }
    assert containers[1]["name"] == "standalone_redis"
    assert containers[1]["status"] == "stopped"
    assert containers[1]["project_name"] == ""
    assert containers[1]["working_dir"] == ""
    assert containers[1]["compose_file"] == ""
    assert containers[1]["port"] == 6380


@pytest.mark.asyncio
async def test_list_containers_handles_docker_failure():
    exe = _FakeDockerExecutor(stdout="", code=1)
    assert await DockerManager.list_containers(exe) == []


def test_register_dialog_toggle_mode_and_kind(qtbot, isolated_ctx):
    dlg = RegisterSourceDialog(isolated_ctx)
    qtbot.addWidget(dlg)

    # Par défaut : MELODI ERP + Natif
    assert dlg.kind_combo.currentData() == "melodi"
    assert dlg.rb_native.isChecked() is True
    assert dlg.native_widget.isHidden() is False
    assert dlg.docker_widget.isHidden() is True
    assert dlg.linked_widget.isHidden() is False
    assert dlg.port_spin.value() == 5000
    assert dlg.service_name_edit.text() == "melodi"

    # Bascule vers Docker
    dlg.rb_docker.setChecked(True)
    assert dlg.native_widget.isHidden() is True
    assert dlg.docker_widget.isHidden() is False
    assert dlg.compose_file_edit.text() == "docker-compose.yml"

    # Bascule vers PostgreSQL
    idx_pg = dlg.kind_combo.findData("postgresql")
    dlg.kind_combo.setCurrentIndex(idx_pg)
    assert dlg.port_spin.value() == 5432
    assert dlg.linked_widget.isHidden() is True
    assert dlg.compose_file_edit.text() == "docker-compose-postgres.yml"

    # Bascule vers Redis
    idx_redis = dlg.kind_combo.findData("redis")
    dlg.kind_combo.setCurrentIndex(idx_redis)
    assert dlg.port_spin.value() == 6379
    assert dlg.linked_widget.isHidden() is True
    assert dlg.compose_file_edit.text() == "docker-compose-redis.yml"


def test_register_native_custom_service_name(qtbot, isolated_ctx):
    dlg = RegisterSourceDialog(isolated_ctx)
    qtbot.addWidget(dlg)

    dlg.rb_native.setChecked(True)
    dlg.name_edit.setText("MELODI Production")
    dlg.port_spin.setValue(5020)
    dlg.dir_edit.setText("/srv/melodi_prod")
    dlg.service_name_edit.setText("melodi_custom_prod")
    dlg.pg_port_spin.setValue(5433)
    dlg.redis_port_spin.setValue(6380)

    dlg._on_save()

    inst = isolated_ctx.instance_manager.get_by_service_name("local", "melodi_custom_prod")
    assert inst is not None
    assert inst["deployment_mode"] == "native"
    assert inst["kind"] == "melodi"
    assert inst["port"] == 5020
    assert inst["install_dir"] == "/srv/melodi_prod"
    assert inst["pg_port"] == 5433
    assert inst["redis_port"] == 6380


def test_register_docker_compose_and_standalone_container(qtbot, isolated_ctx):
    # 1. Conteneur MELODI avec Compose
    dlg1 = RegisterSourceDialog(isolated_ctx)
    qtbot.addWidget(dlg1)
    dlg1.rb_docker.setChecked(True)
    dlg1.name_edit.setText("MELODI Docker Prod")
    dlg1.port_spin.setValue(5050)
    dlg1.dir_edit.setText("/opt/melodi_docker")
    dlg1.container_combo.setEditText("melodi_web_prod")
    dlg1.compose_file_edit.setText("docker-compose.yml")
    dlg1.project_name_edit.setText("")  # auto-dérivé depuis /opt/melodi_docker
    dlg1._on_save()

    inst1 = isolated_ctx.instance_manager.get_by_service_name("local", "melodi_web_prod")
    assert inst1 is not None
    assert inst1["deployment_mode"] == "docker"
    assert inst1["container_name"] == "melodi_web_prod"
    assert inst1["docker_compose_file"] == "docker-compose.yml"
    assert inst1["docker_project_name"] == "melodi_docker"

    # 2. Conteneur PostgreSQL autonome (sans dossier ni Compose)
    dlg2 = RegisterSourceDialog(isolated_ctx)
    qtbot.addWidget(dlg2)
    dlg2.kind_combo.setCurrentIndex(dlg2.kind_combo.findData("postgresql"))
    dlg2.rb_docker.setChecked(True)
    dlg2.name_edit.setText("PG Standalone")
    dlg2.port_spin.setValue(5439)
    dlg2.dir_edit.setText("")
    dlg2.container_combo.setEditText("pg_standalone")
    dlg2.compose_file_edit.setText("")
    dlg2.project_name_edit.setText("")
    dlg2._on_save()

    inst2 = isolated_ctx.instance_manager.get_by_service_name("local", "pg_standalone")
    assert inst2 is not None
    assert inst2["deployment_mode"] == "docker"
    assert inst2["kind"] == "postgresql"
    assert inst2["install_dir"] == ""
    assert "docker_compose_file" not in inst2

    # Vérifier le rendu dans ServicesPage (action Mettre à jour désactivée sans Compose)
    page = ServicesPage(isolated_ctx)
    qtbot.addWidget(page)
    assert "melodi_web_prod" in page._cards
    assert page._cards["melodi_web_prod"]["act_update"].isEnabled() is True
    assert "pg_standalone" in page._cards
    assert page._cards["pg_standalone"]["act_update"].isEnabled() is False


def test_register_dialog_prefills_from_scanned_container(qtbot, isolated_ctx):
    dlg = RegisterSourceDialog(isolated_ctx)
    qtbot.addWidget(dlg)
    dlg.rb_docker.setChecked(True)

    dlg._populate_scanned_containers([
        {
            "name": "melodi_scanned",
            "status": "active",
            "project_name": "proj_melodi",
            "working_dir": "/opt/scanned",
            "compose_file": "docker-compose.yml",
            "port": 5088,
            "ports_raw": "0.0.0.0:5088->5000/tcp",
        }
    ])

    assert dlg.container_combo.currentText() == "melodi_scanned"
    assert dlg.port_spin.value() == 5088
    assert dlg.dir_edit.text() == "/opt/scanned"
    assert dlg.compose_file_edit.text() == "docker-compose.yml"
    assert dlg.project_name_edit.text() == "proj_melodi"


def test_register_dialog_validation_rejects_invalid_container_name(qtbot, isolated_ctx):
    dlg = RegisterSourceDialog(isolated_ctx)
    qtbot.addWidget(dlg)
    dlg.rb_docker.setChecked(True)
    dlg.container_combo.setEditText("invalid name!!")
    dlg._on_save()

    assert isolated_ctx.instance_manager.get_instances("local", kind="melodi") == []
    assert dlg.hint_lbl.text() != ""
