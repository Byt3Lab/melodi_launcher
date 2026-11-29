"""
CriticalActionDialog: Boîte de dialogue de confirmation explicite pour les actions critiques
(avec re-saisie du mot de passe pour les actions destructrices).
"""

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
)
from app.i18n import t
from app.ui.app_context import AppContext
from app.ui.widgets.icon import load_svg_icon


class CriticalActionDialog(QDialog):
    def __init__(
        self,
        ctx: AppContext,
        title: str,
        message: str,
        target: str = "",
        require_password: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.ctx = ctx
        self._require_password = bool(require_password and ctx.current_user and ctx.auth_manager.has_users())

        self.setModal(True)
        self.setMinimumWidth(440)
        self.setWindowTitle(title or t("confirm.title"))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(10)
        icon_lbl = QLabel()
        icon_lbl.setPixmap(load_svg_icon("alert", "#f59e0b", 22).pixmap(22, 22))
        title_lbl = QLabel(title or t("confirm.title"))
        title_lbl.setObjectName("SectionTitle")
        header.addWidget(icon_lbl)
        header.addWidget(title_lbl, stretch=1)
        layout.addLayout(header)

        msg_lbl = QLabel(message)
        msg_lbl.setWordWrap(True)
        layout.addWidget(msg_lbl)

        if target:
            tgt_lbl = QLabel(t("confirm.target_label", target=target))
            tgt_lbl.setObjectName("MutedText")
            layout.addWidget(tgt_lbl)

        self.password_edit = None
        if self._require_password:
            pwd_lbl = QLabel(t("confirm.password_label", user=ctx.current_user))
            layout.addWidget(pwd_lbl)
            self.password_edit = QLineEdit()
            self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.password_edit.setPlaceholderText(t("confirm.password_placeholder"))
            self.password_edit.returnPressed.connect(self._on_confirm)
            layout.addWidget(self.password_edit)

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

        confirm_btn = QPushButton(t("confirm.confirm_btn"))
        confirm_btn.setProperty("variant", "danger" if self._require_password else "primary")
        confirm_btn.clicked.connect(self._on_confirm)
        btns.addWidget(cancel_btn)
        btns.addWidget(confirm_btn)
        layout.addLayout(btns)

    def _on_confirm(self) -> None:
        if self._require_password and self.password_edit is not None:
            pwd = self.password_edit.text()
            if not self.ctx.auth_manager.verify_password(self.ctx.current_user or "", pwd):
                self.error_lbl.setText(t("confirm.err_wrong_password"))
                self.error_lbl.setVisible(True)
                self.password_edit.clear()
                self.password_edit.setFocus()
                return
        self.accept()


def confirm_critical_action(
    parent,
    ctx: AppContext,
    title: str,
    message: str,
    target: str = "",
    require_password: bool = False,
) -> bool:
    """Affiche CriticalActionDialog et retourne True si l'utilisateur confirme."""
    dlg = CriticalActionDialog(
        ctx=ctx,
        title=title,
        message=message,
        target=target,
        require_password=require_password,
        parent=parent,
    )
    return dlg.exec() == QDialog.DialogCode.Accepted
