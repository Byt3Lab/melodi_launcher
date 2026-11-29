"""
AuditLogger: Journal d'audit persistant au format JSON Lines (audit.jsonl)
pour tracer chaque action effectuée dans MELODI Launcher.
"""

import csv
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.utils.helpers import get_user_config_dir


class AuditLogger:
    def __init__(self, audit_file_path: Optional[str] = None):
        if audit_file_path is None:
            audit_file_path = os.path.join(get_user_config_dir(), "audit.jsonl")
        self.audit_file_path = audit_file_path

    def log(
        self,
        action: str,
        target: str = "",
        status: str = "success",
        details: str = "",
        username: Optional[str] = None,
        server_id: str = "local",
        server_name: str = "Localhost",
    ) -> Dict[str, Any]:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "username": (username or "system").strip() or "system",
            "server_id": server_id or "local",
            "server_name": server_name or server_id or "Localhost",
            "action": action,
            "target": target or "",
            "status": status or "success",
            "details": details or "",
        }
        try:
            parent = os.path.dirname(self.audit_file_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.audit_file_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            if os.name != "nt":
                try:
                    os.chmod(self.audit_file_path, 0o600)
                except OSError:
                    pass
        except Exception as exc:
            print(f"[AuditLogger] Write error: {exc}")
        return entry

    def read_entries(
        self,
        limit: int = 500,
        username: Optional[str] = None,
        action_prefix: Optional[str] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if not os.path.exists(self.audit_file_path):
            return []
        entries: List[Dict[str, Any]] = []
        try:
            with open(self.audit_file_path, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    if username and item.get("username", "").lower() != username.lower():
                        continue
                    if action_prefix and not str(item.get("action", "")).startswith(action_prefix):
                        continue
                    if status and item.get("status") != status:
                        continue
                    if search:
                        q = search.lower()
                        hay = " ".join(
                            str(item.get(k, ""))
                            for k in ("username", "server_name", "action", "target", "status", "details")
                        ).lower()
                        if q not in hay:
                            continue
                    entries.append(item)
        except Exception as exc:
            print(f"[AuditLogger] Read error: {exc}")
            return []

        entries.reverse()
        if limit and limit > 0:
            return entries[:limit]
        return entries

    def export_json(self, dest_path: str, entries: Optional[List[Dict[str, Any]]] = None) -> bool:
        data = entries if entries is not None else self.read_entries(limit=0)
        try:
            with open(dest_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            return True
        except Exception as exc:
            print(f"[AuditLogger] Export JSON error: {exc}")
            return False

    def export_csv(self, dest_path: str, entries: Optional[List[Dict[str, Any]]] = None) -> bool:
        data = entries if entries is not None else self.read_entries(limit=0)
        fields = ["timestamp", "username", "server_id", "server_name", "action", "target", "status", "details"]
        try:
            with open(dest_path, "w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                writer.writeheader()
                for row in data:
                    writer.writerow(row)
            return True
        except Exception as exc:
            print(f"[AuditLogger] Export CSV error: {exc}")
            return False
