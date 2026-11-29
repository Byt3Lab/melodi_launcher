"""
AppContext: État partagé de l'application (serveur actif, bus de logs, notifications, thème, langue).
"""

from typing import Optional
from PySide6.QtCore import QObject, Signal, QSettings
from app import i18n
from app.core.audit_logger import AuditLogger
from app.core.auth_manager import AuthManager
from app.core.server_manager import ServerManager
from app.core.instance_manager import InstanceManager
from app.remote.executor import Executor
from app.ui.theme import get_tokens


class AppContext(QObject):
    server_changed = Signal(str)
    servers_updated = Signal()
    instances_updated = Signal()
    log_emitted = Signal(str)
    theme_changed = Signal(str)
    language_changed = Signal(str)
    toast_requested = Signal(str, str)  # message, kind (info|success|warning|error)
    navigate_requested = Signal(str)    # page key
    user_changed = Signal(str)
    audit_logged = Signal(dict)

    def __init__(
        self,
        server_manager: ServerManager | None = None,
        settings: QSettings | None = None,
        instance_manager: InstanceManager | None = None,
        auth_manager: AuthManager | None = None,
        audit_logger: AuditLogger | None = None,
    ):
        super().__init__()
        self.server_manager = server_manager or ServerManager()
        self.instance_manager = instance_manager or InstanceManager()
        self.auth_manager = auth_manager or AuthManager()
        self.audit_logger = audit_logger or AuditLogger()
        self.settings = settings or QSettings("Byt3lab", "MelodiLauncher")
        self._current_server_id = "local"
        self._current_user: Optional[str] = None

        saved_theme = self.settings.value("theme", "dark")
        self._theme_name = saved_theme if saved_theme in ("dark", "light") else "dark"

        saved_lang = self.settings.value("language")
        lang = str(saved_lang) if saved_lang in i18n.SUPPORTED else i18n.detect_system_language()
        i18n.set_language(lang)

    @property
    def current_server_id(self) -> str:
        return self._current_server_id

    def set_current_server(self, server_id: str) -> None:
        if server_id not in [s["id"] for s in self.server_manager.get_all_servers()]:
            server_id = "local"
        if server_id == self._current_server_id:
            return
        self._current_server_id = server_id
        self.server_changed.emit(server_id)

    @property
    def executor(self) -> Executor:
        return self.server_manager.get_executor(self._current_server_id)

    @property
    def current_server(self) -> dict:
        return self.server_manager.get_server(self._current_server_id) or {}

    @property
    def theme_name(self) -> str:
        return self._theme_name

    @property
    def tokens(self) -> dict:
        return get_tokens(self._theme_name)

    def toggle_theme(self) -> None:
        self._theme_name = "light" if self._theme_name == "dark" else "dark"
        self.settings.setValue("theme", self._theme_name)
        self.theme_changed.emit(self._theme_name)

    @property
    def language(self) -> str:
        return i18n.get_language()

    def set_language(self, lang: str) -> None:
        if lang not in i18n.SUPPORTED:
            lang = i18n.FALLBACK
        i18n.set_language(lang)
        self.settings.setValue("language", lang)
        self.language_changed.emit(lang)

    def emit_log(self, text: str) -> None:
        if text:
            self.log_emitted.emit(text)

    def show_toast(self, message: str, kind: str = "info") -> None:
        self.toast_requested.emit(message, kind)

    @property
    def current_user(self) -> Optional[str]:
        return self._current_user

    @property
    def is_admin(self) -> bool:
        return bool(self._current_user and self.auth_manager.is_admin(self._current_user))

    def set_current_user(self, username: Optional[str]) -> None:
        clean = (username or "").strip() or None
        self._current_user = clean
        self.user_changed.emit(clean or "")

    def record_audit(
        self,
        action: str,
        target: str = "",
        status: str = "success",
        details: str = "",
    ) -> dict:
        srv = self.current_server
        entry = self.audit_logger.log(
            action=action,
            target=target,
            status=status,
            details=details,
            username=self._current_user or "system",
            server_id=self._current_server_id,
            server_name=srv.get("name", self._current_server_id),
        )
        self.audit_logged.emit(entry)
        return entry
