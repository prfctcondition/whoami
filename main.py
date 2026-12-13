"""pywebview entry point and the JavaScript-to-Python bridge."""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from config import (
    APP_VERSION,
    GITHUB_RELEASES_API,
    GITHUB_RELEASES_URL,
    SESSIONS_DIR,
    UI_DIR,
    ensure_data_dirs,
)
from core.crypto import CryptoError, CryptoLockedError, CryptoManager
from core.database import (
    AccountAlreadyExistsError,
    Database,
    DatabaseError,
    VALID_ACCOUNT_STATUSES,
)
from core.lcu import LCUClient, check_riot_client_ban, get_lcu_credentials
from core.riot_client import (
    BatchScanner,
    login_with_rpa,
    login_with_session_status,
    save_session,
)
from core.skins_db import SkinsDB

LOGGER = logging.getLogger(__name__)

INDEX_HTML = UI_DIR / "index.html"
ICON_PATH = UI_DIR / "whoami.ico"

LOGIN_TIMEOUT = 60.0
POST_LOGIN_SYNC_DELAY = 2.0
POST_LOGIN_LCU_WAIT_TIMEOUT = 20.0
POST_LOGIN_LCU_WAIT_INTERVAL = 1.5
SESSION_FILE_ATTEMPTS = 5
SESSION_FILE_DELAY = 0.5
_META_LAST_LOGIN_ID = "last_logged_in_account_id"
_META_MINIMIZE_TO_TRAY = "minimize_to_tray"
_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_REG_NAME = "whoami"


def _autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    exe = Path(sys.executable).resolve()
    pythonw = exe.with_name("pythonw.exe")
    runner = pythonw if pythonw.is_file() else exe
    return f'"{runner}" "{Path(__file__).resolve()}"'


def _get_autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_READ
        ) as key:
            value, _ = winreg.QueryValueEx(key, _RUN_REG_NAME)
            return bool(str(value or "").strip())
    except FileNotFoundError:
        return False
    except OSError:
        LOGGER.debug("Unable to read autostart registry key", exc_info=True)
        return False


def _set_autostart_enabled(enabled: bool) -> None:
    if sys.platform != "win32":
        raise RuntimeError("Windows autostart is only supported on Windows")
    import winreg

    if enabled:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, _RUN_REG_NAME, 0, winreg.REG_SZ, _autostart_command())
    else:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.DeleteValue(key, _RUN_REG_NAME)
        except FileNotFoundError:
            pass

RESULT_MESSAGES = {
    "INVALID": "Invalid username or password.",
    "2FA_REQUIRED": "2FA or verification required. Sign in manually.",
    "BANNED": "Account is banned.",
    "ERROR": "Sign-in failed. Check logs for details.",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _friendly_error(error: Exception) -> str:
    """Convert exceptions into messages safe to display in the UI."""
    if isinstance(
        error,
        (
            ValueError,
            CryptoError,
            DatabaseError,
            AccountAlreadyExistsError,
        ),
    ):
        message = str(error).strip()
        return message or "Invalid input"
    if isinstance(error, PermissionError):
        return "Insufficient permissions to access file or directory."
    if isinstance(error, FileNotFoundError):
        return "Required file not found."
    if isinstance(error, OSError):
        return f"Filesystem error: {error}"
    if isinstance(error, RuntimeError) and str(error).strip():
        return str(error).strip()
    return "Internal error. Check application logs."


def _session_path(account_id: int) -> Path:
    return Path(SESSIONS_DIR) / f"{account_id}.yaml"


def _remove_session_file(account_id: int) -> bool:
    """Best-effort removal of a saved session for a deleted account."""
    path = _session_path(account_id)
    for attempt in range(1, SESSION_FILE_ATTEMPTS + 1):
        try:
            path.unlink()
            LOGGER.info("Removed saved session %s", path)
            return True
        except FileNotFoundError:
            return True
        except OSError as error:
            LOGGER.warning(
                "Unable to remove session file %s (attempt %d/%d): %s",
                path,
                attempt,
                SESSION_FILE_ATTEMPTS,
                error,
            )
            if attempt < SESSION_FILE_ATTEMPTS:
                time.sleep(SESSION_FILE_DELAY)
    return not path.exists()


def _format_ban_message(ban_type: str, ban_until: str, *, prefix: str = "Account") -> str:
    normalized = str(ban_type or "").upper()
    if normalized == "PERM":
        return f"{prefix}: permanently banned."
    if ban_until:
        return f"{prefix}: temporary ban until {ban_until}."
    return f"{prefix}: banned."


def _parse_version(value: str) -> tuple[int, ...]:
    """Parse a tag/version like 'v1.0.2' into a comparable integer tuple."""
    cleaned = str(value or "").strip().lstrip("vV")
    parts: list[int] = []
    for chunk in cleaned.split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) if parts else (0,)


class Api:
    """Methods exposed to JavaScript through ``window.pywebview.api``."""

    def __init__(
        self,
        database: Database,
        crypto: CryptoManager,
        skins_db: SkinsDB,
    ) -> None:
        self._db = database
        self._crypto = crypto
        self._skins_db = skins_db
        self._login_lock = threading.Lock()
        self._scanner_lock = threading.Lock()
        self._scanner: BatchScanner | None = None
        self._window: Any = None
        self._is_maximized: bool = False
        self._tray_lock = threading.Lock()
        self._tray_icon: Any = None
        self._last_logged_in_id: int | None = self._load_last_logged_in_id()
        self._login_state: dict[str, Any] = {
            "running": False,
            "account_id": None,
            "username": "",
            "stage": "idle",
            "message": "",
            "result": "",
            "fallback_used": False,
            "started_at": "",
            "finished_at": "",
        }

    # ------------------------------------------------------------------
    # Frameless window controls
    # ------------------------------------------------------------------
    def attach_window(self, window: Any) -> None:
        """Bind the pywebview Window instance for frameless controls."""
        self._window = window
        self._is_maximized = False
        events = getattr(window, "events", None)
        if events is None:
            return
        try:
            def _on_maximized() -> None:
                self._is_maximized = True

            def _on_restored() -> None:
                self._is_maximized = False

            if hasattr(events, "maximized"):
                events.maximized += _on_maximized
            if hasattr(events, "restored"):
                events.restored += _on_restored
        except Exception:
            LOGGER.debug("Unable to subscribe to window maximize events", exc_info=True)

    def minimize_window(self) -> dict[str, Any]:
        try:
            if self._window is not None:
                if self._is_minimize_to_tray() and self._hide_to_tray():
                    return self._ok({"minimized": True, "tray": True})
                self._window.minimize()
            return self._ok({"minimized": True, "tray": False})
        except Exception as error:
            return self._fail("minimize_window", error)

    def toggle_maximize_window(self) -> dict[str, Any]:
        try:
            if self._window is not None:
                if self._is_maximized:
                    self._window.restore()
                    self._is_maximized = False
                else:
                    self._window.maximize()
                    self._is_maximized = True
            return self._ok({"maximized": self._is_maximized})
        except Exception as error:
            return self._fail("toggle_maximize_window", error)

    def close_window(self) -> dict[str, Any]:
        return self.exit_app()

    def exit_app(self) -> dict[str, Any]:
        try:
            self.dispose_tray()
            if self._window is not None:
                self._window.destroy()
            return self._ok({"closed": True})
        except Exception as error:
            return self._fail("exit_app", error)

    def _is_minimize_to_tray(self) -> bool:
        try:
            raw = self._db.get_meta(_META_MINIMIZE_TO_TRAY)
            return str(raw or "0").strip().lower() in {"1", "true", "yes"}
        except Exception:
            return False

    def _load_tray_image(self) -> Any:
        from PIL import Image

        for candidate in (ICON_PATH, UI_DIR / "whoami.png"):
            if candidate.is_file():
                try:
                    return Image.open(candidate)
                except Exception:
                    LOGGER.debug("Unable to open tray icon %s", candidate, exc_info=True)
        return Image.new("RGBA", (64, 64), (255, 255, 255, 255))

    def _ensure_tray(self) -> bool:
        if sys.platform != "win32" or self._window is None:
            return False
        with self._tray_lock:
            if self._tray_icon is not None:
                return True
            try:
                import pystray

                image = self._load_tray_image()
                menu = pystray.Menu(
                    pystray.MenuItem("open", self._on_tray_open, default=True),
                    pystray.MenuItem("close", self._on_tray_close),
                )
                icon = pystray.Icon("whoami", image, "whoami", menu)
                icon.run_detached()
                self._tray_icon = icon
                return True
            except Exception:
                LOGGER.exception("Unable to start pystray icon")
                return False

    def init_tray(self) -> None:
        """Start pystray icon when minimize-to-tray is enabled."""
        if self._is_minimize_to_tray():
            self._ensure_tray()

    def _on_tray_open(self, _icon: Any = None, _item: Any = None) -> None:
        self._restore_from_tray()

    def _on_tray_close(self, _icon: Any = None, _item: Any = None) -> None:
        self.exit_app()

    def _hide_to_tray(self) -> bool:
        if not self._ensure_tray():
            return False
        try:
            self._window.hide()
            return True
        except Exception:
            LOGGER.exception("Unable to hide window to tray")
            return False

    def _set_tray_visible(self, visible: bool) -> None:
        if visible:
            self._ensure_tray()
        else:
            self.dispose_tray()

    def _restore_from_tray(self) -> None:
        if self._window is None:
            return
        try:
            self._window.show()
            self._window.restore()
        except Exception:
            LOGGER.debug("Unable to restore window from tray", exc_info=True)

    def dispose_tray(self) -> None:
        with self._tray_lock:
            icon = self._tray_icon
            self._tray_icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                LOGGER.debug("Unable to stop pystray icon", exc_info=True)

    def get_settings(self) -> dict[str, Any]:
        try:
            return self._ok(
                {
                    "autostart": _get_autostart_enabled(),
                    "minimize_to_tray": self._is_minimize_to_tray(),
                    "version": APP_VERSION,
                }
            )
        except Exception as error:
            return self._fail("get_settings", error)

    def update_settings(
        self,
        autostart: Any = None,
        minimize_to_tray: Any = None,
    ) -> dict[str, Any]:
        try:
            if autostart is not None:
                _set_autostart_enabled(bool(autostart))
            if minimize_to_tray is not None:
                enabled = bool(minimize_to_tray)
                self._db.set_meta(_META_MINIMIZE_TO_TRAY, "1" if enabled else "0")
                self._set_tray_visible(enabled)
            return self._ok(
                {
                    "autostart": _get_autostart_enabled(),
                    "minimize_to_tray": self._is_minimize_to_tray(),
                    "version": APP_VERSION,
                    "message": "Settings saved.",
                }
            )
        except Exception as error:
            return self._fail("update_settings", error)

    def check_for_updates(self) -> dict[str, Any]:
        """Silently check GitHub Releases for a newer version."""
        try:
            response = requests.get(
                GITHUB_RELEASES_API,
                timeout=4.0,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": f"whoami/{APP_VERSION}",
                },
            )
            if response.status_code != 200:
                return self._ok({"update_available": False, "current_version": APP_VERSION})
            payload = response.json()
            if not isinstance(payload, dict):
                return self._ok({"update_available": False, "current_version": APP_VERSION})

            latest_tag = str(payload.get("tag_name") or "").strip()
            latest_version = latest_tag.lstrip("vV")
            release_url = str(payload.get("html_url") or GITHUB_RELEASES_URL).strip()
            if not release_url.startswith(f"https://github.com/"):
                release_url = GITHUB_RELEASES_URL

            is_newer = bool(
                latest_version
                and _parse_version(latest_version) > _parse_version(APP_VERSION)
            )
            return self._ok(
                {
                    "update_available": is_newer,
                    "current_version": APP_VERSION,
                    "latest_version": latest_version or APP_VERSION,
                    "tag": latest_tag,
                    "url": release_url,
                }
            )
        except Exception:
            LOGGER.debug("Update check skipped or failed", exc_info=True)
            return self._ok({"update_available": False, "current_version": APP_VERSION})

    def open_releases_page(self, url: Any = None) -> dict[str, Any]:
        try:
            target = str(url or GITHUB_RELEASES_URL).strip()
            if not target.startswith("https://github.com/prfctcondition/whoami"):
                target = GITHUB_RELEASES_URL
            webbrowser.open(target)
            return self._ok({"opened": True})
        except Exception as error:
            return self._fail("open_releases_page", error)

    def get_window_size(self) -> dict[str, Any]:
        try:
            if self._window is None:
                return self._ok({"width": 1280, "height": 840})
            return self._ok(
                {
                    "width": int(self._window.width),
                    "height": int(self._window.height),
                }
            )
        except Exception as error:
            return self._fail("get_window_size", error)

    def resize_window(
        self,
        width: Any,
        height: Any,
        fix_point: Any = 3,
    ) -> dict[str, Any]:
        try:
            if self._window is not None:
                from webview.window import FixPoint

                w = max(900, int(round(float(width))))
                h = max(600, int(round(float(height))))
                fp_int = int(fix_point)
                fp = FixPoint(fp_int) if fp_int in {1, 2, 3, 4, 5, 6, 8, 9, 10, 12} else (FixPoint.NORTH | FixPoint.WEST)
                self._window.resize(w, h, fp)
                self._is_maximized = False
            return self._ok({"resized": True})
        except Exception as error:
            return self._fail("resize_window", error)

    # ------------------------------------------------------------------
    # Response & state helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _ok(data: Any) -> dict[str, Any]:
        return {"ok": True, "data": data}

    @staticmethod
    def _error(message: str) -> dict[str, Any]:
        return {"ok": False, "error": message or "Unknown error"}

    def _fail(self, method: str, error: Exception) -> dict[str, Any]:
        if isinstance(
            error,
            (
                ValueError,
                CryptoError,
                DatabaseError,
                AccountAlreadyExistsError,
            ),
        ):
            LOGGER.warning("%s rejected: %s", method, error)
        else:
            LOGGER.exception("%s failed", method)
        return self._error(_friendly_error(error))

    def _require_unlocked(self) -> None:
        if not self._crypto.is_unlocked:
            self._crypto.ensure_ready()
        if not self._crypto.is_unlocked:
            raise CryptoLockedError("Encryption key is unavailable")

    def _load_last_logged_in_id(self) -> int | None:
        raw = self._db.get_meta(_META_LAST_LOGIN_ID)
        if not raw:
            return None
        try:
            value = int(raw)
            return value if value >= 0 else None
        except (TypeError, ValueError):
            return None

    def _remember_last_logged_in_id(self, account_id: int) -> None:
        self._last_logged_in_id = account_id
        try:
            self._db.set_meta(_META_LAST_LOGIN_ID, str(account_id))
        except Exception:
            LOGGER.debug("Unable to persist last logged-in account id", exc_info=True)

    def _is_scan_running(self) -> bool:
        with self._scanner_lock:
            return self._scanner is not None and self._scanner.is_alive()

    @staticmethod
    def _account_id(value: Any) -> int:
        try:
            account_id = int(value)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("Invalid account ID") from error
        if account_id < 0:
            raise ValueError("Account ID cannot be negative")
        return account_id

    @staticmethod
    def _safe_skins(raw_value: Any) -> list[dict[str, Any]]:
        if isinstance(raw_value, str):
            try:
                decoded = json.loads(raw_value)
            except (TypeError, ValueError):
                return []
        else:
            decoded = raw_value

        if not isinstance(decoded, list):
            return []

        result: list[dict[str, Any]] = []
        seen: set[int] = set()
        for item in decoded:
            if not isinstance(item, dict):
                continue
            try:
                skin_id = int(item.get("id", 0))
            except (TypeError, ValueError, OverflowError):
                skin_id = 0
            if skin_id < 0:
                skin_id = 0
            name = str(item.get("name") or "").strip()
            if skin_id > 0 and skin_id in seen:
                continue
            if skin_id > 0:
                seen.add(skin_id)
            if not name:
                name = f"Skin #{skin_id}" if skin_id else "Unknown Skin"
            result.append({"id": skin_id, "name": name})
        return result

    def _public_account(self, account: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": int(account.get("id", 0)),
            "username": str(account.get("username") or ""),
            "riot_id": str(account.get("riot_id") or ""),
            "region": str(account.get("region") or ""),
            "rank_tier": str(account.get("rank_tier") or "UNRANKED"),
            "rank_division": str(account.get("rank_division") or ""),
            "rank_lp": int(account.get("rank_lp") or 0),
            "level": int(account.get("level") or 0),
            "blue_essence": int(account.get("blue_essence") or 0),
            "riot_points": int(account.get("riot_points") or 0),
            "skins": self._safe_skins(account.get("skins_json")),
            "status": str(account.get("status") or "NEW"),
            "ban_type": str(account.get("ban_type") or "NONE"),
            "ban_until": str(account.get("ban_until") or ""),
            "has_session": 1 if account.get("has_session") else 0,
            "last_updated": str(account.get("last_updated") or ""),
        }

    # ------------------------------------------------------------------
    # Login state
    # ------------------------------------------------------------------
    def _update_login_state(self, **changes: Any) -> None:
        with self._login_lock:
            self._login_state.update(changes)

    def _get_login_state(self) -> dict[str, Any]:
        with self._login_lock:
            return dict(self._login_state)

    # ------------------------------------------------------------------
    # Storage status (DPAPI auto-unlocked)
    # ------------------------------------------------------------------
    def is_initialized(self) -> dict[str, Any]:
        try:
            self._require_unlocked()
            return self._ok(
                {
                    "initialized": True,
                    "unlocked": True,
                }
            )
        except Exception as error:
            return self._fail("is_initialized", error)

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------
    def list_accounts(self) -> dict[str, Any]:
        try:
            self._require_unlocked()
            accounts = [
                self._public_account(account)
                for account in self._db.list_accounts()
            ]
            return self._ok({"accounts": accounts})
        except Exception as error:
            return self._fail("list_accounts", error)

    def import_accounts(self, text: Any) -> dict[str, Any]:
        try:
            self._require_unlocked()
            if not isinstance(text, str):
                raise ValueError("Expected login:password lines")

            existing = {
                str(account.get("username") or "").casefold()
                for account in self._db.list_accounts()
            }
            seen = set(existing)
            added = 0
            skipped = 0
            added_ids: list[int] = []
            diagnostics: list[str] = []

            for line_number, raw_line in enumerate(text.splitlines(), start=1):
                line = raw_line.strip()
                if not line:
                    skipped += 1
                    continue

                username, separator, password = line.partition(":")
                username = username.strip()
                password = password.strip()
                if not separator or not username or not password:
                    skipped += 1
                    if len(diagnostics) < 20:
                        diagnostics.append(
                            f"Line {line_number}: expected login:password"
                        )
                    continue

                lookup_key = username.casefold()
                if lookup_key in seen:
                    skipped += 1
                    continue

                try:
                    encrypted = self._crypto.encrypt(password)
                    account_id = self._db.add_account(
                        username=username,
                        password_enc=encrypted,
                        status="NEW",
                    )
                except AccountAlreadyExistsError:
                    skipped += 1
                    seen.add(lookup_key)
                    continue
                except Exception as error:
                    skipped += 1
                    LOGGER.warning(
                        "Unable to import an account from line %d: %s",
                        line_number,
                        error,
                    )
                    if len(diagnostics) < 20:
                        diagnostics.append(
                            f"Line {line_number}: unable to add account"
                        )
                    continue

                added += 1
                added_ids.append(account_id)
                seen.add(lookup_key)

            LOGGER.info(
                "Account import finished: added=%d, skipped=%d",
                added,
                skipped,
            )
            return self._ok(
                {
                    "added": added,
                    "skipped": skipped,
                    "total": added + skipped,
                    "added_ids": added_ids,
                    "errors": diagnostics,
                }
            )
        except Exception as error:
            return self._fail("import_accounts", error)

    @staticmethod
    def _normalize_dialog_path(result: Any) -> str:
        if isinstance(result, (list, tuple)):
            return str(result[0]).strip() if result else ""
        return str(result or "").strip()

    def export_whoami_to_path(self, target_path: str | Path) -> dict[str, Any]:
        self._require_unlocked()
        path = Path(target_path)
        if path.suffix.lower() != ".whoami":
            path = path.with_suffix(".whoami")

        exported_accounts: list[dict[str, Any]] = []
        skipped = 0
        for account in self._db.list_accounts():
            username = str(account.get("username") or "").strip()
            if not username:
                skipped += 1
                continue
            try:
                password = self._crypto.decrypt(str(account.get("password_enc") or ""))
            except Exception:
                LOGGER.warning("Skipping %s during export: unable to decrypt", username)
                skipped += 1
                continue

            exported_accounts.append(
                {
                    "username": username,
                    "password": password,
                    "riot_id": str(account.get("riot_id") or ""),
                    "region": str(account.get("region") or ""),
                    "rank_tier": str(account.get("rank_tier") or "UNRANKED"),
                    "rank_division": str(account.get("rank_division") or ""),
                    "rank_lp": int(account.get("rank_lp") or 0),
                    "level": int(account.get("level") or 0),
                    "blue_essence": int(account.get("blue_essence") or 0),
                    "riot_points": int(account.get("riot_points") or 0),
                    "skins": self._safe_skins(account.get("skins_json")),
                    "status": str(account.get("status") or "NEW"),
                    "ban_type": str(account.get("ban_type") or "NONE"),
                    "ban_until": str(account.get("ban_until") or ""),
                    "last_updated": str(account.get("last_updated") or ""),
                }
            )

        payload = {
            "format": "whoami-backup",
            "version": 1,
            "app_version": APP_VERSION,
            "exported_at": _utc_now(),
            "accounts": exported_accounts,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return {
            "exported": len(exported_accounts),
            "skipped": skipped,
            "path": str(path),
        }

    def import_whoami_from_path(self, source_path: str | Path) -> dict[str, Any]:
        self._require_unlocked()
        path = Path(source_path)
        if not path.is_file():
            raise ValueError("Backup file not found")

        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            raise ValueError("Invalid .whoami file") from exc

        if (
            not isinstance(payload, dict)
            or payload.get("format") != "whoami-backup"
            or not isinstance(payload.get("accounts"), list)
        ):
            raise ValueError("Unsupported .whoami file format")

        existing = {
            str(account.get("username") or "").casefold()
            for account in self._db.list_accounts()
        }
        seen = set(existing)
        added = 0
        skipped = 0

        for item in payload["accounts"]:
            if not isinstance(item, dict):
                skipped += 1
                continue
            username = str(item.get("username") or "").strip()
            password = str(item.get("password") or "").strip()
            if not username or not password:
                skipped += 1
                continue

            lookup_key = username.casefold()
            if lookup_key in seen:
                skipped += 1
                continue

            raw_status = str(item.get("status") or "NEW").strip().upper()
            status = raw_status if raw_status in VALID_ACCOUNT_STATUSES else "NEW"
            raw_ban = str(item.get("ban_type") or "NONE").strip().upper()
            ban_type = raw_ban if raw_ban in {"NONE", "TEMP", "PERM"} else "NONE"
            skins = item.get("skins")
            skins_list = skins if isinstance(skins, list) else []

            try:
                encrypted = self._crypto.encrypt(password)
                self._db.add_account(
                    username=username,
                    password_enc=encrypted,
                    riot_id=str(item.get("riot_id") or ""),
                    region=str(item.get("region") or ""),
                    rank_tier=str(item.get("rank_tier") or "UNRANKED"),
                    rank_division=str(item.get("rank_division") or ""),
                    rank_lp=max(0, int(item.get("rank_lp") or 0)),
                    level=max(0, int(item.get("level") or 0)),
                    blue_essence=max(0, int(item.get("blue_essence") or 0)),
                    riot_points=max(0, int(item.get("riot_points") or 0)),
                    skins_json=json.dumps(skins_list, ensure_ascii=False),
                    status=status,
                    ban_type=ban_type,
                    ban_until=str(item.get("ban_until") or ""),
                    has_session=0,
                    last_updated=str(item.get("last_updated") or ""),
                )
            except AccountAlreadyExistsError:
                skipped += 1
                seen.add(lookup_key)
                continue
            except Exception as exc:
                LOGGER.warning("Unable to import %s from .whoami: %s", username, exc)
                skipped += 1
                continue

            added += 1
            seen.add(lookup_key)

        return {
            "added": added,
            "skipped": skipped,
            "total": added + skipped,
            "path": str(path),
        }

    def export_whoami(self) -> dict[str, Any]:
        try:
            self._require_unlocked()
            if self._window is None:
                raise RuntimeError("Window is unavailable")
            import webview

            dialog_type = getattr(
                getattr(webview, "FileDialog", None),
                "SAVE",
                getattr(webview, "SAVE_DIALOG", 30),
            )
            result = self._window.create_file_dialog(
                dialog_type,
                save_filename="accounts.whoami",
                file_types=("whoami backup (*.whoami)", "All files (*.*)"),
            )
            selected = self._normalize_dialog_path(result)
            if not selected:
                return self._ok({"cancelled": True})

            summary = self.export_whoami_to_path(selected)
            return self._ok(
                {
                    "cancelled": False,
                    **summary,
                    "message": f"Exported {summary['exported']} accounts.",
                }
            )
        except Exception as error:
            return self._fail("export_whoami", error)

    def import_whoami(self) -> dict[str, Any]:
        try:
            self._require_unlocked()
            if self._is_scan_running():
                raise RuntimeError("Stop batch scan before importing accounts")
            if self._window is None:
                raise RuntimeError("Window is unavailable")
            import webview

            dialog_type = getattr(
                getattr(webview, "FileDialog", None),
                "OPEN",
                getattr(webview, "OPEN_DIALOG", 10),
            )
            result = self._window.create_file_dialog(
                dialog_type,
                allow_multiple=False,
                file_types=("whoami backup (*.whoami)", "All files (*.*)"),
            )
            selected = self._normalize_dialog_path(result)
            if not selected:
                return self._ok({"cancelled": True})

            summary = self.import_whoami_from_path(selected)
            msg = f"Imported {summary['added']} accounts"
            if summary["skipped"] > 0:
                msg += f" ({summary['skipped']} skipped)"
            return self._ok(
                {
                    "cancelled": False,
                    **summary,
                    "message": msg + ".",
                }
            )
        except Exception as error:
            return self._fail("import_whoami", error)

    def _persist_lcu_snapshot(
        self,
        account_id: int,
        data: dict[str, Any],
        *,
        initial_status: str = "OK",
        save_session_file: bool = True,
    ) -> tuple[str, bool]:
        """Write LCU data and ban status into SQLite for one account."""
        ban_type = str(data.get("ban_type") or "NONE").upper()
        ban_until = str(data.get("ban_until") or "")
        if ban_type == "NONE":
            riot_ban_type, riot_ban_until = check_riot_client_ban()
            if riot_ban_type != "NONE":
                ban_type, ban_until = riot_ban_type, riot_ban_until
        if initial_status == "BANNED" and ban_type == "NONE":
            ban_type = "TEMP"

        final_status = (
            "BANNED" if (initial_status == "BANNED" or ban_type != "NONE") else "OK"
        )

        session_saved = False
        if save_session_file and final_status == "OK":
            session_saved = save_session(account_id)

        has_session = 1 if (
            session_saved or _session_path(account_id).is_file()
        ) else 0

        fields: dict[str, Any] = {
            "rank_tier": data.get("rank_tier", "UNRANKED"),
            "rank_division": data.get("rank_division", ""),
            "rank_lp": data.get("rank_lp", 0),
            "level": data.get("level", 0),
            "blue_essence": data.get("blue_essence", 0),
            "riot_points": data.get("riot_points", 0),
            "skins_json": json.dumps(data.get("skins", []), ensure_ascii=False),
            "status": final_status,
            "ban_type": ban_type,
            "ban_until": ban_until,
            "has_session": has_session,
            "last_updated": _utc_now(),
        }
        riot_id = str(data.get("riot_id") or "").strip()
        region = str(data.get("region") or "").strip()
        if riot_id:
            fields["riot_id"] = riot_id
        if region:
            fields["region"] = region

        self._db.update_account(account_id, **fields)
        return final_status, session_saved

    def update_current_account(self, target_account_id: Any = None) -> dict[str, Any]:
        try:
            self._require_unlocked()
            with self._login_lock:
                if self._login_state["running"]:
                    raise RuntimeError("Wait for current sign-in to finish")
            if self._is_scan_running():
                raise RuntimeError("Stop batch scan before syncing client")

            riot_ban_type, riot_ban_until = check_riot_client_ban()
            credentials = get_lcu_credentials()
            data: dict[str, Any] | None = None

            if credentials is not None:
                port, token = credentials
                with LCUClient(port, token) as client:
                    data = client.fetch_account_data(self._skins_db)
            elif riot_ban_type == "NONE":
                raise RuntimeError(
                    "League Client is not running or LCU API is unavailable."
                )

            riot_id = str((data or {}).get("riot_id") or "").strip()
            ban_type = (
                riot_ban_type
                if riot_ban_type != "NONE"
                else str((data or {}).get("ban_type") or "NONE").upper()
            )
            ban_until = (
                riot_ban_until
                if riot_ban_type != "NONE"
                else str((data or {}).get("ban_until") or "")
            )

            if not riot_id and ban_type == "NONE":
                raise RuntimeError("Unable to read Riot ID from League Client")

            matched: dict[str, Any] | None = None
            linked_by = "riot_id"

            if riot_id:
                target = riot_id.casefold()
                for account in self._db.list_accounts():
                    if str(account.get("riot_id") or "").strip().casefold() == target:
                        matched = account
                        break

            if matched is None and self._last_logged_in_id is not None:
                candidate = self._db.get_account(self._last_logged_in_id)
                if candidate is not None:
                    candidate_riot_id = str(candidate.get("riot_id") or "").strip()
                    if not candidate_riot_id or (
                        riot_id and candidate_riot_id.casefold() == riot_id.casefold()
                    ):
                        matched = candidate
                        linked_by = "last_login"

            if matched is None and target_account_id is not None:
                candidate_id = self._account_id(target_account_id)
                candidate = self._db.get_account(candidate_id)
                if candidate is not None:
                    matched = candidate
                    linked_by = "selected"

            if matched is None:
                label = riot_id or "current client"
                raise ValueError(
                    f"Account {label} not found in database. "
                    "Select an account row and click Sync Client to link it."
                )

            account_id = int(matched["id"])
            if data is not None:
                if ban_type != "NONE":
                    data["ban_type"] = ban_type
                    data["ban_until"] = ban_until
                final_status, session_saved = self._persist_lcu_snapshot(
                    account_id,
                    data,
                    save_session_file=True,
                )
            else:
                # Banned account where only Riot Client is running (no LCU session)
                self._db.update_account(
                    account_id,
                    status="BANNED",
                    ban_type=ban_type,
                    ban_until=ban_until,
                    last_updated=_utc_now(),
                )
                final_status = "BANNED"
                session_saved = False

            self._remember_last_logged_in_id(account_id)

            updated = self._db.get_account(account_id)
            if updated is None:
                raise DatabaseError("Updated account disappeared from database")

            if final_status == "BANNED":
                message = _format_ban_message(
                    str(updated.get("ban_type") or "TEMP"),
                    str(updated.get("ban_until") or ""),
                    prefix="Synced",
                )
            elif linked_by == "selected":
                message = f"Linked and synced to {updated['username']}."
            elif linked_by == "last_login":
                message = f"Synced to last signed-in account ({updated['username']})."
            else:
                message = "Synced current account from League Client."

            if final_status == "OK" and not session_saved:
                message += " Session file was not saved."

            return self._ok(
                {
                    "account": self._public_account(updated),
                    "session_saved": session_saved,
                    "message": message,
                }
            )
        except Exception as error:
            return self._fail("update_current_account", error)

    def delete_account(self, account_id: Any) -> dict[str, Any]:
        try:
            self._require_unlocked()
            normalized_id = self._account_id(account_id)
            with self._login_lock:
                if (
                    self._login_state["running"]
                    and self._login_state["account_id"] == normalized_id
                ):
                    raise RuntimeError("Cannot delete account while signing in")
            if self._is_scan_running():
                raise RuntimeError("Cannot delete accounts while batch scan is running")

            if not self._db.delete_account(normalized_id):
                raise ValueError("Account not found")

            if self._last_logged_in_id == normalized_id:
                self._last_logged_in_id = None

            session_removed = _remove_session_file(normalized_id)
            message = "Account deleted."
            if not session_removed:
                message += " Saved session file could not be removed."

            return self._ok(
                {
                    "id": normalized_id,
                    "session_removed": session_removed,
                    "message": message,
                }
            )
        except Exception as error:
            return self._fail("delete_account", error)

    def update_account_password(
        self,
        account_id: Any,
        new_password: Any,
    ) -> dict[str, Any]:
        try:
            self._require_unlocked()
            normalized_id = self._account_id(account_id)
            password = str(new_password or "").strip()
            if not password:
                raise ValueError("Password cannot be empty")

            with self._login_lock:
                if (
                    self._login_state["running"]
                    and self._login_state["account_id"] == normalized_id
                ):
                    raise RuntimeError("Cannot edit password while signing in")
            if self._is_scan_running():
                raise RuntimeError("Cannot edit password while batch scan is running")

            account = self._db.get_account(normalized_id)
            if account is None:
                raise ValueError("Account not found")

            fields: dict[str, Any] = {
                "password_enc": self._crypto.encrypt(password),
                "last_updated": _utc_now(),
            }
            if str(account.get("status") or "").upper() == "INVALID":
                fields["status"] = "NEW"

            if not self._db.update_account(normalized_id, **fields):
                raise RuntimeError("Unable to update account password")

            updated = self._db.get_account(normalized_id)
            if updated is None:
                raise RuntimeError("Account not found after update")

            return self._ok(
                {
                    "account": self._public_account(updated),
                    "message": "Password updated.",
                }
            )
        except Exception as error:
            return self._fail("update_account_password", error)

    # ------------------------------------------------------------------
    # Batch scanner
    # ------------------------------------------------------------------
    def start_scan(self, account_ids: Any = None) -> dict[str, Any]:
        try:
            self._require_unlocked()
            with self._login_lock:
                if self._login_state["running"]:
                    raise RuntimeError("Wait for current sign-in to finish")

            normalized_ids: list[int] | None = None
            if account_ids is not None:
                if not isinstance(account_ids, list):
                    raise ValueError("account_ids must be a list")
                normalized_ids = [self._account_id(item) for item in account_ids]
                if not normalized_ids:
                    raise ValueError("No accounts selected to scan")
            else:
                new_accounts = self._db.get_accounts_by_status("NEW")
                if not new_accounts:
                    raise ValueError("No NEW accounts to scan")

            with self._scanner_lock:
                if self._scanner is not None and self._scanner.is_alive():
                    return self._error("Batch scan is already running")

                scanner = BatchScanner(
                    self._db,
                    self._crypto,
                    self._skins_db,
                    account_ids=normalized_ids,
                )
                self._scanner = scanner
                scanner.start()
                status = scanner.get_status()

            return self._ok(status)
        except Exception as error:
            return self._fail("start_scan", error)

    def stop_scan(self) -> dict[str, Any]:
        try:
            with self._scanner_lock:
                scanner = self._scanner
            if scanner is None or not scanner.is_alive():
                return self._ok(self._idle_scan_status())
            scanner.stop()
            return self._ok(scanner.get_status())
        except Exception as error:
            return self._fail("stop_scan", error)

    def get_scan_status(self) -> dict[str, Any]:
        try:
            with self._scanner_lock:
                scanner = self._scanner
            if scanner is None:
                return self._ok(self._idle_scan_status())
            return self._ok(scanner.get_status())
        except Exception as error:
            return self._fail("get_scan_status", error)

    @staticmethod
    def _idle_scan_status() -> dict[str, Any]:
        return {
            "running": False,
            "stopping": False,
            "current_account_id": None,
            "current_username": "",
            "processed": 0,
            "total": 0,
            "ok": 0,
            "banned": 0,
            "failed": 0,
            "message": "Ready",
            "last_error": "",
            "started_at": "",
            "finished_at": "",
        }

    # ------------------------------------------------------------------
    # Background login
    # ------------------------------------------------------------------
    def login_account(self, account_id: Any) -> dict[str, Any]:
        try:
            self._require_unlocked()
            if self._is_scan_running():
                return self._error("Stop batch scan before signing in")

            normalized_id = self._account_id(account_id)
            account = self._db.get_account(normalized_id)
            if account is None:
                raise ValueError("Account not found")

            username = str(account.get("username") or "")
            with self._login_lock:
                if self._login_state["running"]:
                    return self._error("Sign-in is already in progress")
                self._login_state = {
                    "running": True,
                    "account_id": normalized_id,
                    "username": username,
                    "stage": "starting",
                    "message": f"Starting sign-in: {username}",
                    "result": "",
                    "fallback_used": False,
                    "started_at": _utc_now(),
                    "finished_at": "",
                }

            try:
                thread = threading.Thread(
                    target=self._login_worker,
                    args=(normalized_id,),
                    name=f"AccountLogin-{normalized_id}",
                    daemon=True,
                )
                thread.start()
            except Exception:
                self._update_login_state(
                    running=False,
                    stage="done",
                    result="ERROR",
                    message="Failed to start sign-in thread",
                    finished_at=_utc_now(),
                )
                raise

            return self._ok(
                {
                    "running": True,
                    "account_id": normalized_id,
                    "username": username,
                    "stage": "starting",
                    "message": f"Signing in: {username}",
                    "result": "",
                    "fallback_used": False,
                }
            )
        except Exception as error:
            return self._fail("login_account", error)

    def get_login_status(self) -> dict[str, Any]:
        try:
            return self._ok(self._get_login_state())
        except Exception as error:
            return self._fail("get_login_status", error)

    def _update_account_status_after_login(
        self,
        account_id: int,
        status: str,
        *,
        has_session: int | None = None,
    ) -> None:
        if status not in VALID_ACCOUNT_STATUSES:
            status = "ERROR"
        fields: dict[str, Any] = {
            "status": status,
            "last_updated": _utc_now(),
        }
        if has_session is not None:
            fields["has_session"] = has_session
        self._db.update_account(account_id, **fields)

    @staticmethod
    def _wait_for_lcu_credentials_for_sync(
        *,
        timeout: float = POST_LOGIN_LCU_WAIT_TIMEOUT,
        interval: float = POST_LOGIN_LCU_WAIT_INTERVAL,
    ) -> tuple[tuple[str, str] | None, str, str]:
        """Wait for LCU credentials (or an active Riot Client ban) after login."""
        deadline = time.monotonic() + max(float(timeout), 0.0)
        while True:
            riot_ban_type, riot_ban_until = check_riot_client_ban()
            credentials = get_lcu_credentials()
            if credentials is not None:
                return credentials, riot_ban_type, riot_ban_until
            if riot_ban_type != "NONE":
                return None, riot_ban_type, riot_ban_until

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "NONE", ""
            time.sleep(min(interval, remaining))

    def _sync_lcu_after_login(
        self,
        account_id: int,
        username: str,
        *,
        initial_status: str,
        via_session: bool,
    ) -> tuple[str, str]:
        """Wait for LCU/inventory/wallet, fetch account data, save session and DB."""
        self._remember_last_logged_in_id(account_id)
        self._update_login_state(
            stage="syncing",
            message=f"Syncing client data: {username}...",
        )

        # Check Riot Client lockfile immediately on banned accounts since League
        # Client often never starts an LCU session when a ban is active.
        riot_ban_type, riot_ban_until = check_riot_client_ban()
        if initial_status == "BANNED" or riot_ban_type != "NONE":
            effective_ban_type = riot_ban_type if riot_ban_type != "NONE" else "TEMP"
            credentials = get_lcu_credentials()
            if credentials is None:
                self._db.update_account(
                    account_id,
                    status="BANNED",
                    ban_type=effective_ban_type,
                    ban_until=riot_ban_until,
                    last_updated=_utc_now(),
                )
                return "BANNED", _format_ban_message(effective_ban_type, riot_ban_until)

        time.sleep(POST_LOGIN_SYNC_DELAY)

        credentials, riot_ban_type, riot_ban_until = self._wait_for_lcu_credentials_for_sync()
        if credentials is None:
            if initial_status == "BANNED" or riot_ban_type != "NONE":
                effective_ban_type = riot_ban_type if riot_ban_type != "NONE" else "TEMP"
                self._db.update_account(
                    account_id,
                    status="BANNED",
                    ban_type=effective_ban_type,
                    ban_until=riot_ban_until,
                    last_updated=_utc_now(),
                )
                return "BANNED", _format_ban_message(effective_ban_type, riot_ban_until)

            saved = save_session(account_id)
            session_available = 1 if (
                saved or _session_path(account_id).is_file()
            ) else 0
            self._update_account_status_after_login(
                account_id,
                "OK",
                has_session=session_available,
            )
            return "OK", "Signed in, but LCU data could not be synced yet."

        try:
            data: dict[str, Any] = {}
            for attempt in (1, 2):
                port, token = credentials
                with LCUClient(port, token) as client:
                    data = client.fetch_account_data(
                        self._skins_db,
                        wait_for_inventory=(initial_status != "BANNED"),
                    )
                if (
                    data.get("riot_id")
                    or data.get("ban_type") != "NONE"
                    or initial_status == "BANNED"
                    or attempt == 2
                ):
                    break
                time.sleep(2.0)
                refreshed_creds = get_lcu_credentials()
                if refreshed_creds is not None:
                    credentials = refreshed_creds

            final_status, session_saved = self._persist_lcu_snapshot(
                account_id,
                data,
                initial_status=initial_status,
                save_session_file=True,
            )
        except Exception:
            LOGGER.exception(
                "Unable to sync LCU data after login for account id %s",
                account_id,
            )
            riot_ban_type, riot_ban_until = check_riot_client_ban()
            if initial_status == "BANNED" or riot_ban_type != "NONE":
                effective_ban_type = riot_ban_type if riot_ban_type != "NONE" else "TEMP"
                self._db.update_account(
                    account_id,
                    status="BANNED",
                    ban_type=effective_ban_type,
                    ban_until=riot_ban_until,
                    last_updated=_utc_now(),
                )
                return "BANNED", _format_ban_message(effective_ban_type, riot_ban_until)

            saved = save_session(account_id) if initial_status == "OK" else False
            session_available = 1 if (
                saved or _session_path(account_id).is_file()
            ) else 0
            self._update_account_status_after_login(
                account_id,
                initial_status,
                has_session=session_available,
            )
            return initial_status, "Signed in, but LCU sync failed."

        if final_status == "BANNED":
            updated = self._db.get_account(account_id) or {}
            return "BANNED", _format_ban_message(
                str(updated.get("ban_type") or data.get("ban_type") or "TEMP"),
                str(updated.get("ban_until") or data.get("ban_until") or ""),
            )

        method_label = "Signed in via session" if via_session else "Signed in"
        if session_saved:
            return "OK", f"{method_label} and synced."
        return "OK", f"{method_label} and synced (session not saved)."

    def _login_worker(self, account_id: int) -> None:
        result_status = "ERROR"
        message = "Sign-in failed."
        fallback_used = False

        try:
            account = self._db.get_account(account_id)
            if account is None:
                message = "Account was deleted before sign-in finished."
                result_status = "ERROR"
                return

            username = str(account.get("username") or "")
            has_session = bool(account.get("has_session"))

            if has_session:
                self._update_login_state(
                    stage="session",
                    message=f"Restoring session: {username}...",
                )
                session_result = login_with_session_status(
                    account_id,
                    timeout=LOGIN_TIMEOUT,
                )
                if session_result in {"OK", "BANNED"}:
                    result_status, message = self._sync_lcu_after_login(
                        account_id,
                        username,
                        initial_status=session_result,
                        via_session=True,
                    )
                    return

                fallback_used = True
                self._update_login_state(
                    stage="fallback",
                    message=f"Session expired. Falling back to RPA: {username}...",
                )

            self._update_login_state(
                stage="rpa",
                message=f"Signing in via RPA: {username}...",
            )
            try:
                password = self._crypto.decrypt(
                    str(account.get("password_enc") or "")
                )
            except Exception:
                LOGGER.exception(
                    "Unable to decrypt password for account id %s",
                    account_id,
                )
                message = "Unable to decrypt account password."
                result_status = "ERROR"
                self._update_account_status_after_login(
                    account_id,
                    "ERROR",
                )
                return

            rpa_result = login_with_rpa(
                username,
                password,
                timeout=LOGIN_TIMEOUT,
            )
            if rpa_result in {"OK", "BANNED"}:
                result_status, message = self._sync_lcu_after_login(
                    account_id,
                    username,
                    initial_status=rpa_result,
                    via_session=False,
                )
            else:
                if rpa_result not in VALID_ACCOUNT_STATUSES:
                    rpa_result = "ERROR"
                result_status = rpa_result
                message = RESULT_MESSAGES.get(
                    rpa_result,
                    "Sign-in failed.",
                )
                self._update_account_status_after_login(
                    account_id,
                    rpa_result,
                )
        except Exception:
            LOGGER.exception(
                "Background login failed for account id %s",
                account_id,
            )
            result_status = "ERROR"
            message = "Internal error during sign-in. Check logs."
            try:
                self._update_account_status_after_login(
                    account_id,
                    "ERROR",
                )
            except Exception:
                LOGGER.exception(
                    "Unable to persist login error for account id %s",
                    account_id,
                )
        finally:
            self._update_login_state(
                running=False,
                stage="done",
                result=result_status,
                message=message,
                fallback_used=fallback_used,
                finished_at=_utc_now(),
            )


def _configure_console_encoding() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            continue


def main() -> int:
    _configure_console_encoding()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if not INDEX_HTML.is_file():
        LOGGER.error("UI file is missing: %s", INDEX_HTML)
        return 1

    database: Database | None = None
    try:
        ensure_data_dirs()
        database = Database()
        crypto = CryptoManager(database)
        skins_db = SkinsDB()
        api = Api(database, crypto, skins_db)

        try:
            import webview
        except ImportError:
            LOGGER.error(
                "pywebview is not installed. "
                "Run: pip install -r requirements-windows.txt"
            )
            return 1

        window = webview.create_window(
            "whoami",
            str(INDEX_HTML),
            js_api=api,
            width=1280,
            height=840,
            min_size=(900, 600),
            resizable=True,
            frameless=True,
            easy_drag=False,
        )
        api.attach_window(window)
        webview.start(
            api.init_tray,
            icon=str(ICON_PATH) if ICON_PATH.is_file() else None,
        )
        return 0
    except Exception:
        LOGGER.exception("Application startup failed")
        return 1
    finally:
        if "api" in locals():
            api.dispose_tray()
        if database is not None:
            try:
                database.close()
            except Exception:
                LOGGER.exception("Unable to close the database")


if __name__ == "__main__":
    raise SystemExit(main())
