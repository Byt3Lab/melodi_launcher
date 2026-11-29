"""
PostgreSQLInstaller: Automated installer for PostgreSQL.
Supports standard system PostgreSQL (port 5432) and isolated multi-port PostgreSQL instances.
"""

import base64
import re
import shlex
from app.core.instance_manager import slugify_pg_service_name
from app.i18n import t
from app.installers.base import BaseInstaller
from app.remote.executor import Executor
from app.core.task_manager import TaskProgress
from app.system.package_manager import PackageManager
from app.system.systemd_manager import SystemdManager

PG_SYSTEMD_UNIT_TEMPLATE = """[Unit]
Description=PostgreSQL Isolated Instance ({service_name} on port {port})
After=network.target

[Service]
Type=simple
User=postgres
Group=postgres
ExecStart={pg_bin}/postgres -D {data_dir} -p {port}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


class PostgreSQLInstaller(BaseInstaller):
    def __init__(self):
        super().__init__(name="postgresql", display_name="PostgreSQL Database")

    async def install(self, executor: Executor, task: TaskProgress, **kwargs):
        port = int(kwargs.get("port") or 5432)
        service_name = kwargs.get("service_name") or slugify_pg_service_name(port)
        data_dir = kwargs.get("data_dir")
        db_name = (kwargs.get("db_name") or "").strip() or None
        db_user = (kwargs.get("db_user") or "").strip() or None
        db_password = (kwargs.get("db_password") or "").strip() or None
        if await executor.is_windows():
            await self._install_windows(
                executor, task,
                port=port, service_name=service_name, data_dir=data_dir,
                db_name=db_name, db_user=db_user, db_password=db_password,
            )
        elif await executor.is_macos():
            await self._install_macos(
                executor, task,
                port=port, service_name=service_name, data_dir=data_dir,
                db_name=db_name, db_user=db_user, db_password=db_password,
            )
        else:
            await self._install_native(
                executor, task,
                port=port, service_name=service_name, data_dir=data_dir,
                db_name=db_name, db_user=db_user, db_password=db_password,
            )

    @staticmethod
    def _build_pg_init_sql(db_user: str | None, db_password: str | None) -> str:
        """Construit le script SQL sécurisé pour créer ou mettre à jour le rôle PostgreSQL."""
        if not db_user or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", db_user):
            return ""
        pwd_clause = ""
        if db_password:
            safe_pwd = db_password.replace("'", "''")
            pwd_clause = f" PASSWORD '{safe_pwd}'"
        return (
            "DO $$\nBEGIN\n"
            f"  IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '{db_user}') THEN\n"
            f'    CREATE ROLE "{db_user}" LOGIN{pwd_clause};\n'
            "  ELSE\n"
            f'    ALTER ROLE "{db_user}" WITH LOGIN{pwd_clause};\n'
            "  END IF;\n"
            "END\n$$;\n"
        )

    async def _configure_db_linux(
        self,
        executor: Executor,
        task: TaskProgress,
        port: int,
        db_name: str | None,
        db_user: str | None,
        db_password: str | None,
    ) -> bool:
        if not db_name and not db_user:
            return True
        task.update(42, t("installer.pg.configuring_db", db=db_name or "melodi", user=db_user or "postgres"))
        if db_user:
            role_sql = self._build_pg_init_sql(db_user, db_password)
            if role_sql:
                b64 = base64.b64encode(role_sql.encode("utf-8")).decode("ascii")
                cmd = f"printf '%s' {shlex.quote(b64)} | base64 -d | su - postgres -c 'psql -p {int(port)} -v ON_ERROR_STOP=1'"
                code, _, stderr = await executor.run_sudo(cmd, on_output=task.append_log)
                if code != 0:
                    task.fail(t("installer.pg.db_config_failed", error=stderr.strip()))
                    return False

        if db_name and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", db_name):
            owner_clause = f' OWNER "{db_user}"' if (db_user and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", db_user)) else ""
            create_sql = f'CREATE DATABASE "{db_name}"{owner_clause};'
            check_cmd = (
                f"su - postgres -c \"psql -p {int(port)} -tAc \\\"SELECT 1 FROM pg_database WHERE datname='{db_name}'\\\"\""
            )
            c_chk, out_chk, _ = await executor.run_sudo(check_cmd)
            if c_chk == 0 and out_chk.strip() != "1":
                b64_db = base64.b64encode(create_sql.encode("utf-8")).decode("ascii")
                cmd_db = f"printf '%s' {shlex.quote(b64_db)} | base64 -d | su - postgres -c 'psql -p {int(port)} -v ON_ERROR_STOP=1'"
                code2, _, stderr2 = await executor.run_sudo(cmd_db, on_output=task.append_log)
                if code2 != 0:
                    task.fail(t("installer.pg.db_config_failed", error=stderr2.strip()))
                    return False
        return True

    async def _install_native(
        self,
        executor: Executor,
        task: TaskProgress,
        port: int = 5432,
        service_name: str = "postgresql",
        data_dir: str | None = None,
        db_name: str | None = None,
        db_user: str | None = None,
        db_password: str | None = None,
    ):
        task.update(10, t("installer.pg.checking"))
        if not await PackageManager.is_installed(executor, "postgresql"):
            task.update(20, t("installer.pg.installing"))
            res = await PackageManager.install(executor, "postgresql postgresql-contrib", on_output=task.append_log)
            if not res["success"]:
                task.fail(t("installer.pg.apt_failed", error=res.get("stderr", "")))
                return

        if port == 5432 and service_name == "postgresql":
            task.update(35, t("installer.pg.starting"))
            start_res = await SystemdManager.start(executor, "postgresql", on_output=task.append_log)
            if not start_res["success"]:
                task.fail(start_res["message"])
                return
            if not await self._configure_db_linux(executor, task, port, db_name, db_user, db_password):
                return
            task.complete(t("installer.pg.done"))
            return

        # Instance PostgreSQL isolée sur un port dédié
        target_data = data_dir or f"/var/lib/postgresql/melodi-{port}"
        code_bin, out_bin, _ = await executor.run("dirname $(ls /usr/lib/postgresql/*/bin/postgres 2>/dev/null | sort -V | tail -n 1)")
        pg_bin = out_bin.strip() if code_bin == 0 and out_bin.strip() else "/usr/bin"

        task.update(25, f"Initialisation du cluster PostgreSQL ({target_data}, port {port})...")
        init_cmd = (
            f"mkdir -p {shlex.quote(target_data)} && "
            f"chown -R postgres:postgres {shlex.quote(target_data)} && "
            f"(test -f {shlex.quote(target_data)}/PG_VERSION || "
            f"su - postgres -c '{pg_bin}/initdb -D {target_data}') && "
            f"grep -q '^port =' {shlex.quote(target_data)}/postgresql.conf "
            f"&& sed -i 's/^port =.*/port = {port}/' {shlex.quote(target_data)}/postgresql.conf "
            f"|| echo 'port = {port}' >> {shlex.quote(target_data)}/postgresql.conf"
        )
        code, _, stderr = await executor.run_sudo(init_cmd, on_output=task.append_log)
        if code != 0:
            task.fail(f"Échec initialisation PostgreSQL ({port}) : {stderr.strip()}")
            return

        task.update(35, t("installer.pg.starting"))
        unit_content = PG_SYSTEMD_UNIT_TEMPLATE.format(
            service_name=service_name,
            port=port,
            pg_bin=pg_bin,
            data_dir=target_data,
        )
        escaped_unit = unit_content.replace('"', '\\"')
        unit_cmd = (
            f'echo "{escaped_unit}" | tee /etc/systemd/system/{shlex.quote(service_name)}.service > /dev/null && '
            f"systemctl daemon-reload && systemctl enable --now {shlex.quote(service_name)}"
        )
        code, _, stderr = await executor.run_sudo(unit_cmd, on_output=task.append_log)
        if code != 0:
            task.fail(t("systemd.start_failed", name=service_name, error=stderr.strip()))
            return

        if not await self._configure_db_linux(executor, task, port, db_name, db_user, db_password):
            return

        task.complete(t("installer.pg.done"))

    async def _configure_db_macos(
        self,
        executor: Executor,
        task: TaskProgress,
        port: int,
        pg_bin: str,
        db_name: str | None,
        db_user: str | None,
        db_password: str | None,
    ) -> bool:
        if not db_name and not db_user:
            return True
        task.update(42, t("installer.pg.configuring_db", db=db_name or "melodi", user=db_user or "postgres"))
        psql_bin = f"{pg_bin}/psql" if pg_bin else "psql"
        if db_user:
            role_sql = self._build_pg_init_sql(db_user, db_password)
            if role_sql:
                b64 = base64.b64encode(role_sql.encode("utf-8")).decode("ascii")
                cmd = f"printf '%s' {shlex.quote(b64)} | base64 -D | {shlex.quote(psql_bin)} -d postgres -p {int(port)} -v ON_ERROR_STOP=1"
                code, _, stderr = await executor.run(cmd, on_output=task.append_log)
                if code != 0:
                    task.fail(t("installer.pg.db_config_failed", error=stderr.strip()))
                    return False

        if db_name and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", db_name):
            owner_clause = f' OWNER "{db_user}"' if (db_user and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", db_user)) else ""
            create_sql = f'CREATE DATABASE "{db_name}"{owner_clause};'
            check_cmd = f"{shlex.quote(psql_bin)} -d postgres -p {int(port)} -tAc \"SELECT 1 FROM pg_database WHERE datname='{db_name}'\""
            c_chk, out_chk, _ = await executor.run(check_cmd)
            if c_chk == 0 and out_chk.strip() != "1":
                b64_db = base64.b64encode(create_sql.encode("utf-8")).decode("ascii")
                cmd_db = f"printf '%s' {shlex.quote(b64_db)} | base64 -D | {shlex.quote(psql_bin)} -d postgres -p {int(port)} -v ON_ERROR_STOP=1"
                code2, _, stderr2 = await executor.run(cmd_db, on_output=task.append_log)
                if code2 != 0:
                    task.fail(t("installer.pg.db_config_failed", error=stderr2.strip()))
                    return False
        return True

    async def _install_macos(
        self,
        executor: Executor,
        task: TaskProgress,
        port: int = 5432,
        service_name: str = "postgresql",
        data_dir: str | None = None,
        db_name: str | None = None,
        db_user: str | None = None,
        db_password: str | None = None,
    ):
        task.update(10, t("installer.pg.checking"))
        if not await PackageManager.is_installed(executor, "postgresql"):
            task.update(20, t("installer.pg.installing"))
            res = await PackageManager.install(executor, "postgresql", on_output=task.append_log)
            if not res["success"]:
                task.fail(t("installer.pg.apt_failed", error=res.get("stderr", "")))
                return

        c_bin, o_bin, _ = await executor.run(
            "dirname $(ls /opt/homebrew/opt/postgresql*/bin/postgres /usr/local/opt/postgresql*/bin/postgres 2>/dev/null | tail -n 1)"
        )
        pg_bin = o_bin.strip() if c_bin == 0 and o_bin.strip() else "/opt/homebrew/opt/postgresql@16/bin"

        if port == 5432 and service_name == "postgresql":
            task.update(35, t("installer.pg.starting"))
            start_res = await SystemdManager.start(executor, "postgresql", on_output=task.append_log)
            if not start_res["success"]:
                task.fail(start_res["message"])
                return
            if not await self._configure_db_macos(executor, task, port, pg_bin, db_name, db_user, db_password):
                return
            task.complete(t("installer.pg.done"))
            return

        # Instance PostgreSQL isolée sur macOS (LaunchAgent)
        c_h, o_h, _ = await executor.run("echo $HOME")
        home = o_h.strip() if c_h == 0 and o_h.strip() else "/tmp"
        target_data = data_dir or f"{home}/Library/Application Support/melodi-postgres-{port}"
        init_cmd = (
            f"mkdir -p {shlex.quote(target_data)} && "
            f"(test -f {shlex.quote(target_data)}/PG_VERSION || {shlex.quote(pg_bin)}/initdb -D {shlex.quote(target_data)}) && "
            f"grep -q '^port =' {shlex.quote(target_data)}/postgresql.conf "
            f"&& sed -i '' 's/^port =.*/port = {port}/' {shlex.quote(target_data)}/postgresql.conf "
            f"|| echo 'port = {port}' >> {shlex.quote(target_data)}/postgresql.conf"
        )
        code, _, stderr = await executor.run(init_cmd, on_output=task.append_log)
        if code != 0:
            task.fail(f"Échec initialisation PostgreSQL ({port}) : {stderr.strip()}")
            return

        task.update(35, t("installer.pg.starting"))
        plist_dir = f"{home}/Library/LaunchAgents"
        log_dir = f"{home}/Library/Logs/melodi"
        plist_path = f"{plist_dir}/com.melodi.{service_name}.plist"
        plist_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f"<key>Label</key><string>com.melodi.{service_name}</string>\n"
            "<key>ProgramArguments</key><array>\n"
            f"<string>{pg_bin}/postgres</string><string>-D</string><string>{target_data}</string><string>-p</string><string>{port}</string>\n"
            "</array>\n"
            "<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>\n"
            f"<key>StandardOutPath</key><string>{log_dir}/{service_name}.log</string>\n"
            f"<key>StandardErrorPath</key><string>{log_dir}/{service_name}.log</string>\n"
            "</dict></plist>\n"
        )
        b64 = base64.b64encode(plist_xml.encode("utf-8")).decode("ascii")
        cmd_plist = (
            f"mkdir -p {shlex.quote(plist_dir)} {shlex.quote(log_dir)} && "
            f"printf '%s' {shlex.quote(b64)} | base64 -D > {shlex.quote(plist_path)} && "
            f"(launchctl unload {shlex.quote(plist_path)} 2>/dev/null || true) && "
            f"launchctl load -w {shlex.quote(plist_path)}"
        )
        code2, _, stderr2 = await executor.run(cmd_plist, on_output=task.append_log)
        if code2 != 0:
            task.fail(t("systemd.start_failed", name=service_name, error=stderr2.strip()))
            return

        if not await self._configure_db_macos(executor, task, port, pg_bin, db_name, db_user, db_password):
            return
        task.complete(t("installer.pg.done"))

    async def _install_windows(
        self,
        executor: Executor,
        task: TaskProgress,
        port: int = 5432,
        service_name: str = "postgresql",
        data_dir: str | None = None,
        db_name: str | None = None,
        db_user: str | None = None,
        db_password: str | None = None,
    ):
        task.update(10, t("installer.pg.checking"))
        if not await PackageManager.is_installed(executor, "postgresql"):
            task.update(20, t("installer.pg.installing"))
            res = await PackageManager.install(executor, "postgresql postgresql-contrib", on_output=task.append_log)
            if not res["success"]:
                task.fail(t("installer.pg.apt_failed", error=res.get("stderr", "")))
                return

        if port == 5432 and service_name == "postgresql":
            task.update(35, t("installer.pg.starting"))
            start_res = await SystemdManager.start(executor, "postgresql", on_output=task.append_log)
            if not start_res["success"]:
                task.fail(start_res["message"])
                return
            task.complete(t("installer.pg.done"))
            return

        target_data = data_dir or f"C:\\postgresql-{port}\\data"
        ps_cmd = (
            f'powershell -NoProfile -Command "'
            f"$bin = (Get-ChildItem 'C:\\Program Files\\PostgreSQL\\*\\bin\\pg_ctl.exe' | Select-Object -Last 1).DirectoryName; "
            f"if (-not (Test-Path '{target_data}\\PG_VERSION')) {{ "
            f"New-Item -ItemType Directory -Force -Path '{target_data}' | Out-Null; "
            f"& \\\"$bin\\initdb.exe\\\" -D '{target_data}' -U postgres }}; "
            f"Add-Content -Path '{target_data}\\postgresql.conf' -Value 'port = {port}'; "
            f"& \\\"$bin\\pg_ctl.exe\\\" register -N '{service_name}' -D '{target_data}'; "
            f"Start-Service -Name '{service_name}'\""
        )
        code, _, stderr = await executor.run(ps_cmd, on_output=task.append_log)
        if code != 0:
            task.fail(t("systemd.start_failed", name=service_name, error=stderr.strip()))
            return
        task.complete(t("installer.pg.done"))

    async def update_native(self, executor: Executor, task: TaskProgress, service_name: str = "postgresql") -> None:
        """Met à jour le paquet PostgreSQL natif puis redémarre le service."""
        task.update(20, t("installer.pg.upgrading"))
        res = await PackageManager.upgrade(executor, "postgresql", on_output=task.append_log)
        if not res["success"]:
            task.fail(res["message"])
            return
        task.update(75, t("installer.pg.restarting", name=service_name))
        restart_res = await SystemdManager.restart(executor, service_name, on_output=task.append_log)
        if not restart_res["success"]:
            task.fail(restart_res["message"])
            return
        task.complete(t("installer.pg.update_done", name=service_name))
