"""
DockerComposeInstaller: Déploie MELODI ERP, PostgreSQL et/ou Redis via les fichiers
docker-compose existants dans le dossier source MELODI, en générant le fichier .env adapté.
"""

import base64
import os
import re
import shlex
from typing import Any, Dict, List, Optional
from app.core.task_manager import TaskProgress
from app.i18n import t
from app.installers.base import BaseInstaller
from app.remote.executor import Executor
from app.system.docker_manager import DockerManager

COMPOSE_FILES = {
    "melodi": "docker-compose.yml",
    "postgresql": "docker-compose-postgres.yml",
    "redis": "docker-compose-redis.yml",
}


def _clean_env_val(value: Any) -> str:
    return str(value if value is not None else "").replace("\r", "").replace("\n", "").strip()


def compose_project_name_from_dir(app_dir: str) -> str:
    """Dérive un nom de projet Docker Compose valide à partir du nom du dossier d'installation."""
    raw = (app_dir or "").replace("\\", "/").rstrip("/")
    base = os.path.basename(raw) if raw else "melodi"
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", base.lower()).strip("_-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"melodi_{cleaned}" if cleaned else "melodi"
    return cleaned


def build_env_content(
    install_melodi: bool = True,
    install_pg: bool = False,
    install_redis: bool = False,
    env_config: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Génère le contenu du fichier .env en fonction des composants sélectionnés
    et des paramètres saisis par l'utilisateur.
    """
    cfg = env_config or {}
    lines: List[str] = ["# Généré automatiquement par MELODI Control Center"]

    project_name = _clean_env_val(cfg.get("COMPOSE_PROJECT_NAME") or "")
    if project_name:
        lines.append("")
        lines.append("# Projet Docker Compose (nom du dossier d'installation)")
        lines.append(f"COMPOSE_PROJECT_NAME={project_name}")

    network_name = _clean_env_val(cfg.get("MELODI_NETWORK") or "")
    if network_name:
        lines.append("")
        lines.append("# Réseau Docker partagé")
        lines.append(f"MELODI_NETWORK={network_name}")

    if install_melodi:
        lines.append("")
        lines.append("# Application MELODI ERP")
        lines.append(f"MELODI_CONTAINER_NAME={_clean_env_val(cfg.get('MELODI_CONTAINER_NAME') or 'melodi')}")
        lines.append(f"MELODI_PORT={_clean_env_val(cfg.get('MELODI_PORT') or 5000)}")

    if install_pg:
        pg_container = _clean_env_val(cfg.get("POSTGRES_CONTAINER_NAME") or "melodi_postgres")
        lines.append("")
        lines.append("# Base de données PostgreSQL")
        lines.append(f"POSTGRES_CONTAINER_NAME={pg_container}")
        lines.append(f"DB_HOST={_clean_env_val(cfg.get('DB_HOST') or pg_container)}")
        lines.append(f"POSTGRES_PORT={_clean_env_val(cfg.get('POSTGRES_PORT') or 5432)}")
        lines.append(f"DB_NAME={_clean_env_val(cfg.get('DB_NAME') or 'melodi')}")
        lines.append(f"DB_USER={_clean_env_val(cfg.get('DB_USER') or 'melodi')}")
        lines.append(f"DB_PASSWORD={_clean_env_val(cfg.get('DB_PASSWORD') or '')}")

    if install_redis:
        redis_container = _clean_env_val(cfg.get("REDIS_CONTAINER_NAME") or "melodi_redis")
        lines.append("")
        lines.append("# Cache Redis")
        lines.append(f"REDIS_CONTAINER_NAME={redis_container}")
        lines.append(f"REDIS_HOST={_clean_env_val(cfg.get('REDIS_HOST') or redis_container)}")
        lines.append(f"REDIS_PORT={_clean_env_val(cfg.get('REDIS_PORT') or 6379)}")
        lines.append(f"REDIS_PASSWORD={_clean_env_val(cfg.get('REDIS_PASSWORD') or '')}")

    lines.append("")
    return "\n".join(lines)


def selected_compose_files(
    install_melodi: bool = True,
    install_pg: bool = False,
    install_redis: bool = False,
) -> List[str]:
    """Retourne la liste ordonnée des fichiers docker-compose à exécuter."""
    files: List[str] = []
    if install_pg:
        files.append(COMPOSE_FILES["postgresql"])
    if install_redis:
        files.append(COMPOSE_FILES["redis"])
    if install_melodi:
        files.append(COMPOSE_FILES["melodi"])
    return files


class DockerComposeInstaller(BaseInstaller):
    def __init__(self):
        super().__init__(name="docker_compose", display_name="MELODI Docker Compose")

    @staticmethod
    async def verify_compose_files(executor: Executor, app_dir: str, compose_files: List[str]) -> tuple[bool, List[str]]:
        """Vérifie la présence des fichiers docker-compose requis dans le dossier cible."""
        missing: List[str] = []
        is_win = await executor.is_windows()
        for fname in compose_files:
            if is_win:
                target = f"{app_dir}\\{fname}"
                code, out, _ = await executor.run(f'powershell -NoProfile -Command "Test-Path \'{target}\'"')
                exists = code == 0 and out.strip().lower() == "true"
            else:
                target = os.path.join(app_dir, fname)
                code, _, _ = await executor.run(f"test -f {shlex.quote(target)}")
                exists = code == 0
            if not exists:
                missing.append(fname)
        return len(missing) == 0, missing

    @staticmethod
    async def write_env_file(
        executor: Executor,
        app_dir: str,
        env_content: str,
        on_output=None,
    ) -> tuple[bool, str]:
        """Écrit le fichier .env dans app_dir de manière sécurisée (permissions 600 sous Linux)."""
        b64 = base64.b64encode(env_content.encode("utf-8")).decode("ascii")
        if await executor.is_windows():
            env_path = f"{app_dir}\\.env"
            cmd = (
                f'powershell -NoProfile -Command "'
                f"$bytes = [Convert]::FromBase64String('{b64}'); "
                f"[System.IO.File]::WriteAllBytes('{env_path}', $bytes)\""
            )
            code, _, stderr = await executor.run(cmd, on_output=on_output)
            return code == 0, stderr.strip()

        env_path = os.path.join(app_dir, ".env")
        if await executor.is_macos():
            cmd = f"printf '%s' {shlex.quote(b64)} | base64 -D > {shlex.quote(env_path)} && chmod 600 {shlex.quote(env_path)}"
            code, _, stderr = await executor.run(cmd, on_output=on_output)
            return code == 0, stderr.strip()

        cmd = f"printf '%s' {shlex.quote(b64)} | base64 -d | tee {shlex.quote(env_path)} > /dev/null && chmod 600 {shlex.quote(env_path)}"
        code, _, stderr = await executor.run_sudo(cmd, on_output=on_output)
        return code == 0, stderr.strip()

    async def install(self, executor: Executor, task: TaskProgress, **kwargs):
        app_dir: str = kwargs.get("app_dir") or kwargs.get("destination_dir") or "/opt/melodi"
        install_melodi: bool = bool(kwargs.get("install_melodi", True))
        install_pg: bool = bool(kwargs.get("install_pg", False))
        install_redis: bool = bool(kwargs.get("install_redis", False))
        force_rebuild: bool = bool(kwargs.get("force_rebuild", False))
        env_config: Dict[str, Any] = dict(kwargs.get("env_config") or {})
        project_name: str = kwargs.get("project_name") or env_config.get("COMPOSE_PROJECT_NAME") or compose_project_name_from_dir(app_dir)
        env_config["COMPOSE_PROJECT_NAME"] = project_name
        on_step_done = kwargs.get("on_step_done")

        compose_files = selected_compose_files(install_melodi, install_pg, install_redis)
        if not compose_files:
            task.fail(t("installer.docker.no_component"))
            return

        task.update(50, t("installer.docker.checking"))
        docker_info = await DockerManager.is_available(executor)
        if not docker_info["available"]:
            task.fail(t("installer.docker.not_available"))
            return

        task.update(60, t("installer.docker.checking_files"))
        ok_files, missing = await self.verify_compose_files(executor, app_dir, compose_files)
        if not ok_files:
            task.fail(t("installer.docker.missing_files", files=", ".join(missing), path=app_dir))
            return

        if callable(on_step_done):
            on_step_done("docker_env", "running")
        task.update(70, t("installer.docker.writing_env", path=app_dir))
        env_content = build_env_content(
            install_melodi=install_melodi,
            install_pg=install_pg,
            install_redis=install_redis,
            env_config=env_config,
        )
        ok_env, err_env = await self.write_env_file(executor, app_dir, env_content, on_output=task.append_log)
        if not ok_env:
            if callable(on_step_done):
                on_step_done("docker_env", "error")
            task.fail(t("installer.docker.env_failed", error=err_env))
            return
        if callable(on_step_done):
            on_step_done("docker_env", "success")

        if callable(on_step_done):
            on_step_done("docker_up", "running")

        should_build_on_up = False
        if install_melodi:
            melodi_images = await DockerManager.get_compose_images(
                executor, app_dir, [COMPOSE_FILES["melodi"]], project_name=project_name
            )
            target_image = melodi_images[0] if melodi_images else ""
            image_already_exists = await DockerManager.image_exists(executor, target_image) if target_image else False

            if image_already_exists:
                task.append_log(t("installer.docker.image_exists_log", image=target_image))
            elif target_image:
                task.append_log(t("installer.docker.image_missing_log", image=target_image))

            if force_rebuild:
                task.update(75, t("installer.docker.rebuilding", image=target_image or "melodi"))
                build_res = await DockerManager.compose_build(
                    executor,
                    app_dir,
                    [COMPOSE_FILES["melodi"]],
                    no_cache=True,
                    services=["melodi"],
                    project_name=project_name,
                    on_output=task.append_log,
                )
                if not build_res["success"]:
                    if callable(on_step_done):
                        on_step_done("docker_up", "error")
                    task.fail(build_res["message"])
                    return
            elif not image_already_exists:
                should_build_on_up = True

        task.update(80, t("installer.docker.starting", files=", ".join(compose_files)))
        res = await DockerManager.compose_up(
            executor,
            app_dir,
            compose_files,
            build=should_build_on_up,
            project_name=project_name,
            on_output=task.append_log,
        )
        if not res["success"]:
            if callable(on_step_done):
                on_step_done("docker_up", "error")
            task.fail(res["message"])
            return
        if callable(on_step_done):
            on_step_done("docker_up", "success")

        task.complete(t("installer.docker.done"))
