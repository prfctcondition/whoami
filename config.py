"""Application paths and Riot Client discovery helpers."""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

LOGGER = logging.getLogger(__name__)

APP_VERSION = "1.0.3"
GITHUB_REPO = "prfctcondition/whoami"
GITHUB_RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"


def _local_appdata_dir() -> Path:
    """Return %LOCALAPPDATA%, with a safe fallback for unusual environments."""
    value = os.environ.get("LOCALAPPDATA")
    if value:
        return Path(value)
    return Path.home() / "AppData" / "Local"


# Project layout
BASE_DIR = Path(__file__).resolve().parent
RESOURCE_DIR = (
    Path(sys._MEIPASS)
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")
    else BASE_DIR
)
UI_DIR = RESOURCE_DIR / "ui"
DATA_DIR = (
    _local_appdata_dir() / "whoami"
    if getattr(sys, "frozen", False)
    else BASE_DIR / "data"
)
SESSIONS_DIR = DATA_DIR / "sessions"
DB_PATH = DATA_DIR / "accounts.db"
SKINS_CACHE_PATH = DATA_DIR / "skins_cache.json"


def _program_data_dir() -> Path:
    """Return %PROGRAMDATA%, with a safe fallback for unusual environments."""
    value = os.environ.get("PROGRAMDATA")
    if value:
        return Path(value)
    return Path(r"C:\ProgramData")


RIOT_SETTINGS_PATH = (
    _local_appdata_dir()
    / "Riot Games"
    / "Riot Client"
    / "Data"
    / "RiotGamesPrivateSettings.yaml"
)
RIOT_INSTALLS_PATH = _program_data_dir() / "Riot Games" / "RiotClientInstalls.json"
RIOT_CLIENT_FALLBACK_PATH = Path(r"C:\Riot Games\Riot Client\RiotClientServices.exe")


def ensure_data_dirs() -> None:
    """Create all application data directories if they do not exist."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        LOGGER.exception("Unable to create application data directories")
        raise RuntimeError(
            f"Не удалось создать каталоги данных в {DATA_DIR}"
        ) from exc


def _validated_install_path(value: object) -> str:
    """Expand a path from RiotClientInstalls.json and ensure it is a file."""
    if not isinstance(value, str) or not value.strip():
        return ""

    expanded = os.path.expandvars(value.strip())
    candidate = Path(os.path.expanduser(expanded))
    try:
        if candidate.is_file():
            return str(candidate)
    except OSError:
        LOGGER.debug("Unable to inspect Riot Client candidate: %s", candidate)
    return ""


def find_riot_client_path() -> str:
    """Find RiotClientServices.exe using Riot's install manifest, then fallback."""
    try:
        if RIOT_INSTALLS_PATH.is_file():
            with RIOT_INSTALLS_PATH.open("r", encoding="utf-8-sig") as handle:
                installs = json.load(handle)

            if isinstance(installs, dict):
                for key in ("rc_default", "rc_live"):
                    path = _validated_install_path(installs.get(key))
                    if path:
                        return path
    except (OSError, ValueError, TypeError):
        LOGGER.exception("Unable to read Riot Client install manifest")

    fallback = _validated_install_path(str(RIOT_CLIENT_FALLBACK_PATH))
    if fallback:
        return fallback

    LOGGER.warning("RiotClientServices.exe was not found")
    return ""
