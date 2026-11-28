"""
Tests automatisés de l'interface PySide6 (pytest-qt), du déploiement depuis un dossier local et de la sécurité.
"""

import json
import os
import pytest
from app.core.instance_manager import InstanceManager
from app.core.server_manager import ServerManager
from app.core.task_manager import TaskProgress
from app.installers.melodi import MelodiInstaller
from app.remote.local_executor import LocalExecutor
from app.ui.app_context import AppContext
from app.ui.main_window import MainWindow


@pytest.fixture
def isolated_ctx(tmp_path):
    servers_file = os.path.join(tmp_path, "servers.json")
    instances_file = os.path.join(tmp_path, "instances.json")
    sm = ServerManager(servers_file)
    im = InstanceManager(instances_file)
    return AppContext(server_manager=sm, instance_manager=im)


def test_main_window_navigation_and_theme(qtbot, isolated_ctx):
    win = MainWindow(ctx=isolated_ctx)
    qtbot.addWidget(win)

    assert win.stack.currentWidget() is win.pages["dashboard"]

    for key in ("install", "services", "logs", "servers", "dashboard"):
        win.sidebar.select_page(key)
        assert win.stack.currentWidget() is win.pages[key]

    assert isolated_ctx.theme_name == "dark"
    isolated_ctx.toggle_theme()
    assert isolated_ctx.theme_name == "light"
    isolated_ctx.toggle_theme()
    assert isolated_ctx.theme_name == "dark"


def test_install_wizard_validation_and_steps(qtbot, isolated_ctx, tmp_path):
    win = MainWindow(ctx=isolated_ctx)
    qtbot.addWidget(win)
    win.sidebar.select_page("install")
    wiz = win.pages["install"]

    # Step 0: Cible -> Suivant actif
    assert wiz._step == 0
    assert wiz.next_btn.isEnabled() is True
    wiz._go_next()

    # Step 1: Source -> chemin vide ou inexistant désactive Suivant
    assert wiz._step == 1
    wiz.rb_folder.setChecked(True)
    assert wiz.next_btn.isEnabled() is False

    wiz.source_edit.setText(os.path.join(tmp_path, "missing_folder"))
    assert wiz.next_btn.isEnabled() is False

    # Dossier source local existant réactive Suivant
    src_dir = tmp_path / "melodi_source"
    src_dir.mkdir()
    (src_dir / "main.py").write_text("print('melodi')", encoding="utf-8")
    wiz.source_edit.setText(str(src_dir))
    assert wiz.next_btn.isEnabled() is True

    # Mode URL invalide puis valide
    wiz.rb_url.setChecked(True)
    wiz.url_edit.setText("not-a-url")
    assert wiz.next_btn.isEnabled() is False
    wiz.url_edit.setText("https://example.com/melodi.zip")
    assert wiz.next_btn.isEnabled() is True

    wiz._go_next()
    assert wiz._step == 2

    # Step 2: Options (PostgreSQL + venv + service de démarrage automatique)
    assert wiz.chk_pg.isChecked() is True
    assert wiz.chk_venv.isChecked() is True
    assert wiz.chk_service.isChecked() is True
    assert wiz.next_btn.isEnabled() is True

    wiz._go_next()
    assert wiz._step == 3
    assert "MELODI ERP" in wiz.summary_label.text()
    assert "PostgreSQL" in wiz.summary_label.text()


@pytest.mark.asyncio
async def test_melodi_installer_deploy_source_folder_in_place(tmp_path):
    src_dir = tmp_path / "melodi_app"
    src_dir.mkdir()
    (src_dir / "main.py").write_text("print('hello')", encoding="utf-8")

    installer = MelodiInstaller()
    executor = LocalExecutor()
    task = TaskProgress("t1", "Deploy folder", "local")

    res = await installer.deploy_source_folder(executor, task, str(src_dir), str(src_dir))
    assert res == str(src_dir)
    assert not task.is_failed()


def test_toast_and_logs(qtbot, isolated_ctx):
    win = MainWindow(ctx=isolated_ctx)
    qtbot.addWidget(win)
    win.resize(1100, 720)

    isolated_ctx.show_toast("Opération réussie", "success")
    assert len(win.toast_manager._active) == 1

    isolated_ctx.emit_log("✓ Test log line")
    assert "Test log line" in win.pages["logs"].live_view.editor.toPlainText()


def test_servers_json_never_stores_plaintext_passwords(tmp_path):
    servers_file = os.path.join(tmp_path, "servers.json")
    sm = ServerManager(servers_file)
    sm.add_server({
        "name": "Secure SSH",
        "host": "10.0.0.10",
        "port": 22,
        "username": "deploy",
        "auth_method": "password",
        "password": "SuperSecretPassword123!",
        "sudo_password": "SuperSecretSudo456!",
    })

    with open(servers_file, "r", encoding="utf-8") as f:
        raw = f.read()

    assert "SuperSecretPassword123!" not in raw
    assert "SuperSecretSudo456!" not in raw
    data = json.loads(raw)
    assert all("password" not in item and "sudo_password" not in item for item in data)


def test_server_change_reloads_all_pages(qtbot, isolated_ctx):
    res = isolated_ctx.server_manager.add_server({
        "name": "Remote Test",
        "host": "10.0.0.50",
        "port": 22,
        "username": "root",
        "auth_method": "key",
    })
    remote_id = res["server"]["id"]

    win = MainWindow(ctx=isolated_ctx)
    qtbot.addWidget(win)
    win._switch_page("services")
    old_pages = dict(win.pages)

    isolated_ctx.set_current_server(remote_id)

    for key, old_page in old_pages.items():
        assert win.pages[key] is not old_page
    assert win.stack.currentWidget() is win.pages["services"]


def test_install_wizard_reset_after_completion(qtbot, isolated_ctx, tmp_path):
    from PySide6.QtGui import QShowEvent

    win = MainWindow(ctx=isolated_ctx)
    qtbot.addWidget(win)
    win.sidebar.select_page("install")
    wiz = win.pages["install"]

    # Simuler une installation précédente terminée avec des valeurs personnalisées
    wiz.rb_url.setChecked(True)
    wiz.url_edit.setText("https://example.com/custom.zip")
    wiz.instance_name_edit.setText("Custom ERP")
    wiz.service_name_edit.setText("custom-erp")
    wiz.dest_edit.setText("/opt/custom-erp")
    wiz.chk_redis.setChecked(True)
    wiz.native_db_password_edit.setText("Secret123!")
    wiz.native_db_password_confirm_edit.setText("Secret123!")
    wiz._last_install_dir = "/opt/custom-erp"
    wiz._step = 4
    wiz._install_completed = True
    wiz.progress_bar.setValue(100)
    wiz.progress_pct.setText("100%")
    wiz.detail_logs.append_line("Old installation log")
    wiz.checklist.set_tasks([("connect", "wizard.task.connect")])
    wiz.new_install_btn.setVisible(True)
    wiz._update_step_ui()

    # Enregistrer une instance sur le port 5000 pour vérifier la suggestion du port suivant
    isolated_ctx.instance_manager.add_or_update_instance(
        server_id=isolated_ctx.current_server_id,
        name="Custom ERP",
        port=5000,
        install_dir="/opt/custom-erp",
        service_name="custom-erp",
        kind="melodi",
    )

    # Cliquer sur "Nouvelle installation" réinitialise complètement l'assistant
    wiz.new_install_btn.click()

    assert wiz._step == 0
    assert wiz._install_completed is False
    assert wiz._last_install_dir is None
    assert wiz.rb_folder.isChecked() is True
    assert wiz.source_edit.text() == ""
    assert wiz.url_edit.text() == ""
    assert wiz.instance_name_edit.text() == "MELODI 5001"
    assert wiz.service_name_edit.text() == "melodi-5001"
    assert wiz.port_spin.value() == 5001
    assert wiz.chk_redis.isChecked() is False
    assert wiz.native_db_password_edit.text() == ""
    assert wiz.native_db_password_confirm_edit.text() == ""
    assert wiz.progress_bar.value() == 0
    assert wiz.progress_pct.text() == "0%"
    assert wiz.detail_logs.editor.toPlainText() == ""
    assert wiz.new_install_btn.isVisible() is False

    # Revenir sur la page "install" après une installation terminée réinitialise automatiquement
    wiz._step = 4
    wiz._install_completed = True
    wiz.source_edit.setText(str(tmp_path))
    win.sidebar.select_page("services")
    win.sidebar.select_page("install")
    wiz.showEvent(QShowEvent())

    assert wiz._step == 0
    assert wiz._install_completed is False
    assert wiz.source_edit.text() == ""
