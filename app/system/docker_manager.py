"""
DockerManager: Gestion cross-platform de Docker et Docker Compose via l'interface Executor
(local ou distant SSH, Linux ou Windows).
"""

import os
import re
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
    async def project_exists(executor: Executor, project_name: str) -> bool:
        """Vérifie si un projet Docker Compose (conteneur actif ou arrêté) existe déjà sur la machine cible."""
        if not project_name:
            return False
        if await executor.is_windows():
            cmd = f'docker ps -a --filter "label=com.docker.compose.project={project_name}" --format "{{{{.Names}}}}"'
        else:
            lbl = shlex.quote(f"label=com.docker.compose.project={project_name}")
            cmd = f"docker ps -a --filter {lbl} --format '{{{{.Names}}}}'"
        code, stdout, _ = await DockerManager._run_docker(executor, cmd, timeout=8.0)
        return code == 0 and bool(stdout.strip())

    @staticmethod
    async def start_container(
        executor: Executor,
        container_name: str,
        compose_dir: Optional[str] = None,
        compose_file: Optional[str] = None,
        project_name: Optional[str] = None,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Démarre un conteneur existant ou le recrée via docker compose up -d si absent."""
        status = await DockerManager.get_container_status(executor, container_name)
        if status == "not_installed" and compose_dir and compose_file:
            return await DockerManager.compose_up(
                executor, compose_dir, [compose_file], project_name=project_name, on_output=on_output
            )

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
        project_name: Optional[str] = None,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Arrête et supprime un conteneur Docker (sans détruire les volumes de données)."""
        if compose_dir and compose_file:
            compose_cmd = await DockerManager.get_compose_command(executor)
            if compose_cmd:
                if await executor.is_windows():
                    proj_arg = f' -p "{project_name}"' if project_name else ""
                    cmd = f'cd /d "{compose_dir}" && {compose_cmd}{proj_arg} -f "{compose_file}" down'
                else:
                    proj_arg = f" -p {shlex.quote(project_name)}" if project_name else ""
                    cmd = f"cd {shlex.quote(compose_dir)} && {compose_cmd}{proj_arg} -f {shlex.quote(compose_file)} down"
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
    async def image_exists(executor: Executor, image_ref: str) -> bool:
        """Vérifie si une image Docker (nom:tag) existe déjà localement sur la machine cible."""
        ref = (image_ref or "").strip()
        if not ref:
            return False
        if await executor.is_windows():
            cmd = f'docker image inspect "{ref}" >nul 2>&1'
        else:
            cmd = f"docker image inspect {shlex.quote(ref)} > /dev/null 2>&1"
        code, _, _ = await DockerManager._run_docker(executor, cmd, timeout=15.0)
        return code == 0

    @staticmethod
    async def get_compose_images(
        executor: Executor,
        project_dir: str,
        compose_files: List[str],
        project_name: Optional[str] = None,
    ) -> List[str]:
        """Retourne la liste des images référencées par les fichiers Docker Compose."""
        compose_cmd = await DockerManager.get_compose_command(executor)
        if not compose_cmd or not compose_files:
            return []
        if await executor.is_windows():
            proj_arg = f' -p "{project_name}"' if project_name else ""
            files_arg = " ".join(f'-f "{f}"' for f in compose_files)
            cmd = f'cd /d "{project_dir}" && {compose_cmd}{proj_arg} {files_arg} config --images'
        else:
            proj_arg = f" -p {shlex.quote(project_name)}" if project_name else ""
            files_arg = " ".join(f"-f {shlex.quote(f)}" for f in compose_files)
            cmd = f"cd {shlex.quote(project_dir)} && {compose_cmd}{proj_arg} {files_arg} config --images"

        code, stdout, _ = await DockerManager._run_docker(executor, cmd, timeout=30.0)
        if code != 0 or not stdout:
            return []
        images: List[str] = []
        for line in stdout.splitlines():
            item = line.strip()
            if item and item not in images:
                images.append(item)
        return images

    @staticmethod
    async def compose_build(
        executor: Executor,
        project_dir: str,
        compose_files: List[str],
        no_cache: bool = False,
        services: Optional[List[str]] = None,
        project_name: Optional[str] = None,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Construit (ou reconstruit avec --no-cache) les images Docker Compose dans project_dir."""
        compose_cmd = await DockerManager.get_compose_command(executor)
        if not compose_cmd:
            return {"success": False, "message": t("docker.compose_missing")}

        is_win = await executor.is_windows()
        no_cache_flag = " --no-cache" if no_cache else ""
        if is_win:
            proj_arg = f' -p "{project_name}"' if project_name else ""
            files_arg = " ".join(f'-f "{f}"' for f in compose_files)
            svc_arg = (" " + " ".join(f'"{s}"' for s in services)) if services else ""
            cmd = f'cd /d "{project_dir}" && {compose_cmd}{proj_arg} {files_arg} build{no_cache_flag}{svc_arg}'
        else:
            proj_arg = f" -p {shlex.quote(project_name)}" if project_name else ""
            files_arg = " ".join(f"-f {shlex.quote(f)}" for f in compose_files)
            svc_arg = (" " + " ".join(shlex.quote(s) for s in services)) if services else ""
            cmd = f"cd {shlex.quote(project_dir)} && {compose_cmd}{proj_arg} {files_arg} build{no_cache_flag}{svc_arg}"

        code, stdout, stderr = await DockerManager._run_docker(executor, cmd, timeout=900.0, on_output=on_output)
        return {
            "success": code == 0,
            "stdout": stdout,
            "stderr": stderr,
            "message": t("docker.compose_build_ok") if code == 0 else t("docker.compose_build_failed", error=stderr.strip() or stdout.strip()),
        }

    @staticmethod
    async def compose_up(
        executor: Executor,
        project_dir: str,
        compose_files: List[str],
        build: bool = False,
        project_name: Optional[str] = None,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Lance un ou plusieurs fichiers Docker Compose dans project_dir."""
        compose_cmd = await DockerManager.get_compose_command(executor)
        if not compose_cmd:
            return {"success": False, "message": t("docker.compose_missing")}

        is_win = await executor.is_windows()
        if is_win:
            proj_arg = f' -p "{project_name}"' if project_name else ""
            files_arg = " ".join(f'-f "{f}"' for f in compose_files)
            build_flag = " --build" if build else ""
            cmd = f'cd /d "{project_dir}" && {compose_cmd}{proj_arg} {files_arg} up -d{build_flag}'
        else:
            proj_arg = f" -p {shlex.quote(project_name)}" if project_name else ""
            files_arg = " ".join(f"-f {shlex.quote(f)}" for f in compose_files)
            build_flag = " --build" if build else ""
            cmd = f"cd {shlex.quote(project_dir)} && {compose_cmd}{proj_arg} {files_arg} up -d{build_flag}"

        code, stdout, stderr = await DockerManager._run_docker(executor, cmd, timeout=600.0, on_output=on_output)
        return {
            "success": code == 0,
            "stdout": stdout,
            "stderr": stderr,
            "message": t("docker.compose_up_ok") if code == 0 else t("docker.compose_up_failed", error=stderr.strip() or stdout.strip()),
        }

    @staticmethod
    async def compose_pull_and_up(
        executor: Executor,
        project_dir: str,
        compose_files: List[str],
        build: bool = False,
        project_name: Optional[str] = None,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Met à jour un ou plusieurs services Docker Compose (pull ou build + force-recreate sans perte de volumes)."""
        compose_cmd = await DockerManager.get_compose_command(executor)
        if not compose_cmd:
            return {"success": False, "message": t("docker.compose_missing")}

        is_win = await executor.is_windows()
        if is_win:
            proj_arg = f' -p "{project_name}"' if project_name else ""
            files_arg = " ".join(f'-f "{f}"' for f in compose_files)
            if build:
                cmd = f'cd /d "{project_dir}" && {compose_cmd}{proj_arg} {files_arg} up -d --build --force-recreate'
            else:
                cmd = (
                    f'cd /d "{project_dir}" && {compose_cmd}{proj_arg} {files_arg} pull && '
                    f'{compose_cmd}{proj_arg} {files_arg} up -d --force-recreate'
                )
        else:
            proj_arg = f" -p {shlex.quote(project_name)}" if project_name else ""
            files_arg = " ".join(f"-f {shlex.quote(f)}" for f in compose_files)
            if build:
                cmd = f"cd {shlex.quote(project_dir)} && {compose_cmd}{proj_arg} {files_arg} up -d --build --force-recreate"
            else:
                cmd = (
                    f"cd {shlex.quote(project_dir)} && {compose_cmd}{proj_arg} {files_arg} pull && "
                    f"{compose_cmd}{proj_arg} {files_arg} up -d --force-recreate"
                )

        code, stdout, stderr = await DockerManager._run_docker(executor, cmd, timeout=600.0, on_output=on_output)
        return {
            "success": code == 0,
            "stdout": stdout,
            "stderr": stderr,
            "message": t("docker.compose_update_ok") if code == 0 else t("docker.compose_update_failed", error=stderr.strip() or stdout.strip()),
        }

    @staticmethod
    def _parse_published_port(ports_str: str) -> Optional[int]:
        """Extrait le premier port hôte TCP publié depuis la chaîne `{{.Ports}}` de Docker."""
        if not ports_str:
            return None
        match = re.search(r":(\d+)->\d+/(?:tcp|udp)", ports_str)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                return None
        return None

    @staticmethod
    async def list_containers(executor: Executor) -> List[Dict[str, Any]]:
        """Liste les conteneurs Docker existants avec leurs métadonnées Docker Compose éventuelles."""
        fmt = (
            '{{.Names}}\t{{.State}}\t'
            '{{.Label "com.docker.compose.project"}}\t'
            '{{.Label "com.docker.compose.project.working_dir"}}\t'
            '{{.Label "com.docker.compose.project.config_files"}}\t'
            '{{.Ports}}'
        )
        if await executor.is_windows():
            win_fmt = fmt.replace('"', '\\"')
            cmd = f'docker ps -a --format "{win_fmt}"'
        else:
            cmd = f"docker ps -a --format {shlex.quote(fmt)}"

        code, stdout, _ = await DockerManager._run_docker(executor, cmd, timeout=15.0)
        if code != 0 or not stdout:
            return []

        containers: List[Dict[str, Any]] = []
        for raw_line in stdout.splitlines():
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            parts = line.split("\t")
            while len(parts) < 6:
                parts.append("")
            name = parts[0].strip()
            if not name:
                continue
            state_raw = parts[1].strip().lower()
            status = "active" if state_raw == "running" else "stopped"
            project_name = parts[2].strip()
            working_dir = parts[3].strip()
            config_files_raw = parts[4].strip()
            ports_raw = parts[5].strip()

            compose_file = ""
            if config_files_raw:
                first_cfg = config_files_raw.split(",")[0].strip()
                if first_cfg:
                    compose_file = os.path.basename(first_cfg.replace("\\", "/"))

            containers.append({
                "name": name,
                "status": status,
                "project_name": project_name,
                "working_dir": working_dir,
                "compose_file": compose_file,
                "port": DockerManager._parse_published_port(ports_raw),
                "ports_raw": ports_raw,
            })
        return containers

    @staticmethod
    async def check_container_availability(executor: Executor, container_name: str, port: int) -> Dict[str, bool]:
        """Vérifie si un nom de conteneur et un port TCP sont disponibles sur la machine cible."""
        from app.system.systemd_manager import SystemdManager

        status = await DockerManager.get_container_status(executor, container_name)
        container_exists = status in ("active", "stopped")
        port_available = await SystemdManager.is_port_available(executor, port)

        return {
            "service_available": not container_exists,
            "port_available": port_available,
            "available": (not container_exists) and port_available,
        }
