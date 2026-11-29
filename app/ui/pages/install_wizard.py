"""
InstallWizardPage: Assistant de déploiement MELODI ERP, PostgreSQL et Redis
(supporte l'installation native Systemd/venv et le déploiement Docker Compose avec génération .env).
"""

import asyncio
from datetime import datetime, timezone
import json
import os
import re
import secrets
import string
import sys
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QStackedWidget,
    QComboBox, QRadioButton, QLineEdit, QCheckBox, QProgressBar, QFileDialog,
    QFormLayout, QSpinBox, QScrollArea, QButtonGroup, QGroupBox
)
from qasync import asyncSlot
from app.i18n import t
from app.core.instance_manager import (
    slugify_service_name,
    slugify_pg_service_name,
    slugify_redis_service_name,
)
from app.core.task_manager import TaskProgress
from app.installers.docker_compose import (
    COMPOSE_FILES,
    DockerComposeInstaller,
    compose_project_name_from_dir,
)
from app.installers.melodi import MelodiInstaller
from app.installers.postgresql import PostgreSQLInstaller
from app.installers.redis import RedisInstaller
from app.system.docker_manager import DockerManager
from app.system.systemd_manager import SystemdManager
from app.ui.app_context import AppContext
from app.ui.pages.servers import ServerDialog
from app.ui.widgets.card import Card
from app.ui.widgets.confirm_dialog import confirm_critical_action
from app.ui.widgets.stepper import StepperHeader, TaskChecklist
from app.ui.widgets.status_pill import StatusPill
from app.ui.widgets.log_view import LogView
from app.ui.widgets.icon import load_svg_icon


WIZARD_STEP_KEYS = [
    "wizard.step.target",
    "wizard.step.source",
    "wizard.step.components",
    "wizard.step.summary",
    "wizard.step.install",
]

# Ports bloqués par les navigateurs (WHATWG Fetch Standard, ex. 6000 = X11)
BROWSER_RESTRICTED_PORTS = {
    1719, 1720, 1723, 2049, 3659, 4045, 4190,
    5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080,
}

_SECURE_PWD_SYMBOLS = "@#_-!.+~"


def generate_secure_password(length: int = 24) -> str:
    """Génère un mot de passe cryptographiquement sûr compatible .env / SQL / Redis."""
    length = max(16, int(length))
    alphabet = string.ascii_letters + string.digits + _SECURE_PWD_SYMBOLS
    chars = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice(_SECURE_PWD_SYMBOLS),
    ]
    chars.extend(secrets.choice(alphabet) for _ in range(length - len(chars)))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


class InstallWizardPage(QWidget):
    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self._step = 0
        self._is_running = False
        self._install_completed = False
        self._current_task: TaskProgress | None = None
        self._target_state = "not_tested"
        self._docker_checked = False
        self._docker_available = False
        self._docker_version = ""
        self._last_install_dir = None
        self._pwd_controls: list[tuple[QLineEdit, QLineEdit, QLabel, QPushButton, QPushButton]] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 24, 28, 20)
        outer.setSpacing(16)

        self.title_lbl = QLabel()
        self.title_lbl.setObjectName("PageTitle")
        self.subtitle_lbl = QLabel()
        self.subtitle_lbl.setObjectName("PageSubtitle")
        outer.addWidget(self.title_lbl)
        outer.addWidget(self.subtitle_lbl)

        self.stepper = StepperHeader(WIZARD_STEP_KEYS)
        outer.addWidget(self.stepper)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_step_target())
        self.stack.addWidget(self._build_step_source())
        self.stack.addWidget(self._build_step_options())
        self.stack.addWidget(self._build_step_summary())
        self.stack.addWidget(self._build_step_progress())
        outer.addWidget(self.stack, stretch=1)

        footer = QHBoxLayout()
        self.back_btn = QPushButton()
        self.back_btn.setProperty("variant", "secondary")
        self.back_btn.clicked.connect(self._go_prev)

        self.next_btn = QPushButton()
        self.next_btn.setProperty("variant", "primary")
        self.next_btn.clicked.connect(self._go_next)

        footer.addWidget(self.back_btn)
        footer.addStretch()
        footer.addWidget(self.next_btn)
        outer.addLayout(footer)

        self.ctx.servers_updated.connect(self._refresh_target_combo)
        self.ctx.server_changed.connect(self._sync_target_combo)
        self.ctx.instances_updated.connect(self._suggest_instance_defaults)
        self.ctx.theme_changed.connect(lambda _: self.stepper.set_step(self._step, self.ctx.tokens))
        self.ctx.language_changed.connect(self.retranslate)

        self._refresh_target_combo()
        self._suggest_instance_defaults()
        self.retranslate()
        self._update_options_visibility()
        self._update_step_ui()

    def _build_step_target(self) -> QWidget:
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(0, 6, 0, 0)

        card = Card(padding=22)
        self.target_heading = QLabel()
        self.target_heading.setObjectName("SectionTitle")
        self.target_desc = QLabel()
        self.target_desc.setObjectName("MutedText")
        card.body_layout.addWidget(self.target_heading)
        card.body_layout.addWidget(self.target_desc)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.target_combo = QComboBox()
        self.target_combo.currentIndexChanged.connect(self._on_target_combo_changed)
        row.addWidget(self.target_combo, stretch=1)

        self.add_srv_btn = QPushButton()
        self.add_srv_btn.setProperty("variant", "secondary")
        self.add_srv_btn.setIcon(load_svg_icon("plus", "#94a3b8", 15))
        self.add_srv_btn.clicked.connect(self._open_add_server)
        row.addWidget(self.add_srv_btn)
        card.body_layout.addLayout(row)

        test_row = QHBoxLayout()
        self.test_conn_btn = QPushButton()
        self.test_conn_btn.setProperty("variant", "secondary")
        self.test_conn_btn.clicked.connect(self._test_target)
        self.target_pill = StatusPill(t("status.not_tested"), "muted")
        test_row.addWidget(self.test_conn_btn)
        test_row.addWidget(self.target_pill)
        test_row.addStretch()
        card.body_layout.addLayout(test_row)

        vbox.addWidget(card)
        vbox.addStretch()
        return page

    def _build_step_source(self) -> QWidget:
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(0, 6, 0, 0)

        card = Card(padding=22)
        self.source_heading = QLabel()
        self.source_heading.setObjectName("SectionTitle")
        card.body_layout.addWidget(self.source_heading)

        mode_row = QHBoxLayout()
        self.rb_folder = QRadioButton()
        self.rb_zip = self.rb_folder  # alias
        self.rb_url = QRadioButton()
        self.rb_folder.setChecked(True)
        self.rb_folder.toggled.connect(self._on_source_changed)
        mode_row.addWidget(self.rb_folder)
        mode_row.addWidget(self.rb_url)
        mode_row.addStretch()
        card.body_layout.addLayout(mode_row)

        local_row = QHBoxLayout()
        local_row.setSpacing(8)
        self.source_edit = QLineEdit()
        self.zip_edit = self.source_edit  # alias
        self.source_edit.textChanged.connect(self._validate_current_step)

        self.folder_browse = QPushButton()
        self.folder_browse.setProperty("variant", "secondary")
        self.folder_browse.setIcon(load_svg_icon("folder", "#94a3b8", 15))
        self.folder_browse.clicked.connect(self._browse_folder)

        self.zip_browse = QPushButton()
        self.zip_browse.setProperty("variant", "secondary")
        self.zip_browse.setIcon(load_svg_icon("download", "#94a3b8", 15))
        self.zip_browse.clicked.connect(self._browse_zip)

        local_row.addWidget(self.source_edit, stretch=1)
        local_row.addWidget(self.folder_browse)
        local_row.addWidget(self.zip_browse)
        self.local_container = QWidget()
        self.local_container.setLayout(local_row)
        local_row.setContentsMargins(0, 0, 0, 0)
        card.body_layout.addWidget(self.local_container)

        self.url_edit = QLineEdit()
        self.url_edit.textChanged.connect(self._validate_current_step)
        self.url_edit.setVisible(False)
        card.body_layout.addWidget(self.url_edit)

        form = QFormLayout()
        self.instance_name_label = QLabel()
        self.instance_name_edit = QLineEdit("MELODI ERP")
        self.instance_name_edit.textChanged.connect(self._on_instance_name_changed)
        form.addRow(self.instance_name_label, self.instance_name_edit)

        self.dest_label = QLabel()
        default_dir = "C:\\melodi" if os.name == "nt" else ("~/melodi" if sys.platform == "darwin" else "/opt/melodi")
        self.dest_edit = QLineEdit(default_dir)
        self.dest_edit.textChanged.connect(self._validate_current_step)
        form.addRow(self.dest_label, self.dest_edit)
        card.body_layout.addLayout(form)

        self.source_hint = QLabel("")
        self.source_hint.setStyleSheet("color: #f59e0b; font-size: 12px;")
        card.body_layout.addWidget(self.source_hint)

        vbox.addWidget(card)
        vbox.addStretch()
        return page

    def _build_step_options(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        page = QWidget()
        page.setObjectName("ScrollContent")
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(0, 6, 4, 6)
        vbox.setSpacing(14)

        # 1. Mode de déploiement (Natif vs Docker)
        mode_card = Card(padding=18)
        self.mode_heading = QLabel()
        self.mode_heading.setObjectName("SectionTitle")
        mode_card.body_layout.addWidget(self.mode_heading)

        self.deploy_mode_group = QButtonGroup(self)
        self.rb_mode_native = QRadioButton()
        self.rb_mode_docker = QRadioButton()
        self.rb_mode_native.setChecked(True)
        self.rb_mode_docker.setEnabled(False)
        self.deploy_mode_group.addButton(self.rb_mode_native)
        self.deploy_mode_group.addButton(self.rb_mode_docker)
        self.rb_mode_native.toggled.connect(self._on_deploy_mode_changed)

        mode_card.body_layout.addWidget(self.rb_mode_native)
        mode_card.body_layout.addWidget(self.rb_mode_docker)

        docker_row = QHBoxLayout()
        docker_row.setContentsMargins(24, 4, 0, 0)
        self.docker_status_pill = StatusPill(t("status.not_tested"), "muted")
        self.recheck_docker_btn = QPushButton()
        self.recheck_docker_btn.setProperty("variant", "secondary")
        self.recheck_docker_btn.clicked.connect(self._on_recheck_docker)
        docker_row.addWidget(self.docker_status_pill)
        docker_row.addWidget(self.recheck_docker_btn)
        docker_row.addStretch()
        mode_card.body_layout.addLayout(docker_row)
        vbox.addWidget(mode_card)

        # 2. Sélection des composants
        comp_card = Card(padding=18)
        self.comp_heading = QLabel()
        self.comp_heading.setObjectName("SectionTitle")
        comp_card.body_layout.addWidget(self.comp_heading)

        self.chk_melodi = QCheckBox()
        self.chk_melodi.setChecked(True)
        self.chk_melodi.toggled.connect(self._on_components_changed)

        self.chk_pg = QCheckBox()
        self.chk_pg.setChecked(True)
        self.chk_pg.toggled.connect(self._on_components_changed)

        self.chk_redis = QCheckBox()
        self.chk_redis.setChecked(False)
        self.chk_redis.toggled.connect(self._on_components_changed)

        comp_card.body_layout.addWidget(self.chk_melodi)
        comp_card.body_layout.addWidget(self.chk_pg)
        comp_card.body_layout.addWidget(self.chk_redis)

        # Options natives (Systemd / venv / ports / identifiants DB & Redis)
        self.native_options_widget = QWidget()
        native_layout = QVBoxLayout(self.native_options_widget)
        native_layout.setContentsMargins(0, 8, 0, 0)
        native_layout.setSpacing(10)

        # Groupe MELODI natif
        self.melodi_native_widget = QGroupBox()
        mn_layout = QVBoxLayout(self.melodi_native_widget)
        mn_layout.setSpacing(8)

        native_melodi_form = QFormLayout()
        native_melodi_form.setSpacing(8)
        self.service_name_label = QLabel()
        self.service_name_edit = QLineEdit("melodi")
        self.service_name_edit.textChanged.connect(self._on_service_name_changed)
        native_melodi_form.addRow(self.service_name_label, self.service_name_edit)

        self.port_label = QLabel()
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1024, 65535)
        self.port_spin.setValue(5000)
        self.port_spin.setMaximumWidth(140)
        self.port_spin.valueChanged.connect(self._on_melodi_port_changed)
        native_melodi_form.addRow(self.port_label, self.port_spin)
        mn_layout.addLayout(native_melodi_form)

        avail_row = QHBoxLayout()
        self.check_avail_btn = QPushButton()
        self.check_avail_btn.setProperty("variant", "secondary")
        self.check_avail_btn.clicked.connect(self._on_check_wizard_availability)
        self.avail_pill = StatusPill(t("status.not_tested"), "muted")
        avail_row.addWidget(self.check_avail_btn)
        avail_row.addWidget(self.avail_pill)
        avail_row.addStretch()
        mn_layout.addLayout(avail_row)

        self.chk_venv = QCheckBox()
        self.chk_venv.setChecked(True)
        self.chk_service = QCheckBox()
        self.chk_service.setChecked(True)
        mn_layout.addWidget(self.chk_venv)
        mn_layout.addWidget(self.chk_service)
        native_layout.addWidget(self.melodi_native_widget)

        # Groupe PostgreSQL natif
        self.native_pg_group = QGroupBox()
        self.pg_port_widget = self.native_pg_group  # alias compatibilité tests
        npg_form = QFormLayout(self.native_pg_group)
        npg_form.setSpacing(8)
        self.pg_port_label = QLabel()
        self.pg_port_spin = QSpinBox()
        self.pg_port_spin.setRange(1024, 65535)
        self.pg_port_spin.setValue(5432)
        self.pg_port_spin.setMaximumWidth(140)
        self.pg_port_spin.valueChanged.connect(self._validate_current_step)
        npg_form.addRow(self.pg_port_label, self.pg_port_spin)

        self.npg_db_name_lbl = QLabel()
        self.native_db_name_edit = QLineEdit("melodi")
        self.native_db_name_edit.textChanged.connect(self._validate_current_step)
        npg_form.addRow(self.npg_db_name_lbl, self.native_db_name_edit)

        self.npg_db_user_lbl = QLabel()
        self.native_db_user_edit = QLineEdit("melodi")
        self.native_db_user_edit.textChanged.connect(self._validate_current_step)
        npg_form.addRow(self.npg_db_user_lbl, self.native_db_user_edit)

        self.npg_db_pwd_lbl = QLabel()
        self.native_db_password_edit, self.native_db_password_confirm_edit, self.native_db_gen_btn = self._add_password_pair(
            npg_form, self.npg_db_pwd_lbl
        )
        native_layout.addWidget(self.native_pg_group)

        # Groupe Redis natif
        self.native_redis_group = QGroupBox()
        self.redis_port_widget = self.native_redis_group  # alias compatibilité tests
        nr_form = QFormLayout(self.native_redis_group)
        nr_form.setSpacing(8)
        self.redis_port_label = QLabel()
        self.redis_port_spin = QSpinBox()
        self.redis_port_spin.setRange(1024, 65535)
        self.redis_port_spin.setValue(6379)
        self.redis_port_spin.setMaximumWidth(140)
        self.redis_port_spin.valueChanged.connect(self._validate_current_step)
        nr_form.addRow(self.redis_port_label, self.redis_port_spin)

        self.nr_pwd_lbl = QLabel()
        self.native_redis_password_edit, self.native_redis_password_confirm_edit, self.native_redis_gen_btn = self._add_password_pair(
            nr_form, self.nr_pwd_lbl
        )
        native_layout.addWidget(self.native_redis_group)

        comp_card.body_layout.addWidget(self.native_options_widget)
        vbox.addWidget(comp_card)

        # 3. Formulaire Docker (.env) adaptatif selon les composants cochés
        self.docker_env_card = Card(padding=18)
        self.docker_env_heading = QLabel()
        self.docker_env_heading.setObjectName("SectionTitle")
        self.docker_env_card.body_layout.addWidget(self.docker_env_heading)

        net_form = QFormLayout()
        net_form.setSpacing(8)
        self.docker_network_lbl = QLabel()
        self.docker_network_edit = QLineEdit()
        self.docker_network_edit.textChanged.connect(self._validate_current_step)
        net_form.addRow(self.docker_network_lbl, self.docker_network_edit)
        self.docker_env_card.body_layout.addLayout(net_form)

        # Groupe MELODI Docker
        self.docker_melodi_group = QGroupBox()
        dm_form = QFormLayout(self.docker_melodi_group)
        dm_form.setSpacing(8)
        self.dm_container_lbl = QLabel()
        self.docker_melodi_container_edit = QLineEdit("melodi")
        self.docker_melodi_container_edit.textChanged.connect(self._validate_current_step)
        dm_form.addRow(self.dm_container_lbl, self.docker_melodi_container_edit)

        self.dm_port_lbl = QLabel()
        self.docker_melodi_port_spin = QSpinBox()
        self.docker_melodi_port_spin.setRange(1024, 65535)
        self.docker_melodi_port_spin.setValue(5000)
        self.docker_melodi_port_spin.setMaximumWidth(140)
        self.docker_melodi_port_spin.valueChanged.connect(self._validate_current_step)
        dm_form.addRow(self.dm_port_lbl, self.docker_melodi_port_spin)

        self.dm_image_status_lbl = QLabel()
        self.docker_image_status_pill = StatusPill(t("wizard.comp.docker_image_not_checked"), "muted")
        dm_form.addRow(self.dm_image_status_lbl, self.docker_image_status_pill)

        self.chk_docker_force_rebuild = QCheckBox()
        self.chk_docker_force_rebuild.setChecked(False)
        dm_form.addRow("", self.chk_docker_force_rebuild)
        self.docker_env_card.body_layout.addWidget(self.docker_melodi_group)

        # Groupe PostgreSQL Docker
        self.docker_pg_group = QGroupBox()
        dp_form = QFormLayout(self.docker_pg_group)
        dp_form.setSpacing(8)
        self.dp_container_lbl = QLabel()
        self.docker_pg_container_edit = QLineEdit("melodi_postgres")
        self.docker_pg_container_edit.textChanged.connect(self._validate_current_step)
        dp_form.addRow(self.dp_container_lbl, self.docker_pg_container_edit)

        self.dp_port_lbl = QLabel()
        self.docker_pg_port_spin = QSpinBox()
        self.docker_pg_port_spin.setRange(1024, 65535)
        self.docker_pg_port_spin.setValue(5432)
        self.docker_pg_port_spin.setMaximumWidth(140)
        self.docker_pg_port_spin.valueChanged.connect(self._validate_current_step)
        dp_form.addRow(self.dp_port_lbl, self.docker_pg_port_spin)

        self.dp_db_name_lbl = QLabel()
        self.docker_db_name_edit = QLineEdit("melodi")
        self.docker_db_name_edit.textChanged.connect(self._validate_current_step)
        dp_form.addRow(self.dp_db_name_lbl, self.docker_db_name_edit)

        self.dp_db_user_lbl = QLabel()
        self.docker_db_user_edit = QLineEdit("melodi")
        self.docker_db_user_edit.textChanged.connect(self._validate_current_step)
        dp_form.addRow(self.dp_db_user_lbl, self.docker_db_user_edit)

        self.dp_db_pwd_lbl = QLabel()
        self.docker_db_password_edit, self.docker_db_password_confirm_edit, self.docker_db_gen_btn = self._add_password_pair(
            dp_form, self.dp_db_pwd_lbl
        )
        self.docker_env_card.body_layout.addWidget(self.docker_pg_group)

        # Groupe Redis Docker
        self.docker_redis_group = QGroupBox()
        dr_form = QFormLayout(self.docker_redis_group)
        dr_form.setSpacing(8)
        self.dr_container_lbl = QLabel()
        self.docker_redis_container_edit = QLineEdit("melodi_redis")
        self.docker_redis_container_edit.textChanged.connect(self._validate_current_step)
        dr_form.addRow(self.dr_container_lbl, self.docker_redis_container_edit)

        self.dr_port_lbl = QLabel()
        self.docker_redis_port_spin = QSpinBox()
        self.docker_redis_port_spin.setRange(1024, 65535)
        self.docker_redis_port_spin.setValue(6379)
        self.docker_redis_port_spin.setMaximumWidth(140)
        self.docker_redis_port_spin.valueChanged.connect(self._validate_current_step)
        dr_form.addRow(self.dr_port_lbl, self.docker_redis_port_spin)

        self.dr_pwd_lbl = QLabel()
        self.docker_redis_password_edit, self.docker_redis_password_confirm_edit, self.docker_redis_gen_btn = self._add_password_pair(
            dr_form, self.dr_pwd_lbl
        )
        self.docker_env_card.body_layout.addWidget(self.docker_redis_group)

        docker_avail_row = QHBoxLayout()
        self.docker_check_avail_btn = QPushButton()
        self.docker_check_avail_btn.setProperty("variant", "secondary")
        self.docker_check_avail_btn.clicked.connect(self._on_check_wizard_availability)
        self.docker_avail_pill = StatusPill(t("status.not_tested"), "muted")
        docker_avail_row.addWidget(self.docker_check_avail_btn)
        docker_avail_row.addWidget(self.docker_avail_pill)
        docker_avail_row.addStretch()
        self.docker_env_card.body_layout.addLayout(docker_avail_row)

        vbox.addWidget(self.docker_env_card)

        self.comp_hint = QLabel("")
        self.comp_hint.setWordWrap(True)
        self.comp_hint.setStyleSheet("color: #f59e0b; font-size: 12px;")
        vbox.addWidget(self.comp_hint)

        vbox.addStretch()
        scroll.setWidget(page)
        return scroll

    def _add_password_pair(self, form: QFormLayout, pwd_label: QLabel) -> tuple[QLineEdit, QLineEdit, QPushButton]:
        """Ajoute un champ mot de passe (avec boutons Afficher/Générer) et son champ de confirmation."""
        pwd_edit = QLineEdit()
        pwd_edit.setEchoMode(QLineEdit.EchoMode.Password)
        pwd_edit.textChanged.connect(self._validate_current_step)

        confirm_edit = QLineEdit()
        confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)
        confirm_edit.textChanged.connect(self._validate_current_step)

        toggle_btn = QPushButton()
        toggle_btn.setProperty("variant", "secondary")
        toggle_btn.setCheckable(True)

        gen_btn = QPushButton()
        gen_btn.setProperty("variant", "secondary")

        def _toggle_vis(checked: bool):
            mode = QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            pwd_edit.setEchoMode(mode)
            confirm_edit.setEchoMode(mode)
            toggle_btn.setText(t("wizard.comp.hide_password") if checked else t("wizard.comp.show_password"))

        def _on_generate():
            secret = generate_secure_password()
            pwd_edit.setText(secret)
            confirm_edit.setText(secret)
            if not toggle_btn.isChecked():
                toggle_btn.setChecked(True)

        toggle_btn.toggled.connect(_toggle_vis)
        gen_btn.clicked.connect(_on_generate)

        row_w = QWidget()
        row_l = QHBoxLayout(row_w)
        row_l.setContentsMargins(0, 0, 0, 0)
        row_l.setSpacing(6)
        row_l.addWidget(pwd_edit, stretch=1)
        row_l.addWidget(toggle_btn)
        row_l.addWidget(gen_btn)

        confirm_lbl = QLabel()
        form.addRow(pwd_label, row_w)
        form.addRow(confirm_lbl, confirm_edit)
        self._pwd_controls.append((pwd_edit, confirm_edit, confirm_lbl, toggle_btn, gen_btn))
        return pwd_edit, confirm_edit, gen_btn

    def _build_step_summary(self) -> QWidget:
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(0, 6, 0, 0)

        card = Card(padding=22)
        self.summary_heading = QLabel()
        self.summary_heading.setObjectName("SectionTitle")
        card.body_layout.addWidget(self.summary_heading)

        self.summary_label = QLabel()
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet("font-size: 13px; line-height: 1.6;")
        card.body_layout.addWidget(self.summary_label)

        export_row = QHBoxLayout()
        self.summary_export_btn = QPushButton()
        self.summary_export_btn.setProperty("variant", "secondary")
        self.summary_export_btn.setIcon(load_svg_icon("download", "#94a3b8", 15))
        self.summary_export_btn.clicked.connect(self._export_deployment_json)
        export_row.addWidget(self.summary_export_btn)
        export_row.addStretch()
        card.body_layout.addLayout(export_row)

        vbox.addWidget(card)
        vbox.addStretch()
        return page

    def _build_step_progress(self) -> QWidget:
        page = QWidget()
        vbox = QVBoxLayout(page)
        vbox.setContentsMargins(0, 6, 0, 0)
        vbox.setSpacing(12)

        card = Card(padding=20)
        top = QHBoxLayout()
        self.progress_title = QLabel()
        self.progress_title.setObjectName("SectionTitle")
        self.progress_pct = QLabel("0%")
        self.progress_pct.setStyleSheet("font-weight: 700; color: #38bdf8;")
        top.addWidget(self.progress_title)
        top.addStretch()
        top.addWidget(self.progress_pct)
        card.body_layout.addLayout(top)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        card.body_layout.addWidget(self.progress_bar)

        self.checklist = TaskChecklist()
        card.body_layout.addWidget(self.checklist)

        ctrl_row = QHBoxLayout()
        self.details_btn = QPushButton()
        self.details_btn.setProperty("variant", "secondary")
        self.details_btn.setIcon(load_svg_icon("chevron-right", "#94a3b8", 15))
        self.details_btn.clicked.connect(self._toggle_details)

        self.cancel_btn = QPushButton()
        self.cancel_btn.setProperty("variant", "danger")
        self.cancel_btn.clicked.connect(self._cancel_install)

        self.done_export_btn = QPushButton()
        self.done_export_btn.setProperty("variant", "secondary")
        self.done_export_btn.setIcon(load_svg_icon("download", "#94a3b8", 15))
        self.done_export_btn.setVisible(False)
        self.done_export_btn.clicked.connect(self._export_deployment_json)

        self.new_install_btn = QPushButton()
        self.new_install_btn.setProperty("variant", "secondary")
        self.new_install_btn.setIcon(load_svg_icon("plus", "#94a3b8", 15))
        self.new_install_btn.setVisible(False)
        self.new_install_btn.clicked.connect(self.reset_wizard)

        self.goto_services_btn = QPushButton()
        self.goto_services_btn.setProperty("variant", "primary")
        self.goto_services_btn.setVisible(False)
        self.goto_services_btn.clicked.connect(lambda: self.ctx.navigate_requested.emit("services"))

        ctrl_row.addWidget(self.details_btn)
        ctrl_row.addStretch()
        ctrl_row.addWidget(self.cancel_btn)
        ctrl_row.addWidget(self.done_export_btn)
        ctrl_row.addWidget(self.new_install_btn)
        ctrl_row.addWidget(self.goto_services_btn)
        card.body_layout.addLayout(ctrl_row)

        vbox.addWidget(card)

        self.detail_logs = LogView(show_toolbar=False)
        self.detail_logs.setVisible(False)
        self.detail_logs.setMinimumHeight(180)
        vbox.addWidget(self.detail_logs, stretch=1)

        return page

    def retranslate(self, *_) -> None:
        self.title_lbl.setText(t("wizard.title"))
        self.subtitle_lbl.setText(t("wizard.subtitle"))
        self.stepper.retranslate()
        self.back_btn.setText(t("common.prev"))

        self.target_heading.setText(t("wizard.target.heading"))
        self.target_desc.setText(t("wizard.target.desc"))
        self.add_srv_btn.setText(t("wizard.target.new_ssh"))
        self.test_conn_btn.setText(t("wizard.target.test_btn"))
        self._render_target_pill()

        self.source_heading.setText(t("wizard.source.heading"))
        self.rb_folder.setText(t("wizard.source.folder_mode"))
        self.rb_url.setText(t("wizard.source.url_mode"))
        self.source_edit.setPlaceholderText(t("wizard.source.folder_placeholder"))
        self.folder_browse.setText(t("wizard.source.browse_folder"))
        self.zip_browse.setText(t("wizard.source.browse_zip"))
        self.url_edit.setPlaceholderText(t("wizard.source.url_placeholder"))
        self.instance_name_label.setText(t("wizard.source.instance_name_label"))
        self.instance_name_edit.setPlaceholderText(t("wizard.source.instance_name_placeholder"))
        self.service_name_label.setText(t("services.service_name_label"))
        self.service_name_edit.setPlaceholderText(t("services.service_name_placeholder"))
        self.port_label.setText(t("wizard.source.port_label"))
        self.dest_label.setText(t("wizard.source.dest_label"))
        self.check_avail_btn.setText(t("services.check_availability"))
        self.docker_check_avail_btn.setText(t("services.check_availability"))

        self.mode_heading.setText(t("wizard.comp.mode_heading"))
        self.rb_mode_native.setText(t("wizard.comp.mode_native"))
        self.rb_mode_docker.setText(t("wizard.comp.mode_docker"))
        self.recheck_docker_btn.setText(t("wizard.comp.docker_recheck"))
        self._render_docker_pill()

        self.comp_heading.setText(t("wizard.comp.components_heading"))
        self.chk_melodi.setText(t("wizard.comp.melodi_check"))
        self.chk_pg.setText(t("wizard.comp.pg"))
        self.chk_redis.setText(t("wizard.comp.redis"))
        self.melodi_native_widget.setTitle(t("wizard.comp.native_melodi_group"))
        self.native_pg_group.setTitle(t("wizard.comp.native_pg_group"))
        self.native_redis_group.setTitle(t("wizard.comp.native_redis_group"))
        self.pg_port_label.setText(t("wizard.comp.pg_port_label"))
        self.npg_db_name_lbl.setText(t("wizard.comp.docker_db_name"))
        self.npg_db_user_lbl.setText(t("wizard.comp.docker_db_user"))
        self.npg_db_pwd_lbl.setText(t("wizard.comp.docker_db_password"))
        self.native_db_password_edit.setPlaceholderText(t("wizard.comp.native_db_password_placeholder"))
        self.redis_port_label.setText(t("wizard.comp.redis_port_label"))
        self.nr_pwd_lbl.setText(t("wizard.comp.docker_redis_password"))
        self.native_redis_password_edit.setPlaceholderText(t("wizard.comp.native_redis_password_placeholder"))
        self.chk_venv.setText(t("wizard.comp.venv"))
        self.chk_service.setText(t("wizard.comp.service"))

        self.docker_env_heading.setText(t("wizard.comp.docker_env_heading"))
        self.docker_network_lbl.setText(t("wizard.comp.docker_network_label"))
        self.docker_network_edit.setPlaceholderText(t("wizard.comp.docker_network_placeholder"))
        self.docker_melodi_group.setTitle(t("wizard.comp.docker_melodi_group"))
        self.dm_container_lbl.setText(t("wizard.comp.docker_container_name"))
        self.dm_port_lbl.setText(t("wizard.comp.docker_melodi_port"))
        self.dm_image_status_lbl.setText(t("wizard.comp.docker_image_status_label"))
        self.chk_docker_force_rebuild.setText(t("wizard.comp.docker_force_rebuild"))

        self.docker_pg_group.setTitle(t("wizard.comp.docker_pg_group"))
        self.dp_container_lbl.setText(t("wizard.comp.docker_container_name"))
        self.dp_port_lbl.setText(t("wizard.comp.docker_pg_port"))
        self.dp_db_name_lbl.setText(t("wizard.comp.docker_db_name"))
        self.dp_db_user_lbl.setText(t("wizard.comp.docker_db_user"))
        self.dp_db_pwd_lbl.setText(t("wizard.comp.docker_db_password"))
        self.docker_db_password_edit.setPlaceholderText(t("wizard.comp.docker_db_password_placeholder"))

        self.docker_redis_group.setTitle(t("wizard.comp.docker_redis_group"))
        self.dr_container_lbl.setText(t("wizard.comp.docker_container_name"))
        self.dr_port_lbl.setText(t("wizard.comp.docker_redis_port"))
        self.dr_pwd_lbl.setText(t("wizard.comp.docker_redis_password"))
        self.docker_redis_password_edit.setPlaceholderText(t("wizard.comp.docker_redis_password_placeholder"))

        self.summary_heading.setText(t("wizard.summary.heading"))
        self.summary_export_btn.setText(t("wizard.export_config_btn"))
        self.done_export_btn.setText(t("wizard.export_config_btn"))
        for _, confirm_edit, confirm_lbl, toggle_btn, gen_btn in self._pwd_controls:
            confirm_lbl.setText(t("wizard.comp.confirm_password"))
            confirm_edit.setPlaceholderText(t("wizard.comp.confirm_password_placeholder"))
            toggle_btn.setText(t("wizard.comp.hide_password") if toggle_btn.isChecked() else t("wizard.comp.show_password"))
            gen_btn.setText(t("wizard.comp.generate_password"))
        self.cancel_btn.setText(t("common.cancel"))
        self.new_install_btn.setText(t("wizard.progress.new_install"))
        self.goto_services_btn.setText(t("wizard.progress.goto_services"))
        self.details_btn.setText(
            t("wizard.progress.hide_details") if self.detail_logs.isVisible() else t("wizard.progress.show_details")
        )
        self.checklist.retranslate()
        self._update_step_ui()

    def _render_target_pill(self) -> None:
        kind_map = {
            "not_tested": ("status.not_tested", "muted"),
            "testing": ("status.testing", "warning"),
            "connected": ("status.connected", "success"),
            "failed": ("status.failed", "danger"),
            "error": ("status.error", "danger"),
        }
        tr_key, kind = kind_map.get(self._target_state, ("status.not_tested", "muted"))
        self.target_pill.set_status(t(tr_key), kind)

    def _render_docker_pill(self) -> None:
        if not self._docker_checked:
            self.docker_status_pill.set_status(t("status.not_tested"), "muted")
        elif self._docker_available:
            ver = self._docker_version or "Docker"
            self.docker_status_pill.set_status(t("wizard.comp.docker_available", version=ver), "success")
        else:
            self.docker_status_pill.set_status(t("wizard.comp.docker_unavailable"), "muted")

    def _set_docker_availability(self, available: bool, version: str = "") -> None:
        self._docker_checked = True
        self._docker_available = available
        self._docker_version = version
        self.rb_mode_docker.setEnabled(available)
        if not available and self.rb_mode_docker.isChecked():
            self.rb_mode_native.setChecked(True)
        self._render_docker_pill()
        self._update_options_visibility()

    @asyncSlot()
    async def _on_recheck_docker(self):
        await self._check_docker_availability()

    async def _check_docker_availability(self) -> None:
        self.recheck_docker_btn.setEnabled(False)
        self.docker_status_pill.set_status(t("wizard.comp.docker_checking"), "warning")
        try:
            info = await DockerManager.is_available(self.ctx.executor)
            ver = info.get("version", "")
            # Raccourcir "Docker version 27.3.1, build ..." en "27.3.1" si possible
            m = re.search(r"(\d+\.\d+\.\d+)", ver)
            short_ver = f"v{m.group(1)}" if m else ver
            self._set_docker_availability(bool(info.get("available")), short_ver)
        except Exception:
            self._set_docker_availability(False, "")
        finally:
            self.recheck_docker_btn.setEnabled(True)

    def _refresh_target_combo(self):
        self.target_combo.blockSignals(True)
        cid = self.ctx.current_server_id
        self.target_combo.clear()
        for idx, srv in enumerate(self.ctx.server_manager.get_all_servers()):
            prefix = "🏠 " if srv.get("type") == "local" else "🌐 "
            self.target_combo.addItem(f"{prefix}{srv.get('name', srv['id'])}", userData=srv["id"])
            if srv["id"] == cid:
                self.target_combo.setCurrentIndex(idx)
        self.target_combo.blockSignals(False)

    def _sync_target_combo(self, sid: str):
        self.target_combo.blockSignals(True)
        for i in range(self.target_combo.count()):
            if self.target_combo.itemData(i) == sid:
                self.target_combo.setCurrentIndex(i)
                break
        self.target_combo.blockSignals(False)
        self._target_state = "not_tested"
        self._docker_checked = False
        self._docker_available = False
        self._docker_version = ""
        self._last_install_dir = None
        self.rb_mode_native.setChecked(True)
        self.rb_mode_docker.setEnabled(False)
        self._render_target_pill()
        self._render_docker_pill()
        self._suggest_instance_defaults()

    def _on_deploy_mode_changed(self):
        self._update_options_visibility()
        self._validate_current_step()

    def _on_components_changed(self):
        self._update_options_visibility()
        self._validate_current_step()

    def _update_options_visibility(self):
        is_docker = self.rb_mode_docker.isChecked()
        has_melodi = self.chk_melodi.isChecked()
        has_pg = self.chk_pg.isChecked()
        has_redis = self.chk_redis.isChecked()

        self.native_options_widget.setVisible(not is_docker)
        self.pg_port_widget.setVisible(not is_docker and has_pg)
        self.redis_port_widget.setVisible(not is_docker and has_redis)
        self.melodi_native_widget.setVisible(not is_docker and has_melodi)

        self.docker_env_card.setVisible(is_docker and (has_melodi or has_pg or has_redis))
        self.docker_melodi_group.setVisible(is_docker and has_melodi)
        self.docker_pg_group.setVisible(is_docker and has_pg)
        self.docker_redis_group.setVisible(is_docker and has_redis)

    def _suggest_instance_defaults(self):
        next_port = self.ctx.instance_manager.suggest_next_port(self.ctx.current_server_id, 5000, kind="melodi")
        self.port_spin.setValue(next_port)
        self.docker_melodi_port_spin.setValue(next_port)
        if next_port > 5000 and self.instance_name_edit.text().strip() == "MELODI ERP":
            self.instance_name_edit.setText(f"MELODI {next_port}")

        next_pg_port = self.ctx.instance_manager.suggest_next_port(self.ctx.current_server_id, 5432, kind="postgresql")
        self.pg_port_spin.setValue(next_pg_port)
        self.docker_pg_port_spin.setValue(next_pg_port)
        if next_pg_port != 5432:
            self.docker_pg_container_edit.setText(f"melodi_postgres_{next_pg_port}")

        next_redis_port = self.ctx.instance_manager.suggest_next_port(self.ctx.current_server_id, 6379, kind="redis")
        self.redis_port_spin.setValue(next_redis_port)
        self.docker_redis_port_spin.setValue(next_redis_port)
        if next_redis_port != 6379:
            self.docker_redis_container_edit.setText(f"melodi_redis_{next_redis_port}")

    def _on_instance_name_changed(self, text: str):
        slug = slugify_service_name(text)
        self.service_name_edit.setText(slug)
        cur = self.dest_edit.text().strip()
        if cur.startswith("C:\\") or (os.name == "nt" and not cur.startswith("/") and not cur.startswith("~")):
            self.dest_edit.setText(f"C:\\{slug}")
        elif cur.startswith("~") or sys.platform == "darwin":
            self.dest_edit.setText(f"~/{slug}")
        else:
            self.dest_edit.setText(f"/opt/{slug}")
        self._validate_current_step()

    def _on_service_name_changed(self, text: str):
        clean = text.strip()
        if clean:
            self.docker_melodi_container_edit.setText(clean)
        self._validate_current_step()

    def _on_melodi_port_changed(self, val: int):
        self.docker_melodi_port_spin.setValue(val)
        self._validate_current_step()

    @asyncSlot()
    async def _on_check_wizard_availability(self):
        await self._check_target_availability()

    def _set_avail_pills(self, text: str, kind: str) -> None:
        self.avail_pill.set_status(text, kind)
        self.docker_avail_pill.set_status(text, kind)

    async def _check_target_availability(self) -> bool:
        """Vérifie la disponibilité des ports et noms de services/conteneurs pour tous les composants sélectionnés."""
        is_docker = self.rb_mode_docker.isChecked()
        has_melodi = self.chk_melodi.isChecked()
        has_pg = self.chk_pg.isChecked()
        has_redis = self.chk_redis.isChecked()

        if not (has_melodi or has_pg or has_redis):
            self.comp_hint.setText(t("wizard.comp.hint_no_component"))
            return False

        self.check_avail_btn.setEnabled(False)
        self.docker_check_avail_btn.setEnabled(False)
        self._set_avail_pills(t("services.checking_availability"), "warning")
        self.comp_hint.setText("")

        try:
            executor = self.ctx.executor
            if is_docker:
                dest_dir = self.dest_edit.text().strip() or "/opt/melodi"
                project_name = compose_project_name_from_dir(dest_dir)
                if await DockerManager.project_exists(executor, project_name):
                    self._set_avail_pills(t("status.failed"), "danger")
                    self.comp_hint.setText(t("services.err_docker_project_exists", name=project_name))
                    return False

                targets = []
                if has_melodi:
                    targets.append((
                        self.docker_melodi_container_edit.text().strip() or "melodi",
                        self.docker_melodi_port_spin.value(),
                    ))
                if has_pg:
                    targets.append((
                        self.docker_pg_container_edit.text().strip() or "melodi_postgres",
                        self.docker_pg_port_spin.value(),
                    ))
                if has_redis:
                    targets.append((
                        self.docker_redis_container_edit.text().strip() or "melodi_redis",
                        self.docker_redis_port_spin.value(),
                    ))

                seen_ports: set[int] = set()
                for cname, port in targets:
                    if port in seen_ports:
                        self._set_avail_pills(t("status.failed"), "danger")
                        self.comp_hint.setText(t("wizard.comp.hint_duplicate_ports", port=port))
                        return False
                    seen_ports.add(port)

                    avail = await DockerManager.check_container_availability(executor, cname, port)
                    if not avail["service_available"]:
                        self._set_avail_pills(t("status.failed"), "danger")
                        self.comp_hint.setText(t("services.err_container_exists", name=cname))
                        return False
                    if not avail["port_available"]:
                        self._set_avail_pills(t("status.failed"), "danger")
                        self.comp_hint.setText(t("services.err_port_busy", port=port))
                        return False

                if has_melodi:
                    image_ref = self._detect_source_melodi_image()
                    img_exists = await DockerManager.image_exists(executor, image_ref)
                    if img_exists:
                        self.docker_image_status_pill.set_status(
                            t("wizard.comp.docker_image_exists", image=image_ref), "warning"
                        )
                    else:
                        self.docker_image_status_pill.set_status(
                            t("wizard.comp.docker_image_missing", image=image_ref), "muted"
                        )

                self._set_avail_pills(t("services.docker_available_ok"), "success")
                return True

            # Mode natif (hôte) : vérifier MELODI, PostgreSQL et/ou Redis
            seen_ports = set()
            if has_melodi:
                svc = self.service_name_edit.text().strip() or slugify_service_name(self.instance_name_edit.text())
                port = self.port_spin.value()
                if not re.match(r"^[a-z0-9][a-z0-9_-]*$", svc):
                    self._set_avail_pills(t("status.error"), "danger")
                    self.comp_hint.setText(t("services.err_invalid_name"))
                    return False
                seen_ports.add(port)
                avail = await SystemdManager.check_availability(executor, svc, port)
                if not avail["service_available"]:
                    self._set_avail_pills(t("status.failed"), "danger")
                    self.comp_hint.setText(t("services.err_service_exists", name=svc))
                    return False
                if not avail["port_available"]:
                    self._set_avail_pills(t("status.failed"), "danger")
                    self.comp_hint.setText(t("services.err_port_busy", port=port))
                    return False

            if has_pg:
                pg_port = self.pg_port_spin.value()
                if pg_port in seen_ports:
                    self._set_avail_pills(t("status.failed"), "danger")
                    self.comp_hint.setText(t("wizard.comp.hint_duplicate_ports", port=pg_port))
                    return False
                seen_ports.add(pg_port)
                pg_svc = slugify_pg_service_name(pg_port)
                if pg_port != 5432 and await SystemdManager.is_installed(executor, pg_svc):
                    self._set_avail_pills(t("status.failed"), "danger")
                    self.comp_hint.setText(t("services.err_service_exists", name=pg_svc))
                    return False
                if not await SystemdManager.is_port_available(executor, pg_port):
                    self._set_avail_pills(t("status.failed"), "danger")
                    self.comp_hint.setText(t("services.err_port_busy", port=pg_port))
                    return False

            if has_redis:
                redis_port = self.redis_port_spin.value()
                if redis_port in seen_ports:
                    self._set_avail_pills(t("status.failed"), "danger")
                    self.comp_hint.setText(t("wizard.comp.hint_duplicate_ports", port=redis_port))
                    return False
                seen_ports.add(redis_port)
                redis_svc = slugify_redis_service_name(redis_port)
                if redis_port != 6379 and await SystemdManager.is_installed(executor, redis_svc):
                    self._set_avail_pills(t("status.failed"), "danger")
                    self.comp_hint.setText(t("services.err_service_exists", name=redis_svc))
                    return False
                if not await SystemdManager.is_port_available(executor, redis_port):
                    self._set_avail_pills(t("status.failed"), "danger")
                    self.comp_hint.setText(t("services.err_port_busy", port=redis_port))
                    return False

            self._set_avail_pills(t("services.available_ok"), "success")
            return True
        finally:
            self.check_avail_btn.setEnabled(True)
            self.docker_check_avail_btn.setEnabled(True)

    def _on_target_combo_changed(self, idx: int):
        if idx >= 0:
            sid = self.target_combo.itemData(idx)
            if sid and sid != self.ctx.current_server_id:
                self.ctx.set_current_server(sid)

    def _open_add_server(self):
        dlg = ServerDialog(self.ctx, None, self)
        dlg.exec()

    @asyncSlot()
    async def _test_target(self):
        self.test_conn_btn.setEnabled(False)
        self._target_state = "testing"
        self._render_target_pill()
        try:
            res = await self.ctx.server_manager.test_server_connection(self.ctx.current_server_id)
            if res.get("success"):
                self._target_state = "connected"
                is_win = await self.ctx.executor.is_windows()
                is_mac = await self.ctx.executor.is_macos()
                cur_dest = self.dest_edit.text().strip()
                if is_win and cur_dest in ("/opt/melodi", "~/melodi"):
                    self.dest_edit.setText("C:\\melodi")
                elif is_mac and cur_dest in ("/opt/melodi", "C:\\melodi"):
                    self.dest_edit.setText("~/melodi")
                elif not is_win and not is_mac and cur_dest in ("C:\\melodi", "~/melodi"):
                    self.dest_edit.setText("/opt/melodi")
                await self._check_docker_availability()
                self.ctx.show_toast(t("servers.conn_success"), "success")
            else:
                self._target_state = "failed"
                self.ctx.show_toast(res.get("message", t("servers.conn_failed")), "error")
        except Exception as exc:
            self._target_state = "error"
            self.ctx.show_toast(str(exc), "error")
        finally:
            self._render_target_pill()
            self.test_conn_btn.setEnabled(True)

    def _on_source_changed(self):
        is_local = self.rb_folder.isChecked()
        self.local_container.setVisible(is_local)
        self.url_edit.setVisible(not is_local)
        self._validate_current_step()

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

    def _toggle_details(self):
        vis = not self.detail_logs.isVisible()
        self.detail_logs.setVisible(vis)
        self.details_btn.setText(t("wizard.progress.hide_details") if vis else t("wizard.progress.show_details"))
        icon = "chevron-down" if vis else "chevron-right"
        self.details_btn.setIcon(load_svg_icon(icon, "#94a3b8", 15))

    def _validate_current_step(self) -> bool:
        valid = True
        self.source_hint.setText("")
        self.comp_hint.setText("")

        if self._step == 1:
            dest = self.dest_edit.text().strip()
            if not dest:
                self.source_hint.setText(t("wizard.source.hint_dest"))
                valid = False
            elif self.rb_folder.isChecked():
                sp = self.source_edit.text().strip()
                if not sp or not os.path.exists(sp):
                    if sp:
                        self.source_hint.setText(t("wizard.source.hint_zip_missing"))
                    valid = False
            else:
                url = self.url_edit.text().strip()
                if not (url.startswith("http://") or url.startswith("https://")):
                    self.source_hint.setText(t("wizard.source.hint_url_invalid"))
                    valid = False

        elif self._step == 2:
            has_melodi = self.chk_melodi.isChecked()
            has_pg = self.chk_pg.isChecked()
            has_redis = self.chk_redis.isChecked()
            if not (has_melodi or has_pg or has_redis):
                self.comp_hint.setText(t("wizard.comp.hint_no_component"))
                valid = False
            elif self.rb_mode_docker.isChecked():
                cname_pat = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
                net_val = self.docker_network_edit.text().strip()
                m_cname = self.docker_melodi_container_edit.text().strip()
                pg_cname = self.docker_pg_container_edit.text().strip()
                r_cname = self.docker_redis_container_edit.text().strip()
                m_port = self.docker_melodi_port_spin.value()
                pg_port = self.docker_pg_port_spin.value()
                r_port = self.docker_redis_port_spin.value()
                selected_ports: list[int] = []
                if has_melodi:
                    selected_ports.append(m_port)
                if has_pg:
                    selected_ports.append(pg_port)
                if has_redis:
                    selected_ports.append(r_port)

                if net_val and not cname_pat.match(net_val):
                    self.comp_hint.setText(t("wizard.comp.hint_network_name"))
                    valid = False
                elif has_melodi and not cname_pat.match(m_cname):
                    self.comp_hint.setText(t("wizard.comp.hint_container_name"))
                    valid = False
                elif has_pg and not cname_pat.match(pg_cname):
                    self.comp_hint.setText(t("wizard.comp.hint_container_name"))
                    valid = False
                elif has_redis and not cname_pat.match(r_cname):
                    self.comp_hint.setText(t("wizard.comp.hint_container_name"))
                    valid = False
                elif len(selected_ports) != len(set(selected_ports)):
                    dup = next(p for p in selected_ports if selected_ports.count(p) > 1)
                    self.comp_hint.setText(t("wizard.comp.hint_duplicate_ports", port=dup))
                    valid = False
                elif has_melodi and m_port in BROWSER_RESTRICTED_PORTS:
                    self.comp_hint.setText(t("wizard.source.hint_port_restricted", port=m_port))
                    valid = False
                elif has_melodi and self.ctx.instance_manager.is_port_used(
                    self.ctx.current_server_id, m_port, exclude_service_name=m_cname, kind="melodi"
                ):
                    self.comp_hint.setText(t("wizard.source.hint_port_used", port=m_port))
                    valid = False
                elif has_pg and self.ctx.instance_manager.is_port_used(
                    self.ctx.current_server_id, pg_port, exclude_service_name=pg_cname, kind="postgresql"
                ):
                    self.comp_hint.setText(t("wizard.source.hint_pg_port_used", port=pg_port))
                    valid = False
                elif has_redis and self.ctx.instance_manager.is_port_used(
                    self.ctx.current_server_id, r_port, exclude_service_name=r_cname, kind="redis"
                ):
                    self.comp_hint.setText(t("wizard.source.hint_port_used", port=r_port))
                    valid = False
                elif has_pg and not self.docker_db_password_edit.text().strip():
                    self.comp_hint.setText(t("wizard.comp.hint_db_password"))
                    valid = False
                elif has_pg and self.docker_db_password_edit.text() != self.docker_db_password_confirm_edit.text():
                    self.comp_hint.setText(t("wizard.comp.hint_db_password_mismatch"))
                    valid = False
                elif has_redis and not self.docker_redis_password_edit.text().strip():
                    self.comp_hint.setText(t("wizard.comp.hint_redis_password"))
                    valid = False
                elif has_redis and self.docker_redis_password_edit.text() != self.docker_redis_password_confirm_edit.text():
                    self.comp_hint.setText(t("wizard.comp.hint_redis_password_mismatch"))
                    valid = False
            else:
                m_port = self.port_spin.value()
                pg_port = self.pg_port_spin.value()
                r_port = self.redis_port_spin.value()
                selected_ports = []
                if has_melodi:
                    selected_ports.append(m_port)
                if has_pg:
                    selected_ports.append(pg_port)
                if has_redis:
                    selected_ports.append(r_port)

                if len(selected_ports) != len(set(selected_ports)):
                    dup = next(p for p in selected_ports if selected_ports.count(p) > 1)
                    self.comp_hint.setText(t("wizard.comp.hint_duplicate_ports", port=dup))
                    valid = False

                if valid and has_melodi:
                    svc = self.service_name_edit.text().strip() or slugify_service_name(self.instance_name_edit.text())
                    if not re.match(r"^[a-z0-9][a-z0-9_-]*$", svc):
                        self.comp_hint.setText(t("services.err_invalid_name"))
                        valid = False
                    elif m_port in BROWSER_RESTRICTED_PORTS:
                        self.comp_hint.setText(t("wizard.source.hint_port_restricted", port=m_port))
                        valid = False
                    elif self.ctx.instance_manager.is_port_used(self.ctx.current_server_id, m_port, exclude_service_name=svc):
                        self.comp_hint.setText(t("wizard.source.hint_port_used", port=m_port))
                        valid = False
                if valid and has_pg:
                    pg_svc = slugify_pg_service_name(pg_port)
                    if self.ctx.instance_manager.is_port_used(
                        self.ctx.current_server_id, pg_port, exclude_service_name=pg_svc, kind="postgresql"
                    ):
                        self.comp_hint.setText(t("wizard.source.hint_pg_port_used", port=pg_port))
                        valid = False
                if valid and has_redis:
                    r_svc = slugify_redis_service_name(r_port)
                    if self.ctx.instance_manager.is_port_used(
                        self.ctx.current_server_id, r_port, exclude_service_name=r_svc, kind="redis"
                    ):
                        self.comp_hint.setText(t("wizard.source.hint_port_used", port=r_port))
                        valid = False
                if valid and has_pg:
                    db_name = self.native_db_name_edit.text().strip()
                    db_user = self.native_db_user_edit.text().strip()
                    ident_pat = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
                    if (db_name and not ident_pat.match(db_name)) or (db_user and not ident_pat.match(db_user)):
                        self.comp_hint.setText(t("wizard.comp.hint_db_identifier"))
                        valid = False
                    elif (
                        (self.native_db_password_edit.text() or self.native_db_password_confirm_edit.text())
                        and self.native_db_password_edit.text() != self.native_db_password_confirm_edit.text()
                    ):
                        self.comp_hint.setText(t("wizard.comp.hint_db_password_mismatch"))
                        valid = False
                if valid and has_redis:
                    if (
                        (self.native_redis_password_edit.text() or self.native_redis_password_confirm_edit.text())
                        and self.native_redis_password_edit.text() != self.native_redis_password_confirm_edit.text()
                    ):
                        self.comp_hint.setText(t("wizard.comp.hint_redis_password_mismatch"))
                        valid = False

        self.next_btn.setEnabled(valid and not self._is_running)
        return valid

    def _update_step_ui(self):
        self.stepper.set_step(self._step, self.ctx.tokens)
        self.stack.setCurrentIndex(self._step)

        self.back_btn.setVisible(0 < self._step < 4)
        self.next_btn.setVisible(self._step < 4)

        if self._step == 2 and not self._docker_checked:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    self._on_recheck_docker()
            except RuntimeError:
                pass

        if self._step == 3:
            self._populate_summary()
            self.next_btn.setText(t("wizard.start_install"))
        else:
            self.next_btn.setText(t("common.next"))

        self._validate_current_step()

    def _detect_source_melodi_image(self) -> str:
        """Extrait le nom:tag de l'image MELODI depuis docker-compose.yml dans la source locale (dossier ou ZIP)."""
        default_image = "byt3lab/melodi:1.0.0"
        if not self.rb_folder.isChecked():
            return default_image
        src = self.source_edit.text().strip()
        if not src or not os.path.exists(src):
            return default_image
        content = ""
        try:
            if os.path.isdir(src):
                dc_path = os.path.join(src, COMPOSE_FILES["melodi"])
                if os.path.isfile(dc_path):
                    with open(dc_path, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read()
            elif src.lower().endswith(".zip"):
                import zipfile
                with zipfile.ZipFile(src, "r") as zf:
                    for name in zf.namelist():
                        if name.replace("\\", "/").endswith(COMPOSE_FILES["melodi"]):
                            content = zf.read(name).decode("utf-8", errors="ignore")
                            break
        except Exception:
            return default_image
        m = re.search(r"^\s*image\s*:\s*([^\s#]+)", content, flags=re.MULTILINE)
        return m.group(1).strip().strip("\"'") if m else default_image

    def _collect_docker_env_config(self) -> dict:
        return {
            "MELODI_NETWORK": self.docker_network_edit.text().strip(),
            "MELODI_CONTAINER_NAME": self.docker_melodi_container_edit.text().strip() or "melodi",
            "MELODI_PORT": self.docker_melodi_port_spin.value(),
            "POSTGRES_CONTAINER_NAME": self.docker_pg_container_edit.text().strip() or "melodi_postgres",
            "POSTGRES_PORT": self.docker_pg_port_spin.value(),
            "DB_NAME": self.docker_db_name_edit.text().strip() or "melodi",
            "DB_USER": self.docker_db_user_edit.text().strip() or "melodi",
            "DB_PASSWORD": self.docker_db_password_edit.text().strip(),
            "REDIS_CONTAINER_NAME": self.docker_redis_container_edit.text().strip() or "melodi_redis",
            "REDIS_PORT": self.docker_redis_port_spin.value(),
            "REDIS_PASSWORD": self.docker_redis_password_edit.text().strip(),
        }

    def build_deployment_export_data(self) -> dict:
        """Construit le dictionnaire JSON complet contenant les infos d'installation et de connexion."""
        srv = self.ctx.current_server
        is_ssh = srv.get("type") == "ssh"
        public_host = srv.get("host", "localhost") if is_ssh else "localhost"
        is_docker = self.rb_mode_docker.isChecked()
        has_melodi = self.chk_melodi.isChecked()
        has_pg = self.chk_pg.isChecked()
        has_redis = self.chk_redis.isChecked()

        inst_name = self.instance_name_edit.text().strip() or "MELODI ERP"
        install_dir = self._last_install_dir or self.dest_edit.text().strip() or "/opt/melodi"

        server_info = {
            "id": srv.get("id", "local"),
            "name": srv.get("name", t("common.localhost")),
            "type": srv.get("type", "local"),
            "host": public_host,
        }
        if is_ssh:
            server_info["ssh_port"] = int(srv.get("port", 22))
            server_info["username"] = srv.get("username", "")

        if is_docker:
            cfg = self._collect_docker_env_config()
            project_name = compose_project_name_from_dir(install_dir)
            m_container = cfg["MELODI_CONTAINER_NAME"]
            m_port = int(cfg["MELODI_PORT"])
            network_name = cfg.get("MELODI_NETWORK") or f"{m_container}_net"

            app_info = {
                "enabled": has_melodi,
                "name": inst_name,
                "deployment_mode": "docker",
                "install_dir": install_dir,
                "docker_project_name": project_name,
                "docker_network": network_name,
                "container_name": m_container if has_melodi else None,
                "port": m_port if has_melodi else None,
                "url": f"http://{public_host}:{m_port}" if has_melodi else None,
                "force_rebuild": bool(self.chk_docker_force_rebuild.isChecked()) if has_melodi else False,
            }
            pg_info = {
                "enabled": has_pg,
                "container_name": cfg["POSTGRES_CONTAINER_NAME"] if has_pg else None,
                "host": cfg["POSTGRES_CONTAINER_NAME"] if has_pg else None,
                "internal_port": 5432 if has_pg else None,
                "external_host": "127.0.0.1" if has_pg else None,
                "port": int(cfg["POSTGRES_PORT"]) if has_pg else None,
                "database": cfg["DB_NAME"] if has_pg else None,
                "username": cfg["DB_USER"] if has_pg else None,
                "password": cfg["DB_PASSWORD"] if has_pg else None,
            }
            redis_info = {
                "enabled": has_redis,
                "container_name": cfg["REDIS_CONTAINER_NAME"] if has_redis else None,
                "host": cfg["REDIS_CONTAINER_NAME"] if has_redis else None,
                "internal_port": 6379 if has_redis else None,
                "external_host": "127.0.0.1" if has_redis else None,
                "port": int(cfg["REDIS_PORT"]) if has_redis else None,
                "password": cfg["REDIS_PASSWORD"] if has_redis else None,
            }
        else:
            svc_name = self.service_name_edit.text().strip() or slugify_service_name(inst_name)
            m_port = self.port_spin.value()
            pg_port = self.pg_port_spin.value()
            redis_port = self.redis_port_spin.value()

            app_info = {
                "enabled": has_melodi,
                "name": inst_name,
                "deployment_mode": "native",
                "install_dir": install_dir,
                "service_name": svc_name if has_melodi else None,
                "port": m_port if has_melodi else None,
                "url": f"http://{public_host}:{m_port}" if has_melodi else None,
                "use_venv": self.chk_venv.isChecked() if has_melodi else None,
                "create_service": self.chk_service.isChecked() if has_melodi else None,
            }
            pg_info = {
                "enabled": has_pg,
                "service_name": slugify_pg_service_name(pg_port) if has_pg else None,
                "host": "127.0.0.1" if has_pg else None,
                "port": pg_port if has_pg else None,
                "database": (self.native_db_name_edit.text().strip() or "melodi") if has_pg else None,
                "username": (self.native_db_user_edit.text().strip() or "melodi") if has_pg else None,
                "password": (self.native_db_password_edit.text().strip() or None) if has_pg else None,
            }
            redis_info = {
                "enabled": has_redis,
                "service_name": slugify_redis_service_name(redis_port) if has_redis else None,
                "host": "127.0.0.1" if has_redis else None,
                "port": redis_port if has_redis else None,
                "password": (self.native_redis_password_edit.text().strip() or None) if has_redis else None,
            }

        return {
            "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "server": server_info,
            "application": app_info,
            "postgresql": pg_info,
            "redis": redis_info,
        }

    def _export_deployment_json(self) -> None:
        """Télécharge/enregistre un fichier JSON contenant toutes les infos de déploiement et connexion."""
        data = self.build_deployment_export_data()
        slug = slugify_service_name(data["application"].get("name") or "melodi")
        default_name = f"{slug}-deployment.json"
        path, _ = QFileDialog.getSaveFileName(
            self,
            t("wizard.export_config_title"),
            default_name,
            t("wizard.export_config_filter"),
        )
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            if os.name != "nt":
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
            self.ctx.show_toast(t("wizard.export_config_saved", path=path), "success")
        except Exception as exc:
            self.ctx.show_toast(t("wizard.export_config_failed", error=exc), "error")

    def _populate_summary(self):
        srv = self.ctx.current_server
        target_txt = srv.get("name", t("common.localhost"))
        if srv.get("type") == "ssh":
            target_txt += f" ({srv.get('username')}@{srv.get('host')})"

        if self.rb_folder.isChecked():
            sp = self.source_edit.text().strip()
            src_txt = sp if sp else t("wizard.summary.no_zip")
        else:
            src_txt = self.url_edit.text().strip()

        is_docker = self.rb_mode_docker.isChecked()
        mode_txt = t("wizard.summary.mode_docker") if is_docker else t("wizard.summary.mode_native")
        opts = []

        if is_docker:
            cfg = self._collect_docker_env_config()
            if self.chk_melodi.isChecked():
                opts.append(f"MELODI ERP ({cfg['MELODI_CONTAINER_NAME']} :{cfg['MELODI_PORT']})")
                if self.chk_docker_force_rebuild.isChecked():
                    opts.append(t("wizard.summary.opt_force_rebuild"))
            if self.chk_pg.isChecked():
                opts.append(f"PostgreSQL ({cfg['POSTGRES_CONTAINER_NAME']} :{cfg['POSTGRES_PORT']}, DB={cfg['DB_NAME']})")
            if self.chk_redis.isChecked():
                opts.append(f"Redis ({cfg['REDIS_CONTAINER_NAME']} :{cfg['REDIS_PORT']})")
            if cfg.get("MELODI_NETWORK"):
                opts.append(f"Network={cfg['MELODI_NETWORK']}")
            summary_port = cfg["MELODI_PORT"]
        else:
            if self.chk_melodi.isChecked():
                opts.append("MELODI ERP")
            if self.chk_pg.isChecked():
                db_n = self.native_db_name_edit.text().strip() or "melodi"
                db_u = self.native_db_user_edit.text().strip() or "melodi"
                opts.append(f"PostgreSQL (:{self.pg_port_spin.value()}, DB={db_n}, user={db_u})")
            if self.chk_redis.isChecked():
                opts.append(f"Redis (:{self.redis_port_spin.value()})")
            if self.chk_melodi.isChecked() and self.chk_venv.isChecked():
                opts.append(t("wizard.summary.opt_venv"))
            if self.chk_melodi.isChecked() and self.chk_service.isChecked():
                opts.append(t("wizard.summary.opt_service"))
            if self.chk_melodi.isChecked() and not self.chk_venv.isChecked() and not self.chk_service.isChecked():
                opts.append(t("wizard.summary.opt_files_only"))
            summary_port = self.port_spin.value()

        self.summary_label.setText(
            t(
                "wizard.summary.body_mode",
                target=target_txt,
                mode=mode_txt,
                instance=self.instance_name_edit.text().strip() or "MELODI ERP",
                port=summary_port,
                source=src_txt,
                dest=self.dest_edit.text().strip() or "/opt/melodi",
                components=", ".join(opts),
            )
        )

    def showEvent(self, event):
        super().showEvent(event)
        if self._install_completed and not self._is_running:
            self.reset_wizard()

    def reset_wizard(self) -> None:
        """Réinitialise complètement l'assistant pour préparer une nouvelle installation."""
        self._step = 0
        self._is_running = False
        self._install_completed = False
        self._current_task = None
        self._last_install_dir = None
        self._target_state = "not_tested"
        self._docker_checked = False
        self._docker_available = False
        self._docker_version = ""

        # Étape 0 : Cible
        self._refresh_target_combo()
        self._render_target_pill()

        # Étape 1 : Source & instance
        self.rb_folder.setChecked(True)
        self._on_source_changed()
        self.source_edit.clear()
        self.url_edit.clear()
        self.source_hint.setText("")

        default_dir = "C:\\melodi" if os.name == "nt" else ("~/melodi" if sys.platform == "darwin" else "/opt/melodi")
        for widget, val in (
            (self.instance_name_edit, "MELODI ERP"),
            (self.service_name_edit, "melodi"),
            (self.dest_edit, default_dir),
        ):
            widget.blockSignals(True)
            widget.setText(val)
            widget.blockSignals(False)

        # Étape 2 : Mode & composants
        self.rb_mode_native.setChecked(True)
        self.rb_mode_docker.setEnabled(False)
        self._render_docker_pill()

        self.chk_melodi.setChecked(True)
        self.chk_pg.setChecked(True)
        self.chk_redis.setChecked(False)
        self.chk_venv.setChecked(True)
        self.chk_service.setChecked(True)

        self.native_db_name_edit.setText("melodi")
        self.native_db_user_edit.setText("melodi")
        self.docker_network_edit.clear()
        self.docker_melodi_container_edit.setText("melodi")
        self.chk_docker_force_rebuild.setChecked(False)
        self.docker_image_status_pill.set_status(t("wizard.comp.docker_image_not_checked"), "muted")
        self.docker_pg_container_edit.setText("melodi_postgres")
        self.docker_db_name_edit.setText("melodi")
        self.docker_db_user_edit.setText("melodi")
        self.docker_redis_container_edit.setText("melodi_redis")

        for pwd_edit, confirm_edit, _, toggle_btn, _ in self._pwd_controls:
            pwd_edit.clear()
            confirm_edit.clear()
            toggle_btn.setChecked(False)

        self._set_avail_pills(t("status.not_tested"), "muted")
        self.comp_hint.setText("")
        self._suggest_instance_defaults()
        self._update_options_visibility()

        # Étape 3 & 4 : Résumé & Progression
        self.summary_label.setText("")
        self.progress_bar.setValue(0)
        self.progress_pct.setText("0%")
        self.progress_title.setText(t("wizard.progress.running"))
        self.checklist.set_tasks([])
        self.detail_logs.clear()
        self.detail_logs.setVisible(False)
        self.details_btn.setText(t("wizard.progress.show_details"))
        self.details_btn.setIcon(load_svg_icon("chevron-right", "#94a3b8", 15))
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setVisible(True)
        self.done_export_btn.setVisible(False)
        self.new_install_btn.setVisible(False)
        self.goto_services_btn.setVisible(False)

        self._update_step_ui()

    def _go_prev(self):
        if self._step > 0 and not self._is_running:
            self._step -= 1
            self._update_step_ui()

    def _go_next(self):
        if not self._validate_current_step():
            return
        if self._step == 2:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    self._go_next_after_check()
                    return
            except RuntimeError:
                pass
        if self._step < 3:
            self._step += 1
            self._update_step_ui()
        elif self._step == 3:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    self._start_after_check()
                    return
            except RuntimeError:
                pass
            self._step = 4
            self._update_step_ui()
            self._start_installation()

    @asyncSlot()
    async def _go_next_after_check(self):
        if await self._check_target_availability():
            self._step += 1
            self._update_step_ui()
        else:
            msg = self.comp_hint.text().strip()
            if msg:
                self.ctx.show_toast(msg, "error")

    @asyncSlot()
    async def _start_after_check(self):
        """Vérifie une dernière fois la disponibilité des ports (hôte et Docker) avant de lancer l'installation."""
        self.next_btn.setEnabled(False)
        ok = False
        try:
            ok = await self._check_target_availability()
        finally:
            self.next_btn.setEnabled(True)
        if ok:
            inst_name = self.instance_name_edit.text().strip() or "MELODI ERP"
            target_name = self.ctx.current_server.get("name", self.ctx.current_server_id)
            if not confirm_critical_action(
                self,
                self.ctx,
                title=t("confirm.install_title"),
                message=t("confirm.install_body", name=inst_name, target=target_name),
                target=f"{inst_name} @ {target_name}",
                require_password=False,
            ):
                self.ctx.record_audit("install.start", target=inst_name, status="cancelled")
                return
            self.ctx.record_audit("install.start", target=inst_name, status="success")
            self._step = 4
            self._update_step_ui()
            self._start_installation()
        else:
            msg = self.comp_hint.text().strip() or t("services.err_port_busy", port="?")
            self.ctx.show_toast(msg, "error")
            self._step = 2
            self._update_step_ui()

    def _cancel_install(self):
        if self._current_task:
            self._current_task.cancel()
            self.detail_logs.append_line(t("wizard.progress.cancel_requested"))
            self.cancel_btn.setEnabled(False)

    async def _prepare_source_kwargs(self, executor, task: TaskProgress, is_win: bool) -> dict:
        kwargs: dict = {}
        if self.rb_folder.isChecked():
            sp = self.source_edit.text().strip()
            if os.path.isdir(sp):
                kwargs["source_dir"] = sp
            elif os.path.isfile(sp):
                if executor.name != "Localhost":
                    task.update(20, t("wizard.uploading_zip"))
                    remote_zip = (
                        f"C:\\Windows\\Temp\\{os.path.basename(sp)}"
                        if is_win
                        else f"/tmp/{os.path.basename(sp)}"
                    )
                    ok_up, err_up = await executor.upload_file(sp, remote_zip)
                    if not ok_up:
                        raise RuntimeError(t("wizard.err.upload", error=err_up))
                    kwargs["zip_path"] = remote_zip
                else:
                    kwargs["zip_path"] = sp
        else:
            kwargs["url"] = self.url_edit.text().strip()
            kwargs["source_type"] = "url"
        return kwargs

    @asyncSlot()
    async def _start_installation(self):
        self._is_running = True
        self._install_completed = False
        self.goto_services_btn.setVisible(False)
        self.new_install_btn.setVisible(False)
        self.done_export_btn.setVisible(False)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setVisible(True)
        self.detail_logs.clear()
        self.progress_bar.setValue(0)
        self.progress_pct.setText("0%")
        self.progress_title.setText(t("wizard.progress.running"))

        is_docker = self.rb_mode_docker.isChecked()
        has_melodi = self.chk_melodi.isChecked()
        has_pg = self.chk_pg.isChecked()
        has_redis = self.chk_redis.isChecked()

        tasks_def = [("connect", "wizard.task.connect")]
        if is_docker:
            tasks_def.append(("melodi", "wizard.task.melodi"))
            tasks_def.append(("docker_env", "wizard.task.docker_env"))
            tasks_def.append(("docker_up", "wizard.task.docker_up"))
        else:
            if has_pg:
                tasks_def.append(("pg", "wizard.task.pg"))
            if has_redis:
                tasks_def.append(("redis", "wizard.task.redis"))
            if has_melodi:
                tasks_def.append(("melodi", "wizard.task.melodi"))
                if self.chk_venv.isChecked():
                    tasks_def.append(("venv", "wizard.task.venv"))
                if self.chk_service.isChecked():
                    tasks_def.append(("service", "wizard.task.service"))
        self.checklist.set_tasks(tasks_def)

        executor = self.ctx.executor
        task = TaskProgress("install", "MELODI Install", executor.name)
        self._current_task = task

        orig_update = task.update
        orig_log = task.append_log

        def _on_update(pct: int, desc: str):
            orig_update(pct, desc)
            self.progress_bar.setValue(pct)
            self.progress_pct.setText(f"{pct}%")
            self.progress_title.setText(desc)
            self.detail_logs.append_line(f"[{pct}%] {desc}")
            self.ctx.emit_log(f"[{pct}%] {desc}")

        def _on_log(text: str):
            orig_log(text)
            self.detail_logs.append_line(text)
            self.ctx.emit_log(text)

        task.update = _on_update
        task.append_log = _on_log

        try:
            self.checklist.set_state("connect", "running")
            if hasattr(executor, "connect"):
                ok = await executor.connect()
                if not ok:
                    self.checklist.set_state("connect", "error", t("wizard.err.conn_refused"))
                    raise RuntimeError(t("wizard.err.conn_failed", name=executor.name))
            self.checklist.set_state("connect", "success")

            is_win = await executor.is_windows()
            inst_name = self.instance_name_edit.text().strip() or "MELODI ERP"
            svc_name = self.service_name_edit.text().strip() or slugify_service_name(inst_name)
            default_dest = f"C:\\{svc_name}" if is_win else f"/opt/{svc_name}"
            dest_dir = self.dest_edit.text().strip() or default_dest

            if is_docker:
                # 1. Déployer le dossier source MELODI (contenant les docker-compose*.yml)
                self.checklist.set_state("melodi", "running")
                src_kwargs = await self._prepare_source_kwargs(executor, task, is_win)
                src_kwargs["destination_dir"] = dest_dir
                src_kwargs["deploy_only"] = True
                melodi_installer = MelodiInstaller()
                if src_kwargs.get("source_dir"):
                    final_dir = await melodi_installer.deploy_source_folder(
                        executor, task, src_kwargs["source_dir"], dest_dir
                    )
                else:
                    final_dir = await melodi_installer.deploy_archive(executor, task, **src_kwargs)
                if not final_dir or task.is_failed():
                    self.checklist.set_state("melodi", "error")
                    raise RuntimeError(task.error or t("wizard.err.melodi_failed"))
                self.checklist.set_state("melodi", "success")
                self._last_install_dir = final_dir

                # 2. Générer .env et lancer les fichiers docker-compose sélectionnés
                env_cfg = self._collect_docker_env_config()
                docker_project_name = compose_project_name_from_dir(final_dir)
                env_cfg["COMPOSE_PROJECT_NAME"] = docker_project_name
                await DockerComposeInstaller().install(
                    executor,
                    task,
                    app_dir=final_dir,
                    project_name=docker_project_name,
                    install_melodi=has_melodi,
                    install_pg=has_pg,
                    install_redis=has_redis,
                    force_rebuild=self.chk_docker_force_rebuild.isChecked(),
                    env_config=env_cfg,
                    on_step_done=self.checklist.set_state,
                )
                if task.is_failed():
                    raise RuntimeError(task.error or t("wizard.err.docker_failed"))

                # 3. Enregistrer chaque composant Docker dans InstanceManager
                if has_pg:
                    pg_c = env_cfg["POSTGRES_CONTAINER_NAME"]
                    pg_p = int(env_cfg["POSTGRES_PORT"])
                    self.ctx.instance_manager.add_or_update_instance(
                        server_id=self.ctx.current_server_id,
                        name=f"PostgreSQL ({pg_c})",
                        port=pg_p,
                        install_dir=final_dir,
                        service_name=pg_c,
                        kind="postgresql",
                        deployment_mode="docker",
                        container_name=pg_c,
                        docker_compose_file=COMPOSE_FILES["postgresql"],
                        docker_project_name=docker_project_name,
                    )
                if has_redis:
                    r_c = env_cfg["REDIS_CONTAINER_NAME"]
                    r_p = int(env_cfg["REDIS_PORT"])
                    self.ctx.instance_manager.add_or_update_instance(
                        server_id=self.ctx.current_server_id,
                        name=f"Redis ({r_c})",
                        port=r_p,
                        install_dir=final_dir,
                        service_name=r_c,
                        kind="redis",
                        deployment_mode="docker",
                        container_name=r_c,
                        docker_compose_file=COMPOSE_FILES["redis"],
                        docker_project_name=docker_project_name,
                    )
                if has_melodi:
                    m_c = env_cfg["MELODI_CONTAINER_NAME"]
                    m_p = int(env_cfg["MELODI_PORT"])
                    self.ctx.instance_manager.add_or_update_instance(
                        server_id=self.ctx.current_server_id,
                        name=inst_name,
                        port=m_p,
                        install_dir=final_dir,
                        service_name=m_c,
                        kind="melodi",
                        pg_port=int(env_cfg["POSTGRES_PORT"]) if has_pg else None,
                        pg_service_name=env_cfg["POSTGRES_CONTAINER_NAME"] if has_pg else None,
                        redis_port=int(env_cfg["REDIS_PORT"]) if has_redis else None,
                        redis_service_name=env_cfg["REDIS_CONTAINER_NAME"] if has_redis else None,
                        deployment_mode="docker",
                        container_name=m_c,
                        docker_compose_file=COMPOSE_FILES["melodi"],
                        docker_project_name=docker_project_name,
                    )
            else:
                pg_port = self.pg_port_spin.value()
                pg_svc_name = slugify_pg_service_name(pg_port)
                if has_pg:
                    self.checklist.set_state("pg", "running")
                    pg_data_dir = (
                        f"C:\\postgresql-{pg_port}\\data"
                        if is_win
                        else (f"/var/lib/postgresql/melodi-{pg_port}" if pg_port != 5432 else "/var/lib/postgresql")
                    )
                    await PostgreSQLInstaller().install(
                        executor,
                        task,
                        port=pg_port,
                        service_name=pg_svc_name,
                        data_dir=pg_data_dir,
                        db_name=self.native_db_name_edit.text().strip() or "melodi",
                        db_user=self.native_db_user_edit.text().strip() or "melodi",
                        db_password=self.native_db_password_edit.text().strip() or None,
                    )
                    if task.is_failed():
                        self.checklist.set_state("pg", "error")
                        raise RuntimeError(task.error or t("wizard.err.pg_failed"))
                    self.ctx.instance_manager.add_or_update_instance(
                        server_id=self.ctx.current_server_id,
                        name=f"PostgreSQL {pg_port}",
                        port=pg_port,
                        install_dir=pg_data_dir,
                        service_name=pg_svc_name,
                        kind="postgresql",
                        deployment_mode="native",
                    )
                    self.checklist.set_state("pg", "success")

                redis_port = self.redis_port_spin.value()
                redis_svc_name = slugify_redis_service_name(redis_port)
                if has_redis:
                    self.checklist.set_state("redis", "running")
                    redis_data_dir = (
                        f"C:\\redis-{redis_port}"
                        if is_win
                        else (f"/var/lib/redis/melodi-{redis_port}" if redis_port != 6379 else "/var/lib/redis")
                    )
                    await RedisInstaller().install(
                        executor,
                        task,
                        port=redis_port,
                        service_name=redis_svc_name,
                        data_dir=redis_data_dir,
                        redis_password=self.native_redis_password_edit.text().strip() or None,
                    )
                    if task.is_failed():
                        self.checklist.set_state("redis", "error")
                        raise RuntimeError(task.error or t("wizard.err.redis_failed"))
                    self.ctx.instance_manager.add_or_update_instance(
                        server_id=self.ctx.current_server_id,
                        name=f"Redis {redis_port}",
                        port=redis_port,
                        install_dir=redis_data_dir,
                        service_name=redis_svc_name,
                        kind="redis",
                        deployment_mode="native",
                    )
                    self.checklist.set_state("redis", "success")

                if has_melodi:
                    self.checklist.set_state("melodi", "running")
                    port = self.port_spin.value()
                    setup_venv = self.chk_venv.isChecked()
                    setup_service = self.chk_service.isChecked()

                    kwargs = await self._prepare_source_kwargs(executor, task, is_win)
                    kwargs.update({
                        "destination_dir": dest_dir,
                        "service_name": svc_name,
                        "port": port,
                        "pg_service_name": pg_svc_name,
                        "pg_port": pg_port,
                        "redis_port": redis_port,
                        "setup_venv": setup_venv,
                        "setup_service": setup_service,
                        "deploy_only": not setup_venv and not setup_service,
                        "on_step_done": self.checklist.set_state,
                    })

                    await MelodiInstaller().install(executor, task, **kwargs)
                    if task.is_failed():
                        self.checklist.set_state("melodi", "error")
                        raise RuntimeError(task.error or t("wizard.err.melodi_failed"))
                    self.checklist.set_state("melodi", "success")
                    self._last_install_dir = dest_dir

                    self.ctx.instance_manager.add_or_update_instance(
                        server_id=self.ctx.current_server_id,
                        name=inst_name,
                        port=port,
                        install_dir=dest_dir,
                        service_name=svc_name,
                        kind="melodi",
                        pg_port=pg_port if has_pg else None,
                        pg_service_name=pg_svc_name if has_pg else None,
                        redis_port=redis_port if has_redis else None,
                        redis_service_name=redis_svc_name if has_redis else None,
                        deployment_mode="native",
                    )

            self.ctx.instances_updated.emit()
            self.ctx.record_audit(
                "install.complete",
                target=self.instance_name_edit.text().strip() or "MELODI ERP",
                status="success",
            )

            self._install_completed = True
            self.progress_bar.setValue(100)
            self.progress_pct.setText("100%")
            self.progress_title.setText(t("wizard.done_title"))
            self.cancel_btn.setVisible(False)
            self.done_export_btn.setVisible(True)
            self.new_install_btn.setVisible(True)
            self.goto_services_btn.setVisible(True)
            self.back_btn.setVisible(False)
            self.ctx.show_toast(t("wizard.done_toast"), "success")

        except Exception as exc:
            self.ctx.record_audit(
                "install.complete",
                target=self.instance_name_edit.text().strip() or "MELODI ERP",
                status="failed",
                details=str(exc),
            )
            self._install_completed = False
            self.progress_title.setText(t("wizard.failed_title", error=exc))
            self.detail_logs.append_line(f"❌ {exc}")
            self.cancel_btn.setVisible(False)
            self.new_install_btn.setVisible(True)
            self.back_btn.setVisible(True)
            self.ctx.show_toast(t("wizard.failed_toast", error=exc), "error")
        finally:
            self._is_running = False
            self._current_task = None
