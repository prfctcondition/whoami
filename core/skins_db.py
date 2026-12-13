"""CommunityDragon skin-name cache with an offline-safe fallback."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import requests

from config import SKINS_CACHE_PATH

LOGGER = logging.getLogger(__name__)

SKINS_JSON_URL = (
    "https://raw.communitydragon.org/latest/plugins/"
    "rcp-be-lol-game-data/global/default/v1/skins.json"
)


class SkinsDB:
    """Loads skin names from a local JSON cache.

    When the cache is absent, CommunityDragon is queried once. Network or
    parsing failures never abort the application: unknown skins are rendered
    as ``Skin #<id>``.
    """

    def __init__(
        self,
        cache_path: str | Path = SKINS_CACHE_PATH,
        *,
        timeout: float | tuple[float, float] = (10.0, 60.0),
    ) -> None:
        self.cache_path = Path(cache_path)
        self._timeout = timeout
        self._lock = threading.RLock()
        self._skins: dict[str, str] = {}
        self._loaded = False
        self._load()

    def _load(self) -> None:
        with self._lock:
            if self._loaded:
                return
            try:
                cached = self._read_cache()
                if cached is not None:
                    self._skins = cached
                    LOGGER.info(
                        "Loaded %d skin names from %s",
                        len(self._skins),
                        self.cache_path,
                    )
                    self._loaded = True
                    return

                downloaded = self._download_skins()
                if downloaded:
                    self._skins = downloaded
                    self._save_cache(downloaded)
                    LOGGER.info(
                        "Downloaded %d skin names from CommunityDragon",
                        len(self._skins),
                    )
                else:
                    self._skins = {}
                    LOGGER.warning(
                        "Skin-name cache is empty; fallback names will be used"
                    )
            finally:
                self._loaded = True

    def _read_cache(self) -> dict[str, str] | None:
        try:
            if not self.cache_path.is_file():
                return None
            with self.cache_path.open("r", encoding="utf-8-sig") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, TypeError) as exc:
            LOGGER.warning("Unable to read skin cache %s: %s", self.cache_path, exc)
            return None

        if not isinstance(payload, dict):
            LOGGER.warning("Skin cache has an unexpected format: %s", self.cache_path)
            return None

        result: dict[str, str] = {}
        for skin_id, name in payload.items():
            if isinstance(name, str) and name.strip():
                result[str(skin_id)] = name.strip()

        if not result:
            LOGGER.warning("Skin cache contains no usable names: %s", self.cache_path)
            return None
        return result

    def _download_skins(self) -> dict[str, str]:
        try:
            response = requests.get(
                SKINS_JSON_URL,
                timeout=self._timeout,
                headers={"Accept": "application/json"},
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError, TypeError) as exc:
            LOGGER.warning(
                "CommunityDragon skin download failed; using fallback names: %s",
                exc,
            )
            return {}
        except Exception as exc:
            # The skin cache must never prevent the application from starting.
            LOGGER.warning(
                "Unexpected CommunityDragon error; using fallback names: %s",
                exc,
            )
            return {}

        if not isinstance(payload, dict):
            LOGGER.warning("CommunityDragon returned an unexpected skins payload")
            return {}

        result: dict[str, str] = {}
        for skin_id, skin_data in payload.items():
            if not isinstance(skin_data, dict):
                continue
            name = skin_data.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            result[str(skin_id)] = name.strip()

        if not result:
            LOGGER.warning("CommunityDragon returned no usable skin names")
        return result

    def _save_cache(self, skins: dict[str, str]) -> None:
        temporary_path: Path | None = None
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = self.cache_path.with_name(
                f"{self.cache_path.name}.{os.getpid()}.{time.time_ns()}.tmp"
            )
            with temporary_path.open("w", encoding="utf-8") as handle:
                json.dump(
                    skins,
                    handle,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            os.replace(temporary_path, self.cache_path)
            temporary_path = None
        except OSError as exc:
            LOGGER.warning("Unable to save skin cache %s: %s", self.cache_path, exc)
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    LOGGER.debug("Unable to remove temporary skin cache file")

    def get_skin_name(self, skin_id: int | str) -> str:
        """Return a cached name or a stable fallback such as ``Skin #1001``."""
        try:
            key = str(int(skin_id))
        except (TypeError, ValueError, OverflowError):
            key = str(skin_id)

        with self._lock:
            name = self._skins.get(key)
        if name:
            return name
        return f"Skin #{skin_id}"

    def __len__(self) -> int:
        with self._lock:
            return len(self._skins)

    def __contains__(self, skin_id: object) -> bool:
        try:
            key = str(int(skin_id))  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            key = str(skin_id)
        with self._lock:
            return key in self._skins
