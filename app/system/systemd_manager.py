"""
SystemdManager: Cross-platform service management
(systemd on Linux, Services/ScheduledTasks on Windows, launchd/Homebrew services on macOS).
Supports multiple MELODI ERP instances (melodi, melodi-<slug>), PostgreSQL, and Redis.
"""

import shlex
from typing import Dict, Any, List, Optional, Callable
from app.core.instance_manager import win_task_name_for_service
from app.i18n import t
from app.remote.executor import Executor


class SystemdManager:
    @staticmethod
    def _is_melodi_service(service_name: str) -> bool:
        return service_name == "melodi" or service_name.startswith("melodi-")

    @staticmethod
    async def _win_service_pattern(service_name: str) -> str:
        low = service_name.lower()
        if "postgres" in low:
            return "postgresql*"
        if low in ("redis", "redis-server"):
            return "*redis*"
        return service_name

    @staticmethod
    def _macos_label(service_name: str) -> str:
        return f"com.melodi.{service_name}"

    @staticmethod
    def _macos_plist_path(service_name: str) -> str:
        return f"$HOME/Library/LaunchAgents/com.melodi.{service_name}.plist"

    @staticmethod
    async def _macos_brew_service(executor: Executor, service_name: str) -> Optional[str]:
        """Résout le nom du service Homebrew pour les services par défaut macOS (postgresql, redis-server)."""
        low = service_name.lower()
        if low == "postgresql":
            code, out, _ = await executor.run("brew services list 2>/dev/null | awk '/^postgresql/{print $1; exit}'", timeout=8.0)
            if code == 0 and out.strip():
                return out.strip()
            return "postgresql@16"
        if low in ("redis", "redis-server"):
            return "redis"
        return None

    @staticmethod
    async def _is_active_raw(executor: Executor, service_name: str) -> tuple[int, bool]:
        """Retourne (exit_code, is_active) avec timeout pour détecter les hôtes injoignables."""
        if await executor.is_windows():
            if SystemdManager._is_melodi_service(service_name):
                task_name = win_task_name_for_service(service_name)
                cmd = (
                    'powershell -NoProfile -Command "'
                    f"$s = Get-Service -Name '{service_name}' -ErrorAction SilentlyContinue; "
                    "if ($s -and $s.Status -eq 'Running') { 'active'; exit 0 }; "
                    f"$t = Get-ScheduledTask -TaskName '{task_name}' -ErrorAction SilentlyContinue; "
                    "if ($t -and $t.State -eq 'Running') { 'active' } else { 'inactive' }\""
                )
            else:
                pat = await SystemdManager._win_service_pattern(service_name)
                cmd = (
                    f'powershell -NoProfile -Command "'
                    f"$s = Get-Service -Name '{pat}' -ErrorAction SilentlyContinue | Where-Object {{$_.Status -eq 'Running'}}; "
                    f"if ($s) {{ 'active' }} else {{ 'inactive' }}\""
                )
            code, stdout, _ = await executor.run(cmd, timeout=8.0)
            return code, (code == 0 and stdout.strip().lower() == "active")

        if await executor.is_macos():
            brew_svc = await SystemdManager._macos_brew_service(executor, service_name)
            if brew_svc:
                code, stdout, _ = await executor.run(
                    f"brew services list 2>/dev/null | awk '$1==\"{brew_svc}\"{{print $2; exit}}'",
                    timeout=8.0,
                )
                return code, (code == 0 and stdout.strip().lower() == "started")
            label = SystemdManager._macos_label(service_name)
            code, stdout, _ = await executor.run(
                f"launchctl list {shlex.quote(label)} 2>/dev/null | grep -q '\"PID\"' && echo active || echo inactive",
                timeout=8.0,
            )
            return code, (code == 0 and stdout.strip() == "active")

        code, stdout, _ = await executor.run(f"systemctl is-active {shlex.quote(service_name)}", timeout=8.0)
        return code, (code == 0 and stdout.strip() == "active")

    @staticmethod
    async def is_active(executor: Executor, service_name: str) -> bool:
        """Vérifie si un service est actif (systemctl sous Linux, Get-Service / ScheduledTask sous Windows)."""
        _, active = await SystemdManager._is_active_raw(executor, service_name)
        return active

    @staticmethod
    async def _is_installed_raw(executor: Executor, service_name: str) -> tuple[int, bool]:
        """Retourne (exit_code, is_installed) avec timeout pour détecter les hôtes injoignables."""
        if await executor.is_windows():
            if SystemdManager._is_melodi_service(service_name):
                task_name = win_task_name_for_service(service_name)
                cmd = (
                    'powershell -NoProfile -Command "'
                    f"$s = Get-Service -Name '{service_name}' -ErrorAction SilentlyContinue; "
                    f"$t = Get-ScheduledTask -TaskName '{task_name}' -ErrorAction SilentlyContinue; "
                    "if ($s -or $t) { 'yes' } else { 'no' }\""
                )
            else:
                pat = await SystemdManager._win_service_pattern(service_name)
                cmd = (
                    f'powershell -NoProfile -Command "'
                    f"$s = Get-Service -Name '{pat}' -ErrorAction SilentlyContinue; "
                    f"if ($s) {{ 'yes' }} else {{ 'no' }}\""
                )
            code, stdout, _ = await executor.run(cmd, timeout=8.0)
            return code, (code == 0 and stdout.strip().lower() == "yes")

        if await executor.is_macos():
            brew_svc = await SystemdManager._macos_brew_service(executor, service_name)
            if brew_svc:
                code, stdout, _ = await executor.run(
                    f"brew list --formula {shlex.quote(brew_svc)} >/dev/null 2>&1 && echo yes || echo no",
                    timeout=8.0,
                )
                return code, (code == 0 and stdout.strip() == "yes")
            plist = SystemdManager._macos_plist_path(service_name)
            code, stdout, _ = await executor.run(f'test -f "{plist}" && echo yes || echo no', timeout=8.0)
            return code, (code == 0 and stdout.strip() == "yes")

        code, stdout, _ = await executor.run(
            f"systemctl list-unit-files {shlex.quote(service_name)}.service",
            timeout=8.0,
        )
        return code, (code == 0 and service_name in stdout)

    @staticmethod
    async def is_installed(executor: Executor, service_name: str) -> bool:
        """Vérifie si un service existe sur le système."""
        _, installed = await SystemdManager._is_installed_raw(executor, service_name)
        return installed

    @staticmethod
    async def get_status(executor: Executor, service_name: str) -> str:
        """Retourne 'active', 'stopped', 'not_installed' ou 'unreachable'."""
        code, active = await SystemdManager._is_active_raw(executor, service_name)
        if code == -1:
            return "unreachable"
        if active:
            return "active"
        code_inst, installed = await SystemdManager._is_installed_raw(executor, service_name)
        if code_inst == -1:
            return "unreachable"
        return "stopped" if installed else "not_installed"

    @staticmethod
    async def start(executor: Executor, service_name: str, on_output: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        """Démarre un service (systemd sous Linux, Start-Service / Start-ScheduledTask sous Windows)."""
        if await executor.is_windows():
            if SystemdManager._is_melodi_service(service_name):
                task_name = win_task_name_for_service(service_name)
                cmd = (
                    'powershell -NoProfile -Command "'
                    f"$s = Get-Service -Name '{service_name}' -ErrorAction SilentlyContinue; "
                    f"if ($s) {{ Start-Service -Name '{service_name}' }} else {{ Start-ScheduledTask -TaskName '{task_name}' }}\""
                )
            else:
                pat = await SystemdManager._win_service_pattern(service_name)
                cmd = f'powershell -NoProfile -Command "Get-Service -Name \'{pat}\' | Start-Service"'
            code, _, stderr = await executor.run(cmd, on_output=on_output)
            return {
                "success": code == 0,
                "message": t("systemd.started", name=service_name) if code == 0 else t("systemd.start_failed", name=service_name, error=stderr.strip())
            }

        if await executor.is_macos():
            brew_svc = await SystemdManager._macos_brew_service(executor, service_name)
            if brew_svc:
                code, _, stderr = await executor.run(f"brew services start {shlex.quote(brew_svc)}", on_output=on_output)
            else:
                plist = SystemdManager._macos_plist_path(service_name)
                code, _, stderr = await executor.run(f'launchctl load -w "{plist}"', on_output=on_output)
            return {
                "success": code == 0,
                "message": t("systemd.started", name=service_name) if code == 0 else t("systemd.start_failed", name=service_name, error=stderr.strip())
            }

        code, _, stderr = await executor.run_sudo(f"systemctl start {service_name}", on_output=on_output)
        return {
            "success": code == 0,
            "message": t("systemd.started", name=service_name) if code == 0 else t("systemd.start_failed", name=service_name, error=stderr.strip())
        }

    @staticmethod
    async def stop(executor: Executor, service_name: str, on_output: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        """Arrête un service (systemd sous Linux, Stop-Service / Stop-ScheduledTask sous Windows)."""
        if await executor.is_windows():
            if SystemdManager._is_melodi_service(service_name):
                task_name = win_task_name_for_service(service_name)
                cmd = (
                    'powershell -NoProfile -Command "'
                    f"$s = Get-Service -Name '{service_name}' -ErrorAction SilentlyContinue; "
                    f"if ($s) {{ Stop-Service -Name '{service_name}' -Force }} else {{ Stop-ScheduledTask -TaskName '{task_name}' }}\""
                )
            else:
                pat = await SystemdManager._win_service_pattern(service_name)
                cmd = f'powershell -NoProfile -Command "Get-Service -Name \'{pat}\' | Stop-Service -Force"'
            code, _, stderr = await executor.run(cmd, on_output=on_output)
            return {
                "success": code == 0,
                "message": t("systemd.stopped", name=service_name) if code == 0 else t("systemd.stop_failed", name=service_name, error=stderr.strip())
            }

        if await executor.is_macos():
            brew_svc = await SystemdManager._macos_brew_service(executor, service_name)
            if brew_svc:
                code, _, stderr = await executor.run(f"brew services stop {shlex.quote(brew_svc)}", on_output=on_output)
            else:
                plist = SystemdManager._macos_plist_path(service_name)
                code, _, stderr = await executor.run(f'launchctl unload -w "{plist}"', on_output=on_output)
            return {
                "success": code == 0,
                "message": t("systemd.stopped", name=service_name) if code == 0 else t("systemd.stop_failed", name=service_name, error=stderr.strip())
            }

        code, _, stderr = await executor.run_sudo(f"systemctl stop {service_name}", on_output=on_output)
        return {
            "success": code == 0,
            "message": t("systemd.stopped", name=service_name) if code == 0 else t("systemd.stop_failed", name=service_name, error=stderr.strip())
        }

    @staticmethod
    async def restart(executor: Executor, service_name: str, on_output: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        """Redémarre un service."""
        if await executor.is_windows():
            if SystemdManager._is_melodi_service(service_name):
                await SystemdManager.stop(executor, service_name, on_output=on_output)
                res = await SystemdManager.start(executor, service_name, on_output=on_output)
                return {
                    "success": res["success"],
                    "message": t("systemd.restarted", name=service_name) if res["success"] else t("systemd.restart_failed", name=service_name, error=res["message"])
                }
            pat = await SystemdManager._win_service_pattern(service_name)
            cmd = f'powershell -NoProfile -Command "Get-Service -Name \'{pat}\' | Restart-Service -Force"'
            code, _, stderr = await executor.run(cmd, on_output=on_output)
            return {
                "success": code == 0,
                "message": t("systemd.restarted", name=service_name) if code == 0 else t("systemd.restart_failed", name=service_name, error=stderr.strip())
            }

        if await executor.is_macos():
            brew_svc = await SystemdManager._macos_brew_service(executor, service_name)
            if brew_svc:
                code, _, stderr = await executor.run(f"brew services restart {shlex.quote(brew_svc)}", on_output=on_output)
            else:
                plist = SystemdManager._macos_plist_path(service_name)
                code, _, stderr = await executor.run(
                    f'launchctl unload "{plist}" 2>/dev/null || true; launchctl load -w "{plist}"',
                    on_output=on_output,
                )
            return {
                "success": code == 0,
                "message": t("systemd.restarted", name=service_name) if code == 0 else t("systemd.restart_failed", name=service_name, error=stderr.strip())
            }

        code, _, stderr = await executor.run_sudo(f"systemctl restart {service_name}", on_output=on_output)
        return {
            "success": code == 0,
            "message": t("systemd.restarted", name=service_name) if code == 0 else t("systemd.restart_failed", name=service_name, error=stderr.strip())
        }

    @staticmethod
    async def delete(executor: Executor, service_name: str, on_output: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        """Arrête, désactive et supprime un service (systemd sous Linux, Service/ScheduledTask sous Windows)."""
        if await executor.is_windows():
            if SystemdManager._is_melodi_service(service_name):
                task_name = win_task_name_for_service(service_name)
                await SystemdManager.stop(executor, service_name, on_output=on_output)
                cmd = (
                    f'powershell -NoProfile -Command "'
                    f"schtasks /Delete /TN '{task_name}' /F 2>$null; "
                    f"if (Get-Service -Name '{service_name}' -ErrorAction SilentlyContinue) {{ sc.exe delete '{service_name}' }}\""
                )
            else:
                await SystemdManager.stop(executor, service_name, on_output=on_output)
                cmd = f'sc.exe delete "{service_name}"'
            code, _, stderr = await executor.run(cmd, on_output=on_output)
            return {
                "success": code == 0,
                "message": t("systemd.deleted", name=service_name) if code == 0 else t("systemd.delete_failed", name=service_name, error=stderr.strip())
            }

        if await executor.is_macos():
            brew_svc = await SystemdManager._macos_brew_service(executor, service_name)
            if brew_svc:
                code, _, stderr = await executor.run(f"brew services stop {shlex.quote(brew_svc)}", on_output=on_output)
            else:
                plist = SystemdManager._macos_plist_path(service_name)
                code, _, stderr = await executor.run(
                    f'launchctl unload -w "{plist}" 2>/dev/null || true; rm -f "{plist}"',
                    on_output=on_output,
                )
            return {
                "success": code == 0,
                "message": t("systemd.deleted", name=service_name) if code == 0 else t("systemd.delete_failed", name=service_name, error=stderr.strip())
            }

        svc = shlex.quote(service_name)
        unit_path = shlex.quote(f"/etc/systemd/system/{service_name}.service")
        cmd = (
            f"systemctl stop {svc} 2>/dev/null || true; "
            f"systemctl disable {svc} 2>/dev/null || true; "
            f"rm -f {unit_path} && "
            f"systemctl daemon-reload && "
            f"(systemctl reset-failed {svc} 2>/dev/null || true)"
        )
        code, _, stderr = await executor.run_sudo(cmd, on_output=on_output)
        return {
            "success": code == 0,
            "message": t("systemd.deleted", name=service_name) if code == 0 else t("systemd.delete_failed", name=service_name, error=stderr.strip())
        }

    @staticmethod
    async def get_logs(executor: Executor, service_name: str, lines: int = 100, log_path: Optional[str] = None) -> List[str]:
        """Extrait les logs récents (journalctl sous Linux, fichier log / EventLog sous Windows)."""
        if await executor.is_windows():
            if SystemdManager._is_melodi_service(service_name):
                target_log = log_path or f"C:\\{service_name}\\melodi.log"
                cmd = (
                    f'powershell -NoProfile -Command "'
                    f"if (Test-Path '{target_log}') {{ Get-Content -Path '{target_log}' -Tail {lines} }} "
                    f"else {{ 'No log file found at {target_log}' }}\""
                )
            else:
                cmd = (
                    f'powershell -NoProfile -Command "'
                    f"Get-EventLog -LogName Application -Source 'PostgreSQL*' -Newest {lines} -ErrorAction SilentlyContinue "
                    f"| Format-Table TimeGenerated,EntryType,Message -AutoSize | Out-String\""
                )
            code, stdout, _ = await executor.run(cmd)
            if code == 0 and stdout.strip():
                return stdout.splitlines()
            return [t("systemd.logs_error", name=service_name)]

        if await executor.is_macos():
            target_log = log_path or f"$HOME/Library/Logs/melodi/{service_name}.log"
            code, stdout, _ = await executor.run(
                f'test -f "{target_log}" && tail -n {int(lines)} "{target_log}" || echo "No log file found at {target_log}"'
            )
            if code == 0 and stdout.strip():
                return stdout.splitlines()
            return [t("systemd.logs_error", name=service_name)]

        code, stdout, _ = await executor.run(f"journalctl -u {service_name} -n {lines} --no-pager")
        if code == 0:
            return stdout.splitlines()
        return [t("systemd.logs_error", name=service_name)]

    @staticmethod
    async def is_port_available(executor: Executor, port: int) -> bool:
        """Vérifie si un port TCP est libre sur la machine cible (Windows, macOS ou Linux)."""
        if await executor.is_windows():
            cmd = (
                f'powershell -NoProfile -Command "'
                f"if (Get-NetTCPConnection -LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue) "
                f"{{ 'used' }} else {{ 'free' }}\""
            )
            code, stdout, _ = await executor.run(cmd, timeout=5.0)
            port_in_use = code == 0 and stdout.strip().lower() == "used"
        elif await executor.is_macos():
            cmd = f'sh -c "lsof -iTCP:{int(port)} -sTCP:LISTEN -P -n >/dev/null 2>&1 && echo used || echo free"'
            code, stdout, _ = await executor.run(cmd, timeout=5.0)
            port_in_use = code == 0 and "used" in stdout.lower()
        else:
            cmd = f'sh -c "ss -tlnH sport = :{int(port)} 2>/dev/null | grep -q . && echo used || echo free"'
            code, stdout, _ = await executor.run(cmd, timeout=5.0)
            port_in_use = code == 0 and "used" in stdout.lower()

        return not port_in_use

    @staticmethod
    async def check_availability(executor: Executor, service_name: str, port: int) -> Dict[str, bool]:
        """Vérifie si le nom de service et le port TCP sont disponibles sur la machine cible."""
        service_exists = await SystemdManager.is_installed(executor, service_name)
        port_available = await SystemdManager.is_port_available(executor, port)

        return {
            "service_available": not service_exists,
            "port_available": port_available,
            "available": (not service_exists) and port_available,
        }
