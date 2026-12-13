"""Read-only access to the locally running League Client (LCU) and Riot Client APIs."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil
import requests
import urllib3
from urllib3.exceptions import InsecureRequestWarning

if TYPE_CHECKING:
    from core.skins_db import SkinsDB

LOGGER = logging.getLogger(__name__)

urllib3.disable_warnings(InsecureRequestWarning)

_PORT_PATTERN = re.compile(r"--app-port=(\d+)")
_TOKEN_PATTERN = re.compile(r"--remoting-auth-token=([\w-]+)")
_UNRANKED_TIER_VALUES = frozenset({"", "NONE", "UNRANKED", "NA"})
_EMPTY_DIVISION_VALUES = frozenset({"", "NONE", "NA", "UNRANKED"})
_INVENTORY_WALLET_PATH = "/lol-inventory/v1/wallet"
_INVENTORY_WALLET_PARAMS = {"currencyTypes": '["lol_blue_essence","RP"]'}
_INVENTORY_READY_TIMEOUT = 15.0
_INVENTORY_READY_INTERVAL = 2.0
# 2100-01-01 00:00:00 UTC in seconds. Riot often uses far-future timestamps
# (such as year 2100+ or 9999) to represent permanent bans, which can overflow
# datetime.fromtimestamp on Windows if converted directly.
_PERM_BAN_EPOCH_SECONDS = 4_102_444_800
_PERM_BAN_MARKERS = (
    "PERMANENT_BAN",
    "PERM_BAN",
    "PERMA_BAN",
    "PERMANENTLY_BANNED",
    "PERMANENT",
)
_BAN_MARKERS = (
    "ACCOUNT_BANNED",
    "PERMANENT_BAN",
    "PERM_BAN",
    "BANNED",
    "SUSPENDED",
)
_RIOT_BAN_SCOPES = frozenset({"", "lol", "league_of_legends", "riot", "global", "all"})
_RIOT_PERM_BAN_TYPES = frozenset(
    {
        "PERMANENT_BAN",
        "PERM_BAN",
        "PERMA_BAN",
        "PERMANENT_SUSPENSION",
        "PERM_SUSPENSION",
        "PERMANENT_ACCOUNT_BAN",
    }
)
_RIOT_TEMP_BAN_TYPES = frozenset(
    {
        "TIME_BAN",
        "TEMP_BAN",
        "TEMPORARY_BAN",
        "ACCOUNT_BAN",
        "LOGIN_BAN",
        "GAME_BAN",
        "SUSPENSION",
        "TIME_SUSPENSION",
        "TEMP_SUSPENSION",
        "BAN",
    }
)
_RIOT_NON_BAN_KEYWORDS = (
    "CHAT",
    "VOICE",
    "REPUTATION",
    "HONOR",
    "RANKED",
    "QUEUE",
    "DODGE",
    "LEAVER",
    "WARNING",
)


def _riot_lockfile_path() -> Path:
    """Return %LOCALAPPDATA%\\Riot Games\\Riot Client\\Config\\lockfile."""
    local_appdata = os.environ.get("LOCALAPPDATA")
    base = Path(local_appdata) if local_appdata else Path.home() / "AppData" / "Local"
    return base / "Riot Games" / "Riot Client" / "Config" / "lockfile"


def _safe_text(value: Any) -> str:
    """Convert a scalar JSON value to a trimmed string."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _safe_non_negative_int(value: Any) -> int:
    """Convert a JSON number to int, clamping invalid/negative values to 0."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(result, 0)


def _normalize_rank(rank_payload: Any) -> tuple[str, str, int]:
    """Return a validated solo-queue tier, division and league points."""
    queue_map: Any = None
    if isinstance(rank_payload, dict):
        queue_map = rank_payload.get("queueMap")

    solo_queue: Any = None
    if isinstance(queue_map, dict):
        solo_queue = queue_map.get("RANKED_SOLO_5x5")

    if not isinstance(solo_queue, dict):
        return "UNRANKED", "", 0

    tier = _safe_text(solo_queue.get("tier")).upper()
    if tier in _UNRANKED_TIER_VALUES:
        return "UNRANKED", "", 0

    division = _safe_text(solo_queue.get("division")).upper()
    if division in _EMPTY_DIVISION_VALUES:
        division = ""
    league_points = _safe_non_negative_int(solo_queue.get("leaguePoints"))

    return tier, division, league_points


def _build_riot_id(summoner: dict[str, Any]) -> str:
    game_name = _safe_text(summoner.get("gameName"))
    tag_line = _safe_text(summoner.get("tagLine"))
    display_name = _safe_text(
        summoner.get("displayName") or summoner.get("summonerName")
    )

    if game_name and tag_line:
        return f"{game_name}#{tag_line}"
    if game_name:
        if "#" in display_name:
            return display_name
        return game_name
    return display_name


def _format_ban_timestamp(millis: int) -> tuple[str, str]:
    """Classify a millisecond Unix timestamp as PERM or TEMP with formatted date."""
    if millis <= 0:
        return "NONE", ""

    seconds = millis / 1000.0
    if seconds >= _PERM_BAN_EPOCH_SECONDS:
        return "PERM", ""

    try:
        dt = datetime.fromtimestamp(seconds)
    except (OSError, OverflowError, ValueError):
        try:
            dt = datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return "PERM", ""

    if dt.year >= 2100:
        return "PERM", ""

    return "TEMP", dt.strftime("%Y-%m-%d %H:%M")


def _extract_ban_entries(payload: Any) -> list[dict[str, Any]]:
    """Collect candidate ban objects from /lol-player-behavior/v1/ban payloads."""
    entries: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        entries.append(payload)
        for key in ("banNotifications", "notifications", "bans"):
            nested = payload.get(key)
            if isinstance(nested, list):
                entries.extend(item for item in nested if isinstance(item, dict))
    elif isinstance(payload, list):
        entries.extend(item for item in payload if isinstance(item, dict))
    return entries


def _extract_skins_minimal_items(payload: Any) -> list[Any]:
    """Return the raw skin entries list from a skins-minimal LCU payload."""
    if isinstance(payload, dict):
        items = payload.get("skins", [])
    elif isinstance(payload, list):
        items = payload
    else:
        return []
    return items if isinstance(items, list) else []


def _parse_riot_client_ban_payload(
    payload: Any,
    *,
    now_ts: float | None = None,
) -> tuple[str, str]:
    """Parse Riot Client ``GET /player-behavior-token/v1/jwt/payload`` response.

    Only actual login/account bans (such as ``TIME_BAN`` and ``PERMANENT_BAN``)
    in LoL/global scopes are reported. Non-ban penalties such as
    ``TEXT_CHAT_RESTRICTION`` and ``REPUTATION_LIMIT`` are ignored.
    """
    if not isinstance(payload, dict):
        return "NONE", ""

    restrictions: Any = None
    claim = payload.get("restrictionsClaim")
    if isinstance(claim, dict):
        restrictions = claim.get("activeRestrictions")
    if not isinstance(restrictions, list):
        restrictions = payload.get("activeRestrictions")
    if not isinstance(restrictions, list):
        return "NONE", ""

    current_ts = time.time() if now_ts is None else float(now_ts)
    max_temp_millis = 0
    has_undated_ban = False

    for item in restrictions:
        if not isinstance(item, dict):
            continue

        scope = _safe_text(item.get("scope")).lower()
        if scope not in _RIOT_BAN_SCOPES:
            continue

        r_type = _safe_text(item.get("type")).upper()
        if not r_type:
            continue

        if any(keyword in r_type for keyword in _RIOT_NON_BAN_KEYWORDS):
            continue

        if r_type in _RIOT_PERM_BAN_TYPES or (
            "PERM" in r_type and ("BAN" in r_type or "SUSPEND" in r_type)
        ):
            return "PERM", ""

        is_ban_type = (
            r_type in _RIOT_TEMP_BAN_TYPES
            or "BAN" in r_type
            or "SUSPENSION" in r_type
        )
        if not is_ban_type:
            continue

        exp_ms = _safe_non_negative_int(item.get("expirationMillis"))
        if exp_ms > 0:
            seconds = exp_ms / 1000.0
            if seconds >= _PERM_BAN_EPOCH_SECONDS:
                return "PERM", ""
            if seconds > current_ts and exp_ms > max_temp_millis:
                max_temp_millis = exp_ms
        elif r_type in {"ACCOUNT_BAN", "LOGIN_BAN", "BAN", "SUSPENSION"}:
            has_undated_ban = True

    if max_temp_millis > 0:
        return _format_ban_timestamp(max_temp_millis)
    if has_undated_ban:
        return "TEMP", ""
    return "NONE", ""


def _parse_ban_status(
    login_session: Any,
    ban_payload: Any,
    *,
    now_ts: float | None = None,
) -> tuple[str, str]:
    """Inspect read-only LCU login-session and ban payloads.

    Returns ``(ban_type, ban_until)`` where ``ban_type`` is ``NONE``, ``TEMP``
    or ``PERM`` and ``ban_until`` is ``""`` or ``"YYYY-MM-DD HH:MM"``.
    """
    current_ts = time.time() if now_ts is None else float(now_ts)
    session_banned = False
    session_perm = False
    max_millis = 0

    if isinstance(login_session, dict):
        error_obj = login_session.get("error")
        if isinstance(error_obj, dict):
            error_blob = " ".join(
                _safe_text(error_obj.get(field)).upper()
                for field in ("messageId", "errorCode", "description", "message")
            )
            if any(marker in error_blob for marker in _PERM_BAN_MARKERS):
                session_banned = True
                session_perm = True
            elif any(marker in error_blob for marker in _BAN_MARKERS):
                session_banned = True

            for ts_key in ("punishedUntilDateMillis", "banEndDate", "expiresAt"):
                candidate_ms = _safe_non_negative_int(error_obj.get(ts_key))
                if candidate_ms > max_millis:
                    max_millis = candidate_ms

    behavior_perm = False
    for entry in _extract_ban_entries(ban_payload):
        if entry.get("isPermanent") is True or entry.get("permanent") is True:
            behavior_perm = True

        reason_blob = " ".join(
            _safe_text(entry.get(field)).upper()
            for field in ("reason", "banType", "source", "messageId")
        )
        if any(marker in reason_blob for marker in _PERM_BAN_MARKERS):
            behavior_perm = True

        candidate_ms = _safe_non_negative_int(entry.get("punishedUntilDateMillis"))
        if candidate_ms > max_millis:
            max_millis = candidate_ms

    if session_perm or behavior_perm:
        return "PERM", ""

    if max_millis > 0:
        seconds = max_millis / 1000.0
        if seconds >= _PERM_BAN_EPOCH_SECONDS:
            return "PERM", ""
        if session_banned or seconds > current_ts:
            return _format_ban_timestamp(max_millis)

    if session_banned:
        return "TEMP", ""

    return "NONE", ""


def get_riot_client_credentials(
    lockfile_path: Path | None = None,
) -> tuple[str, str, str] | None:
    """Read Riot Client local API ``(port, password, protocol)`` from lockfile."""
    path = Path(lockfile_path) if lockfile_path is not None else _riot_lockfile_path()
    if not path.is_file():
        return None

    try:
        raw = path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError as exc:
        LOGGER.debug("Unable to read Riot Client lockfile %s: %s", path, exc)
        return None

    parts = raw.split(":")
    if len(parts) < 5:
        LOGGER.debug("Riot Client lockfile has unexpected format")
        return None

    try:
        port = int(parts[2].strip())
    except (TypeError, ValueError):
        return None

    token = parts[3].strip()
    protocol = parts[4].strip().lower() or "https"
    if not (1 <= port <= 65535) or not token:
        return None
    if protocol not in {"https", "http"}:
        protocol = "https"

    return str(port), token, protocol


def check_riot_client_ban(
    *,
    timeout: float = 3.0,
    lockfile_path: Path | None = None,
) -> tuple[str, str]:
    """Query Riot Client local API read-only for active LoL account bans.

    Uses ``GET /player-behavior-token/v1/jwt/payload`` authenticated via the
    Riot Client lockfile. Returns ``(ban_type, ban_until)``.
    """
    creds = get_riot_client_credentials(lockfile_path)
    if creds is None:
        return "NONE", ""

    port, token, protocol = creds
    url = f"{protocol}://127.0.0.1:{port}/player-behavior-token/v1/jwt/payload"
    session = requests.Session()
    session.trust_env = False
    session.verify = False
    session.auth = ("riot", token)
    session.headers.update(
        {
            "Accept": "application/json",
            "User-Agent": "LoL-Account-Manager/1.0",
        }
    )

    try:
        response = session.get(url, timeout=timeout)
        if response.status_code != 200 or not response.content:
            LOGGER.debug(
                "Riot Client ban endpoint returned HTTP %d",
                response.status_code,
            )
            return "NONE", ""
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        LOGGER.debug("Riot Client ban check unavailable: %s", exc)
        return "NONE", ""
    finally:
        try:
            session.close()
        except Exception:
            pass

    ban_type, ban_until = _parse_riot_client_ban_payload(payload)
    if ban_type != "NONE":
        LOGGER.info(
            "Riot Client reported active ban: type=%s until=%s",
            ban_type,
            ban_until or "PERM",
        )
    return ban_type, ban_until


def get_lcu_credentials() -> tuple[str, str] | None:
    """Find LeagueClientUx.exe and extract its LCU port and auth token."""
    try:
        processes = psutil.process_iter(["name", "cmdline"])
    except (psutil.Error, OSError):
        LOGGER.exception("Unable to enumerate running processes")
        return None

    for process in processes:
        try:
            name = str(process.info.get("name") or "")
            if name.lower() != "leagueclientux.exe":
                continue

            cmdline = process.info.get("cmdline") or []
            if not isinstance(cmdline, (list, tuple)) or not cmdline:
                continue

            command_line = " ".join(str(part) for part in cmdline)
            port_match = _PORT_PATTERN.search(command_line)
            token_match = _TOKEN_PATTERN.search(command_line)
            if not port_match or not token_match:
                LOGGER.debug("LeagueClientUx.exe has no usable LCU credentials")
                continue

            port = int(port_match.group(1))
            token = token_match.group(1)
            if not 1 <= port <= 65535:
                LOGGER.warning("LeagueClientUx.exe reported an invalid port")
                continue

            LOGGER.info("Found LCU credentials on port %d", port)
            return str(port), token
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
        ) as exc:
            LOGGER.debug("Skipped inaccessible process: %s", exc)
            continue
        except (TypeError, ValueError, OSError) as exc:
            LOGGER.warning("Unable to parse LeagueClientUx.exe command line: %s", exc)
            continue

    LOGGER.info("LeagueClientUx.exe is not running or its credentials are unavailable")
    return None


class LCUClient:
    """Minimal client for read-only LCU requests.

    All endpoint failures are handled locally and expressed as safe defaults,
    allowing the UI to work while the client is still loading.
    """

    def __init__(
        self,
        port: int | str,
        token: str,
        *,
        timeout: float | tuple[float, float] = 5.0,
    ) -> None:
        try:
            port_number = int(port)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("LCU port must be an integer") from exc
        if not 1 <= port_number <= 65535:
            raise ValueError("LCU port is out of valid range")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("LCU token cannot be empty")

        self.port = port_number
        self._timeout = timeout
        self._base_url = f"https://127.0.0.1:{port_number}"
        self._session = requests.Session()
        self._session.trust_env = False
        self._session.verify = False
        self._session.auth = ("riot", token.strip())
        self._session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "LoL-Account-Manager/1.0",
            }
        )

    def __enter__(self) -> "LCUClient":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            LOGGER.debug("Unable to close the LCU HTTP session", exc_info=True)

    def _get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Any | None:
        """Perform a GET request and return JSON, or None on any failure."""
        if not path.startswith("/"):
            path = "/" + path

        try:
            response = self._session.get(
                f"{self._base_url}{path}",
                params=params,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            LOGGER.warning("LCU GET %s failed: %s", path, exc)
            return None

        if response.status_code == 404:
            LOGGER.debug("LCU endpoint is unavailable: %s", path)
            return None
        if response.status_code != 200:
            LOGGER.warning(
                "LCU GET %s returned HTTP %d", path, response.status_code
            )
            return None
        if not response.content:
            LOGGER.debug("LCU GET %s returned an empty response", path)
            return None

        try:
            return response.json()
        except ValueError as exc:
            LOGGER.warning("LCU GET %s returned invalid JSON: %s", path, exc)
            return None

    def get_summoner_id(self) -> int:
        """Return the logged-in summoner id, or 0 while the client is loading."""
        payload = self._get_json("/lol-summoner/v1/current-summoner")
        if not isinstance(payload, dict):
            return 0
        return _safe_non_negative_int(payload.get("summonerId"))

    def _get_inventory_wallet(self) -> dict[str, Any] | None:
        """Query the primary inventory wallet endpoint for BE and RP."""
        payload = self._get_json(
            _INVENTORY_WALLET_PATH,
            params=_INVENTORY_WALLET_PARAMS,
        )
        return payload if isinstance(payload, dict) else None

    def _fetch_wallet(self) -> tuple[int, int]:
        """Read ``(blue_essence, riot_points)`` with store wallet fallback."""
        inv_wallet = self._get_inventory_wallet()
        be = 0
        rp = 0
        if isinstance(inv_wallet, dict):
            be = _safe_non_negative_int(
                inv_wallet.get("lol_blue_essence", inv_wallet.get("blueEssence", 0))
            )
            rp = _safe_non_negative_int(
                inv_wallet.get("RP", inv_wallet.get("rp", 0))
            )
            if be > 0 or rp > 0:
                return be, rp

        store_payload = self._get_json("/lol-store/v1/wallet")
        if isinstance(store_payload, dict):
            store_be = _safe_non_negative_int(
                store_payload.get("ip", store_payload.get("blueEssence", 0))
            )
            store_rp = _safe_non_negative_int(
                store_payload.get("rp", store_payload.get("riotPoints", 0))
            )
            if inv_wallet is None or store_be > 0 or store_rp > 0:
                return store_be, store_rp

        return be, rp

    def wait_for_inventory_ready(
        self,
        summoner_id: int | None = None,
        *,
        timeout: float = _INVENTORY_READY_TIMEOUT,
        interval: float = _INVENTORY_READY_INTERVAL,
        stop_event: threading.Event | None = None,
    ) -> bool:
        """Poll skins-minimal and inventory wallet until both are loaded.

        Waits up to ``timeout`` seconds (default 15s) in ``interval`` steps
        (default 2s) until ``skins-minimal`` returns a non-empty list (including
        base skins) and ``/lol-inventory/v1/wallet`` returns HTTP 200 with JSON.
        """
        timeout = max(float(timeout), 0.0)
        interval = max(float(interval), 0.2)
        deadline = time.monotonic() + timeout
        current_summoner_id = _safe_non_negative_int(summoner_id)

        while True:
            if stop_event is not None and stop_event.is_set():
                return False

            if current_summoner_id <= 0:
                current_summoner_id = self.get_summoner_id()

            skins_ready = False
            if current_summoner_id > 0:
                skins_payload = self._get_json(
                    f"/lol-champions/v1/inventories/{current_summoner_id}/skins-minimal"
                )
                skins_items = _extract_skins_minimal_items(skins_payload)
                skins_ready = len(skins_items) > 0

            wallet_ready = self._get_inventory_wallet() is not None

            if skins_ready and wallet_ready:
                LOGGER.info(
                    "LCU inventory and wallet are ready (summonerId=%d)",
                    current_summoner_id,
                )
                return True

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            delay = min(interval, remaining)
            if stop_event is not None:
                if stop_event.wait(delay):
                    return False
            else:
                time.sleep(delay)

        LOGGER.warning(
            "LCU inventory/wallet not fully ready after %.1fs; continuing with available data",
            timeout,
        )
        return False

    def check_ban(self) -> tuple[str, str]:
        """Check Riot Client lockfile API first, then fallback to LCU endpoints.

        Returns ``(ban_type, ban_until)`` where ``ban_type`` is ``NONE``,
        ``TEMP`` or ``PERM``.
        """
        riot_ban_type, riot_ban_until = check_riot_client_ban()
        if riot_ban_type != "NONE":
            return riot_ban_type, riot_ban_until

        login_session = self._get_json("/lol-login/v1/session")
        ban_payload = self._get_json("/lol-player-behavior/v1/ban")
        return _parse_ban_status(login_session, ban_payload)

    def fetch_account_data(
        self,
        skins_db: "SkinsDB | None" = None,
        *,
        wait_for_inventory: bool = False,
        inventory_timeout: float = _INVENTORY_READY_TIMEOUT,
        inventory_interval: float = _INVENTORY_READY_INTERVAL,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Collect account fields and ban status from read-only LCU/Riot APIs."""
        summoner_payload = self._get_json("/lol-summoner/v1/current-summoner")
        summoner = summoner_payload if isinstance(summoner_payload, dict) else {}
        summoner_id = _safe_non_negative_int(summoner.get("summonerId"))

        if wait_for_inventory:
            self.wait_for_inventory_ready(
                summoner_id,
                timeout=inventory_timeout,
                interval=inventory_interval,
                stop_event=stop_event,
            )
            refreshed_summoner = self._get_json("/lol-summoner/v1/current-summoner")
            if isinstance(refreshed_summoner, dict) and refreshed_summoner:
                summoner = refreshed_summoner
                summoner_id = _safe_non_negative_int(summoner.get("summonerId"))

        region_payload = self._get_json("/riotclient/region-locale")
        region_data = region_payload if isinstance(region_payload, dict) else {}

        rank_payload = self._get_json("/lol-ranked/v1/current-ranked-stats")
        rank_tier, rank_division, rank_lp = _normalize_rank(rank_payload)

        blue_essence, riot_points = self._fetch_wallet()
        ban_type, ban_until = self.check_ban()
        skins = self._fetch_owned_skins(summoner_id, skins_db)

        return {
            "riot_id": _build_riot_id(summoner),
            "region": _safe_text(region_data.get("region")),
            "rank_tier": rank_tier,
            "rank_division": rank_division,
            "rank_lp": rank_lp,
            "level": _safe_non_negative_int(summoner.get("summonerLevel")),
            "blue_essence": blue_essence,
            "riot_points": riot_points,
            "skins": skins,
            "ban_type": ban_type,
            "ban_until": ban_until,
        }

    def _fetch_owned_skins(
        self,
        summoner_id: int,
        skins_db: "SkinsDB | None",
    ) -> list[dict[str, Any]]:
        if summoner_id <= 0:
            LOGGER.debug("Skipping skins request: summonerId is unavailable")
            return []

        payload = self._get_json(
            f"/lol-champions/v1/inventories/{summoner_id}/skins-minimal"
        )
        items = _extract_skins_minimal_items(payload)
        if not items:
            return []

        result: list[dict[str, Any]] = []
        seen_ids: set[int] = set()

        for item in items:
            if not isinstance(item, dict):
                continue

            ownership = item.get("ownership")
            if not isinstance(ownership, dict) or ownership.get("owned") is not True:
                continue
            if item.get("isBase") is True:
                continue

            skin_id = _safe_non_negative_int(item.get("id"))
            if (
                skin_id <= 0
                or skin_id >= 60000000
                or skin_id % 1000 == 0
                or skin_id in seen_ids
            ):
                continue

            if skins_db is not None:
                try:
                    skin_name = skins_db.get_skin_name(skin_id)
                except Exception:
                    LOGGER.warning(
                        "Unable to resolve skin name for id %d", skin_id, exc_info=True
                    )
                    skin_name = f"Skin #{skin_id}"
            else:
                skin_name = f"Skin #{skin_id}"

            if skin_name.strip().lower().startswith("classic "):
                continue

            seen_ids.add(skin_id)
            result.append({"id": skin_id, "name": skin_name})

        return result
