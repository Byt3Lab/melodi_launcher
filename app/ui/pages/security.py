"""
SecurityPage: Gestion des utilisateurs (jusqu'à 3 max) et consultation/export du journal d'audit.
"""

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTabWidget,
    QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView,
    QComboBox, QLineEdit, QDialog, QFormLayout, QFileDialog,
)
from app.core.auth_manager import MAX_USERS
from app.i18n import t
from app.ui.app_context import AppContext
from app.ui.widgets.card import Card
from app.ui.widgets.confirm_dialog import confirm_critical_action
from app.ui.widgets.icon import load_svg_icon


class AddUserDialog(QDialog):
    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.created_username: str | None = None
        self.created_role: str = "operator"
        self.setModal(True)
        self.setMinimumWidth(420)
        self.setWindowTitle(t("security.add_user_title"))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)

        self.username_edit = QLineEdit()
        self.username_edit.setPlaceholderText(t("auth.username_placeholder"))
        form.addRow(t("auth.username"), self.username_edit)

        self.role_combo = QComboBox()
        self.role_combo.addItem(t("security.role_operator"), "operator")
        self.role_combo.addItem(t("security.role_admin"), "admin")
        form.addRow(t("security.role_label"), self.role_combo)

        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText(t("auth.password_placeholder"))
        form.addRow(t("auth.password"), self.password_edit)

        self.confirm_edit = QLineEdit()
        self.confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_edit.setPlaceholderText(t("auth.confirm_placeholder"))
        form.addRow(t("auth.confirm_password"), self.confirm_edit)

        layout.addLayout(form)

        self.error_lbl = QLabel("")
        self.error_lbl.setWordWrap(True)
        self.error_lbl.setStyleSheet("color: #ef4444; font-size: 12px;")
        self.error_lbl.setVisible(False)
        layout.addWidget(self.error_lbl)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton(t("common.cancel"))
        cancel_btn.setProperty("variant", "secondary")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton(t("common.save"))
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self._on_save)
        btns.addWidget(cancel_btn)
        btns.addWidget(save_btn)
        layout.addLayout(btns)

    def _on_save(self) -> None:
        username = self.username_edit.text().strip()
        role = self.role_combo.currentData() or "operator"
        pwd = self.password_edit.text()
        confirm = self.confirm_edit.text()
        if pwd != confirm:
            self.error_lbl.setText(t("auth.err_password_mismatch"))
            self.error_lbl.setVisible(True)
            return
        res = self.ctx.auth_manager.create_user(
            username,
            pwd,
            role=role,
            actor_username=self.ctx.current_user,
        )
        if not res.get("success"):
            err = res.get("error")
            key_map = {
                "invalid_username": "auth.err_invalid_username",
                "password_too_short": "auth.err_password_short",
                "username_exists": "auth.err_username_exists",
                "max_users_reached": "auth.err_max_users",
                "forbidden": "auth.err_forbidden",
            }
            self.error_lbl.setText(t(key_map.get(err, "auth.err_invalid_credentials")))
            self.error_lbl.setVisible(True)
            return
        self.created_username = res["user"]["username"]
        self.created_role = res["user"].get("role", role)
        self.accept()


class ChangePasswordDialog(QDialog):
    def __init__(self, ctx: AppContext, username: str, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.username = username
        self.setModal(True)
        self.setMinimumWidth(400)
        self.setWindowTitle(t("security.change_pwd_title", name=username))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)

        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText(t("auth.password_placeholder"))
        form.addRow(t("security.new_pwd_label"), self.password_edit)

        self.confirm_edit = QLineEdit()
        self.confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_edit.setPlaceholderText(t("auth.confirm_placeholder"))
        form.addRow(t("auth.confirm_password"), self.confirm_edit)
        layout.addLayout(form)

        self.error_lbl = QLabel("")
        self.error_lbl.setWordWrap(True)
        self.error_lbl.setStyleSheet("color: #ef4444; font-size: 12px;")
        self.error_lbl.setVisible(False)
        layout.addWidget(self.error_lbl)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton(t("common.cancel"))
        cancel_btn.setProperty("variant", "secondary")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton(t("common.save"))
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self._on_save)
        btns.addWidget(cancel_btn)
        btns.addWidget(save_btn)
        layout.addLayout(btns)

    def _on_save(self) -> None:
        pwd = self.password_edit.text()
        if pwd != self.confirm_edit.text():
            self.error_lbl.setText(t("auth.err_password_mismatch"))
            self.error_lbl.setVisible(True)
            return
        res = self.ctx.auth_manager.change_password(
            self.username,
            pwd,
            actor_username=self.ctx.current_user,
        )
        if not res.get("success"):
            err = res.get("error")
            self.error_lbl.setText(t("auth.err_forbidden" if err == "forbidden" else "auth.err_password_short"))
            self.error_lbl.setVisible(True)
            return
        self.accept()


class SecurityPage(QWidget):
    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(16)

        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        self.title_lbl = QLabel()
        self.title_lbl.setObjectName("PageTitle")
        self.subtitle_lbl = QLabel()
        self.subtitle_lbl.setObjectName("PageSubtitle")
        title_box.addWidget(self.title_lbl)
        title_box.addWidget(self.subtitle_lbl)
        header.addLayout(title_box)
        header.addStretch()
        layout.addLayout(header)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, stretch=1)

        # --- Tab 1: Utilisateurs (max 3) ---
        users_tab = QWidget()
        users_lay = QVBoxLayout(users_tab)
        users_lay.setContentsMargins(12, 16, 12, 12)
        users_lay.setSpacing(12)

        users_bar = QHBoxLayout()
        self.users_heading_lbl = QLabel()
        self.users_heading_lbl.setObjectName("SectionTitle")
        users_bar.addWidget(self.users_heading_lbl)
        users_bar.addStretch()

        self.add_user_btn = QPushButton()
        self.add_user_btn.setProperty("variant", "primary")
        self.add_user_btn.setIcon(load_svg_icon("plus", "#082f49", 15))
        self.add_user_btn.clicked.connect(self._on_add_user)
        users_bar.addWidget(self.add_user_btn)
        users_lay.addLayout(users_bar)

        self.operator_notice_lbl = QLabel()
        self.operator_notice_lbl.setObjectName("MutedText")
        self.operator_notice_lbl.setWordWrap(True)
        self.operator_notice_lbl.setVisible(False)
        users_lay.addWidget(self.operator_notice_lbl)

        self.users_table = QTableWidget(0, 5)
        self.users_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.users_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.users_table.setAlternatingRowColors(True)
        self.users_table.setShowGrid(False)
        self.users_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.users_table.verticalHeader().setVisible(False)
        self.users_table.verticalHeader().setDefaultSectionSize(48)
        uhdr = self.users_table.horizontalHeader()
        for col in range(4):
            uhdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        uhdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.users_table.setColumnWidth(4, 220)
        users_lay.addWidget(self.users_table, stretch=1)

        # --- Tab 2: Journal d'audit ---
        audit_tab = QWidget()
        audit_lay = QVBoxLayout(audit_tab)
        audit_lay.setContentsMargins(12, 16, 12, 12)
        audit_lay.setSpacing(12)

        filter_card = Card(padding=12)
        frow = QHBoxLayout()
        frow.setSpacing(8)

        self.user_filter = QComboBox()
        self.user_filter.currentIndexChanged.connect(self.refresh_audit)
        self.cat_filter = QComboBox()
        self.cat_filter.currentIndexChanged.connect(self.refresh_audit)
        self.status_filter = QComboBox()
        self.status_filter.currentIndexChanged.connect(self.refresh_audit)

        self.search_edit = QLineEdit()
        self.search_edit.textChanged.connect(self.refresh_audit)

        self.refresh_audit_btn = QPushButton()
        self.refresh_audit_btn.setProperty("variant", "secondary")
        self.refresh_audit_btn.setIcon(load_svg_icon("refresh", "#94a3b8", 14))
        self.refresh_audit_btn.clicked.connect(self.refresh_audit)

        self.export_csv_btn = QPushButton()
        self.export_csv_btn.setProperty("variant", "secondary")
        self.export_csv_btn.clicked.connect(self._export_csv)

        self.export_json_btn = QPushButton()
        self.export_json_btn.setProperty("variant", "secondary")
        self.export_json_btn.clicked.connect(self._export_json)

        frow.addWidget(self.user_filter)
        frow.addWidget(self.cat_filter)
        frow.addWidget(self.status_filter)
        frow.addWidget(self.search_edit, stretch=1)
        frow.addWidget(self.refresh_audit_btn)
        frow.addWidget(self.export_csv_btn)
        frow.addWidget(self.export_json_btn)
        filter_card.body_layout.addLayout(frow)
        audit_lay.addWidget(filter_card)

        self.audit_table = QTableWidget(0, 7)
        self.audit_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.audit_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.audit_table.setAlternatingRowColors(True)
        self.audit_table.setShowGrid(False)
        self.audit_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.audit_table.verticalHeader().setVisible(False)
        self.audit_table.verticalHeader().setDefaultSectionSize(38)
        ahdr = self.audit_table.horizontalHeader()
        ahdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        ahdr.setStretchLastSection(True)
        self.audit_table.setColumnWidth(0, 155)
        self.audit_table.setColumnWidth(1, 105)
        self.audit_table.setColumnWidth(2, 130)
        self.audit_table.setColumnWidth(3, 145)
        self.audit_table.setColumnWidth(4, 140)
        self.audit_table.setColumnWidth(5, 90)
        audit_lay.addWidget(self.audit_table, stretch=1)

        self.tabs.addTab(users_tab, "")
        self.tabs.addTab(audit_tab, "")

        self.ctx.language_changed.connect(self.retranslate)
        self.ctx.user_changed.connect(self.refresh_users)
        self.ctx.audit_logged.connect(lambda _: self.refresh_audit())

        self.retranslate()
        self.refresh_users()
        self.refresh_audit()

    def retranslate(self, *_) -> None:
        self.title_lbl.setText(t("security.title"))
        self.subtitle_lbl.setText(t("security.subtitle"))
        self.add_user_btn.setText(t("security.add_user_btn"))
        self.operator_notice_lbl.setText(t("security.operator_readonly_notice"))
        self.refresh_audit_btn.setText(t("common.refresh"))
        self.export_csv_btn.setText(t("audit.export_csv"))
        self.export_json_btn.setText(t("audit.export_json"))
        self.search_edit.setPlaceholderText(t("audit.search_placeholder"))

        self.users_table.setHorizontalHeaderLabels([
            t("security.col_username"),
            t("security.col_role"),
            t("security.col_created"),
            t("security.col_last_login"),
            "",
        ])
        self.audit_table.setHorizontalHeaderLabels([
            t("audit.col_time"),
            t("audit.col_user"),
            t("audit.col_server"),
            t("audit.col_action"),
            t("audit.col_target"),
            t("audit.col_status"),
            t("audit.col_details"),
        ])

        self._rebuild_filter_combos()
        self.refresh_users()
        self.refresh_audit()

    def _rebuild_filter_combos(self) -> None:
        cur_cat = self.cat_filter.currentData()
        self.cat_filter.blockSignals(True)
        self.cat_filter.clear()
        self.cat_filter.addItem(t("audit.filter_category"), "")
        self.cat_filter.addItem(t("audit.cat_auth"), "auth.")
        self.cat_filter.addItem(t("audit.cat_service"), "service.")
        self.cat_filter.addItem(t("audit.cat_install"), "install.")
        self.cat_filter.addItem(t("audit.cat_server"), "server.")
        self.cat_filter.addItem(t("audit.cat_security"), "security.")
        for i in range(self.cat_filter.count()):
            if self.cat_filter.itemData(i) == cur_cat:
                self.cat_filter.setCurrentIndex(i)
                break
        self.cat_filter.blockSignals(False)

        cur_st = self.status_filter.currentData()
        self.status_filter.blockSignals(True)
        self.status_filter.clear()
        self.status_filter.addItem(t("audit.filter_status"), "")
        self.status_filter.addItem(t("audit.status_success"), "success")
        self.status_filter.addItem(t("audit.status_failed"), "failed")
        self.status_filter.addItem(t("audit.status_cancelled"), "cancelled")
        for i in range(self.status_filter.count()):
            if self.status_filter.itemData(i) == cur_st:
                self.status_filter.setCurrentIndex(i)
                break
        self.status_filter.blockSignals(False)

    @staticmethod
    def _format_ts(ts: str) -> str:
        if not ts:
            return ""
        return ts.replace("T", " ").split("+")[0].split(".")[0]

    def refresh_users(self, *_) -> None:
        users = self.ctx.auth_manager.list_users()
        count = len(users)
        is_admin = self.ctx.is_admin
        self.tabs.setTabText(0, t("security.tab_users", count=count))
        self.tabs.setTabText(1, t("security.tab_audit"))
        self.users_heading_lbl.setText(t("security.users_heading", count=count))
        self.operator_notice_lbl.setVisible(bool(self.ctx.current_user and not is_admin))
        self.add_user_btn.setVisible(is_admin)
        self.add_user_btn.setEnabled(is_admin and count < MAX_USERS)
        if not is_admin:
            self.add_user_btn.setToolTip(t("auth.err_forbidden"))
        elif count >= MAX_USERS:
            self.add_user_btn.setToolTip(t("auth.err_max_users"))
        else:
            self.add_user_btn.setToolTip("")

        cur_user = self.user_filter.currentData()
        self.user_filter.blockSignals(True)
        self.user_filter.clear()
        self.user_filter.addItem(t("audit.filter_user"), "")
        for u in users:
            self.user_filter.addItem(u["username"], u["username"])
        for i in range(self.user_filter.count()):
            if self.user_filter.itemData(i) == cur_user:
                self.user_filter.setCurrentIndex(i)
                break
        self.user_filter.blockSignals(False)

        self.users_table.setRowCount(count)
        for row_idx, u in enumerate(users):
            uname = u["username"]
            role_txt = t("security.role_admin") if u.get("role", "admin") == "admin" else t("security.role_operator")
            last_login = self._format_ts(u.get("last_login_at", "")) or t("security.never_logged")

            self.users_table.setItem(row_idx, 0, QTableWidgetItem(uname))
            self.users_table.setItem(row_idx, 1, QTableWidgetItem(role_txt))
            self.users_table.setItem(row_idx, 2, QTableWidgetItem(self._format_ts(u.get("created_at", ""))))
            self.users_table.setItem(row_idx, 3, QTableWidgetItem(last_login))

            actions_w = QWidget()
            actions_w.setStyleSheet("background: transparent;")
            actions_lay = QHBoxLayout(actions_w)
            actions_lay.setContentsMargins(6, 4, 6, 4)
            actions_lay.setSpacing(8)

            pwd_btn = QPushButton(t("security.change_pwd_btn"))
            pwd_btn.setProperty("variant", "secondary")
            pwd_btn.setProperty("compact", "true")
            is_self = bool(self.ctx.current_user and uname.lower() == self.ctx.current_user.lower())
            pwd_btn.setEnabled(is_admin or is_self)
            pwd_btn.clicked.connect(lambda _=False, name=uname: self._on_change_password(name))
            actions_lay.addWidget(pwd_btn)

            del_btn = QPushButton(t("security.delete_user_btn"))
            del_btn.setProperty("variant", "danger")
            del_btn.setProperty("compact", "true")
            admin_count = sum(1 for item in users if item.get("role", "admin") == "admin")
            is_last_admin = u.get("role", "admin") == "admin" and admin_count <= 1
            del_btn.setEnabled(is_admin and not is_self and count > 1 and not is_last_admin)
            del_btn.clicked.connect(lambda _=False, name=uname: self._on_delete_user(name))
            actions_lay.addWidget(del_btn)

            self.users_table.setCellWidget(row_idx, 4, actions_w)

    def _filtered_audit_entries(self) -> list[dict]:
        return self.ctx.audit_logger.read_entries(
            limit=500,
            username=self.user_filter.currentData() or None,
            action_prefix=self.cat_filter.currentData() or None,
            status=self.status_filter.currentData() or None,
            search=self.search_edit.text().strip() or None,
        )

    def refresh_audit(self, *_) -> None:
        entries = self._filtered_audit_entries()
        self.audit_table.setRowCount(len(entries))
        for row_idx, item in enumerate(entries):
            status_val = str(item.get("status", ""))
            vals = [
                self._format_ts(item.get("timestamp", "")),
                item.get("username", ""),
                item.get("server_name", ""),
                item.get("action", ""),
                item.get("target", ""),
                status_val,
                item.get("details", ""),
            ]
            for col_idx, val in enumerate(vals):
                cell = QTableWidgetItem(str(val))
                if col_idx == 5:
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if status_val == "success":
                        cell.setForeground(QColor("#22c55e"))
                    elif status_val == "failed":
                        cell.setForeground(QColor("#ef4444"))
                    elif status_val == "cancelled":
                        cell.setForeground(QColor("#f59e0b"))
                self.audit_table.setItem(row_idx, col_idx, cell)

    def _on_add_user(self) -> None:
        if not self.ctx.is_admin:
            self.ctx.show_toast(t("auth.err_forbidden"), "error")
            return
        dlg = AddUserDialog(self.ctx, self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.created_username:
            self.ctx.record_audit(
                "security.user_create",
                target=dlg.created_username,
                status="success",
                details=f"role={dlg.created_role}",
            )
            self.ctx.show_toast(t("security.user_created", name=dlg.created_username), "success")
            self.refresh_users()

    def _on_change_password(self, username: str) -> None:
        dlg = ChangePasswordDialog(self.ctx, username, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.ctx.record_audit("security.password_change", target=username, status="success")
            self.ctx.show_toast(t("security.pwd_updated", name=username), "success")

    def _on_delete_user(self, username: str) -> None:
        if not self.ctx.is_admin:
            self.ctx.show_toast(t("auth.err_forbidden"), "error")
            return
        confirmed = confirm_critical_action(
            self,
            self.ctx,
            title=t("confirm.delete_user_title"),
            message=t("confirm.delete_user_body", name=username),
            target=username,
            require_password=True,
        )
        if not confirmed:
            self.ctx.record_audit("security.user_delete", target=username, status="cancelled")
            return
        res = self.ctx.auth_manager.delete_user(username, actor_username=self.ctx.current_user)
        if res.get("success"):
            self.ctx.record_audit("security.user_delete", target=username, status="success")
            self.ctx.show_toast(t("security.user_deleted", name=username), "info")
            self.refresh_users()
        else:
            err = res.get("error", "")
            self.ctx.record_audit("security.user_delete", target=username, status="failed", details=err)
            self.ctx.show_toast(err, "error")

    def _export_csv(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, t("audit.export_csv"), "audit.csv", "CSV (*.csv)")
        if not path:
            return
        ok = self.ctx.audit_logger.export_csv(path, self._filtered_audit_entries())
        self.ctx.show_toast(
            t("audit.exported", path=path) if ok else t("audit.export_failed"),
            "success" if ok else "error",
        )

    def _export_json(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, t("audit.export_json"), "audit.json", "JSON (*.json)")
        if not path:
            return
        ok = self.ctx.audit_logger.export_json(path, self._filtered_audit_entries())
        self.ctx.show_toast(
            t("audit.exported", path=path) if ok else t("audit.export_failed"),
            "success" if ok else "error",
        )
