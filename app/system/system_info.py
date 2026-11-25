"""
SystemInfo: Collecting system health metrics (CPU, RAM, Disk, Uptime) locally and remotely.
"""

import os
import psutil
import time
from typing import Dict, Any
from app.remote.executor import Executor
from app.remote.local_executor import LocalExecutor

class SystemInfo:
    @staticmethod
    async def get_metrics(executor: Executor) -> Dict[str, Any]:
        """Récupère les métriques système (CPU, RAM, Disque, Uptime)."""
        if isinstance(executor, LocalExecutor):
            return SystemInfo._get_local_metrics()
        return await SystemInfo._get_remote_metrics(executor)

    @staticmethod
    def _get_local_metrics() -> Dict[str, Any]:
        cpu_pct = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage(os.path.abspath(os.sep))
        boot_time = psutil.boot_time()
        uptime_sec = time.time() - boot_time

        hours, remainder = divmod(int(uptime_sec), 3600)
        days, hours = divmod(hours, 24)
        minutes, _ = divmod(remainder, 60)

        uptime_str = f"{days}d {hours}h {minutes}m" if days > 0 else f"{hours}h {minutes}m"

        return {
            "cpu_percent": round(cpu_pct, 1),
            "ram_used_gb": round((mem.total - mem.available) / (1024**3), 2),
            "ram_total_gb": round(mem.total / (1024**3), 2),
            "ram_percent": round(mem.percent, 1),
            "disk_used_gb": round(disk.used / (1024**3), 2),
            "disk_total_gb": round(disk.total / (1024**3), 2),
            "disk_percent": round(disk.percent, 1),
            "uptime_seconds": round(uptime_sec, 0),
            "uptime_formatted": uptime_str,
            "status": "online"
        }

    @staticmethod
    async def _get_remote_metrics(executor: Executor) -> Dict[str, Any]:
        if await executor.is_windows():
            ps = (
                "powershell -NoProfile -Command \""
                "$cpu = (Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average; "
                "$os = Get-CimInstance Win32_OperatingSystem; "
                "$tot = [math]::Round($os.TotalVisibleMemorySize / 1MB, 1); "
                "$used = [math]::Round(($os.TotalVisibleMemorySize - $os.FreePhysicalMemory) / 1MB, 1); "
                "$mpct = [math]::Round($used * 100 / $tot, 1); "
                "$d = Get-CimInstance Win32_LogicalDisk -Filter \\\"DeviceID='C:'\\\"; "
                "$dtot = [math]::Round($d.Size / 1GB, 1); "
                "$dused = [math]::Round(($d.Size - $d.FreeSpace) / 1GB, 1); "
                "$dpct = [math]::Round($dused * 100 / $dtot, 1); "
                "$up = (Get-Date) - $os.LastBootUpTime; "
                "Write-Output ('CPU: ' + $cpu); "
                "Write-Output ('MEM: ' + $used + ' ' + $tot + ' ' + $mpct); "
                "Write-Output ('DISK: ' + $dused + ' ' + $dtot + ' ' + $dpct); "
                "Write-Output ('UPTIME: ' + $up.Days + 'd ' + $up.Hours + 'h ' + $up.Minutes + 'm')\""
            )
            cmd = ps
        elif await executor.is_macos():
            cmd = (
                "echo CPU: $(top -l 1 -n 0 | awk '/CPU usage/{gsub(/%/,\"\"); print $3 + $5}') && "
                "echo MEM: $(vm_stat | awk -v tot=$(sysctl -n hw.memsize) "
                "'/page size of/{ps=$8} /Pages active/{a=$3} /Pages wired/{w=$4} "
                "END{gsub(/\\./,\"\",a); gsub(/\\./,\"\",w); u=(a+w)*ps/1073741824; t=tot/1073741824; "
                "printf \"%.1f %.1f %.1f\", u, t, (t>0 ? u*100/t : 0)}') && "
                "echo DISK: $(df -h / | awk 'NR==2{printf \"%s %s %s\", $3, $2, $5}') && "
                "echo UPTIME: $(uptime | sed 's/.*up //; s/, [0-9]* user.*//')"
            )
        else:
            cmd = (
                "echo CPU: $(top -bn1 | grep 'Cpu(s)' | awk '{print $2 + $4}') && "
                "echo MEM: $(free -m | awk 'NR==2{printf \"%.1f %.1f %.1f\", $3/1024, $2/1024, $3*100/$2}') && "
                "echo DISK: $(df -h / | awk 'NR==2{printf \"%s %s %s\", $3, $2, $5}') && "
                "echo UPTIME: $(uptime -p || uptime)"
            )
        code, stdout, _ = await executor.run(cmd, timeout=5.0)
        if code != 0:
            return {
                "cpu_percent": 0.0,
                "ram_used_gb": 0.0,
                "ram_total_gb": 0.0,
                "ram_percent": 0.0,
                "disk_used_gb": "0",
                "disk_total_gb": "0",
                "disk_percent": 0.0,
                "uptime_formatted": "Indisponible",
                "status": "offline"
            }

        lines = stdout.splitlines()
        metrics = {
            "cpu_percent": 0.0,
            "ram_used_gb": 0.0,
            "ram_total_gb": 0.0,
            "ram_percent": 0.0,
            "disk_used_gb": "0",
            "disk_total_gb": "0",
            "disk_percent": 0.0,
            "uptime_formatted": "Actif",
            "status": "online"
        }

        for line in lines:
            if line.startswith("CPU:"):
                try: metrics["cpu_percent"] = float(line.split(":")[1].strip())
                except Exception: pass
            elif line.startswith("MEM:"):
                try:
                    parts = line.split(":")[1].strip().split()
                    metrics["ram_used_gb"] = float(parts[0])
                    metrics["ram_total_gb"] = float(parts[1])
                    metrics["ram_percent"] = float(parts[2])
                except Exception: pass
            elif line.startswith("DISK:"):
                try:
                    parts = line.split(":")[1].strip().split()
                    metrics["disk_used_gb"] = parts[0]
                    metrics["disk_total_gb"] = parts[1]
                    metrics["disk_percent"] = float(parts[2].replace("%", ""))
                except Exception: pass
            elif line.startswith("UPTIME:"):
                metrics["uptime_formatted"] = line.split(":", 1)[1].strip()

        return metrics
