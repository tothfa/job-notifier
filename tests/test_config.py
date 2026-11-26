import importlib
import os
from typing import Any

import dotenv
import pytest
from pydantic_settings.sources import DotEnvSettingsSource

import config


def test_settings_env_file_is_disabled_in_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tesztfutás közben a Settings env_file=None beállítással fut és nem olvassa be a .env fájlt."""
    assert os.environ.get("ENV_FILE") == ""
    assert config.Settings.model_config.get("env_file") is None

    def _fail_dotenv_read(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("A .env fájl nem olvasható be tesztfutás közben.")

    dotenv_provider = importlib.import_module(DotEnvSettingsSource.__module__)
    monkeypatch.setattr(DotEnvSettingsSource, "_read_env_file", _fail_dotenv_read)
    monkeypatch.setattr(
        DotEnvSettingsSource, "_static_read_env_file", staticmethod(_fail_dotenv_read)
    )
    monkeypatch.setattr(dotenv, "dotenv_values", _fail_dotenv_read)
    if hasattr(dotenv_provider, "dotenv_values"):
        monkeypatch.setattr(dotenv_provider, "dotenv_values", _fail_dotenv_read)

    original_read_env_files = DotEnvSettingsSource._read_env_files
    read_env_files_calls: list[tuple[Any, dict[str, str | None]]] = []

    def _spy_read_env_files(self: DotEnvSettingsSource) -> dict[str, str | None]:
        result = dict(original_read_env_files(self))
        read_env_files_calls.append((self.env_file, result))
        return result

    monkeypatch.setattr(DotEnvSettingsSource, "_read_env_files", _spy_read_env_files)
    monkeypatch.delenv("LOG_LEVEL", raising=False)

    loaded = config.Settings()
    assert read_env_files_calls == [(None, {})]
    assert loaded.db_user == "test_user"
    assert loaded.log_level == "INFO"


def test_resolve_env_file_supports_default_empty_and_custom_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Az ENV_FILE kezelése támogatja az alapértelmezett '.env', az üres (None) és az egyéni útvonalat."""
    monkeypatch.delenv("ENV_FILE", raising=False)
    assert config._resolve_env_file() == ".env"

    monkeypatch.setenv("ENV_FILE", "")
    assert config._resolve_env_file() is None

    monkeypatch.setenv("ENV_FILE", "   ")
    assert config._resolve_env_file() is None

    monkeypatch.setenv("ENV_FILE", "/tmp/custom.env")
    assert config._resolve_env_file() == "/tmp/custom.env"
