"""
DockerManager: Gestion cross-platform de Docker et Docker Compose via l'interface Executor
(local ou distant SSH, Linux ou Windows).
"""

import shlex
from typing import Any, Callable, Dict, List, Optional
from app.i18n import t
from app.remote.executor import Executor


class DockerManager:
    @staticmethod
    async def _run_docker(
        executor: Executor,
        cmd: str,
        timeout: Optional[float] = 30.0,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> tuple[int, str, str]:
        """Exécute une commande docker, avec repli sudo sous Linux en cas de permission refusée."""
        code, stdout, stderr = await executor.run(cmd, timeout=timeout, on_output=on_output)
        if code != 0 and not await executor.is_windows() and not await executor.is_macos():
            err_low = (stderr or "").lower()
            if "permission denied" in err_low or "got permission denied" in err_low:
                code, stdout, stderr = await executor.run_sudo(cmd, timeout=timeout, on_output=on_output)
        return code, stdout, stderr

    @staticmethod
    async def get_compose_command(executor: Executor) -> Optional[str]:
        """Détecte la commande Docker Compose disponible ('docker compose' ou 'docker-compose')."""
        code, _, _ = await executor.run("docker compose version", timeout=8.0)
        if code == 0:
            return "docker compose"
        code2, _, _ = await executor.run("docker-compose --version", timeout=8.0)
        if code2 == 0:
            return "docker-compose"
        return None

    @staticmethod
    async def is_available(executor: Executor) -> Dict[str, Any]:
        """
        Vérifie si Docker et Docker Compose sont installés et opérationnels sur la machine cible.
        Retourne {"installed", "daemon_running", "compose_cmd", "version", "available"}.
        """
        code_v, out_v, _ = await executor.run("docker --version", timeout=8.0)
        if code_v != 0:
            return {
                "installed": False,
                "daemon_running": False,
                "compose_cmd": None,
                "version": "",
                "available": False,
            }

        version = out_v.strip()
        code_info, _, _ = await DockerManager._run_docker(executor, "docker info --format '{{.ServerVersion}}'", timeout=10.0)
        daemon_running = code_info == 0
        compose_cmd = await DockerManager.get_compose_command(executor)

        return {
            "installed": True,
            "daemon_running": daemon_running,
            "compose_cmd": compose_cmd,
            "version": version,
            "available": bool(daemon_running and compose_cmd),
        }

    @staticmethod
    async def get_container_status(executor: Executor, container_name: str) -> str:
        """Retourne 'active', 'stopped', 'not_installed' ou 'unreachable' pour un conteneur Docker."""
        if await executor.is_windows():
            cmd = f'docker inspect -f "{{{{.State.Status}}}}" {container_name}'
        else:
            cmd = f"docker inspect -f '{{{{.State.Status}}}}' {shlex.quote(container_name)}"
        code, stdout, _ = await DockerManager._run_docker(executor, cmd, timeout=8.0)
        if code == -1:
            return "unreachable"
        if code != 0:
            return "not_installed"
        status = stdout.strip().lower()
        if status == "running":
            return "active"
        if status in ("exited", "created", "paused", "dead", "restarting"):
            return "stopped"
        return "not_installed"

    @staticmethod
    async def start_container(
        executor: Executor,
        container_name: str,
        compose_dir: Optional[str] = None,
        compose_file: Optional[str] = None,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Démarre un conteneur existant ou le recrée via docker compose up -d si absent."""
        status = await DockerManager.get_container_status(executor, container_name)
        if status == "not_installed" and compose_dir and compose_file:
            return await DockerManager.compose_up(executor, compose_dir, [compose_file], on_output=on_output)

        target = container_name if await executor.is_windows() else shlex.quote(container_name)
        code, _, stderr = await DockerManager._run_docker(executor, f"docker start {target}", on_output=on_output)
        return {
            "success": code == 0,
            "message": t("docker.started", name=container_name) if code == 0 else t("docker.start_failed", name=container_name, error=stderr.strip()),
        }

    @staticmethod
    async def stop_container(
        executor: Executor,
        container_name: str,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Arrête un conteneur Docker."""
        target = container_name if await executor.is_windows() else shlex.quote(container_name)
        code, _, stderr = await DockerManager._run_docker(executor, f"docker stop {target}", on_output=on_output)
        return {
            "success": code == 0,
            "message": t("docker.stopped", name=container_name) if code == 0 else t("docker.stop_failed", name=container_name, error=stderr.strip()),
        }

    @staticmethod
    async def restart_container(
        executor: Executor,
        container_name: str,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Redémarre un conteneur Docker."""
        target = container_name if await executor.is_windows() else shlex.quote(container_name)
        code, _, stderr = await DockerManager._run_docker(executor, f"docker restart {target}", on_output=on_output)
        return {
            "success": code == 0,
            "message": t("docker.restarted", name=container_name) if code == 0 else t("docker.restart_failed", name=container_name, error=stderr.strip()),
        }

    @staticmethod
    async def remove_container(
        executor: Executor,
        container_name: str,
        compose_dir: Optional[str] = None,
        compose_file: Optional[str] = None,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Arrête et supprime un conteneur Docker (sans détruire les volumes de données)."""
        if compose_dir and compose_file:
            compose_cmd = await DockerManager.get_compose_command(executor)
            if compose_cmd:
                if await executor.is_windows():
                    cmd = f'cd /d "{compose_dir}" && {compose_cmd} -f "{compose_file}" down'
                else:
                    cmd = f"cd {shlex.quote(compose_dir)} && {compose_cmd} -f {shlex.quote(compose_file)} down"
                code, _, stderr = await DockerManager._run_docker(executor, cmd, timeout=60.0, on_output=on_output)
                if code == 0:
                    return {"success": True, "message": t("docker.removed", name=container_name)}

        target = container_name if await executor.is_windows() else shlex.quote(container_name)
        code, _, stderr = await DockerManager._run_docker(executor, f"docker rm -f {target}", on_output=on_output)
        return {
            "success": code == 0,
            "message": t("docker.removed", name=container_name) if code == 0 else t("docker.remove_failed", name=container_name, error=stderr.strip()),
        }

    @staticmethod
    async def get_container_logs(executor: Executor, container_name: str, lines: int = 100) -> List[str]:
        """Récupère les dernières lignes de logs d'un conteneur Docker."""
        target = container_name if await executor.is_windows() else shlex.quote(container_name)
        code, stdout, stderr = await DockerManager._run_docker(
            executor, f"docker logs --tail {int(lines)} {target}", timeout=15.0
        )
        if code == 0:
            combined = stdout or stderr
            return combined.splitlines() if combined else [t("docker.logs_empty", name=container_name)]
        return [t("docker.logs_error", name=container_name, error=stderr.strip())]

    @staticmethod
    async def compose_up(
        executor: Executor,
        project_dir: str,
        compose_files: List[str],
        build: bool = False,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Lance un ou plusieurs fichiers Docker Compose dans project_dir."""
        compose_cmd = await DockerManager.get_compose_command(executor)
        if not compose_cmd:
            return {"success": False, "message": t("docker.compose_missing")}

        is_win = await executor.is_windows()
        if is_win:
            files_arg = " ".join(f'-f "{f}"' for f in compose_files)
            build_flag = " --build" if build else ""
            cmd = f'cd /d "{project_dir}" && {compose_cmd} {files_arg} up -d{build_flag}'
        else:
            files_arg = " ".join(f"-f {shlex.quote(f)}" for f in compose_files)
            build_flag = " --build" if build else ""
            cmd = f"cd {shlex.quote(project_dir)} && {compose_cmd} {files_arg} up -d{build_flag}"

        code, stdout, stderr = await DockerManager._run_docker(executor, cmd, timeout=600.0, on_output=on_output)
        return {
            "success": code == 0,
            "stdout": stdout,
            "stderr": stderr,
            "message": t("docker.compose_up_ok") if code == 0 else t("docker.compose_up_failed", error=stderr.strip() or stdout.strip()),
        }

    @staticmethod
    async def check_container_availability(executor: Executor, container_name: str, port: int) -> Dict[str, bool]:
        """Vérifie si un nom de conteneur et un port TCP sont disponibles sur la machine cible."""
        status = await DockerManager.get_container_status(executor, container_name)
        container_exists = status in ("active", "stopped")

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

        return {
            "service_available": not container_exists,
            "port_available": not port_in_use,
            "available": (not container_exists) and (not port_in_use),
        }
