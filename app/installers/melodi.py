"""
MelodiInstaller: Automated step-by-step installer for MELODI ERP.
Supports deploying from a local source folder, a local .zip archive, or a download URL,
configuring a Python virtual environment (venv) and creating an auto-start systemd service.
"""

import asyncio
import base64
import os
import shlex
import shutil
import tempfile
import zipfile
from typing import Optional
from app.core.instance_manager import win_task_name_for_service
from app.i18n import t
from app.installers.base import BaseInstaller
from app.remote.executor import Executor
from app.core.task_manager import TaskProgress
from app.system.package_manager import PackageManager

SYSTEMD_UNIT_TEMPLATE = """[Unit]
Description=MELODI ERP Application Service ({service_name})
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory={app_dir}
Environment="PYTHONUNBUFFERED=1"
Environment="PYTHONDONTWRITEBYTECODE=1"
Environment="PORT={port}"
Environment="MELODI_PORT={port}"
Environment="PGPORT={pg_port}"
Environment="REDIS_PORT={redis_port}"
ExecStart={python_bin} -m scripts.start --plateform {plateform} --env {env} --port {port} --service_name {service_name} --host {host}
Restart=always
RestartSec=5
StandardOutput=append:/var/log/{service_name}.log
StandardError=append:/var/log/{service_name}.log

[Install]
WantedBy=multi-user.target
"""

MACOS_PLIST_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.melodi.{service_name}</string>
    <key>WorkingDirectory</key>
    <string>{app_dir}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{python_bin}</string>
        <string>-m</string>
        <string>scripts.start</string>
        <string>--plateform</string>
        <string>{plateform}</string>
        <string>--env</string>
        <string>{env}</string>
        <string>--port</string>
        <string>{port}</string>
        <string>--service_name</string>
        <string>{service_name}</string>
        <string>--host</string>
        <string>{host}</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
        <key>PYTHONDONTWRITEBYTECODE</key>
        <string>1</string>
        <key>PORT</key>
        <string>{port}</string>
        <key>MELODI_PORT</key>
        <string>{port}</string>
        <key>PGPORT</key>
        <string>{pg_port}</string>
        <key>REDIS_PORT</key>
        <string>{redis_port}</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{log_path}</string>
    <key>StandardErrorPath</key>
    <string>{log_path}</string>
</dict>
</plist>
"""


def _build_windows_bat_command(
    app_dir: str,
    python_exe: str,
    bat_path: str,
    port: int,
    service_name: str,
    pg_port: Optional[int] = None,
    redis_port: Optional[int] = None,
    plateform: str = "windows",
    env: str = "prod",
    host: str = "0.0.0.0",
) -> str:
    """Construit la commande PowerShell générant le script de démarrage Windows."""
    pg_env = f"\nset PGPORT={pg_port}" if pg_port is not None else ""
    redis_env = f"\nset REDIS_PORT={redis_port}" if redis_port is not None else ""
    start_args = (
        f"-m scripts.start --plateform {plateform} --env {env} "
        f"--port {port} --service_name {service_name} --host {host}"
    )
    return (
        f'powershell -NoProfile -Command "'
        f"$content = @'\n@echo off\ncd /d \"{app_dir}\"\n"
        f"set PYTHONUNBUFFERED=1\nset PYTHONDONTWRITEBYTECODE=1\n"
        f"set PORT={port}\nset MELODI_PORT={port}{pg_env}{redis_env}\n"
        f'"{python_exe}" {start_args} >> "{app_dir}\\melodi.log" 2>&1\n\'@; '
        f"Set-Content -Path '{bat_path}' -Value $content -Encoding ASCII\""
    )


EXCLUDED_DIRS = {
    "venv", ".venv", ".git", "node_modules", "__pycache__",
    ".pytest_cache", "build", "dist", ".mypy_cache", ".ruff_cache",
}
EXCLUDED_EXTS = {".pyc", ".pyo"}


def _pack_source_zip_sync(source_dir: str, zip_path: str) -> int:
    """Compresse le dossier source en excluant venv/.git/node_modules/__pycache__ (compression rapide)."""
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        for root, dirs, files in os.walk(source_dir):
            dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
            for fname in files:
                if os.path.splitext(fname)[1].lower() in EXCLUDED_EXTS:
                    continue
                full_path = os.path.join(root, fname)
                rel_path = os.path.relpath(full_path, source_dir)
                zf.write(full_path, rel_path)
    return os.path.getsize(zip_path)


class MelodiInstaller(BaseInstaller):
    def __init__(self):
        super().__init__(name="melodi", display_name="MELODI ERP")

    async def deploy_source_folder(
        self,
        executor: Executor,
        task: TaskProgress,
        source_dir: str,
        destination_dir: str = "/opt/melodi"
    ) -> Optional[str]:
        """
        Déploie un dossier source local vers la machine locale ou un serveur distant (SSH).
        En local : copie directe (ou utilisation sur place si même dossier).
        À distance : compression temporaire automatique + envoi SFTP + extraction.
        """
        if not os.path.isdir(source_dir):
            task.fail(t("executor.local.file_not_found", path=source_dir))
            return None

        is_win = await executor.is_windows()
        is_mac = await executor.is_macos()

        if executor.name == "Localhost":
            if os.path.abspath(source_dir) == os.path.abspath(destination_dir):
                task.append_log(t("installer.melodi.copy_ok"))
                return destination_dir

            if is_win or is_mac:
                dest_expanded = os.path.expanduser(destination_dir)
                task.update(35, t("installer.melodi.copying_folder", src=source_dir, dest=dest_expanded))
                try:
                    os.makedirs(dest_expanded, exist_ok=True)
                    await asyncio.to_thread(shutil.copytree, source_dir, dest_expanded, dirs_exist_ok=True)
                    task.append_log(t("installer.melodi.copy_ok"))
                    return dest_expanded
                except Exception as exc:
                    task.fail(t("installer.melodi.copy_failed", error=str(exc)))
                    return None

            task.update(25, t("installer.melodi.prep_dir", path=destination_dir))
            code, _, stderr = await executor.run_sudo(
                f"mkdir -p {shlex.quote(destination_dir)} && chmod 755 {shlex.quote(destination_dir)}",
                on_output=task.append_log
            )
            if code != 0:
                task.fail(t("installer.melodi.mkdir_failed", path=destination_dir, error=stderr.strip()))
                return None

            task.update(35, t("installer.melodi.copying_folder", src=source_dir, dest=destination_dir))
            src_dot = os.path.join(source_dir, ".")
            code, _, stderr = await executor.run_sudo(
                f"cp -a {shlex.quote(src_dot)} {shlex.quote(destination_dir)}/",
                on_output=task.append_log
            )
            if code != 0:
                task.fail(t("installer.melodi.copy_failed", error=stderr.strip()))
                return None
            task.append_log(t("installer.melodi.copy_ok"))
            return destination_dir

        # Serveur distant SSH : compression rapide (exclusions venv/.git/node_modules) + SFTP pipelining
        task.update(18, t("wizard.packing_folder"))
        tmp_dir = tempfile.mkdtemp(prefix="melodi_pack_")
        try:
            local_zip = os.path.join(tmp_dir, "melodi_source.zip")
            size_bytes = await asyncio.to_thread(_pack_source_zip_sync, source_dir, local_zip)
            size_mb = round(size_bytes / (1024 * 1024), 2)
            task.append_log(f"✓ Archive: {size_mb} Mo (venv/.git/node_modules exclus)")
            task.update(25, t("wizard.uploading_zip"))
            remote_zip = "C:\\Windows\\Temp\\melodi_source_upload.zip" if is_win else "/tmp/melodi_source_upload.zip"

            last_pct = [-1]

            def _on_upload_progress(copied: int, total: int):
                if total <= 0:
                    return
                pct = int(copied * 100 / total)
                if pct >= last_pct[0] + 10 or pct == 100:
                    last_pct[0] = pct
                    mb_c = copied / (1024 * 1024)
                    mb_t = total / (1024 * 1024)
                    task.update(25 + int(pct * 0.2), f"{t('wizard.uploading_zip')} ({mb_c:.1f} / {mb_t:.1f} Mo - {pct}%)")

            try:
                ok_up, err_up = await executor.upload_file(local_zip, remote_zip, on_progress=_on_upload_progress)
            except TypeError:
                ok_up, err_up = await executor.upload_file(local_zip, remote_zip)
            if not ok_up:
                task.fail(t("wizard.err.upload", error=err_up))
                return None
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        return await self.deploy_archive(
            executor,
            task,
            zip_path=remote_zip,
            destination_dir=destination_dir,
            delete_zip=True
        )

    async def deploy_archive(self, executor: Executor, task: TaskProgress, **kwargs) -> Optional[str]:
        """
        Téléverse/télécharge l'archive ZIP, la décompresse dans le dossier cible
        et supprime le fichier ZIP temporaire (compatible Linux et Windows).
        """
        is_win = await executor.is_windows()
        source_type = kwargs.get("source_type")
        url = kwargs.get("url") or kwargs.get("download_url")
        zip_path = kwargs.get("zip_path")
        default_dest = "C:\\melodi" if is_win else "/opt/melodi"
        destination_dir = kwargs.get("destination_dir") or kwargs.get("target_dir") or default_dest
        delete_zip = kwargs.get("delete_zip", kwargs.get("cleanup_zip", True))

        if is_win:
            return await self._deploy_archive_windows(executor, task, url, source_type, zip_path, destination_dir, delete_zip, kwargs.get("deploy_only", False))

        # 1. Vérification rapide des outils nécessaires (unzip, curl, wget)
        check_tools_code, _, _ = await executor.run("which unzip curl")
        if check_tools_code != 0:
            task.update(10, t("installer.melodi.installing_tools"))
            tools_res = await PackageManager.install(executor, "unzip curl wget", on_output=task.append_log)
            if not tools_res["success"]:
                task.update(12, t("installer.melodi.tools_warn", error=tools_res.get("stderr", "")[:150]))

        # 2. Résolution du fichier ZIP (Téléchargement direct si URL)
        effective_zip_path = zip_path
        if url or source_type == "url":
            if not url:
                task.fail(t("installer.melodi.missing_url"))
                return None
            task.update(20, t("installer.melodi.downloading", url=url))
            download_dest = "/tmp/melodi_download.zip"
            success_dl, err_dl = await executor.download_file(url, download_dest, on_output=task.append_log)
            if not success_dl:
                task.fail(t("installer.melodi.download_failed", error=err_dl))
                return None
            effective_zip_path = download_dest

        if not effective_zip_path:
            task.update(30, t("installer.melodi.no_zip"))
            return destination_dir

        # 3. Préparation du répertoire de destination
        task.update(30, t("installer.melodi.prep_dir", path=destination_dir))
        code, _, stderr = await executor.run_sudo(
            f"mkdir -p {shlex.quote(destination_dir)} && chmod 755 {shlex.quote(destination_dir)}",
            on_output=task.append_log
        )
        if code != 0:
            task.fail(t("installer.melodi.mkdir_failed", path=destination_dir, error=stderr.strip()))
            return None

        # 4. Décompression de l'archive ZIP
        task.update(40, t("installer.melodi.unzipping", zip_path=effective_zip_path, dest=destination_dir))
        code, _, stderr = await executor.run_sudo(
            f"unzip -o {shlex.quote(effective_zip_path)} -d {shlex.quote(destination_dir)}",
            on_output=task.append_log
        )
        if code != 0:
            task.fail(t("installer.melodi.unzip_failed", error=stderr.strip()))
            return None
        task.append_log(t("installer.melodi.unzip_ok"))

        # 5. Suppression automatique de l'archive ZIP
        if delete_zip:
            task.update(48, t("installer.melodi.cleanup", zip_path=effective_zip_path))
            del_code, _, del_err = await executor.run_sudo(
                f"rm -f {shlex.quote(effective_zip_path)}",
                on_output=task.append_log
            )
            if del_code == 0:
                task.append_log(t("installer.melodi.cleanup_ok"))
            else:
                task.append_log(t("installer.melodi.cleanup_warn", error=del_err.strip()))

        # 6. Aplatissement si l'archive contient un dossier racine melodi/ (extraction directe dans destination_dir)
        melodi_sub = os.path.join(destination_dir, "melodi")
        code_sub, _, _ = await executor.run(
            f"test -d {shlex.quote(melodi_sub)} && test ! -f {shlex.quote(os.path.join(destination_dir, 'main.py'))}"
        )
        if code_sub == 0:
            flatten_cmd = (
                f"cp -a {shlex.quote(melodi_sub)}/. {shlex.quote(destination_dir)}/ && "
                f"rm -rf {shlex.quote(melodi_sub)}"
            )
            if await executor.is_macos():
                await executor.run(flatten_cmd, on_output=task.append_log)
            else:
                await executor.run_sudo(flatten_cmd, on_output=task.append_log)
        final_dir = destination_dir

        if kwargs.get("deploy_only") and not task.is_failed():
            task.complete(t("installer.melodi.deploy_done", path=final_dir))

        return final_dir

    async def _deploy_archive_windows(
        self,
        executor: Executor,
        task: TaskProgress,
        url: Optional[str],
        source_type: Optional[str],
        zip_path: Optional[str],
        destination_dir: str,
        delete_zip: bool,
        deploy_only: bool
    ) -> Optional[str]:
        effective_zip = zip_path
        if url or source_type == "url":
            if not url:
                task.fail(t("installer.melodi.missing_url"))
                return None
            task.update(20, t("installer.melodi.downloading", url=url))
            dl_dest = os.path.join(tempfile.gettempdir(), "melodi_download.zip") if executor.name == "Localhost" else "C:\\Windows\\Temp\\melodi_download.zip"
            ok_dl, err_dl = await executor.download_file(url, dl_dest, on_output=task.append_log)
            if not ok_dl:
                task.fail(t("installer.melodi.download_failed", error=err_dl))
                return None
            effective_zip = dl_dest

        if not effective_zip:
            task.update(30, t("installer.melodi.no_zip"))
            return destination_dir

        task.update(40, t("installer.melodi.unzipping", zip_path=effective_zip, dest=destination_dir))
        if executor.name == "Localhost":
            try:
                os.makedirs(destination_dir, exist_ok=True)
                def _extract():
                    with zipfile.ZipFile(effective_zip, "r") as zf:
                        zf.extractall(destination_dir)
                await asyncio.to_thread(_extract)
            except Exception as exc:
                task.fail(t("installer.melodi.unzip_failed", error=str(exc)))
                return None
            if delete_zip and os.path.exists(effective_zip):
                try:
                    os.remove(effective_zip)
                except OSError:
                    pass
            melodi_sub = os.path.join(destination_dir, "melodi")
            if os.path.isdir(melodi_sub) and not os.path.isfile(os.path.join(destination_dir, "main.py")):
                def _flatten_local():
                    shutil.copytree(melodi_sub, destination_dir, dirs_exist_ok=True)
                    shutil.rmtree(melodi_sub, ignore_errors=True)
                await asyncio.to_thread(_flatten_local)
            final_dir = destination_dir
        else:
            ps_extract = (
                f'powershell -NoProfile -Command "'
                f"New-Item -ItemType Directory -Force -Path '{destination_dir}' | Out-Null; "
                f"Expand-Archive -Path '{effective_zip}' -DestinationPath '{destination_dir}' -Force\""
            )
            code, _, stderr = await executor.run(ps_extract, on_output=task.append_log)
            if code != 0:
                task.fail(t("installer.melodi.unzip_failed", error=stderr.strip()))
                return None
            if delete_zip:
                await executor.run(f'powershell -NoProfile -Command "Remove-Item -Force -ErrorAction SilentlyContinue \'{effective_zip}\'"')
            ps_flatten = (
                f'powershell -NoProfile -Command "'
                f"if ((Test-Path '{destination_dir}\\melodi') -and -not (Test-Path '{destination_dir}\\main.py')) {{ "
                f"Get-ChildItem -Force '{destination_dir}\\melodi' | Move-Item -Destination '{destination_dir}' -Force; "
                f"Remove-Item -Recurse -Force '{destination_dir}\\melodi' }}\""
            )
            await executor.run(ps_flatten, on_output=task.append_log)
            final_dir = destination_dir

        task.append_log(t("installer.melodi.unzip_ok"))
        if deploy_only and not task.is_failed():
            task.complete(t("installer.melodi.deploy_done", path=final_dir))
        return final_dir

    async def install(self, executor: Executor, task: TaskProgress, **kwargs):
        is_win = await executor.is_windows()
        is_mac = await executor.is_macos()
        default_dest = "C:\\melodi" if is_win else ("~/melodi" if is_mac else "/opt/melodi")

        if kwargs.get("deploy_only"):
            if kwargs.get("source_dir"):
                res_dir = await self.deploy_source_folder(
                    executor,
                    task,
                    kwargs["source_dir"],
                    kwargs.get("destination_dir") or default_dest
                )
                if res_dir and not task.is_failed():
                    task.complete(t("installer.melodi.deploy_done", path=res_dir))
            else:
                await self.deploy_archive(executor, task, **kwargs)
            return

        if is_win:
            await self._install_windows(executor, task, **kwargs)
        elif is_mac:
            await self._install_macos(executor, task, **kwargs)
        else:
            await self._install_native(executor, task, **kwargs)

    async def _install_macos(self, executor: Executor, task: TaskProgress, **kwargs):
        setup_venv = kwargs.get("setup_venv", True)
        setup_service = kwargs.get("setup_service", True)
        on_step_done = kwargs.get("on_step_done")
        service_name = kwargs.get("service_name") or "melodi"
        port = int(kwargs.get("port") or 5000)

        task.update(10, t("installer.melodi.checking_deps"))
        py_code, _, _ = await executor.run("which python3")
        if py_code != 0:
            deps_res = await PackageManager.install(executor, "python3", on_output=task.append_log)
            if not deps_res["success"]:
                task.fail(t("installer.melodi.deps_failed", error=deps_res.get("stderr", "")))
                return

        raw_dest = kwargs.get("destination_dir") or kwargs.get("target_dir") or f"$HOME/melodi/{service_name}"
        if raw_dest.startswith("~"):
            c_h, o_h, _ = await executor.run("echo $HOME")
            home = o_h.strip() if c_h == 0 and o_h.strip() else os.path.expanduser("~")
            app_dir = raw_dest.replace("~", home, 1)
        else:
            app_dir = raw_dest

        if kwargs.get("source_dir"):
            deployed_dir = await self.deploy_source_folder(executor, task, kwargs["source_dir"], app_dir)
            if not deployed_dir or task.is_failed():
                return
            app_dir = deployed_dir
        elif kwargs.get("zip_path") or kwargs.get("url") or kwargs.get("download_url"):
            deployed_dir = await self.deploy_archive(executor, task, **kwargs)
            if not deployed_dir or task.is_failed():
                return
            app_dir = deployed_dir
        else:
            task.update(25, t("installer.melodi.prep_dir", path=app_dir))
            code, _, stderr = await executor.run(f"mkdir -p {shlex.quote(app_dir)}", on_output=task.append_log)
            if code != 0:
                task.fail(t("installer.melodi.mkdir_failed", path=app_dir, error=stderr))
                return

        if callable(on_step_done):
            on_step_done("melodi", "success")

        if setup_venv:
            if callable(on_step_done):
                on_step_done("venv", "running")
            task.update(55, t("installer.melodi.creating_venv", path=app_dir))
            code, _, stderr = await executor.run(f"python3 -m venv {shlex.quote(app_dir)}/venv", on_output=task.append_log)
            if code != 0:
                if callable(on_step_done):
                    on_step_done("venv", "error")
                task.fail(t("installer.melodi.venv_failed", error=stderr))
                return

            task.update(70, t("installer.melodi.installing_pip"))
            check_req_code, _, _ = await executor.run(f"test -f {shlex.quote(app_dir)}/requirements.txt")
            if check_req_code == 0:
                pip_cmd = f"{shlex.quote(app_dir)}/venv/bin/pip install --upgrade pip && {shlex.quote(app_dir)}/venv/bin/pip install -r {shlex.quote(app_dir)}/requirements.txt"
                code, _, stderr = await executor.run(pip_cmd, timeout=300.0, on_output=task.append_log)
                if code != 0:
                    task.update(75, t("installer.melodi.pip_warn", error=stderr.strip()[:200]))
            if callable(on_step_done):
                on_step_done("venv", "success")

        if setup_service:
            if callable(on_step_done):
                on_step_done("service", "running")
            task.update(85, t("installer.melodi.configuring_systemd"))
            ok, err = await MelodiInstaller.create_service(
                executor,
                service_name=service_name,
                app_dir=app_dir,
                port=port,
                use_venv=setup_venv,
                pg_service_name=kwargs.get("pg_service_name") or "postgresql",
                pg_port=int(kwargs.get("pg_port") or 5432),
                redis_port=int(kwargs.get("redis_port") or 6379),
                on_output=task.append_log,
            )
            if not ok:
                if callable(on_step_done):
                    on_step_done("service", "error")
                task.fail(t("installer.melodi.systemd_failed", error=err))
                return
            if callable(on_step_done):
                on_step_done("service", "success")

        task.complete(t("installer.melodi.done", path=app_dir))

    async def _install_windows(self, executor: Executor, task: TaskProgress, **kwargs):
        setup_venv = kwargs.get("setup_venv", True)
        setup_service = kwargs.get("setup_service", True)
        on_step_done = kwargs.get("on_step_done")
        service_name = kwargs.get("service_name") or "melodi"
        port = int(kwargs.get("port") or 5000)
        app_dir = kwargs.get("destination_dir") or kwargs.get("target_dir") or f"C:\\{service_name}"

        task.update(10, t("installer.melodi.checking_deps"))
        py_code, _, _ = await executor.run("python --version")
        if py_code != 0:
            await PackageManager.install(executor, "python3", on_output=task.append_log)

        if kwargs.get("source_dir"):
            deployed_dir = await self.deploy_source_folder(executor, task, kwargs["source_dir"], app_dir)
            if not deployed_dir or task.is_failed():
                return
            app_dir = deployed_dir
        elif kwargs.get("zip_path") or kwargs.get("url") or kwargs.get("download_url"):
            deployed_dir = await self.deploy_archive(executor, task, **kwargs)
            if not deployed_dir or task.is_failed():
                return
            app_dir = deployed_dir
        else:
            await executor.run(f'powershell -NoProfile -Command "New-Item -ItemType Directory -Force -Path \'{app_dir}\' | Out-Null"')

        if callable(on_step_done):
            on_step_done("melodi", "success")

        if setup_venv:
            if callable(on_step_done):
                on_step_done("venv", "running")
            task.update(55, t("installer.melodi.creating_venv", path=app_dir))
            code, _, stderr = await executor.run(f'python -m venv "{app_dir}\\venv"', on_output=task.append_log)
            if code != 0:
                if callable(on_step_done):
                    on_step_done("venv", "error")
                task.fail(t("installer.melodi.venv_failed", error=stderr))
                return

            task.update(70, t("installer.melodi.installing_pip"))
            req_check, req_out, _ = await executor.run(f'powershell -NoProfile -Command "Test-Path \'{app_dir}\\requirements.txt\'"')
            if req_check == 0 and req_out.strip().lower() == "true":
                pip_cmd = f'"{app_dir}\\venv\\Scripts\\pip.exe" install --upgrade pip && "{app_dir}\\venv\\Scripts\\pip.exe" install -r "{app_dir}\\requirements.txt"'
                code, _, stderr = await executor.run(pip_cmd, timeout=300.0, on_output=task.append_log)
                if code != 0:
                    task.update(75, t("installer.melodi.pip_warn", error=stderr.strip()[:200]))
            if callable(on_step_done):
                on_step_done("venv", "success")

        if setup_service:
            if callable(on_step_done):
                on_step_done("service", "running")
            task.update(85, t("installer.melodi.configuring_systemd"))
            python_exe = f"{app_dir}\\venv\\Scripts\\python.exe" if setup_venv else "python"
            bat_path = f"{app_dir}\\start_melodi.bat"
            task_name = win_task_name_for_service(service_name)
            bat_ps = _build_windows_bat_command(
                app_dir=app_dir,
                python_exe=python_exe,
                bat_path=bat_path,
                port=port,
                service_name=service_name,
                pg_port=kwargs.get("pg_port"),
                redis_port=kwargs.get("redis_port"),
            )
            await executor.run(bat_ps, on_output=task.append_log)

            task.update(92, t("installer.melodi.starting_service"))
            reg_cmd = (
                f'schtasks /Create /TN "{task_name}" /TR "\\"{bat_path}\\"" '
                f'/SC ONSTART /RL HIGHEST /F'
            )
            code, _, stderr = await executor.run(reg_cmd, on_output=task.append_log)
            if code != 0:
                if callable(on_step_done):
                    on_step_done("service", "error")
                task.fail(t("installer.melodi.systemd_failed", error=stderr))
                return
            await executor.run(f'powershell -NoProfile -Command "Start-ScheduledTask -TaskName \'{task_name}\'"', on_output=task.append_log)
            if callable(on_step_done):
                on_step_done("service", "success")

        task.complete(t("installer.melodi.done", path=app_dir))

    async def _install_native(self, executor: Executor, task: TaskProgress, **kwargs):
        setup_venv = kwargs.get("setup_venv", True)
        setup_service = kwargs.get("setup_service", True)
        on_step_done = kwargs.get("on_step_done")
        service_name = kwargs.get("service_name") or "melodi"
        port = int(kwargs.get("port") or 5000)

        task.update(10, t("installer.melodi.checking_deps"))
        check_code, _, _ = await executor.run("which python3 unzip curl wget git && python3 -m venv --help >/dev/null 2>&1")
        if check_code != 0:
            deps_res = await PackageManager.install(executor, "python3 python3-venv unzip curl wget git", on_output=task.append_log)
            if not deps_res["success"]:
                task.fail(t("installer.melodi.deps_failed", error=deps_res.get("stderr", "")))
                return

        app_dir = kwargs.get("destination_dir") or kwargs.get("target_dir") or f"/opt/{service_name}"
        if kwargs.get("source_dir"):
            deployed_dir = await self.deploy_source_folder(executor, task, kwargs["source_dir"], app_dir)
            if not deployed_dir or task.is_failed():
                return
            app_dir = deployed_dir
        elif kwargs.get("zip_path") or kwargs.get("url") or kwargs.get("download_url"):
            deployed_dir = await self.deploy_archive(executor, task, **kwargs)
            if not deployed_dir or task.is_failed():
                return
            app_dir = deployed_dir
        else:
            task.update(25, t("installer.melodi.prep_dir", path=app_dir))
            code, _, stderr = await executor.run_sudo(f"mkdir -p {shlex.quote(app_dir)} && chmod 755 {shlex.quote(app_dir)}", on_output=task.append_log)
            if code != 0:
                task.fail(t("installer.melodi.mkdir_failed", path=app_dir, error=stderr))
                return

        if callable(on_step_done):
            on_step_done("melodi", "success")

        if setup_venv:
            if callable(on_step_done):
                on_step_done("venv", "running")
            task.update(55, t("installer.melodi.creating_venv", path=app_dir))
            code, _, stderr = await executor.run_sudo(f"python3 -m venv {shlex.quote(app_dir)}/venv", on_output=task.append_log)
            if code != 0:
                if callable(on_step_done):
                    on_step_done("venv", "error")
                task.fail(t("installer.melodi.venv_failed", error=stderr))
                return

            task.update(70, t("installer.melodi.installing_pip"))
            check_req_code, _, _ = await executor.run(f"test -f {shlex.quote(app_dir)}/requirements.txt")
            if check_req_code == 0:
                pip_cmd = f"{shlex.quote(app_dir)}/venv/bin/pip install --upgrade pip && {shlex.quote(app_dir)}/venv/bin/pip install -r {shlex.quote(app_dir)}/requirements.txt"
                code, _, stderr = await executor.run_sudo(pip_cmd, timeout=300.0, on_output=task.append_log)
                if code != 0:
                    task.update(75, t("installer.melodi.pip_warn", error=stderr.strip()[:200]))
            if callable(on_step_done):
                on_step_done("venv", "success")

        if setup_service:
            if callable(on_step_done):
                on_step_done("service", "running")
            task.update(85, t("installer.melodi.configuring_systemd"))
            pg_service_name = kwargs.get("pg_service_name") or "postgresql"
            pg_port = int(kwargs.get("pg_port") or 5432)
            redis_port = int(kwargs.get("redis_port") or 6379)
            ok, err = await MelodiInstaller.create_service(
                executor,
                service_name=service_name,
                app_dir=app_dir,
                port=port,
                use_venv=setup_venv,
                pg_service_name=pg_service_name,
                pg_port=pg_port,
                redis_port=redis_port,
                on_output=task.append_log,
            )
            if not ok:
                if callable(on_step_done):
                    on_step_done("service", "error")
                task.fail(t("installer.melodi.systemd_failed", error=err))
                return
            if callable(on_step_done):
                on_step_done("service", "success")

        task.complete(t("installer.melodi.done", path=app_dir))

    @staticmethod
    async def create_service(
        executor: Executor,
        service_name: str,
        app_dir: str,
        port: int = 5000,
        use_venv: Optional[bool] = None,
        pg_service_name: str = "postgresql",
        pg_port: int = 5432,
        redis_port: int = 6379,
        plateform: Optional[str] = None,
        env: str = "prod",
        host: str = "0.0.0.0",
        on_output=None,
    ) -> tuple[bool, str]:
        """Crée ou recrée et démarre le service système à partir d'un dossier source installé."""
        if await executor.is_windows():
            if use_venv is None:
                c_v, o_v, _ = await executor.run(f'powershell -NoProfile -Command "Test-Path \'{app_dir}\\venv\\Scripts\\python.exe\'"')
                use_venv = c_v == 0 and o_v.strip().lower() == "true"
            python_exe = f"{app_dir}\\venv\\Scripts\\python.exe" if use_venv else "python"
            bat_path = f"{app_dir}\\start_melodi.bat"
            task_name = win_task_name_for_service(service_name)
            bat_ps = _build_windows_bat_command(
                app_dir=app_dir,
                python_exe=python_exe,
                bat_path=bat_path,
                port=port,
                service_name=service_name,
                pg_port=pg_port,
                redis_port=redis_port,
                plateform=plateform or "windows",
                env=env,
                host=host,
            )
            await executor.run(bat_ps, on_output=on_output)
            reg_cmd = (
                f'schtasks /Create /TN "{task_name}" /TR "\\"{bat_path}\\"" '
                f'/SC ONSTART /RL HIGHEST /F'
            )
            code, _, stderr = await executor.run(reg_cmd, on_output=on_output)
            if code != 0:
                return False, stderr.strip()
            await executor.run(f'powershell -NoProfile -Command "Start-ScheduledTask -TaskName \'{task_name}\'"', on_output=on_output)
            return True, ""

        if await executor.is_macos():
            c_h, o_h, _ = await executor.run("echo $HOME")
            home = o_h.strip() if c_h == 0 and o_h.strip() else os.path.expanduser("~")
            if use_venv is None:
                c_v, _, _ = await executor.run(f"test -x {shlex.quote(app_dir)}/venv/bin/python3")
                use_venv = c_v == 0
            python_bin = f"{app_dir}/venv/bin/python3" if use_venv else "/usr/bin/python3"
            log_dir = f"{home}/Library/Logs/melodi"
            log_path = f"{log_dir}/{service_name}.log"
            plist_dir = f"{home}/Library/LaunchAgents"
            plist_path = f"{plist_dir}/com.melodi.{service_name}.plist"
            plist_xml = MACOS_PLIST_TEMPLATE.format(
                service_name=service_name,
                app_dir=app_dir,
                python_bin=python_bin,
                plateform=plateform or "darwin",
                env=env,
                port=port,
                host=host,
                pg_port=pg_port,
                redis_port=redis_port,
                log_path=log_path,
            )
            b64 = base64.b64encode(plist_xml.encode("utf-8")).decode("ascii")
            cmd = (
                f"mkdir -p {shlex.quote(plist_dir)} {shlex.quote(log_dir)} && "
                f"printf '%s' {shlex.quote(b64)} | base64 -D > {shlex.quote(plist_path)} && "
                f"(launchctl unload {shlex.quote(plist_path)} 2>/dev/null || true) && "
                f"launchctl load -w {shlex.quote(plist_path)}"
            )
            code, _, stderr = await executor.run(cmd, on_output=on_output)
            return code == 0, stderr.strip()

        if use_venv is None:
            c_v, _, _ = await executor.run(f"test -x {shlex.quote(app_dir)}/venv/bin/python3")
            use_venv = c_v == 0
        python_bin = f"{app_dir}/venv/bin/python3" if use_venv else "/usr/bin/python3"
        unit_content = SYSTEMD_UNIT_TEMPLATE.format(
            service_name=service_name,
            pg_service_name=pg_service_name,
            app_dir=app_dir,
            port=port,
            pg_port=pg_port,
            redis_port=redis_port,
            python_bin=python_bin,
            plateform=plateform or "linux",
            env=env,
            host=host,
        )
        escaped_unit = unit_content.replace('"', '\\"')
        cmd = f'echo "{escaped_unit}" | tee /etc/systemd/system/{shlex.quote(service_name)}.service > /dev/null'
        code, _, stderr = await executor.run_sudo(cmd, on_output=on_output)
        if code != 0:
            return False, stderr.strip()
        code2, _, stderr2 = await executor.run_sudo(
            f"systemctl daemon-reload && systemctl enable --now {shlex.quote(service_name)}",
            on_output=on_output,
        )
        return code2 == 0, stderr2.strip()

    async def update_native(
        self,
        executor: Executor,
        task: TaskProgress,
        app_dir: str,
        service_name: str = "melodi",
        source_dir: Optional[str] = None,
        zip_path: Optional[str] = None,
        url: Optional[str] = None,
    ) -> None:
        """Met à jour une installation native MELODI ERP (code optionnel + dépendances pip + redémarrage service)."""
        from app.system.systemd_manager import SystemdManager

        is_win = await executor.is_windows()
        is_mac = await executor.is_macos()

        if source_dir:
            task.update(20, t("installer.melodi.updating_source", path=app_dir))
            deployed = await self.deploy_source_folder(executor, task, source_dir, app_dir)
            if not deployed or task.is_failed():
                return
            app_dir = deployed
        elif zip_path or url:
            task.update(20, t("installer.melodi.updating_source", path=app_dir))
            deployed = await self.deploy_archive(
                executor, task, zip_path=zip_path, url=url,
                source_type="url" if url else None, destination_dir=app_dir,
                delete_zip=bool(url or executor.name != "Localhost"),
            )
            if not deployed or task.is_failed():
                return
            app_dir = deployed

        task.update(60, t("installer.melodi.updating_pip"))
        if is_win:
            c_v, o_v, _ = await executor.run(f'powershell -NoProfile -Command "Test-Path \'{app_dir}\\venv\\Scripts\\pip.exe\'"')
            c_r, o_r, _ = await executor.run(f'powershell -NoProfile -Command "Test-Path \'{app_dir}\\requirements.txt\'"')
            if c_v == 0 and o_v.strip().lower() == "true" and c_r == 0 and o_r.strip().lower() == "true":
                pip_cmd = f'"{app_dir}\\venv\\Scripts\\pip.exe" install --upgrade -r "{app_dir}\\requirements.txt"'
                code, _, stderr = await executor.run(pip_cmd, timeout=300.0, on_output=task.append_log)
                if code != 0:
                    task.update(70, t("installer.melodi.pip_warn", error=stderr.strip()[:200]))
        else:
            c_v, _, _ = await executor.run(f"test -x {shlex.quote(app_dir)}/venv/bin/pip")
            c_r, _, _ = await executor.run(f"test -f {shlex.quote(app_dir)}/requirements.txt")
            if c_v == 0 and c_r == 0:
                pip_cmd = f"{shlex.quote(app_dir)}/venv/bin/pip install --upgrade -r {shlex.quote(app_dir)}/requirements.txt"
                if is_mac:
                    code, _, stderr = await executor.run(pip_cmd, timeout=300.0, on_output=task.append_log)
                else:
                    code, _, stderr = await executor.run_sudo(pip_cmd, timeout=300.0, on_output=task.append_log)
                if code != 0:
                    task.update(70, t("installer.melodi.pip_warn", error=stderr.strip()[:200]))

        task.update(85, t("installer.melodi.restarting_service", name=service_name))
        res = await SystemdManager.restart(executor, service_name, on_output=task.append_log)
        if not res["success"]:
            task.fail(res["message"])
            return

        task.complete(t("installer.melodi.update_done", name=service_name))
