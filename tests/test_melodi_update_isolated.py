"""
Tests d'intégration complets et 100 % isolés pour la mise à jour de MELODI ERP :
1. Cycle natif complet (venv réel, pip, dossier source, archive .zip locale préservée, .env intact, cas d'échec).
2. Cycle Docker Compose réel isolé (port éphémère, volume persistant, --build --force-recreate, nettoyage garanti).
3. Parcours UI complet (ServicesPage + UpdateMelodiDialog) avec AppContext isolé dans tmp_path.
"""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
import zipfile
import pytest

from app.core.instance_manager import InstanceManager
from app.core.server_manager import ServerManager
from app.core.task_manager import TaskProgress
from app.installers.docker_compose import DockerComposeInstaller
from app.installers.melodi import MelodiInstaller
from app.remote.local_executor import LocalExecutor
from app.system.docker_manager import DockerManager
from app.ui.app_context import AppContext
from app.ui.main_window import MainWindow
from app.ui.pages.services import UpdateMelodiDialog


class IsolatedLocalExecutor(LocalExecutor):
    """Exécuteur local isolé : n'utilise jamais sudo réel et simule uniquement systemctl."""

    def __init__(self, fail_restart: bool = False):
        super().__init__()
        self.fail_restart = fail_restart
        self.commands: list[str] = []
        self.restarted_services: list[str] = []

    async def run(self, command: str, timeout: float = 120.0, on_output=None):
        self.commands.append(command)
        if "systemctl restart " in command:
            svc = command.split("systemctl restart ", 1)[1].strip().split()[0]
            if self.fail_restart:
                return 1, "", f"Simulated restart failure for {svc}"
            self.restarted_services.append(svc)
            return 0, "", ""
        if "systemctl is-active " in command:
            return 0, "active\n", ""
        return await super().run(command, timeout=timeout, on_output=on_output)

    async def run_sudo(self, command: str, timeout: float = 120.0, on_output=None):
        return await self.run(command, timeout=timeout, on_output=on_output)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _docker_available() -> bool:
    try:
        res = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return res.returncode == 0
    except Exception:
        return False


def _pick_cached_python_image() -> str:
    for candidate in ("byt3lab/melodi:1.0.0", "python:3.12-slim"):
        res = subprocess.run(["docker", "image", "inspect", candidate], capture_output=True)
        if res.returncode == 0:
            return candidate
    return "python:3.12-slim"


@pytest.mark.asyncio
async def test_native_update_full_isolated_lifecycle(tmp_path):
    app_dir = tmp_path / "melodi_app"
    app_dir.mkdir()
    (app_dir / "main.py").write_text('VERSION = "1.0.0"\n', encoding="utf-8")
    (app_dir / ".env").write_text("SECRET_KEY=keep-me-123\nPORT=5099\n", encoding="utf-8")
    (app_dir / "requirements.txt").write_text("# isolated empty requirements\n", encoding="utf-8")

    # Création d'un vrai venv Python isolé dans tmp_path
    subprocess.run([sys.executable, "-m", "venv", str(app_dir / "venv")], check=True)

    ex = IsolatedLocalExecutor()
    installer = MelodiInstaller()

    # 1. Mise à jour pip uniquement
    t1 = TaskProgress("upd_pip", "Update pip", ex.name)
    await installer.update_native(ex, t1, app_dir=str(app_dir), service_name="melodi-iso")
    assert not t1.is_failed(), t1.error
    assert any("venv/bin/pip install --upgrade -r" in c for c in ex.commands)
    assert ex.restarted_services == ["melodi-iso"]
    assert (app_dir / ".env").read_text(encoding="utf-8") == "SECRET_KEY=keep-me-123\nPORT=5099\n"

    # 2. Mise à jour depuis un dossier source v2
    src_v2 = tmp_path / "src_v2"
    src_v2.mkdir()
    (src_v2 / "main.py").write_text('VERSION = "2.0.0"\n', encoding="utf-8")
    (src_v2 / "requirements.txt").write_text("# v2\n", encoding="utf-8")

    t2 = TaskProgress("upd_dir", "Update folder", ex.name)
    await installer.update_native(
        ex, t2, app_dir=str(app_dir), service_name="melodi-iso", source_dir=str(src_v2)
    )
    assert not t2.is_failed(), t2.error
    assert 'VERSION = "2.0.0"' in (app_dir / "main.py").read_text(encoding="utf-8")
    assert (app_dir / ".env").read_text(encoding="utf-8") == "SECRET_KEY=keep-me-123\nPORT=5099\n"
    assert ex.restarted_services == ["melodi-iso", "melodi-iso"]

    # 3. Mise à jour depuis une archive .zip locale v3 (l'archive source doit être préservée)
    zip_v3 = tmp_path / "melodi_v3.zip"
    with zipfile.ZipFile(zip_v3, "w") as zf:
        zf.writestr("main.py", 'VERSION = "3.0.0"\n')
        zf.writestr("requirements.txt", "# v3\n")

    t3 = TaskProgress("upd_zip", "Update zip", ex.name)
    await installer.update_native(
        ex, t3, app_dir=str(app_dir), service_name="melodi-iso", zip_path=str(zip_v3)
    )
    assert not t3.is_failed(), t3.error
    assert 'VERSION = "3.0.0"' in (app_dir / "main.py").read_text(encoding="utf-8")
    assert zip_v3.exists() is True  # L'archive locale de l'utilisateur ne doit pas être supprimée
    assert (app_dir / ".env").read_text(encoding="utf-8") == "SECRET_KEY=keep-me-123\nPORT=5099\n"

    # 4. Cas d'échec : erreur lors du redémarrage du service
    ex_fail = IsolatedLocalExecutor(fail_restart=True)
    t4 = TaskProgress("upd_fail", "Update fail", ex_fail.name)
    await installer.update_native(ex_fail, t4, app_dir=str(app_dir), service_name="melodi-iso")
    assert t4.is_failed() is True


@pytest.mark.asyncio
async def test_docker_compose_update_full_isolated_lifecycle(tmp_path):
    if not _docker_available():
        pytest.skip("Daemon Docker indisponible")

    uid = uuid.uuid4().hex[:8]
    project_name = f"melodi-upd-test-{uid}"
    container_name = f"melodi_upd_test_{uid}"
    port = _find_free_port()
    base_image = _pick_cached_python_image()

    app_dir = tmp_path / "docker_app"
    app_dir.mkdir()

    server_template = '''import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

VERSION = "{version}"
SENTINEL = "/data/sentinel.txt"

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        sentinel_val = ""
        if os.path.exists(SENTINEL):
            with open(SENTINEL, "r", encoding="utf-8") as f:
                sentinel_val = f.read().strip()
        payload = json.dumps({{"version": VERSION, "sentinel": sentinel_val}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass

HTTPServer(("0.0.0.0", 5000), Handler).serve_forever()
'''

    (app_dir / "server.py").write_text(server_template.format(version="1.0.0"), encoding="utf-8")
    (app_dir / "Dockerfile").write_text(
        f"FROM {base_image}\n"
        "WORKDIR /app\n"
        "COPY server.py /app/server.py\n"
        "ENTRYPOINT []\n"
        'CMD ["python3", "/app/server.py"]\n',
        encoding="utf-8",
    )
    (app_dir / "docker-compose.yml").write_text(
        "services:\n"
        "  melodi:\n"
        "    build: .\n"
        "    container_name: ${MELODI_CONTAINER_NAME}\n"
        "    ports:\n"
        '      - "127.0.0.1:${MELODI_PORT}:5000"\n'
        "    volumes:\n"
        "      - melodi_test_data:/data\n"
        "volumes:\n"
        "  melodi_test_data:\n",
        encoding="utf-8",
    )

    ex = IsolatedLocalExecutor()
    env_cfg = {
        "COMPOSE_PROJECT_NAME": project_name,
        "MELODI_CONTAINER_NAME": container_name,
        "MELODI_PORT": str(port),
    }

    def _poll_http(expected_version: str) -> dict:
        deadline = time.time() + 45.0
        last_err = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("version") == expected_version:
                        return data
            except Exception as exc:
                last_err = exc
            time.sleep(0.5)
        raise AssertionError(f"Timeout waiting for HTTP version {expected_version}: {last_err}")

    try:
        # 1. Déploiement initial v1
        t_init = TaskProgress("docker_v1", "Docker v1", ex.name)
        await DockerComposeInstaller().install(
            ex,
            t_init,
            app_dir=str(app_dir),
            project_name=project_name,
            install_melodi=True,
            install_pg=False,
            install_redis=False,
            env_config=env_cfg,
        )
        assert not t_init.is_failed(), t_init.error
        data_v1 = _poll_http("1.0.0")
        assert data_v1["version"] == "1.0.0"

        # 2. Écriture d'une donnée persistante dans le volume Docker
        code, _, stderr = await ex.run(
            f'docker exec -u 0 {container_name} sh -c "echo persisted-ok > /data/sentinel.txt"'
        )
        assert code == 0, stderr

        # 3. Mise à jour vers v2 (déploiement source + build + force-recreate)
        src_v2 = tmp_path / "docker_src_v2"
        src_v2.mkdir()
        (src_v2 / "server.py").write_text(server_template.format(version="2.0.0"), encoding="utf-8")

        t_upd = TaskProgress("docker_v2", "Docker v2", ex.name)
        deployed = await MelodiInstaller().deploy_source_folder(ex, t_upd, str(src_v2), str(app_dir))
        assert deployed == str(app_dir)
        assert not t_upd.is_failed(), t_upd.error

        res_upd = await DockerManager.compose_pull_and_up(
            ex,
            str(app_dir),
            ["docker-compose.yml"],
            build=True,
            project_name=project_name,
        )
        assert res_upd["success"] is True, res_upd["message"]

        # 4. Vérification v2 active, volume préservé, et .env intact
        data_v2 = _poll_http("2.0.0")
        assert data_v2["version"] == "2.0.0"
        assert data_v2["sentinel"] == "persisted-ok"
        env_text = (app_dir / ".env").read_text(encoding="utf-8")
        assert f"MELODI_PORT={port}" in env_text
        assert f"COMPOSE_PROJECT_NAME={project_name}" in env_text
    finally:
        await ex.run(
            f"docker compose -p {project_name} -f {app_dir / 'docker-compose.yml'} down -v --rmi local",
            timeout=60.0,
        )


@pytest.mark.asyncio
async def test_services_page_update_ui_isolated(qtbot, tmp_path):
    app_dir = tmp_path / "ui_melodi"
    app_dir.mkdir()
    (app_dir / "main.py").write_text('VERSION = "1.0.0"\n', encoding="utf-8")
    (app_dir / ".env").write_text("APP_ENV=isolated\n", encoding="utf-8")
    (app_dir / "requirements.txt").write_text("# ui test\n", encoding="utf-8")
    subprocess.run([sys.executable, "-m", "venv", str(app_dir / "venv")], check=True)

    src_v2 = tmp_path / "ui_src_v2"
    src_v2.mkdir()
    (src_v2 / "main.py").write_text('VERSION = "2.0.0"\n', encoding="utf-8")

    sm = ServerManager(os.path.join(tmp_path, "servers.json"))
    im = InstanceManager(os.path.join(tmp_path, "instances.json"))
    im.add_or_update_instance(
        server_id="local",
        name="MELODI UI Test",
        port=5088,
        install_dir=str(app_dir),
        service_name="melodi-ui-test",
        kind="melodi",
        deployment_mode="native",
    )

    ctx = AppContext(server_manager=sm, instance_manager=im)
    iso_exec = IsolatedLocalExecutor()
    sm.get_executor = lambda _sid="local": iso_exec  # type: ignore[method-assign]

    win = MainWindow(ctx=ctx)
    qtbot.addWidget(win)
    services_page = win.pages["services"]

    toasts: list[tuple[str, str]] = []
    ctx.toast_requested.connect(lambda msg, kind: toasts.append((msg, kind)))

    # Vérifier le dialogue de mise à jour
    meta = services_page._cards["melodi-ui-test"]["meta"]
    dlg = UpdateMelodiDialog(meta, services_page)
    qtbot.addWidget(dlg)
    dlg.rb_source.setChecked(True)
    dlg.source_edit.setText(str(src_v2))
    assert dlg.update_btn.isEnabled() is True
    opts = dlg.get_update_options()
    assert opts == {"use_source": True, "source_path": str(src_v2), "build_docker": False}

    # Exécuter la mise à jour via ServicesPage
    await services_page._execute_update_service.__wrapped__(services_page, "melodi-ui-test", opts)

    assert 'VERSION = "2.0.0"' in (app_dir / "main.py").read_text(encoding="utf-8")
    assert (app_dir / ".env").read_text(encoding="utf-8") == "APP_ENV=isolated\n"
    assert iso_exec.restarted_services == ["melodi-ui-test"]
    assert any(kind == "success" for _, kind in toasts)
    assert services_page._cards["melodi-ui-test"]["btn"].isEnabled() is True
    assert services_page._cards["melodi-ui-test"]["more"].isEnabled() is True
