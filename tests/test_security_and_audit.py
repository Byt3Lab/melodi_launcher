"""
Tests automatisés pour AuthManager (max 3 utilisateurs, PBKDF2, 0o600),
AuditLogger (journalisation, filtrage, export CSV/JSON),
LoginDialog, CriticalActionDialog et SecurityPage.
"""

import csv
import json
import os
import stat
import pytest
from PySide6.QtWidgets import QDialog

from app.core.audit_logger import AuditLogger
from app.core.auth_manager import MAX_USERS, AuthManager
from app.core.instance_manager import InstanceManager
from app.core.server_manager import ServerManager
from app.ui.app_context import AppContext
from app.ui.dialogs.login_dialog import LoginDialog
from app.ui.pages.security import SecurityPage
from app.ui.pages.servers import ServersPage
from app.ui.pages.services import ServicesPage
from app.ui.widgets.confirm_dialog import CriticalActionDialog


@pytest.fixture
def sec_ctx(tmp_path):
    return AppContext(
        server_manager=ServerManager(os.path.join(tmp_path, "servers.json")),
        instance_manager=InstanceManager(os.path.join(tmp_path, "instances.json")),
        auth_manager=AuthManager(os.path.join(tmp_path, "users.json")),
        audit_logger=AuditLogger(os.path.join(tmp_path, "audit.jsonl")),
    )


def test_auth_manager_max_3_users_hashing_and_permissions(tmp_path):
    users_file = os.path.join(tmp_path, "users.json")
    am = AuthManager(users_file)
    assert am.has_users() is False
    assert am.can_add_user() is True

    # Création de 3 utilisateurs max
    for idx in range(1, MAX_USERS + 1):
        res = am.create_user(f"user{idx}", f"SecretPass{idx}!")
        assert res["success"] is True

    assert am.user_count() == 3
    assert am.can_add_user() is False

    # Le 4e utilisateur doit être refusé
    res4 = am.create_user("user4", "SecretPass4!")
    assert res4["success"] is False
    assert res4["error"] == "max_users_reached"

    # Aucun mot de passe en clair dans users.json + permissions 0o600
    raw = open(users_file, "r", encoding="utf-8").read()
    assert "SecretPass1!" not in raw
    assert "SecretPass2!" not in raw
    if os.name != "nt":
        mode = stat.S_IMODE(os.stat(users_file).st_mode)
        assert mode == 0o600

    # Authentification & changement de mot de passe
    ok, user = am.authenticate("user1", "SecretPass1!")
    assert ok is True
    assert user["username"] == "user1"
    assert user["last_login_at"] != ""

    ok_bad, _ = am.authenticate("user1", "WrongPass")
    assert ok_bad is False

    assert am.change_password("user2", "NewPass999!")["success"] is True
    assert am.authenticate("user2", "NewPass999!")[0] is True

    # Interdiction de supprimer l'utilisateur courant, autorisé pour un autre
    assert am.delete_user("user1", actor_username="user1")["error"] == "cannot_delete_self"
    assert am.delete_user("user3", actor_username="user1")["success"] is True
    assert am.user_count() == 2


def test_audit_logger_write_filter_and_exports(tmp_path):
    audit_file = os.path.join(tmp_path, "audit.jsonl")
    al = AuditLogger(audit_file)

    al.log("auth.login", target="alice", status="success", username="alice", server_id="local", server_name="Local")
    al.log("service.stop", target="melodi", status="cancelled", username="bob", server_id="s1", server_name="Prod")
    al.log("service.delete", target="melodi", status="success", username="alice", server_id="s1", server_name="Prod")

    entries = al.read_entries()
    assert len(entries) == 3
    # Ordre décroissant (le plus récent en premier)
    assert entries[0]["action"] == "service.delete"
    assert entries[2]["action"] == "auth.login"

    # Filtres
    assert len(al.read_entries(username="bob")) == 1
    assert len(al.read_entries(action_prefix="service.")) == 2
    assert len(al.read_entries(status="cancelled")) == 1
    assert len(al.read_entries(search="Prod")) == 2

    # Export JSON & CSV
    json_out = os.path.join(tmp_path, "export.json")
    csv_out = os.path.join(tmp_path, "export.csv")
    assert al.export_json(json_out) is True
    assert al.export_csv(csv_out) is True

    loaded_json = json.load(open(json_out, "r", encoding="utf-8"))
    assert len(loaded_json) == 3

    with open(csv_out, "r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 3
    assert rows[0]["action"] == "service.delete"


def test_login_dialog_setup_and_login_modes(qtbot, sec_ctx):
    # 1. Mode configuration initiale (aucun utilisateur)
    setup_dlg = LoginDialog(sec_ctx)
    qtbot.addWidget(setup_dlg)
    assert setup_dlg.is_setup_mode is True

    setup_dlg.username_edit.setText("admin")
    setup_dlg.password_edit.setText("Admin123!")
    setup_dlg.confirm_edit.setText("Admin123!")
    setup_dlg._on_submit()

    assert setup_dlg.result() == QDialog.DialogCode.Accepted
    assert sec_ctx.current_user == "admin"
    assert sec_ctx.auth_manager.has_users() is True

    # 2. Mode connexion : mauvais mot de passe puis bon mot de passe
    sec_ctx.set_current_user(None)
    login_dlg = LoginDialog(sec_ctx)
    qtbot.addWidget(login_dlg)
    assert login_dlg.is_setup_mode is False

    login_dlg.user_combo.setEditText("admin")
    login_dlg.password_edit.setText("WrongPwd")
    login_dlg._on_submit()
    assert login_dlg.result() != QDialog.DialogCode.Accepted
    assert login_dlg.error_lbl.isHidden() is False

    login_dlg.password_edit.setText("Admin123!")
    login_dlg._on_submit()
    assert login_dlg.result() == QDialog.DialogCode.Accepted
    assert sec_ctx.current_user == "admin"

    # L'échec et le succès doivent être dans l'audit
    actions = [e["action"] for e in sec_ctx.audit_logger.read_entries()]
    assert "auth.login_failed" in actions
    assert "auth.login" in actions
    assert "auth.setup" in actions


def test_critical_action_dialog_password_verification(qtbot, sec_ctx):
    sec_ctx.auth_manager.create_user("admin", "Admin123!")
    sec_ctx.set_current_user("admin")

    # Confirmation avec mot de passe requis
    dlg = CriticalActionDialog(
        ctx=sec_ctx,
        title="Supprimer",
        message="Confirmer suppression ?",
        target="melodi",
        require_password=True,
    )
    qtbot.addWidget(dlg)

    dlg.password_edit.setText("Mauvais")
    dlg._on_confirm()
    assert dlg.result() != QDialog.DialogCode.Accepted
    assert dlg.error_lbl.isHidden() is False

    dlg.password_edit.setText("Admin123!")
    dlg._on_confirm()
    assert dlg.result() == QDialog.DialogCode.Accepted


def test_security_page_users_limit_and_audit_table(qtbot, sec_ctx):
    assert sec_ctx.auth_manager.create_user("usr1", "Pass111!")["success"] is True
    assert sec_ctx.auth_manager.create_user("usr2", "Pass222!")["success"] is True
    sec_ctx.set_current_user("usr1")
    sec_ctx.record_audit("service.restart", target="melodi", status="success")

    page = SecurityPage(sec_ctx)
    qtbot.addWidget(page)

    assert page.users_table.rowCount() == 2
    assert page.add_user_btn.isEnabled() is True
    assert page.audit_table.rowCount() == 1

    # Ajout du 3e utilisateur -> bouton désactivé à 3/3
    assert sec_ctx.auth_manager.create_user("usr3", "Pass333!")["success"] is True
    page.refresh_users()
    assert page.users_table.rowCount() == 3
    assert page.add_user_btn.isEnabled() is False


def test_critical_actions_cancelled_are_audited(qtbot, sec_ctx, monkeypatch):
    sec_ctx.auth_manager.create_user("admin", "Admin123!")
    sec_ctx.set_current_user("admin")

    # Simuler annulation par l'utilisateur sur ServicesPage et ServersPage
    monkeypatch.setattr("app.ui.pages.services.confirm_critical_action", lambda *a, **kw: False)
    monkeypatch.setattr("app.ui.pages.servers.confirm_critical_action", lambda *a, **kw: False)

    sec_ctx.instance_manager.add_or_update_instance(
        server_id="local",
        name="MELODI",
        port=5000,
        install_dir="/opt/melodi",
        service_name="melodi",
        kind="melodi",
    )
    svc_page = ServicesPage(sec_ctx)
    qtbot.addWidget(svc_page)
    svc_page._prompt_delete_service("melodi")

    res = sec_ctx.server_manager.add_server({
        "name": "SSH Prod",
        "host": "10.0.0.10",
        "port": 22,
        "username": "root",
        "auth_method": "key",
    })
    srv_page = ServersPage(sec_ctx)
    qtbot.addWidget(srv_page)
    srv_page._delete_server(res["server"]["id"])
    # Le serveur ne doit pas être supprimé
    assert sec_ctx.server_manager.get_server(res["server"]["id"]) is not None

    cancelled = sec_ctx.audit_logger.read_entries(status="cancelled")
    actions = {e["action"] for e in cancelled}
    assert "service.delete" in actions
    assert "server.delete" in actions


def test_admin_and_operator_roles_permissions(qtbot, sec_ctx):
    # 1er utilisateur créé = admin
    assert sec_ctx.auth_manager.create_user("boss", "BossPass1!", role="admin")["success"] is True
    assert sec_ctx.auth_manager.is_admin("boss") is True

    # L'admin crée un operator et un autre utilisateur
    op_res = sec_ctx.auth_manager.create_user("oper1", "OperPass1!", role="operator", actor_username="boss")
    assert op_res["success"] is True
    assert op_res["user"]["role"] == "operator"
    assert sec_ctx.auth_manager.is_admin("oper1") is False

    # Un operator ne peut ni créer, ni supprimer un autre utilisateur, ni changer le mot de passe d'un autre
    assert sec_ctx.auth_manager.create_user("intruder", "Pass1234!", role="admin", actor_username="oper1")["error"] == "forbidden"
    assert sec_ctx.auth_manager.delete_user("boss", actor_username="oper1")["error"] == "forbidden"
    assert sec_ctx.auth_manager.change_password("boss", "NewBoss99!", actor_username="oper1")["error"] == "forbidden"

    # Un operator peut changer son propre mot de passe
    assert sec_ctx.auth_manager.change_password("oper1", "NewOper99!", actor_username="oper1")["success"] is True

    # Impossible de supprimer le dernier admin (même par lui-même ou un autre)
    assert sec_ctx.auth_manager.create_user("oper2", "OperPass2!", role="operator", actor_username="boss")["success"] is True
    assert sec_ctx.auth_manager.delete_user("boss", actor_username="boss")["error"] in ("cannot_delete_self", "cannot_delete_last_admin")

    # UI SecurityPage : en tant qu'operator, le bouton d'ajout est masqué et le bandeau d'info est visible
    sec_ctx.set_current_user("oper1")
    page = SecurityPage(sec_ctx)
    qtbot.addWidget(page)
    assert sec_ctx.is_admin is False
    assert page.add_user_btn.isHidden() is True
    assert page.operator_notice_lbl.isHidden() is False

    # En tant qu'admin, le bouton d'ajout est visible et le bandeau masqué
    sec_ctx.set_current_user("boss")
    assert sec_ctx.is_admin is True
    assert page.add_user_btn.isHidden() is False
    assert page.operator_notice_lbl.isHidden() is True


def test_only_admin_can_perform_permanent_deletions(qtbot, sec_ctx, monkeypatch):
    sec_ctx.auth_manager.create_user("boss", "BossPass1!", role="admin")
    sec_ctx.auth_manager.create_user("oper1", "OperPass1!", role="operator", actor_username="boss")

    sec_ctx.instance_manager.add_or_update_instance(
        server_id="local",
        name="MELODI",
        port=5000,
        install_dir="/opt/melodi",
        service_name="melodi",
        kind="melodi",
    )
    srv_res = sec_ctx.server_manager.add_server({
        "name": "SSH Prod",
        "host": "10.0.0.20",
        "port": 22,
        "username": "root",
        "auth_method": "key",
    })
    sid = srv_res["server"]["id"]

    # En tant qu'operator : actions de suppression désactivées et bloquées
    sec_ctx.set_current_user("oper1")
    svc_page = ServicesPage(sec_ctx)
    srv_page = ServersPage(sec_ctx)
    qtbot.addWidget(svc_page)
    qtbot.addWidget(srv_page)

    assert svc_page._cards["melodi"]["act_delete"].isEnabled() is False
    svc_page._prompt_delete_service("melodi")
    srv_page._delete_server(sid)
    assert sec_ctx.server_manager.get_server(sid) is not None

    denied = sec_ctx.audit_logger.read_entries(status="failed")
    assert any(e["action"] == "service.delete" and e["details"] == "forbidden" for e in denied)
    assert any(e["action"] == "server.delete" and e["details"] == "forbidden" for e in denied)

    # En tant qu'admin : suppression autorisée (avec confirmation simulée)
    monkeypatch.setattr("app.ui.pages.servers.confirm_critical_action", lambda *a, **kw: True)
    sec_ctx.set_current_user("boss")
    assert svc_page._cards["melodi"]["act_delete"].isEnabled() is True
    srv_page._delete_server(sid)
    assert sec_ctx.server_manager.get_server(sid) is None


