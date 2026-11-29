"""
LoginDialog: Écran d'authentification et de configuration initiale (1er utilisateur).
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QFormLayout, QComboBox,
)
from app.i18n import t
from app.ui.app_context import AppContext


class LoginDialog(QDialog):
    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.is_setup_mode = not ctx.auth_manager.has_users()
        self.authenticated_user: str | None = None

        self.setModal(True)
        self.setMinimumWidth(430)
        self.setWindowTitle(t("auth.setup_title") if self.is_setup_mode else t("auth.login_title"))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(14)

        heading = QLabel(t("auth.setup_heading") if self.is_setup_mode else t("auth.login_heading"))
        heading.setObjectName("SectionTitle")
        layout.addWidget(heading)

        desc = QLabel(t("auth.setup_desc") if self.is_setup_mode else t("auth.login_desc"))
        desc.setObjectName("MutedText")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        form = QFormLayout()
        form.setSpacing(10)

        if self.is_setup_mode:
            self.username_edit = QLineEdit()
            self.username_edit.setPlaceholderText(t("auth.username_placeholder"))
            form.addRow(t("auth.username"), self.username_edit)
            self.user_combo = None
        else:
            self.user_combo = QComboBox()
            self.user_combo.setEditable(True)
            for u in ctx.auth_manager.list_users():
                self.user_combo.addItem(u["username"])
            if self.user_combo.lineEdit():
                self.user_combo.lineEdit().setPlaceholderText(t("auth.username_placeholder"))
            form.addRow(t("auth.username"), self.user_combo)
            self.username_edit = None

        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText(t("auth.password_placeholder"))
        self.password_edit.returnPressed.connect(self._on_submit)
        form.addRow(t("auth.password"), self.password_edit)

        self.confirm_edit = None
        if self.is_setup_mode:
            self.confirm_edit = QLineEdit()
            self.confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.confirm_edit.setPlaceholderText(t("auth.confirm_placeholder"))
            self.confirm_edit.returnPressed.connect(self._on_submit)
            form.addRow(t("auth.confirm_password"), self.confirm_edit)

        layout.addLayout(form)

        self.error_lbl = QLabel("")
        self.error_lbl.setWordWrap(True)
        self.error_lbl.setStyleSheet("color: #ef4444; font-size: 12px;")
        self.error_lbl.setVisible(False)
        layout.addWidget(self.error_lbl)

        btns = QHBoxLayout()
        btns.addStretch()
        self.quit_btn = QPushButton(t("auth.quit_btn"))
        self.quit_btn.setProperty("variant", "secondary")
        self.quit_btn.clicked.connect(self.reject)
        self.submit_btn = QPushButton(t("auth.create_btn") if self.is_setup_mode else t("auth.login_btn"))
        self.submit_btn.setProperty("variant", "primary")
        self.submit_btn.setDefault(True)
        self.submit_btn.clicked.connect(self._on_submit)
        btns.addWidget(self.quit_btn)
        btns.addWidget(self.submit_btn)
        layout.addLayout(btns)

        if self.is_setup_mode and self.username_edit is not None:
            self.username_edit.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        else:
            self.password_edit.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _show_error(self, msg: str) -> None:
        self.error_lbl.setText(msg)
        self.error_lbl.setVisible(True)

    def _current_username(self) -> str:
        if self.username_edit is not None:
            return self.username_edit.text().strip()
        if self.user_combo is not None:
            return self.user_combo.currentText().strip()
        return ""

    def _on_submit(self) -> None:
        username = self._current_username()
        password = self.password_edit.text()

        if self.is_setup_mode:
            confirm = self.confirm_edit.text() if self.confirm_edit is not None else ""
            if password != confirm:
                self._show_error(t("auth.err_password_mismatch"))
                return
            res = self.ctx.auth_manager.create_user(username, password, role="admin")
            if not res.get("success"):
                err = res.get("error")
                key_map = {
                    "invalid_username": "auth.err_invalid_username",
                    "password_too_short": "auth.err_password_short",
                    "username_exists": "auth.err_username_exists",
                    "max_users_reached": "auth.err_max_users",
                }
                self._show_error(t(key_map.get(err, "auth.err_invalid_credentials")))
                return
            created_name = res["user"]["username"]
            self.ctx.set_current_user(created_name)
            self.ctx.record_audit("auth.setup", target=created_name, status="success")
            self.authenticated_user = created_name
            self.accept()
            return

        ok, user = self.ctx.auth_manager.authenticate(username, password)
        if not ok or not user:
            self.ctx.record_audit("auth.login_failed", target=username, status="failed")
            self._show_error(t("auth.err_invalid_credentials"))
            self.password_edit.clear()
            self.password_edit.setFocus()
            return

        self.ctx.set_current_user(user["username"])
        self.ctx.record_audit("auth.login", target=user["username"], status="success")
        self.authenticated_user = user["username"]
        self.accept()
