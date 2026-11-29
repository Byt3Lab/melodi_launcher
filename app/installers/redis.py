"""
RedisInstaller: Automated installer for Redis In-Memory Data Store.
Supports standard system Redis (port 6379) and isolated multi-port Redis instances.
"""

import base64
import shlex
from app.core.instance_manager import slugify_redis_service_name
from app.i18n import t
from app.installers.base import BaseInstaller
from app.remote.executor import Executor
from app.core.task_manager import TaskProgress
from app.system.package_manager import PackageManager
from app.system.systemd_manager import SystemdManager

REDIS_CONF_TEMPLATE = """bind 127.0.0.1 ::1
port {port}
dir {data_dir}
appendonly yes
daemonize no
supervised no
"""

REDIS_SYSTEMD_UNIT_TEMPLATE = """[Unit]
Description=Redis Isolated Instance ({service_name} on port {port})
After=network.target

[Service]
Type=simple
User=redis
Group=redis
ExecStart={redis_bin} {conf_path}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


class RedisInstaller(BaseInstaller):
    def __init__(self):
        super().__init__(name="redis", display_name="Redis In-Memory Data Store")

    async def install(self, executor: Executor, task: TaskProgress, **kwargs):
        port = int(kwargs.get("port") or 6379)
        service_name = kwargs.get("service_name") or slugify_redis_service_name(port)
        data_dir = kwargs.get("data_dir")
        redis_password = (kwargs.get("redis_password") or "").strip() or None
        if await executor.is_windows():
            await self._install_windows(
                executor, task, port=port, service_name=service_name,
                data_dir=data_dir, redis_password=redis_password,
            )
        elif await executor.is_macos():
            await self._install_macos(
                executor, task, port=port, service_name=service_name,
                data_dir=data_dir, redis_password=redis_password,
            )
        else:
            await self._install_native(
                executor, task, port=port, service_name=service_name,
                data_dir=data_dir, redis_password=redis_password,
            )

    async def _install_native(
        self,
        executor: Executor,
        task: TaskProgress,
        port: int = 6379,
        service_name: str = "redis-server",
        data_dir: str | None = None,
        redis_password: str | None = None,
    ):
        task.update(10, t("installer.redis.checking"))
        if not await PackageManager.is_installed(executor, "redis-server"):
            task.update(25, t("installer.redis.installing"))
            res = await PackageManager.install(executor, "redis-server", on_output=task.append_log)
            if not res["success"]:
                task.fail(t("installer.redis.apt_failed", error=res.get("stderr", "")))
                return

        if port == 6379 and service_name == "redis-server":
            if redis_password:
                task.update(55, t("installer.redis.configuring_auth"))
                clean_pwd = redis_password.replace("\r", "").replace("\n", "")
                line = f"requirepass {clean_pwd}\n"
                b64 = base64.b64encode(line.encode("utf-8")).decode("ascii")
                auth_cmd = (
                    "if [ -f /etc/redis/redis.conf ]; then "
                    "sed -i '/^[# ]*requirepass /d' /etc/redis/redis.conf && "
                    f"printf '%s' {shlex.quote(b64)} | base64 -d >> /etc/redis/redis.conf && "
                    "chmod 640 /etc/redis/redis.conf; fi"
                )
                code_a, _, err_a = await executor.run_sudo(auth_cmd, on_output=task.append_log)
                if code_a != 0:
                    task.fail(t("installer.redis.auth_failed", error=err_a.strip()))
                    return
                task.update(75, t("installer.redis.starting"))
                start_res = await SystemdManager.restart(executor, "redis-server", on_output=task.append_log)
            else:
                task.update(75, t("installer.redis.starting"))
                start_res = await SystemdManager.start(executor, "redis-server", on_output=task.append_log)
            if not start_res["success"]:
                task.fail(start_res["message"])
                return
            task.complete(t("installer.redis.done"))
            return

        # Instance Redis isolée sur un port dédié
        target_data = data_dir or f"/var/lib/redis/melodi-{port}"
        conf_path = f"/etc/redis/{service_name}.conf"
        code_bin, out_bin, _ = await executor.run("which redis-server")
        redis_bin = out_bin.strip() if code_bin == 0 and out_bin.strip() else "/usr/bin/redis-server"

        task.update(55, t("installer.redis.init_isolated", path=target_data, port=port))
        conf_content = REDIS_CONF_TEMPLATE.format(port=port, data_dir=target_data)
        if redis_password:
            clean_pwd = redis_password.replace("\r", "").replace("\n", "")
            conf_content += f"requirepass {clean_pwd}\n"
        b64_conf = base64.b64encode(conf_content.encode("utf-8")).decode("ascii")
        init_cmd = (
            f"mkdir -p {shlex.quote(target_data)} /etc/redis && "
            f"(id -u redis >/dev/null 2>&1 && chown -R redis:redis {shlex.quote(target_data)} || true) && "
            f"printf '%s' {shlex.quote(b64_conf)} | base64 -d | tee {shlex.quote(conf_path)} > /dev/null && "
            f"chmod 640 {shlex.quote(conf_path)}"
        )
        code, _, stderr = await executor.run_sudo(init_cmd, on_output=task.append_log)
        if code != 0:
            task.fail(t("installer.redis.init_failed", port=port, error=stderr.strip()))
            return

        task.update(75, t("installer.redis.starting"))
        unit_content = REDIS_SYSTEMD_UNIT_TEMPLATE.format(
            service_name=service_name,
            port=port,
            redis_bin=redis_bin,
            conf_path=conf_path,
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

        task.complete(t("installer.redis.done"))

    async def _install_macos(
        self,
        executor: Executor,
        task: TaskProgress,
        port: int = 6379,
        service_name: str = "redis-server",
        data_dir: str | None = None,
        redis_password: str | None = None,
    ):
        task.update(10, t("installer.redis.checking"))
        if not await PackageManager.is_installed(executor, "redis-server"):
            task.update(25, t("installer.redis.installing"))
            res = await PackageManager.install(executor, "redis-server", on_output=task.append_log)
            if not res["success"]:
                task.fail(t("installer.redis.apt_failed", error=res.get("stderr", "")))
                return

        if port == 6379 and service_name == "redis-server":
            if redis_password:
                task.update(55, t("installer.redis.configuring_auth"))
                clean_pwd = redis_password.replace("\r", "").replace("\n", "")
                line = f"requirepass {clean_pwd}\n"
                b64 = base64.b64encode(line.encode("utf-8")).decode("ascii")
                auth_cmd = (
                    'CONF="$(brew --prefix)/etc/redis.conf"; '
                    'if [ -f "$CONF" ]; then '
                    'sed -i "" "/^[# ]*requirepass /d" "$CONF" && '
                    f"printf '%s' {shlex.quote(b64)} | base64 -D >> \"$CONF\" && chmod 600 \"$CONF\"; fi"
                )
                code_a, _, err_a = await executor.run(auth_cmd, on_output=task.append_log)
                if code_a != 0:
                    task.fail(t("installer.redis.auth_failed", error=err_a.strip()))
                    return
                task.update(75, t("installer.redis.starting"))
                start_res = await SystemdManager.restart(executor, "redis-server", on_output=task.append_log)
            else:
                task.update(75, t("installer.redis.starting"))
                start_res = await SystemdManager.start(executor, "redis-server", on_output=task.append_log)
            if not start_res["success"]:
                task.fail(start_res["message"])
                return
            task.complete(t("installer.redis.done"))
            return

        # Instance Redis isolée sur macOS (LaunchAgent)
        c_h, o_h, _ = await executor.run("echo $HOME")
        home = o_h.strip() if c_h == 0 and o_h.strip() else "/tmp"
        target_data = data_dir or f"{home}/Library/Application Support/melodi-redis-{port}"
        conf_path = f"{target_data}/{service_name}.conf"
        c_bin, o_bin, _ = await executor.run("which redis-server")
        redis_bin = o_bin.strip() if c_bin == 0 and o_bin.strip() else "/opt/homebrew/bin/redis-server"

        task.update(55, t("installer.redis.init_isolated", path=target_data, port=port))
        conf_content = REDIS_CONF_TEMPLATE.format(port=port, data_dir=target_data)
        if redis_password:
            clean_pwd = redis_password.replace("\r", "").replace("\n", "")
            conf_content += f"requirepass {clean_pwd}\n"
        b64_conf = base64.b64encode(conf_content.encode("utf-8")).decode("ascii")
        init_cmd = (
            f"mkdir -p {shlex.quote(target_data)} && "
            f"printf '%s' {shlex.quote(b64_conf)} | base64 -D > {shlex.quote(conf_path)} && "
            f"chmod 600 {shlex.quote(conf_path)}"
        )
        code, _, stderr = await executor.run(init_cmd, on_output=task.append_log)
        if code != 0:
            task.fail(t("installer.redis.init_failed", port=port, error=stderr.strip()))
            return

        task.update(75, t("installer.redis.starting"))
        plist_dir = f"{home}/Library/LaunchAgents"
        log_dir = f"{home}/Library/Logs/melodi"
        plist_path = f"{plist_dir}/com.melodi.{service_name}.plist"
        plist_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f"<key>Label</key><string>com.melodi.{service_name}</string>\n"
            "<key>ProgramArguments</key><array>\n"
            f"<string>{redis_bin}</string><string>{conf_path}</string>\n"
            "</array>\n"
            "<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>\n"
            f"<key>StandardOutPath</key><string>{log_dir}/{service_name}.log</string>\n"
            f"<key>StandardErrorPath</key><string>{log_dir}/{service_name}.log</string>\n"
            "</dict></plist>\n"
        )
        b64_plist = base64.b64encode(plist_xml.encode("utf-8")).decode("ascii")
        cmd_plist = (
            f"mkdir -p {shlex.quote(plist_dir)} {shlex.quote(log_dir)} && "
            f"printf '%s' {shlex.quote(b64_plist)} | base64 -D > {shlex.quote(plist_path)} && "
            f"(launchctl unload {shlex.quote(plist_path)} 2>/dev/null || true) && "
            f"launchctl load -w {shlex.quote(plist_path)}"
        )
        code2, _, stderr2 = await executor.run(cmd_plist, on_output=task.append_log)
        if code2 != 0:
            task.fail(t("systemd.start_failed", name=service_name, error=stderr2.strip()))
            return
        task.complete(t("installer.redis.done"))

    async def _install_windows(
        self,
        executor: Executor,
        task: TaskProgress,
        port: int = 6379,
        service_name: str = "redis-server",
        data_dir: str | None = None,
        redis_password: str | None = None,
    ):
        task.update(10, t("installer.redis.checking"))
        if not await PackageManager.is_installed(executor, "redis-server"):
            task.update(25, t("installer.redis.installing"))
            res = await PackageManager.install(executor, "redis-server", on_output=task.append_log)
            if not res["success"]:
                task.fail(t("installer.redis.apt_failed", error=res.get("stderr", "")))
                return

        if port == 6379 and service_name == "redis-server":
            task.update(75, t("installer.redis.starting"))
            start_res = await SystemdManager.start(executor, "redis-server", on_output=task.append_log)
            if not start_res["success"]:
                task.fail(start_res["message"])
                return
            task.complete(t("installer.redis.done"))
            return

        target_data = data_dir or f"C:\\redis-{port}"
        ps_cmd = (
            f'powershell -NoProfile -Command "'
            f"New-Item -ItemType Directory -Force -Path '{target_data}' | Out-Null; "
            f"Set-Content -Path '{target_data}\\redis.conf' -Value 'port {port}'; "
            f"$bin = (Get-Command redis-server -ErrorAction SilentlyContinue).Source; "
            f"if (-not $bin) {{ throw 'redis-server not found' }}; "
            f"sc.exe create '{service_name}' binPath= '\\\"$bin\\\" --service-run \\\"{target_data}\\redis.conf\\\"' start= auto; "
            f"Start-Service -Name '{service_name}'\""
        )
        code, _, stderr = await executor.run(ps_cmd, on_output=task.append_log)
        if code != 0:
            task.fail(t("systemd.start_failed", name=service_name, error=stderr.strip()))
            return
        task.complete(t("installer.redis.done"))

    async def update_native(self, executor: Executor, task: TaskProgress, service_name: str = "redis-server") -> None:
        """Met à jour le paquet Redis natif puis redémarre le service."""
        task.update(20, t("installer.redis.upgrading"))
        res = await PackageManager.upgrade(executor, "redis-server", on_output=task.append_log)
        if not res["success"]:
            task.fail(res["message"])
            return
        task.update(75, t("installer.redis.restarting", name=service_name))
        restart_res = await SystemdManager.restart(executor, service_name, on_output=task.append_log)
        if not restart_res["success"]:
            task.fail(restart_res["message"])
            return
        task.complete(t("installer.redis.update_done", name=service_name))
