"""
ServicesPage: Gère les services MELODI ERP, PostgreSQL et Redis (natif systemd/Windows ou Docker Compose).
Permet d'enregistrer une source existante et de créer, démarrer, arrêter, redémarrer ou supprimer
chaque service/conteneur de façon isolée.
"""

import os
import re
import webbrowser
from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QMenu, QScrollArea,
    QDialog, QFormLayout, QLineEdit, QSpinBox, QFileDialog, QRadioButton,
    QComboBox,
)
import shiboken6
from qasync import asyncSlot
from app.core.instance_manager import (
    slugify_service_name,
    slugify_pg_service_name,
    slugify_redis_service_name,
)
from app.core.task_manager import TaskProgress
from app.i18n import t
from app.installers.docker_compose import COMPOSE_FILES, compose_project_name_from_dir
from app.installers.melodi import MelodiInstaller
from app.installers.postgresql import PostgreSQLInstaller
from app.installers.redis import RedisInstaller
from app.system.docker_manager import DockerManager
from app.system.systemd_manager import SystemdManager
from app.ui.app_context import AppContext
from app.ui.widgets.card import Card
from app.ui.widgets.confirm_dialog import confirm_critical_action
from app.ui.widgets.status_pill import StatusPill
from app.ui.widgets.icon import load_svg_icon


class RegisterSourceDialog(QDialog):
    """Enregistre une installation ou un service existant (MELODI ERP, PostgreSQL ou Redis) en mode Natif ou Docker."""

    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self._service_name_edited = False
        self._name_edited = False
        self._scanned_containers: list[dict] = []

        self.setWindowTitle(t("services.register_title"))
        self.setMinimumWidth(520)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)

        # Bloc principal : Type de service + Mode (Natif / Docker) + Champs communs
        top_form = QFormLayout()
        top_form.setSpacing(10)

        self.kind_combo = QComboBox()
        self.kind_combo.addItem(t("services.register_kind_melodi"), "melodi")
        self.kind_combo.addItem(t("services.register_kind_pg"), "postgresql")
        self.kind_combo.addItem(t("services.register_kind_redis"), "redis")
        self.kind_combo.currentIndexChanged.connect(self._on_kind_changed)
        top_form.addRow(t("services.register_kind_label"), self.kind_combo)

        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(16)
        self.rb_native = QRadioButton(t("services.register_mode_native"))
        self.rb_docker = QRadioButton(t("services.register_mode_docker"))
        self.rb_native.setChecked(True)
        self.rb_native.toggled.connect(self._on_mode_changed)
        mode_row.addWidget(self.rb_native)
        mode_row.addWidget(self.rb_docker)
        mode_row.addStretch()
        mode_w = QWidget()
        mode_w.setLayout(mode_row)
        top_form.addRow(t("services.register_mode_label"), mode_w)

        self.name_edit = QLineEdit()
        self.name_edit.textEdited.connect(self._on_name_edited)
        top_form.addRow(t("wizard.source.instance_name_label"), self.name_edit)

        self.port_spin = QSpinBox()
        self.port_spin.setRange(1024, 65535)
        self.port_spin.valueChanged.connect(self._on_port_changed)
        top_form.addRow(t("wizard.source.port_label"), self.port_spin)

        dir_row = QHBoxLayout()
        dir_row.setContentsMargins(0, 0, 0, 0)
        self.dir_edit = QLineEdit()
        self.browse_btn = QPushButton(t("common.browse"))
        self.browse_btn.setProperty("variant", "secondary")
        self.browse_btn.setEnabled(ctx.current_server_id == "local")
        self.browse_btn.clicked.connect(self._browse_dir)
        dir_row.addWidget(self.dir_edit, stretch=1)
        dir_row.addWidget(self.browse_btn)
        dir_w = QWidget()
        dir_w.setLayout(dir_row)
        top_form.addRow(t("services.register_dir"), dir_w)

        layout.addLayout(top_form)

        # Bloc spécifique Natif (nom de service système librement éditable)
        self.native_widget = QWidget()
        native_form = QFormLayout(self.native_widget)
        native_form.setContentsMargins(0, 0, 0, 0)
        native_form.setSpacing(10)
        self.service_name_edit = QLineEdit()
        self.service_name_edit.setPlaceholderText(t("services.service_name_placeholder"))
        self.service_name_edit.textEdited.connect(self._on_service_name_edited)
        self.service_name_edit.textChanged.connect(self._reset_verify_status)
        native_form.addRow(t("services.service_name_label"), self.service_name_edit)
        layout.addWidget(self.native_widget)

        # Bloc spécifique Docker (conteneur + scan + compose file + project)
        self.docker_widget = QWidget()
        docker_form = QFormLayout(self.docker_widget)
        docker_form.setContentsMargins(0, 0, 0, 0)
        docker_form.setSpacing(10)

        container_row = QHBoxLayout()
        container_row.setContentsMargins(0, 0, 0, 0)
        container_row.setSpacing(6)
        self.container_combo = QComboBox()
        self.container_combo.setEditable(True)
        if self.container_combo.lineEdit():
            self.container_combo.lineEdit().setPlaceholderText(t("services.register_container_placeholder"))
        self.container_combo.currentIndexChanged.connect(self._on_scanned_container_selected)
        self.container_combo.editTextChanged.connect(self._reset_verify_status)
        self.scan_btn = QPushButton(t("services.register_scan_containers"))
        self.scan_btn.setProperty("variant", "secondary")
        self.scan_btn.clicked.connect(self._on_scan_containers)
        container_row.addWidget(self.container_combo, stretch=1)
        container_row.addWidget(self.scan_btn)
        container_w = QWidget()
        container_w.setLayout(container_row)
        docker_form.addRow(t("services.register_container_label"), container_w)

        self.compose_file_edit = QLineEdit()
        self.compose_file_edit.setPlaceholderText(t("services.register_compose_file_placeholder"))
        docker_form.addRow(t("services.register_compose_file_label"), self.compose_file_edit)

        self.project_name_edit = QLineEdit()
        self.project_name_edit.setPlaceholderText(t("services.register_project_placeholder"))
        docker_form.addRow(t("services.register_project_label"), self.project_name_edit)

        self.docker_widget.setVisible(False)
        layout.addWidget(self.docker_widget)

        # Ports liés PG / Redis (uniquement pour kind == "melodi")
        self.linked_widget = QWidget()
        linked_form = QFormLayout(self.linked_widget)
        linked_form.setContentsMargins(0, 0, 0, 0)
        linked_form.setSpacing(10)
        self.pg_port_spin = QSpinBox()
        self.pg_port_spin.setRange(1024, 65535)
        self.pg_port_spin.setValue(5432)
        linked_form.addRow(t("wizard.comp.pg_port_label"), self.pg_port_spin)

        self.redis_port_spin = QSpinBox()
        self.redis_port_spin.setRange(1024, 65535)
        self.redis_port_spin.setValue(6379)
        linked_form.addRow(t("wizard.comp.redis_port_label"), self.redis_port_spin)
        layout.addWidget(self.linked_widget)

        # Barre de vérification en direct sur le serveur
        verify_row = QHBoxLayout()
        verify_row.setContentsMargins(0, 4, 0, 0)
        self.verify_btn = QPushButton(t("services.register_verify_btn"))
        self.verify_btn.setProperty("variant", "secondary")
        self.verify_btn.clicked.connect(self._on_verify_clicked)
        self.status_pill = StatusPill(t("status.not_tested"), "muted")
        verify_row.addWidget(self.verify_btn)
        verify_row.addWidget(self.status_pill)
        verify_row.addStretch()
        layout.addLayout(verify_row)

        self.hint_lbl = QLabel("")
        self.hint_lbl.setWordWrap(True)
        self.hint_lbl.setStyleSheet("color: #94a3b8; font-size: 12px;")
        layout.addWidget(self.hint_lbl)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton(t("common.cancel"))
        cancel_btn.setProperty("variant", "secondary")
        cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton(t("common.save"))
        self.save_btn.setProperty("variant", "primary")
        self.save_btn.clicked.connect(self._on_save)
        btns.addWidget(cancel_btn)
        btns.addWidget(self.save_btn)
        layout.addLayout(btns)

        self._apply_defaults_for_kind()
        self._on_mode_changed()

    def _current_kind(self) -> str:
        return self.kind_combo.currentData() or "melodi"

    def _default_dir_for_kind(self, kind: str) -> str:
        is_local_win = self.ctx.current_server_id == "local" and os.name == "nt"
        if kind == "postgresql":
            return "C:\\postgresql\\data" if is_local_win else "/var/lib/postgresql"
        if kind == "redis":
            return "C:\\redis" if is_local_win else "/var/lib/redis"
        return "C:\\melodi" if is_local_win else "/opt/melodi"

    def _compute_default_service_name(self) -> str:
        kind = self._current_kind()
        name = self.name_edit.text().strip()
        port = self.port_spin.value()
        if kind == "postgresql":
            return slugify_pg_service_name(port, name)
        if kind == "redis":
            return slugify_redis_service_name(port, name)
        return slugify_service_name(name)

    def _apply_defaults_for_kind(self) -> None:
        kind = self._current_kind()
        base_ports = {"melodi": 5000, "postgresql": 5432, "redis": 6379}
        base_port = base_ports.get(kind, 5000)
        next_port = self.ctx.instance_manager.suggest_next_port(self.ctx.current_server_id, base_port, kind=kind)

        self.port_spin.blockSignals(True)
        self.port_spin.setValue(next_port)
        self.port_spin.blockSignals(False)

        if not self._name_edited:
            if kind == "postgresql":
                default_name = "PostgreSQL" if next_port == 5432 else f"PostgreSQL {next_port}"
            elif kind == "redis":
                default_name = "Redis" if next_port == 6379 else f"Redis {next_port}"
            else:
                default_name = "MELODI ERP" if next_port == 5000 else f"MELODI {next_port}"
            self.name_edit.setText(default_name)

        self.dir_edit.setText(self._default_dir_for_kind(kind) if self.rb_native.isChecked() else "")
        self.compose_file_edit.setText(COMPOSE_FILES.get(kind, ""))
        if not self._service_name_edited:
            self.service_name_edit.setText(self._compute_default_service_name())
        self.linked_widget.setVisible(kind == "melodi")
        self._reset_verify_status()

    def _on_kind_changed(self, *_):
        self._name_edited = False
        self._service_name_edited = False
        self._apply_defaults_for_kind()

    def _on_mode_changed(self, *_):
        is_docker = self.rb_docker.isChecked()
        self.native_widget.setVisible(not is_docker)
        self.docker_widget.setVisible(is_docker)
        if is_docker:
            self.dir_edit.setPlaceholderText(t("services.register_dir_docker_placeholder"))
            if self.dir_edit.text().strip() == self._default_dir_for_kind(self._current_kind()):
                self.dir_edit.clear()
        else:
            self.dir_edit.setPlaceholderText("")
            if not self.dir_edit.text().strip():
                self.dir_edit.setText(self._default_dir_for_kind(self._current_kind()))
        self._reset_verify_status()

    def _on_name_edited(self, *_):
        self._name_edited = True
        if not self._service_name_edited:
            self.service_name_edit.setText(self._compute_default_service_name())

    def _on_port_changed(self, *_):
        if not self._service_name_edited and self._current_kind() in ("postgresql", "redis"):
            self.service_name_edit.setText(self._compute_default_service_name())
        self._reset_verify_status()

    def _on_service_name_edited(self, *_):
        self._service_name_edited = True

    def _reset_verify_status(self, *_):
        self.status_pill.set_status(t("status.not_tested"), "muted")
        self.hint_lbl.setText("")
        self.hint_lbl.setStyleSheet("color: #94a3b8; font-size: 12px;")

    def _set_hint(self, text: str, error: bool = False) -> None:
        self.hint_lbl.setText(text)
        color = "#ef4444" if error else "#94a3b8"
        self.hint_lbl.setStyleSheet(f"color: {color}; font-size: 12px;")

    def _browse_dir(self):
        path = QFileDialog.getExistingDirectory(self, t("services.register_title"))
        if path:
            self.dir_edit.setText(path)

    def _populate_scanned_containers(self, containers: list[dict]) -> None:
        self._scanned_containers = containers
        current_text = self.container_combo.currentText().strip()
        self.container_combo.blockSignals(True)
        self.container_combo.clear()
        for item in containers:
            self.container_combo.addItem(item["name"], item)
        if current_text:
            idx = self.container_combo.findText(current_text)
            if idx >= 0:
                self.container_combo.setCurrentIndex(idx)
            else:
                self.container_combo.setEditText(current_text)
        elif containers:
            self.container_combo.setCurrentIndex(0)
        self.container_combo.blockSignals(False)

        if containers:
            self._set_hint(t("services.register_containers_found", count=len(containers)), error=False)
            if self.container_combo.currentIndex() >= 0 and not current_text:
                self._on_scanned_container_selected(self.container_combo.currentIndex())
        else:
            self._set_hint(t("services.register_no_containers"), error=False)

    def _on_scanned_container_selected(self, idx: int):
        if idx < 0:
            return
        info = self.container_combo.itemData(idx)
        if not isinstance(info, dict):
            return
        port = info.get("port")
        if isinstance(port, int) and 1024 <= port <= 65535:
            self.port_spin.setValue(port)
        if info.get("working_dir"):
            self.dir_edit.setText(info["working_dir"])
        if info.get("compose_file"):
            self.compose_file_edit.setText(info["compose_file"])
        else:
            self.compose_file_edit.clear()
        if info.get("project_name"):
            self.project_name_edit.setText(info["project_name"])
        else:
            self.project_name_edit.clear()

        status = info.get("status")
        if status == "active":
            self.status_pill.set_status(t("status.active"), "success")
        elif status == "stopped":
            self.status_pill.set_status(t("status.stopped"), "danger")

    @asyncSlot()
    async def _on_scan_containers(self):
        self.scan_btn.setEnabled(False)
        self.scan_btn.setText(t("services.register_scanning"))
        try:
            containers = await DockerManager.list_containers(self.ctx.executor)
            if shiboken6.isValid(self):
                self._populate_scanned_containers(containers)
        except Exception as exc:
            if shiboken6.isValid(self):
                self._set_hint(str(exc), error=True)
        finally:
            if shiboken6.isValid(self):
                self.scan_btn.setEnabled(True)
                self.scan_btn.setText(t("services.register_scan_containers"))

    @asyncSlot()
    async def _on_verify_clicked(self):
        is_docker = self.rb_docker.isChecked()
        target = self.container_combo.currentText().strip() if is_docker else self.service_name_edit.text().strip()
        if not target:
            self._set_hint(
                t("services.register_err_container_name") if is_docker else t("services.register_err_service_name"),
                error=True,
            )
            return

        self.verify_btn.setEnabled(False)
        self.status_pill.set_status(t("status.checking"), "warning")
        self._set_hint("", error=False)
        try:
            if is_docker:
                state = await DockerManager.get_container_status(self.ctx.executor, target)
            else:
                state = await SystemdManager.get_status(self.ctx.executor, target)

            if not shiboken6.isValid(self):
                return
            if state == "active":
                self.status_pill.set_status(t("status.active"), "success")
            elif state == "stopped":
                self.status_pill.set_status(t("status.stopped"), "danger")
            elif state == "unreachable":
                self.status_pill.set_status(t("status.unreachable"), "warning")
            else:
                lbl = t("services.register_container_not_found") if is_docker else t("status.service_not_created")
                self.status_pill.set_status(lbl, "muted")
        except Exception as exc:
            if shiboken6.isValid(self):
                self.status_pill.set_status(t("status.error"), "danger")
                self._set_hint(str(exc), error=True)
        finally:
            if shiboken6.isValid(self):
                self.verify_btn.setEnabled(True)

    def _on_save(self):
        kind = self._current_kind()
        is_docker = self.rb_docker.isChecked()
        default_names = {"melodi": "MELODI ERP", "postgresql": "PostgreSQL", "redis": "Redis"}
        name = self.name_edit.text().strip() or default_names.get(kind, "MELODI ERP")
        install_dir = self.dir_edit.text().strip()
        port = self.port_spin.value()

        if is_docker:
            container_name = self.container_combo.currentText().strip()
            if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$", container_name):
                self._set_hint(t("services.register_err_container_name"), error=True)
                self.container_combo.setFocus()
                return
            service_name = container_name
            compose_file = self.compose_file_edit.text().strip() or None
            project_name = self.project_name_edit.text().strip() or (
                compose_project_name_from_dir(install_dir) if (install_dir and compose_file) else None
            )
        else:
            if not install_dir:
                self._set_hint(t("services.register_err_dir_required"), error=True)
                self.dir_edit.setFocus()
                return
            service_name = self.service_name_edit.text().strip() or self._compute_default_service_name()
            if not re.match(r"^[a-zA-Z0-9@._:-]+$", service_name):
                self._set_hint(t("services.register_err_service_name"), error=True)
                self.service_name_edit.setFocus()
                return
            container_name = None
            compose_file = None
            project_name = None

        pg_port = self.pg_port_spin.value() if kind == "melodi" else None
        redis_port = self.redis_port_spin.value() if kind == "melodi" else None

        res = self.ctx.instance_manager.add_or_update_instance(
            server_id=self.ctx.current_server_id,
            name=name,
            port=port,
            install_dir=install_dir,
            service_name=service_name,
            kind=kind,
            pg_port=pg_port,
            pg_service_name=slugify_pg_service_name(pg_port) if pg_port is not None else None,
            redis_port=redis_port,
            redis_service_name=slugify_redis_service_name(redis_port) if redis_port is not None else None,
            deployment_mode="docker" if is_docker else "native",
            container_name=container_name,
            docker_compose_file=compose_file,
            docker_project_name=project_name,
        )
        if not res.get("success"):
            msg = t("wizard.source.hint_port_used", port=port)
            self._set_hint(msg, error=True)
            self.ctx.show_toast(msg, "error")
            return
        self.ctx.record_audit(
            "service.register",
            target=service_name,
            status="success",
            details=f"kind={kind}, mode={'docker' if is_docker else 'native'}, port={port}",
        )
        self.ctx.instances_updated.emit()
        self.accept()


class CreateServiceDialog(QDialog):
    """Affiche et valide le nom du service et le port générés avant de créer le service système."""

    def __init__(self, ctx: AppContext, meta: dict, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.meta = meta
        self.chosen_service_name = meta["id"]
        self.chosen_port = int(meta["port"])

        self.setWindowTitle(t("services.create_dialog_title"))
        self.setMinimumWidth(470)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)

        desc = QLabel(t("services.create_dialog_desc"))
        desc.setObjectName("MutedText")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        form = QFormLayout()
        form.setSpacing(10)

        self.svc_edit = QLineEdit(self.chosen_service_name)
        self.svc_edit.setPlaceholderText(t("services.service_name_placeholder"))
        self.svc_edit.textChanged.connect(self._reset_status)
        form.addRow(t("services.service_name_label"), self.svc_edit)

        self.port_spin = QSpinBox()
        self.port_spin.setRange(1024, 65535)
        self.port_spin.setValue(self.chosen_port)
        self.port_spin.valueChanged.connect(self._reset_status)
        form.addRow(t("wizard.source.port_label"), self.port_spin)

        dir_lbl = QLabel(meta.get("install_dir", ""))
        dir_lbl.setObjectName("MutedText")
        form.addRow(t("services.register_dir"), dir_lbl)

        layout.addLayout(form)

        status_row = QHBoxLayout()
        self.check_btn = QPushButton(t("services.check_availability"))
        self.check_btn.setProperty("variant", "secondary")
        self.check_btn.clicked.connect(self._on_check_clicked)
        self.status_pill = StatusPill(t("status.not_tested"), "muted")
        status_row.addWidget(self.check_btn)
        status_row.addWidget(self.status_pill)
        status_row.addStretch()
        layout.addLayout(status_row)

        self.hint_lbl = QLabel("")
        self.hint_lbl.setWordWrap(True)
        self.hint_lbl.setStyleSheet("color: #ef4444; font-size: 12px;")
        layout.addWidget(self.hint_lbl)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton(t("common.cancel"))
        cancel_btn.setProperty("variant", "secondary")
        cancel_btn.clicked.connect(self.reject)
        self.create_btn = QPushButton(t("services.create_btn"))
        self.create_btn.setProperty("variant", "primary")
        self.create_btn.clicked.connect(self._on_confirm_clicked)
        btns.addWidget(cancel_btn)
        btns.addWidget(self.create_btn)
        layout.addLayout(btns)

    def _reset_status(self):
        self.status_pill.set_status(t("status.not_tested"), "muted")
        self.hint_lbl.setText("")

    async def _run_availability_check(self) -> bool:
        svc = self.svc_edit.text().strip()
        port = self.port_spin.value()

        if not re.match(r"^[a-z0-9][a-z0-9_-]*$", svc):
            self.status_pill.set_status(t("status.error"), "danger")
            self.hint_lbl.setText(t("services.err_invalid_name"))
            return False

        self.check_btn.setEnabled(False)
        self.create_btn.setEnabled(False)
        self.status_pill.set_status(t("services.checking_availability"), "warning")
        self.hint_lbl.setText("")

        try:
            kind = self.meta.get("kind", "melodi" if self.meta.get("is_melodi") else "postgresql")
            if self.ctx.instance_manager.is_port_used(
                self.ctx.current_server_id, port, exclude_service_name=self.meta["id"], kind=kind
            ):
                self.status_pill.set_status(t("status.failed"), "danger")
                self.hint_lbl.setText(t("wizard.source.hint_port_used", port=port))
                return False

            avail = await SystemdManager.check_availability(self.ctx.executor, svc, port)
            if not avail["service_available"]:
                self.status_pill.set_status(t("status.failed"), "danger")
                self.hint_lbl.setText(t("services.err_service_exists", name=svc))
                return False
            if not avail["port_available"]:
                self.status_pill.set_status(t("status.failed"), "danger")
                self.hint_lbl.setText(t("services.err_port_busy", port=port))
                return False

            self.status_pill.set_status(t("services.available_ok"), "success")
            self.chosen_service_name = svc
            self.chosen_port = port
            return True
        finally:
            self.check_btn.setEnabled(True)
            self.create_btn.setEnabled(True)

    @asyncSlot()
    async def _on_check_clicked(self):
        await self._run_availability_check()

    @asyncSlot()
    async def _on_confirm_clicked(self):
        if await self._run_availability_check():
            self.accept()


class UpdateMelodiDialog(QDialog):
    """Dialogue de mise à jour MELODI ERP adapté au mode d'installation (Docker ou Natif)."""

    def __init__(self, meta: dict, parent=None):
        super().__init__(parent)
        self.meta = meta
        self.is_docker = meta.get("deployment_mode") == "docker"
        self.setWindowTitle(t("services.update_dialog_title"))
        self.setMinimumWidth(500)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)

        info_lbl = QLabel(f"<b>{meta['name']}</b>  ({meta.get('install_dir', '')})")
        layout.addWidget(info_lbl)

        self.rb_primary = QRadioButton(
            t("services.update_docker_pull") if self.is_docker else t("services.update_native_pip_only")
        )
        self.rb_source = QRadioButton(
            t("services.update_docker_build") if self.is_docker else t("services.update_native_with_source")
        )
        self.rb_primary.setChecked(True)
        self.rb_source.toggled.connect(self._on_mode_toggled)
        layout.addWidget(self.rb_primary)
        layout.addWidget(self.rb_source)

        src_row = QHBoxLayout()
        src_row.setContentsMargins(22, 2, 0, 2)
        src_row.setSpacing(6)
        self.source_edit = QLineEdit()
        self.source_edit.setPlaceholderText(t("services.update_source_placeholder"))
        self.source_edit.textChanged.connect(self._validate)

        folder_btn = QPushButton(t("wizard.source.browse_folder"))
        folder_btn.setProperty("variant", "secondary")
        folder_btn.clicked.connect(self._browse_folder)

        zip_btn = QPushButton(t("wizard.source.browse_zip"))
        zip_btn.setProperty("variant", "secondary")
        zip_btn.clicked.connect(self._browse_zip)

        src_row.addWidget(self.source_edit, stretch=1)
        src_row.addWidget(folder_btn)
        src_row.addWidget(zip_btn)
        self.src_widget = QWidget()
        self.src_widget.setLayout(src_row)
        self.src_widget.setVisible(False)
        layout.addWidget(self.src_widget)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton(t("common.cancel"))
        cancel_btn.setProperty("variant", "secondary")
        cancel_btn.clicked.connect(self.reject)
        self.update_btn = QPushButton(t("services.update_btn"))
        self.update_btn.setProperty("variant", "primary")
        self.update_btn.clicked.connect(self.accept)
        btns.addWidget(cancel_btn)
        btns.addWidget(self.update_btn)
        layout.addLayout(btns)

    def _on_mode_toggled(self, checked: bool):
        self.src_widget.setVisible(checked)
        self._validate()

    def _browse_folder(self):
        path = QFileDialog.getExistingDirectory(self, t("wizard.source.select_folder"))
        if path:
            self.source_edit.setText(path)

    def _browse_zip(self):
        path, _ = QFileDialog.getOpenFileName(
            self, t("wizard.source.select_zip"), "", t("wizard.source.zip_filter")
        )
        if path:
            self.source_edit.setText(path)

    def _validate(self):
        if not self.rb_source.isChecked():
            self.update_btn.setEnabled(True)
            return
        sp = self.source_edit.text().strip()
        is_url = sp.startswith("http://") or sp.startswith("https://")
        self.update_btn.setEnabled(bool(sp) and (is_url or os.path.exists(sp)))

    def get_update_options(self) -> dict:
        use_source = self.rb_source.isChecked()
        sp = self.source_edit.text().strip() if use_source else ""
        return {
            "use_source": use_source,
            "source_path": sp,
            "build_docker": self.is_docker and use_source,
        }


class ServicesPage(QWidget):
    view_service_logs = Signal(str)

    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self._cards: dict[str, dict] = {}

        self._refreshing = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        content.setObjectName("ScrollContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(18)

        # Header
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

        self.register_btn = QPushButton()
        self.register_btn.setProperty("variant", "secondary")
        self.register_btn.setIcon(load_svg_icon("plus", "#94a3b8", 15))
        self.register_btn.clicked.connect(self._register_existing_source)
        header.addWidget(self.register_btn)

        self.refresh_btn = QPushButton()
        self.refresh_btn.setProperty("variant", "secondary")
        self.refresh_btn.setIcon(load_svg_icon("refresh", "#94a3b8", 15))
        self.refresh_btn.clicked.connect(self.refresh)
        header.addWidget(self.refresh_btn)

        self.open_btn = QPushButton()
        self.open_btn.setProperty("variant", "primary")
        self.open_btn.setIcon(load_svg_icon("external-link", "#082f49", 15))
        self.open_btn.clicked.connect(self._open_first_instance)
        header.addWidget(self.open_btn)
        layout.addLayout(header)

        self.cards_container = QVBoxLayout()
        self.cards_container.setSpacing(14)
        layout.addLayout(self.cards_container)

        layout.addStretch()
        scroll.setWidget(content)
        outer.addWidget(scroll)

        self.ctx.server_changed.connect(self._on_list_changed)
        self.ctx.instances_updated.connect(self._on_list_changed)
        self.ctx.user_changed.connect(self._on_list_changed)
        self.ctx.language_changed.connect(self.retranslate)

        self._rebuild_cards()
        self.retranslate()

    def _melodi_entries(self) -> list[dict]:
        entries = []
        for inst in self.ctx.instance_manager.get_instances(self.ctx.current_server_id, kind="melodi"):
            is_docker = inst.get("deployment_mode") == "docker"
            cname = inst.get("container_name", inst["service_name"])
            desc = inst.get("install_dir") or (
                t("services.container_desc", name=cname) if is_docker else t("services.melodi_desc")
            )
            if inst.get("pg_port"):
                desc = f"{desc}  •  {t('services.linked_pg', port=inst['pg_port'])}"
            if inst.get("redis_port"):
                desc = f"{desc}  •  {t('services.linked_redis', port=inst['redis_port'])}"
            entries.append({
                "id": inst["service_name"],
                "instance_id": inst["id"],
                "name": inst["name"],
                "kind": "melodi",
                "port": int(inst.get("port", 5000)),
                "install_dir": inst.get("install_dir", "" if is_docker else "/opt/melodi"),
                "pg_service_name": inst.get("pg_service_name", "postgresql"),
                "pg_port": int(inst.get("pg_port", 5432)),
                "redis_service_name": inst.get("redis_service_name", "redis-server"),
                "redis_port": int(inst.get("redis_port", 6379)),
                "deployment_mode": inst.get("deployment_mode", "native"),
                "container_name": cname,
                "docker_compose_file": inst.get("docker_compose_file"),
                "docker_project_name": inst.get("docker_project_name"),
                "desc": desc,
                "is_melodi": True,
                "is_default": False,
            })
        return entries

    def _pg_entries(self) -> list[dict]:
        pg_list = self.ctx.instance_manager.get_pg_instances(self.ctx.current_server_id)
        entries = []
        has_default = any(inst.get("service_name") == "postgresql" for inst in pg_list)
        if not has_default:
            entries.append({
                "id": "postgresql",
                "instance_id": None,
                "name": "PostgreSQL",
                "kind": "postgresql",
                "port": 5432,
                "install_dir": "/var/lib/postgresql",
                "deployment_mode": "native",
                "desc_key": "services.pg_desc",
                "is_melodi": False,
                "is_default": True,
            })
        for inst in pg_list:
            is_docker = inst.get("deployment_mode") == "docker"
            cname = inst.get("container_name", inst["service_name"])
            entries.append({
                "id": inst["service_name"],
                "instance_id": inst["id"],
                "name": inst["name"],
                "kind": "postgresql",
                "port": int(inst.get("port", 5432)),
                "install_dir": inst.get("install_dir", "" if is_docker else "/var/lib/postgresql"),
                "deployment_mode": inst.get("deployment_mode", "native"),
                "container_name": cname,
                "docker_compose_file": inst.get("docker_compose_file"),
                "docker_project_name": inst.get("docker_project_name"),
                "desc": inst.get("install_dir") or (
                    t("services.container_desc", name=cname) if is_docker else t("services.pg_desc")
                ),
                "is_melodi": False,
                "is_default": False,
            })
        return entries

    def _redis_entries(self) -> list[dict]:
        redis_list = self.ctx.instance_manager.get_redis_instances(self.ctx.current_server_id)
        entries = []
        has_default = any(inst.get("service_name") == "redis-server" for inst in redis_list)
        if not has_default:
            entries.append({
                "id": "redis-server",
                "instance_id": None,
                "name": "Redis",
                "kind": "redis",
                "port": 6379,
                "install_dir": "/var/lib/redis",
                "deployment_mode": "native",
                "desc_key": "services.redis_desc",
                "is_melodi": False,
                "is_default": True,
            })
        for inst in redis_list:
            is_docker = inst.get("deployment_mode") == "docker"
            cname = inst.get("container_name", inst["service_name"])
            entries.append({
                "id": inst["service_name"],
                "instance_id": inst["id"],
                "name": inst["name"],
                "kind": "redis",
                "port": int(inst.get("port", 6379)),
                "install_dir": inst.get("install_dir", "" if is_docker else "/var/lib/redis"),
                "deployment_mode": inst.get("deployment_mode", "native"),
                "container_name": cname,
                "docker_compose_file": inst.get("docker_compose_file"),
                "docker_project_name": inst.get("docker_project_name"),
                "desc": inst.get("install_dir") or (
                    t("services.container_desc", name=cname) if is_docker else t("services.redis_desc")
                ),
                "is_melodi": False,
                "is_default": False,
            })
        return entries

    def _add_section_label(self, text: str) -> None:
        lbl = QLabel(text)
        lbl.setObjectName("SectionTitle")
        self.cards_container.addWidget(lbl)

    def _add_service_card(self, meta: dict) -> None:
        svc_id = meta["id"]
        port = meta["port"]
        is_docker = meta.get("deployment_mode") == "docker"
        card = Card(padding=18)
        row = QHBoxLayout()
        row.setSpacing(14)

        info = QVBoxLayout()
        info.setSpacing(4)
        top_line = QHBoxLayout()
        top_line.setSpacing(8)
        name_lbl = QLabel(meta["name"])
        name_lbl.setObjectName("SectionTitle")
        port_lbl = QLabel(t("services.port", port=port))
        port_lbl.setStyleSheet(
            "background-color: rgba(148,163,184,0.12); color: #94a3b8; "
            "border-radius: 6px; padding: 2px 8px; font-size: 11px; font-weight: 600;"
        )
        top_line.addWidget(name_lbl)
        top_line.addWidget(port_lbl)
        if is_docker:
            docker_badge = QLabel(t("services.badge_docker"))
            docker_badge.setStyleSheet(
                "background-color: rgba(56,189,248,0.16); color: #38bdf8; "
                "border-radius: 6px; padding: 2px 8px; font-size: 11px; font-weight: 600;"
            )
            top_line.addWidget(docker_badge)
        top_line.addStretch()

        desc_lbl = QLabel(t(meta["desc_key"]) if "desc_key" in meta else meta["desc"])
        desc_lbl.setObjectName("MutedText")

        info.addLayout(top_line)
        info.addWidget(desc_lbl)
        row.addLayout(info, stretch=1)

        pill = StatusPill(t("status.unknown"), "muted")
        pill.setFixedWidth(134)
        row.addWidget(pill)

        primary_btn = QPushButton()
        primary_btn.setProperty("variant", "primary")
        primary_btn.setFixedWidth(124)
        primary_btn.clicked.connect(lambda _=False, sid=svc_id: self._on_primary_action(sid))
        row.addWidget(primary_btn)

        more_btn = QPushButton()
        more_btn.setProperty("variant", "secondary")
        more_btn.setIcon(load_svg_icon("more", "#94a3b8", 16))
        more_btn.setFixedWidth(38)
        menu = QMenu(more_btn)
        act_open = None
        if meta["is_melodi"]:
            act_open = menu.addAction(t("services.open_in_browser"))
            act_open.triggered.connect(lambda _=False, p=port: self._open_port(p))
        act_restart = menu.addAction(t("common.restart"))
        act_restart.triggered.connect(lambda _=False, sid=svc_id: self._confirm_and_run_action(sid, "restart"))
        act_update = menu.addAction(t("services.update_action"))
        act_update.triggered.connect(lambda _=False, sid=svc_id: self._prompt_update_service(sid))
        if is_docker and not meta.get("docker_compose_file"):
            act_update.setEnabled(False)
            act_update.setToolTip(t("services.update_requires_compose"))
        act_create = menu.addAction(t("services.recreate_container") if is_docker else t("services.create_service"))
        act_create.triggered.connect(lambda _=False, sid=svc_id: self._prompt_create_service(sid))
        act_logs = menu.addAction(t("services.view_logs"))
        act_logs.triggered.connect(lambda _=False, sid=svc_id: self._open_logs(sid))
        menu.addSeparator()
        act_delete = menu.addAction(t("services.delete_container") if is_docker else t("services.delete_service"))
        act_delete.triggered.connect(lambda _=False, sid=svc_id: self._prompt_delete_service(sid))
        if self.ctx.current_user and not self.ctx.is_admin:
            act_delete.setEnabled(False)
            act_delete.setToolTip(t("auth.err_forbidden"))
        act_remove = None
        if not meta["is_default"]:
            act_remove = menu.addAction(t("services.remove_instance"))
            act_remove.triggered.connect(lambda _=False, iid=meta["instance_id"]: self._remove_instance(iid))
        more_btn.setMenu(menu)
        row.addWidget(more_btn)

        card.body_layout.addLayout(row)
        self.cards_container.addWidget(card)

        self._cards[svc_id] = {
            "meta": meta,
            "port_lbl": port_lbl,
            "desc_lbl": desc_lbl,
            "pill": pill,
            "btn": primary_btn,
            "more": more_btn,
            "act_open": act_open,
            "act_restart": act_restart,
            "act_update": act_update,
            "act_create": act_create,
            "act_logs": act_logs,
            "act_delete": act_delete,
            "act_remove": act_remove,
            "state": "unknown",
        }

    def _rebuild_cards(self) -> None:
        while self.cards_container.count():
            item = self.cards_container.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._cards.clear()

        # Section 1 : Applications MELODI ERP installées
        self._add_section_label(t("services.melodi_apps_section"))
        melodi_list = self._melodi_entries()
        self.open_btn.setEnabled(bool(melodi_list))
        if not melodi_list:
            empty_card = Card(padding=18)
            erow = QHBoxLayout()
            elbl = QLabel(t("services.empty_melodi"))
            elbl.setObjectName("MutedText")
            ebtn = QPushButton(t("dashboard.launch_wizard"))
            ebtn.setProperty("variant", "primary")
            ebtn.clicked.connect(lambda: self.ctx.navigate_requested.emit("install"))
            erow.addWidget(elbl)
            erow.addStretch()
            erow.addWidget(ebtn)
            empty_card.body_layout.addLayout(erow)
            self.cards_container.addWidget(empty_card)
        else:
            for meta in melodi_list:
                self._add_service_card(meta)

        # Section 2 : Instances PostgreSQL
        self._add_section_label(t("services.pg_section"))
        for meta in self._pg_entries():
            self._add_service_card(meta)

        # Section 3 : Instances Redis
        self._add_section_label(t("services.redis_section"))
        for meta in self._redis_entries():
            self._add_service_card(meta)

        self._render_states()

    def _on_list_changed(self, *_) -> None:
        self._rebuild_cards()
        if self.isVisible():
            self.refresh()

    def retranslate(self, *_) -> None:
        self.title_lbl.setText(t("services.title"))
        self.subtitle_lbl.setText(t("services.subtitle"))
        self.register_btn.setText(t("services.register_existing"))
        self.refresh_btn.setText(t("common.refresh"))
        self.open_btn.setText(t("common.open_erp"))
        self._rebuild_cards()

    def _render_states(self) -> None:
        for refs in self._cards.values():
            state = refs["state"]
            btn = refs["btn"]
            if state == "active":
                refs["pill"].set_status(t("status.active"), "success")
                btn.setText(t("common.stop"))
                btn.setProperty("variant", "danger")
            elif state == "stopped":
                refs["pill"].set_status(t("status.stopped"), "danger")
                btn.setText(t("common.start"))
                btn.setProperty("variant", "primary")
            elif state == "not_installed":
                refs["pill"].set_status(t("status.service_not_created"), "muted")
                btn.setText(t("services.create_btn"))
                btn.setProperty("variant", "secondary")
            elif state == "running":
                refs["pill"].set_status(t("status.running"), "warning")
            elif state == "unreachable":
                refs["pill"].set_status(t("status.unreachable"), "warning")
                btn.setText(t("common.start"))
            else:
                refs["pill"].set_status(t("status.unknown"), "muted")
                btn.setText(t("common.start"))
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def _register_existing_source(self):
        dlg = RegisterSourceDialog(self.ctx, self)
        dlg.exec()

    def _open_port(self, port: int):
        srv = self.ctx.current_server
        host = srv.get("host", "localhost") if srv.get("type") == "ssh" else "localhost"
        webbrowser.open(f"http://{host}:{port}")

    def _open_first_instance(self):
        insts = self.ctx.instance_manager.get_instances(self.ctx.current_server_id, kind="melodi")
        port = int(insts[0].get("port", 5000)) if insts else 5000
        self._open_port(port)

    def _open_logs(self, svc_id: str):
        self.view_service_logs.emit(svc_id)
        self.ctx.navigate_requested.emit("logs")

    def _remove_instance(self, instance_id: str):
        target_name = instance_id
        for refs in self._cards.values():
            if refs["meta"].get("instance_id") == instance_id:
                target_name = refs["meta"].get("name", instance_id)
                break
        if not confirm_critical_action(
            self,
            self.ctx,
            title=t("confirm.remove_instance_title"),
            message=t("confirm.remove_instance_body", name=target_name),
            target=target_name,
            require_password=False,
        ):
            self.ctx.record_audit("service.remove_instance", target=target_name, status="cancelled")
            return
        res = self.ctx.instance_manager.delete_instance(instance_id)
        if res.get("success"):
            self.ctx.record_audit("service.remove_instance", target=target_name, status="success")
            self.ctx.instances_updated.emit()
            self.ctx.show_toast(t("services.instance_removed"), "info")

    def _prompt_create_service(self, svc_id: str):
        """Ouvre le dialogue synchrone hors tâche asyncio pour éviter le blocage qasync."""
        if svc_id not in self._cards:
            return
        meta = self._cards[svc_id]["meta"]
        if meta.get("deployment_mode") == "docker":
            self._execute_recreate_docker(svc_id)
            return
        dlg = CreateServiceDialog(self.ctx, meta, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._execute_create_service(svc_id, dlg.chosen_service_name, dlg.chosen_port)

    @asyncSlot()
    async def _execute_recreate_docker(self, svc_id: str):
        if svc_id not in self._cards:
            return
        refs = self._cards[svc_id]
        meta = refs["meta"]
        refs["btn"].setEnabled(False)
        refs["more"].setEnabled(False)
        refs["state"] = "running"
        self._render_states()
        try:
            compose_file = meta.get("docker_compose_file")
            if compose_file:
                res = await DockerManager.compose_up(
                    self.ctx.executor,
                    meta["install_dir"],
                    [compose_file],
                    project_name=meta.get("docker_project_name"),
                    on_output=self.ctx.emit_log,
                )
            else:
                res = await DockerManager.start_container(
                    self.ctx.executor,
                    meta.get("container_name", svc_id),
                    project_name=meta.get("docker_project_name"),
                    on_output=self.ctx.emit_log,
                )
            self.ctx.record_audit(
                "service.create",
                target=meta.get("container_name", svc_id),
                status="success" if res["success"] else "failed",
                details=res.get("message", ""),
            )
            self.ctx.show_toast(res["message"], "success" if res["success"] else "error")
        except Exception as exc:
            self.ctx.record_audit("service.create", target=svc_id, status="failed", details=str(exc))
            self.ctx.show_toast(str(exc), "error")
        finally:
            if shiboken6.isValid(self) and svc_id in self._cards:
                self._cards[svc_id]["btn"].setEnabled(True)
                self._cards[svc_id]["more"].setEnabled(True)
        if shiboken6.isValid(self):
            await self.refresh()

    @asyncSlot()
    async def _execute_create_service(self, svc_id: str, target_svc: str, target_port: int):
        if svc_id not in self._cards:
            return
        meta = self._cards[svc_id]["meta"]
        kind = meta.get("kind", "melodi" if meta.get("is_melodi") else "postgresql")

        if not meta["is_default"] and (target_svc != svc_id or target_port != meta["port"]):
            if meta.get("instance_id"):
                self.ctx.instance_manager.delete_instance(meta["instance_id"])
            self.ctx.instance_manager.add_or_update_instance(
                server_id=self.ctx.current_server_id,
                name=meta["name"],
                port=target_port,
                install_dir=meta["install_dir"],
                service_name=target_svc,
                kind=kind,
                pg_port=meta.get("pg_port") if kind == "melodi" else None,
                pg_service_name=meta.get("pg_service_name") if kind == "melodi" else None,
                redis_port=meta.get("redis_port") if kind == "melodi" else None,
                redis_service_name=meta.get("redis_service_name") if kind == "melodi" else None,
            )
            self.ctx.instances_updated.emit()
            svc_id = target_svc
            meta = self._cards[svc_id]["meta"]

        refs = self._cards[svc_id]
        refs["btn"].setEnabled(False)
        refs["more"].setEnabled(False)
        refs["state"] = "running"
        self._render_states()

        try:
            if kind == "melodi":
                ok, err = await MelodiInstaller.create_service(
                    self.ctx.executor,
                    service_name=target_svc,
                    app_dir=meta["install_dir"],
                    port=target_port,
                    pg_service_name=meta.get("pg_service_name", "postgresql"),
                    pg_port=meta.get("pg_port", 5432),
                    redis_port=meta.get("redis_port", 6379),
                    on_output=self.ctx.emit_log,
                )
                self.ctx.record_audit(
                    "service.create",
                    target=target_svc,
                    status="success" if ok else "failed",
                    details=err or "",
                )
                self.ctx.show_toast(
                    t("services.service_created", name=target_svc) if ok else t("systemd.start_failed", name=target_svc, error=err),
                    "success" if ok else "error",
                )
            elif kind == "redis":
                task = TaskProgress("redis_svc", "Redis Service", self.ctx.executor.name)
                await RedisInstaller().install(
                    self.ctx.executor,
                    task,
                    port=target_port,
                    service_name=target_svc,
                    data_dir=meta["install_dir"],
                )
                self.ctx.record_audit(
                    "service.create",
                    target=target_svc,
                    status="success" if not task.is_failed() else "failed",
                    details=task.error or "",
                )
                self.ctx.show_toast(
                    t("services.service_created", name=target_svc) if not task.is_failed() else (task.error or "Error"),
                    "success" if not task.is_failed() else "error",
                )
            else:
                task = TaskProgress("pg_svc", "PostgreSQL Service", self.ctx.executor.name)
                await PostgreSQLInstaller().install(
                    self.ctx.executor,
                    task,
                    port=target_port,
                    service_name=target_svc,
                    data_dir=meta["install_dir"],
                )
                self.ctx.record_audit(
                    "service.create",
                    target=target_svc,
                    status="success" if not task.is_failed() else "failed",
                    details=task.error or "",
                )
                self.ctx.show_toast(
                    t("services.service_created", name=target_svc) if not task.is_failed() else (task.error or "Error"),
                    "success" if not task.is_failed() else "error",
                )
        except Exception as exc:
            self.ctx.record_audit("service.create", target=target_svc, status="failed", details=str(exc))
            self.ctx.show_toast(str(exc), "error")
        finally:
            if shiboken6.isValid(self) and svc_id in self._cards:
                self._cards[svc_id]["btn"].setEnabled(True)
                self._cards[svc_id]["more"].setEnabled(True)
        if shiboken6.isValid(self):
            await self.refresh()

    def _prompt_update_service(self, svc_id: str):
        if svc_id not in self._cards:
            return
        meta = self._cards[svc_id]["meta"]
        is_docker = meta.get("deployment_mode") == "docker"
        if meta.get("kind") == "melodi" or meta.get("is_melodi"):
            dlg = UpdateMelodiDialog(meta, self)
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._execute_update_service(svc_id, dlg.get_update_options())
            return

        body_key = "services.update_confirm_docker" if is_docker else "services.update_confirm_native"
        if confirm_critical_action(
            self,
            self.ctx,
            title=t("services.update_confirm_title"),
            message=t(body_key, name=meta["name"]),
            target=svc_id,
            require_password=False,
        ):
            self._execute_update_service(svc_id, {"use_source": False, "source_path": "", "build_docker": False})
        else:
            self.ctx.record_audit("service.update", target=svc_id, status="cancelled")

    @asyncSlot()
    async def _execute_update_service(self, svc_id: str, options: dict):
        if svc_id not in self._cards:
            return
        refs = self._cards[svc_id]
        meta = refs["meta"]
        kind = meta.get("kind", "melodi" if meta.get("is_melodi") else "postgresql")
        is_docker = meta.get("deployment_mode") == "docker"
        refs["btn"].setEnabled(False)
        refs["more"].setEnabled(False)
        refs["state"] = "running"
        self._render_states()

        executor = self.ctx.executor
        task = TaskProgress(f"update_{svc_id}", f"Update {meta['name']}", executor.name)
        task.append_log = self.ctx.emit_log

        try:
            source_path = (options.get("source_path") or "").strip()
            source_dir = None
            zip_path = None
            url = None
            if options.get("use_source") and source_path:
                if source_path.startswith("http://") or source_path.startswith("https://"):
                    url = source_path
                elif os.path.isdir(source_path):
                    source_dir = source_path
                elif os.path.isfile(source_path):
                    if executor.name != "Localhost":
                        is_win = await executor.is_windows()
                        remote_zip = (
                            f"C:\\Windows\\Temp\\{os.path.basename(source_path)}"
                            if is_win
                            else f"/tmp/{os.path.basename(source_path)}"
                        )
                        ok_up, err_up = await executor.upload_file(source_path, remote_zip)
                        if not ok_up:
                            raise RuntimeError(t("wizard.err.upload", error=err_up))
                        zip_path = remote_zip
                    else:
                        zip_path = source_path

            if is_docker:
                app_dir = meta["install_dir"]
                if kind == "melodi" and (source_dir or zip_path or url):
                    mi = MelodiInstaller()
                    if source_dir:
                        deployed = await mi.deploy_source_folder(executor, task, source_dir, app_dir)
                    else:
                        deployed = await mi.deploy_archive(
                            executor, task, zip_path=zip_path, url=url,
                            source_type="url" if url else None, destination_dir=app_dir,
                            delete_zip=bool(url or executor.name != "Localhost"),
                        )
                    if not deployed or task.is_failed():
                        raise RuntimeError(task.error or t("wizard.err.melodi_failed"))
                    app_dir = deployed

                compose_file = meta.get("docker_compose_file")
                if not compose_file:
                    raise RuntimeError(t("docker.compose_missing"))
                res = await DockerManager.compose_pull_and_up(
                    executor,
                    app_dir,
                    [compose_file],
                    build=bool(options.get("build_docker", False)),
                    project_name=meta.get("docker_project_name"),
                    on_output=self.ctx.emit_log,
                )
                self.ctx.record_audit(
                    "service.update",
                    target=svc_id,
                    status="success" if res["success"] else "failed",
                    details=res.get("message", ""),
                )
                self.ctx.show_toast(
                    t("services.updated_ok", name=meta["name"]) if res["success"] else res["message"],
                    "success" if res["success"] else "error",
                )
            else:
                if kind == "melodi":
                    await MelodiInstaller().update_native(
                        executor,
                        task,
                        app_dir=meta["install_dir"],
                        service_name=svc_id,
                        source_dir=source_dir,
                        zip_path=zip_path,
                        url=url,
                    )
                elif kind == "redis":
                    await RedisInstaller().update_native(executor, task, service_name=svc_id)
                else:
                    await PostgreSQLInstaller().update_native(executor, task, service_name=svc_id)

                self.ctx.record_audit(
                    "service.update",
                    target=svc_id,
                    status="success" if not task.is_failed() else "failed",
                    details=task.error or "",
                )
                self.ctx.show_toast(
                    t("services.updated_ok", name=meta["name"]) if not task.is_failed() else (task.error or "Error"),
                    "success" if not task.is_failed() else "error",
                )
        except Exception as exc:
            self.ctx.record_audit("service.update", target=svc_id, status="failed", details=str(exc))
            self.ctx.show_toast(str(exc), "error")
        finally:
            if shiboken6.isValid(self) and svc_id in self._cards:
                self._cards[svc_id]["btn"].setEnabled(True)
                self._cards[svc_id]["more"].setEnabled(True)
        if shiboken6.isValid(self):
            await self.refresh()

    def _prompt_delete_service(self, svc_id: str):
        if svc_id not in self._cards:
            return
        if self.ctx.current_user and not self.ctx.is_admin:
            self.ctx.record_audit("service.delete", target=svc_id, status="failed", details="forbidden")
            self.ctx.show_toast(t("auth.err_forbidden"), "error")
            return
        meta = self._cards[svc_id]["meta"]
        is_docker = meta.get("deployment_mode") == "docker"
        body_key = "services.delete_container_confirm_body" if is_docker else "services.delete_confirm_body"
        if confirm_critical_action(
            self,
            self.ctx,
            title=t("services.delete_confirm_title"),
            message=t(body_key, name=svc_id),
            target=svc_id,
            require_password=True,
        ):
            self._execute_delete_service(svc_id)
        else:
            self.ctx.record_audit("service.delete", target=svc_id, status="cancelled")

    @asyncSlot()
    async def _execute_delete_service(self, svc_id: str):
        """Supprime uniquement le service systemctl ou le conteneur Docker, en conservant la source."""
        if svc_id not in self._cards:
            return
        refs = self._cards[svc_id]
        meta = refs["meta"]
        is_docker = meta.get("deployment_mode") == "docker"
        refs["btn"].setEnabled(False)
        refs["more"].setEnabled(False)
        refs["state"] = "running"
        self._render_states()

        try:
            if is_docker:
                res = await DockerManager.remove_container(
                    self.ctx.executor,
                    meta.get("container_name", svc_id),
                    compose_dir=meta.get("install_dir"),
                    compose_file=meta.get("docker_compose_file"),
                    project_name=meta.get("docker_project_name"),
                    on_output=self.ctx.emit_log,
                )
                msg = t("services.container_deleted_keep_source", name=svc_id) if res["success"] else res["message"]
            else:
                res = await SystemdManager.delete(self.ctx.executor, svc_id, on_output=self.ctx.emit_log)
                msg = t("services.service_deleted_keep_source", name=svc_id) if res["success"] else res["message"]
            self.ctx.record_audit(
                "service.delete",
                target=svc_id,
                status="success" if res["success"] else "failed",
                details=msg,
            )
            self.ctx.show_toast(msg, "success" if res["success"] else "error")
        except Exception as exc:
            self.ctx.record_audit("service.delete", target=svc_id, status="failed", details=str(exc))
            self.ctx.show_toast(str(exc), "error")
        finally:
            if shiboken6.isValid(self) and svc_id in self._cards:
                self._cards[svc_id]["btn"].setEnabled(True)
                self._cards[svc_id]["more"].setEnabled(True)
        if shiboken6.isValid(self):
            await self.refresh()

    @asyncSlot()
    async def refresh(self):
        if self._refreshing or not shiboken6.isValid(self):
            return
        self._refreshing = True
        self.refresh_btn.setEnabled(False)
        executor = self.ctx.executor
        try:
            for svc_id in list(self._cards.keys()):
                if not shiboken6.isValid(self):
                    return
                meta = self._cards[svc_id]["meta"]
                try:
                    if meta.get("deployment_mode") == "docker":
                        state = await DockerManager.get_container_status(executor, meta.get("container_name", svc_id))
                    else:
                        state = await SystemdManager.get_status(executor, svc_id)
                except Exception:
                    state = "unreachable"
                if shiboken6.isValid(self) and svc_id in self._cards:
                    self._cards[svc_id]["state"] = state
                    self._render_states()
        finally:
            self._refreshing = False
            if shiboken6.isValid(self):
                self.refresh_btn.setEnabled(True)

    def _on_primary_action(self, svc_id: str):
        if svc_id not in self._cards:
            return
        state = self._cards[svc_id]["state"]
        if state == "not_installed":
            self._prompt_create_service(svc_id)
            return
        action = "stop" if state == "active" else "start"
        self._confirm_and_run_action(svc_id, action)

    def _confirm_and_run_action(self, svc_id: str, action: str):
        if svc_id not in self._cards:
            return
        meta = self._cards[svc_id]["meta"]
        if action in ("stop", "restart"):
            title_key = "confirm.stop_service_title" if action == "stop" else "confirm.restart_service_title"
            body_key = "confirm.stop_service_body" if action == "stop" else "confirm.restart_service_body"
            if not confirm_critical_action(
                self,
                self.ctx,
                title=t(title_key),
                message=t(body_key, name=meta["name"]),
                target=svc_id,
                require_password=False,
            ):
                self.ctx.record_audit(f"service.{action}", target=svc_id, status="cancelled")
                return
        self._run_action(svc_id, action)

    @asyncSlot()
    async def _run_action(self, svc_id: str, action: str):
        await self._run_action_coro(svc_id, action)

    async def _run_action_coro(self, svc_id: str, action: str):
        if svc_id not in self._cards:
            return
        refs = self._cards[svc_id]
        meta = refs["meta"]
        is_docker = meta.get("deployment_mode") == "docker"
        refs["btn"].setEnabled(False)
        refs["more"].setEnabled(False)
        refs["state"] = "running"
        self._render_states()
        executor = self.ctx.executor

        try:
            if is_docker:
                cname = meta.get("container_name", svc_id)
                if action == "start":
                    res = await DockerManager.start_container(
                        executor,
                        cname,
                        compose_dir=meta.get("install_dir"),
                        compose_file=meta.get("docker_compose_file"),
                        project_name=meta.get("docker_project_name"),
                        on_output=self.ctx.emit_log,
                    )
                elif action == "stop":
                    res = await DockerManager.stop_container(executor, cname, on_output=self.ctx.emit_log)
                else:
                    res = await DockerManager.restart_container(executor, cname, on_output=self.ctx.emit_log)
            else:
                if action == "start":
                    res = await SystemdManager.start(executor, svc_id, on_output=self.ctx.emit_log)
                elif action == "stop":
                    res = await SystemdManager.stop(executor, svc_id, on_output=self.ctx.emit_log)
                else:
                    res = await SystemdManager.restart(executor, svc_id, on_output=self.ctx.emit_log)
            self.ctx.record_audit(
                f"service.{action}",
                target=svc_id,
                status="success" if res["success"] else "failed",
                details=res.get("message", ""),
            )
            self.ctx.show_toast(res["message"], "success" if res["success"] else "error")
        except Exception as exc:
            self.ctx.record_audit(f"service.{action}", target=svc_id, status="failed", details=str(exc))
            self.ctx.show_toast(str(exc), "error")
        finally:
            if shiboken6.isValid(self) and svc_id in self._cards:
                refs["btn"].setEnabled(True)
                refs["more"].setEnabled(True)
            if shiboken6.isValid(self):
                await self.refresh()
