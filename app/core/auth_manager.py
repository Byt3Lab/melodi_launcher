"""
AuthManager: Gestion locale des comptes utilisateurs (max 3) avec hachage PBKDF2-HMAC-SHA256.
Aucun mot de passe en clair n'est jamais stocké.
"""

import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.utils.helpers import get_user_config_dir

MAX_USERS = 3
PBKDF2_ITERATIONS = 200_000
USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,32}$")
MIN_PASSWORD_LEN = 6


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hash_password(password: str, salt_hex: str) -> str:
    salt = bytes.fromhex(salt_hex)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return digest.hex()


class AuthManager:
    def __init__(self, users_file_path: Optional[str] = None):
        if users_file_path is None:
            users_file_path = os.path.join(get_user_config_dir(), "users.json")
        self.users_file_path = users_file_path
        self._users: Dict[str, Dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        self._users.clear()
        if not os.path.exists(self.users_file_path):
            return
        try:
            with open(self.users_file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and item.get("username"):
                        key = item["username"].lower()
                        self._users[key] = item
        except Exception as exc:
            print(f"[AuthManager] Error loading users.json: {exc}")

    def save(self) -> bool:
        try:
            parent = os.path.dirname(self.users_file_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.users_file_path, "w", encoding="utf-8") as f:
                json.dump(list(self._users.values()), f, indent=4, ensure_ascii=False)
            if os.name != "nt":
                try:
                    os.chmod(self.users_file_path, 0o600)
                except OSError:
                    pass
            return True
        except Exception as exc:
            print(f"[AuthManager] Save error: {exc}")
            return False

    def has_users(self) -> bool:
        return len(self._users) > 0

    def user_count(self) -> int:
        return len(self._users)

    def can_add_user(self) -> bool:
        return len(self._users) < MAX_USERS

    @staticmethod
    def _public_user(record: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "username": record["username"],
            "role": record.get("role", "admin"),
            "created_at": record.get("created_at", ""),
            "last_login_at": record.get("last_login_at", ""),
        }

    def list_users(self) -> List[Dict[str, Any]]:
        return [
            self._public_user(u)
            for u in sorted(self._users.values(), key=lambda x: x.get("created_at", ""))
        ]

    def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        rec = self._users.get((username or "").strip().lower())
        return self._public_user(rec) if rec else None

    def is_admin(self, username: Optional[str]) -> bool:
        if not username:
            return False
        rec = self._users.get(username.strip().lower())
        return bool(rec and rec.get("role", "admin") == "admin")

    def create_user(
        self,
        username: str,
        password: str,
        role: str = "admin",
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        if actor_username is not None and self.has_users() and not self.is_admin(actor_username):
            return {"success": False, "error": "forbidden"}
        clean_user = (username or "").strip()
        if not USERNAME_RE.match(clean_user):
            return {"success": False, "error": "invalid_username"}
        if len(password or "") < MIN_PASSWORD_LEN:
            return {"success": False, "error": "password_too_short"}
        if not self.can_add_user():
            return {"success": False, "error": "max_users_reached"}
        key = clean_user.lower()
        if key in self._users:
            return {"success": False, "error": "username_exists"}

        resolved_role = role if role in ("admin", "operator") else "admin"
        if not self.has_users():
            resolved_role = "admin"

        salt_hex = os.urandom(16).hex()
        record = {
            "username": clean_user,
            "role": resolved_role,
            "salt": salt_hex,
            "password_hash": _hash_password(password, salt_hex),
            "created_at": _now_iso(),
            "last_login_at": "",
        }
        self._users[key] = record
        self.save()
        return {"success": True, "user": self._public_user(record)}

    def verify_password(self, username: str, password: str) -> bool:
        key = (username or "").strip().lower()
        record = self._users.get(key)
        if not record or not password:
            return False
        salt_hex = record.get("salt", "")
        expected = record.get("password_hash", "")
        if not salt_hex or not expected:
            return False
        computed = _hash_password(password, salt_hex)
        return hmac.compare_digest(computed, expected)

    def authenticate(self, username: str, password: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        key = (username or "").strip().lower()
        if not self.verify_password(key, password):
            return False, None
        record = self._users[key]
        record["last_login_at"] = _now_iso()
        self.save()
        return True, self._public_user(record)

    def change_password(
        self,
        username: str,
        new_password: str,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = (username or "").strip().lower()
        if key not in self._users:
            return {"success": False, "error": "user_not_found"}
        if actor_username is not None and actor_username.strip().lower() != key and not self.is_admin(actor_username):
            return {"success": False, "error": "forbidden"}
        if len(new_password or "") < MIN_PASSWORD_LEN:
            return {"success": False, "error": "password_too_short"}
        salt_hex = os.urandom(16).hex()
        self._users[key]["salt"] = salt_hex
        self._users[key]["password_hash"] = _hash_password(new_password, salt_hex)
        self.save()
        return {"success": True}

    def delete_user(self, username: str, actor_username: Optional[str] = None) -> Dict[str, Any]:
        key = (username or "").strip().lower()
        if key not in self._users:
            return {"success": False, "error": "user_not_found"}
        if actor_username is not None and not self.is_admin(actor_username):
            return {"success": False, "error": "forbidden"}
        if actor_username and key == actor_username.strip().lower():
            return {"success": False, "error": "cannot_delete_self"}
        if len(self._users) <= 1:
            return {"success": False, "error": "cannot_delete_last_user"}
        if self._users[key].get("role", "admin") == "admin":
            admin_count = sum(1 for u in self._users.values() if u.get("role", "admin") == "admin")
            if admin_count <= 1:
                return {"success": False, "error": "cannot_delete_last_admin"}
        del self._users[key]
        self.save()
        return {"success": True}
