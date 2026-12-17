import base64
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from noverin.application import secrets as secret_module


def test_credential_failure_disables_persistent_approvals(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_module, "sys", SimpleNamespace(platform="darwin"))
    store = secret_module.SecretStore(tmp_path)
    monkeypatch.setattr(store, "get", Mock(return_value=""))
    monkeypatch.setattr(store, "set", Mock(side_effect=RuntimeError("unavailable")))
    assert store.permission_signing_key() is None


def test_native_keyring_preserves_service_and_signing_key(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_module, "sys", SimpleNamespace(platform="darwin"))
    values = {}

    def credential(service, account, value, timeout):
        assert service == secret_module.SERVICE
        if value is None:
            return values.get(account)
        values[account] = value
        return None

    monkeypatch.setattr(secret_module, "_credential_call", credential)
    store = secret_module.SecretStore(tmp_path)
    store.set("test_provider", "fixture")
    assert store.get("test_provider", allow_environment=False) == "fixture"
    assert len(store.permission_signing_key()) == 32
    assert store.permission_signing_key() == secret_module.SecretStore(tmp_path).permission_signing_key()
    assert not store.path.exists()


def test_linux_requires_environment_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_module, "sys", SimpleNamespace(platform="linux"))
    store = secret_module.SecretStore(tmp_path)
    monkeypatch.setenv("NOVERIN_TEST_PROVIDER_API_KEY", "fixture")
    assert store.get("test_provider") == "fixture"
    assert store.get("test_provider", allow_environment=False) == ""
    assert store.permission_signing_key() is None
    with pytest.raises(RuntimeError, match="Unable to store"):
        store.set("test_provider", "fixture")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native credential vault and DPAPI")
def test_windows_dpapi_migrates_without_persisting_plaintext(tmp_path):
    import win32crypt

    store = secret_module.SecretStore(tmp_path)
    plaintext = "noverin-fixture-api-key"
    account = "test_provider"
    encrypted = win32crypt.CryptProtectData(
        plaintext.encode(), secret_module.SERVICE, secret_module.SERVICE.encode(), None, None, 1,
    )
    store.path.write_text(json.dumps({
        account: {"encoding": "dpapi", "value": base64.b64encode(encrypted).decode()},
    }))
    try:
        assert store.get(account, allow_environment=False) == plaintext
        assert secret_module._native_keyring().get_password(store.service, account) == plaintext
        assert plaintext not in store.path.read_text(encoding="utf-8")
        assert store.source(account) == "dpapi"
        store.path.unlink()
        assert secret_module.SecretStore(tmp_path).get(account, allow_environment=False) == plaintext
    finally:
        if secret_module._native_keyring().get_password(store.service, account) is not None:
            secret_module._native_keyring().delete_password(store.service, account)
