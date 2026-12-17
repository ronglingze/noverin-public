"""OS credential storage; never fall back to a plaintext keyring."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

SERVICE = "com.noverin.desktop.model-api-key"


def _native_keyring():
    # Select only native backends, not user-configured plaintext plugins.
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
        return Keyring()
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring
        return WinVaultKeyring()
    raise RuntimeError("Use an environment variable on this platform")


def _credential_call(service: str, account: str, value: str | None, timeout: float | None) -> str | None:
    if timeout is not None:
        # Native credential APIs can block on an OS prompt. Keep the bounded
        # startup path and pass credentials over stdin, never command arguments.
        result = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve())],
            input=json.dumps([service, account, value]), text=True,
            capture_output=True, check=True, timeout=timeout,
        )
        return json.loads(result.stdout)
    backend = _native_keyring()
    if value is None:
        return backend.get_password(service, account)
    backend.set_password(service, account, value)
    return None


class SecretStore:
    def __init__(self, settings_dir: Path):
        self.path = settings_dir / "secrets.json"
        # Keep existing macOS service/account names. Preserve per-directory
        # credential scope on Windows when moving out of the old DPAPI file.
        self.service = SERVICE if sys.platform != "win32" else (
            SERVICE + ":" + hashlib.sha256(str(self.path.resolve()).casefold().encode()).hexdigest()[:24]
        )

    def permission_signing_key(self) -> bytes | None:
        if sys.platform not in {"darwin", "win32"}:
            return None
        account = "__permission_rules_signing_key_v2"
        try:
            encoded = self.get(account, allow_environment=False, timeout=5)
            if not encoded:
                self.set(account, base64.b64encode(secrets.token_bytes(32)).decode("ascii"), timeout=5)
                encoded = self.get(account, allow_environment=False, timeout=5)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return None
        if not encoded:
            return None
        try:
            key = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise RuntimeError("permission signing key is invalid") from exc
        if len(key) < 32:
            raise RuntimeError("permission signing key is too short")
        return key

    def _legacy_windows(self, provider: str) -> str | None:
        if sys.platform != "win32" or not self.path.is_file():
            return None
        entry = json.loads(self.path.read_text(encoding="utf-8")).get(provider)
        if not isinstance(entry, dict) or entry.get("encoding") != "dpapi":
            return None
        # Migrate only previously encrypted entries. pywin32 owns the native
        # DPAPI call; retain the old encrypted file as a rollback backup.
        import win32crypt
        _, raw = win32crypt.CryptUnprotectData(
            base64.b64decode(entry["value"], validate=True), SERVICE.encode(), None, None, 1,
        )
        return raw.decode("utf-8")

    def get(self, provider: str, *, allow_environment: bool = True, timeout: float | None = None) -> str:
        if allow_environment and (env := os.getenv(f"NOVERIN_{provider.upper()}_API_KEY", "")):
            return env
        if sys.platform not in {"darwin", "win32"}:
            return ""
        try:
            value = _credential_call(self.service, provider, None, timeout)
            if value is None and (value := self._legacy_windows(provider)) is not None:
                self.set(provider, value, timeout=timeout)
            return value or ""
        except Exception:
            if timeout is not None:
                raise RuntimeError("OS credential store unavailable") from None
            return ""

    def source(self, provider: str) -> str:
        if os.getenv(f"NOVERIN_{provider.upper()}_API_KEY", ""):
            return "environment"
        if not self.get(provider, allow_environment=False):
            return "none"
        # Keep the existing RPC source labels for frontend compatibility.
        return "keychain" if sys.platform == "darwin" else "dpapi"

    def set(self, provider: str, secret: str, *, timeout: float | None = None) -> None:
        try:
            _credential_call(self.service, provider, secret, timeout)
        except Exception:
            raise RuntimeError("Unable to store credential in the OS credential store") from None

if __name__ == "__main__":
    print(json.dumps(_credential_call(*json.load(sys.stdin), None)))
