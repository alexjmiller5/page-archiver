"""Portable, side-effect-free runtime configuration."""

import json
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, JsonConfigSettingsSource, SettingsConfigDict


def default_state_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/page-archiver"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "page-archiver"


def config_directory() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "page-archiver"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PAGE_ARCHIVER_", hide_input_in_errors=True)

    state_dir: Path = Field(default_factory=default_state_dir)
    hub_url: str | None = None
    hub_token: SecretStr | None = Field(default=None, exclude=True)
    credential_command: list[str] | None = None
    subscription_id: str | None = None
    capture_table: str | None = None
    artifact_prefix: str | None = None
    max_pending_jobs: int = Field(default=10_000, ge=100, le=1_000_000)
    browser_executable: Path | None = None
    capture_timeout: int = Field(default=90, ge=1, le=600)
    max_artifact_bytes: int = Field(default=50 * 1024 * 1024, ge=1024, le=250 * 1024 * 1024)
    max_screenshot_pixels: int = Field(default=50_000_000, ge=1_000_000, le=200_000_000)

    min_screenshot_scale: float = Field(default=1.0, ge=0.5, le=1.0)
    retain_partial: bool = False
    browser_headless: bool = True

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        directory = config_directory()
        return (
            init_settings,
            env_settings,
            JsonConfigSettingsSource(settings_cls, json_file=directory / "config.json"),
            JsonConfigSettingsSource(settings_cls, json_file=directory / "adopted.json"),
            file_secret_settings,
        )

    @field_validator("state_dir", "browser_executable")
    @classmethod
    def expand_path(cls, value: Path | None) -> Path | None:
        return value.expanduser().absolute() if value is not None else None

    @field_validator("hub_url")
    @classmethod
    def valid_hub(cls, value: str | None) -> str | None:
        if value is None:
            return None
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or url.path not in ("", "/")
        ):
            raise ValueError("hub_url must be an HTTPS origin without credentials")
        return value.rstrip("/")

    @field_validator("subscription_id")
    @classmethod
    def valid_subscription(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value
        ):
            raise ValueError("subscription_id must be a canonical hub subscription ID")
        return value

    @field_validator("capture_table")
    @classmethod
    def valid_table(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", value):
            raise ValueError("capture_table must be a canonical table identifier")
        return value

    @field_validator("artifact_prefix")
    @classmethod
    def valid_prefix(cls, value: str | None) -> str | None:
        if value is not None and (
            not value.endswith("/")
            or value == "/"
            or "%" in value
            or "\\" in value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or any(p in ("", ".", "..") for p in value[:-1].split("/"))
        ):
            raise ValueError("artifact_prefix must be a canonical key prefix ending in slash")
        return value


def save_adopted_settings(settings: Settings) -> Path:
    path = config_directory() / "adopted.json"
    values = settings.model_dump(mode="json", exclude={"hub_token", "credential_command"})
    data = (json.dumps(values, indent=2, sort_keys=True) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A no-replace publication preserves a previous adoption, including on a race.
    with NamedTemporaryFile(dir=path.parent, prefix=".adopted-", delete_on_close=False) as draft:
        draft.write(data)
        draft.flush()
        os.fsync(draft.fileno())
        try:
            os.link(draft.name, path)
        except FileExistsError:
            if path.is_symlink() or path.read_bytes() != data:
                raise ValueError("adopted_configuration_changed") from None
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    return path
