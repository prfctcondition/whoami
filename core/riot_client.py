"""Riot Client process control, session swapping, RPA login and batch scanning."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psutil
import pyperclip
from pywinauto import Desktop

from config import RIOT_SETTINGS_PATH, SESSIONS_DIR, ensure_data_dirs, find_riot_client_path
from core.crypto import CryptoManager
from core.database import Database, VALID_ACCOUNT_STATUSES
from core.lcu import LCUClient, check_riot_client_ban, get_lcu_credentials
from core.skins_db import SkinsDB

LOGGER = logging.getLogger(__name__)

RIOT_PROCESS_NAMES = frozenset(
    {
        "leagueclient.exe",
        "leagueclientux.exe",
        "leagueclientuxrender.exe",
        "riot client.exe",
        "riotclientservices.exe",
        "riotclientux.exe",
        "riotclientuxrender.exe",
    }
)

_FILE_RETRY_ATTEMPTS = 5
_FILE_RETRY_DELAY = 0.5
_PROCESS_TERMINATE_TIMEOUT = 3.0
_PROCESS_EXIT_PAUSE = 2.0
_BLANK_SCREEN_RETRY_PAUSE = 3.0
_WINDOW_TIMEOUT = 45.0
_LOGIN_FIELDS_TIMEOUT = 35.0
_LCU_READY_TIMEOUT = 60.0
_LCU_POLL_INTERVAL = 2.0
_BATCH_PAUSE_SECONDS = 0.0
_POST_LOGIN_LOAD_DELAY = 2.0
_VK_CONTROL = 0x11
_VK_A = 0x41
_VK_V = 0x56
_KEYEVENTF_KEYUP = 0x0002


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _process_name_matches(name: str) -> bool:
    return name.casefold() in RIOT_PROCESS_NAMES


def kill_riot_processes() -> int:
    """Terminate every known Riot process and wait for file handles to close.

    Graceful termination is attempted first. Processes still alive after three
    seconds are killed. A two-second pause always follows so Windows can release
    RiotGamesPrivateSettings.yaml.
    """
    targets: list[psutil.Process] = []

    try:
        for process in psutil.process_iter(["name"]):
            try:
                name = str(process.info.get("name") or "")
                if _process_name_matches(name):
                    targets.append(process)
            except (
                psutil.NoSuchProcess,
                psutil.AccessDenied,
                psutil.ZombieProcess,
            ) as exc:
                LOGGER.debug("Skipped Riot process during discovery: %s", exc)
    except (psutil.Error, OSError):
        LOGGER.exception("Unable to enumerate Riot processes")

    for process in targets:
        try:
            LOGGER.info(
                "Terminating %s (PID %s)",
                process.name(),
                process.pid,
            )
            process.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except (psutil.Error, OSError) as exc:
            LOGGER.warning(
                "Unable to terminate process PID %s: %s", process.pid, exc
            )

    alive: list[psutil.Process] = []
    if targets:
        try:
            _, alive = psutil.wait_procs(
                targets,
                timeout=_PROCESS_TERMINATE_TIMEOUT,
            )
        except (psutil.Error, OSError):
            LOGGER.exception("Unable to wait for Riot processes to terminate")
            alive = targets

    for process in alive:
        try:
            LOGGER.warning("Killing unresponsive process PID %s", process.pid)
            process.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except (psutil.Error, OSError) as exc:
            LOGGER.warning("Unable to kill process PID %s: %s", process.pid, exc)

    if alive:
        try:
            psutil.wait_procs(alive, timeout=1.0)
        except (psutil.Error, OSError):
            LOGGER.debug("Remaining Riot processes did not exit within 1 second")

    LOGGER.info("Riot process shutdown finished; waiting for file locks to clear")
    time.sleep(_PROCESS_EXIT_PAUSE)
    return len(targets)


def _copy_file_with_retries(
    source: Path,
    destination: Path,
    *,
    attempts: int = _FILE_RETRY_ATTEMPTS,
    delay: float = _FILE_RETRY_DELAY,
) -> bool:
    """Copy a file, retrying temporary Windows sharing violations."""
    source = Path(source)
    destination = Path(destination)
    last_error: OSError | None = None

    if not source.is_file():
        LOGGER.error("Source file does not exist: %s", source)
        return False

    for attempt in range(1, attempts + 1):
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            LOGGER.info("Copied %s -> %s", source, destination)
            return True
        except FileNotFoundError as exc:
            LOGGER.error("Copy failed because a path disappeared: %s", exc)
            return False
        except OSError as exc:
            last_error = exc
            LOGGER.warning(
                "Copy attempt %d/%d failed for %s: %s",
                attempt,
                attempts,
                destination,
                exc,
            )
            if attempt < attempts:
                time.sleep(delay)

    LOGGER.error("Unable to copy %s -> %s: %s", source, destination, last_error)
    return False


def _remove_file_with_retries(
    path: Path,
    *,
    attempts: int = _FILE_RETRY_ATTEMPTS,
    delay: float = _FILE_RETRY_DELAY,
) -> bool:
    """Delete a file, retrying while Riot/Windows still holds a handle."""
    path = Path(path)

    for attempt in range(1, attempts + 1):
        try:
            path.unlink()
            LOGGER.info("Removed %s", path)
            return True
        except FileNotFoundError:
            return True
        except OSError as exc:
            LOGGER.warning(
                "Delete attempt %d/%d failed for %s: %s",
                attempt,
                attempts,
                path,
                exc,
            )
            if attempt < attempts:
                time.sleep(delay)

    LOGGER.error("Unable to remove locked file: %s", path)
    return False


def save_session(account_id: int) -> bool:
    """Copy the current Riot private settings file into the session store."""
    try:
        normalized_id = int(account_id)
        if normalized_id < 0:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        LOGGER.error("Invalid account id for session save: %r", account_id)
        return False

    try:
        ensure_data_dirs()
    except RuntimeError:
        LOGGER.exception("Unable to prepare the sessions directory")
        return False

    if not RIOT_SETTINGS_PATH.is_file():
        LOGGER.warning(
            "Cannot save session: Riot settings file is missing at %s",
            RIOT_SETTINGS_PATH,
        )
        return False

    try:
        if RIOT_SETTINGS_PATH.stat().st_size <= 0:
            LOGGER.warning("Cannot save session: Riot settings file is empty")
            return False
    except OSError as exc:
        LOGGER.warning("Cannot inspect Riot settings file: %s", exc)
        return False

    destination = Path(SESSIONS_DIR) / f"{normalized_id}.yaml"
    return _copy_file_with_retries(RIOT_SETTINGS_PATH, destination)


def _clean_riot_env() -> dict[str, str]:
    """Return an environment dict free of PyInstaller-specific variables."""
    env = dict(os.environ)
    for key in ("_MEIPASS2", "PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY"):
        env.pop(key, None)
    return env


def _riot_process_running() -> bool:
    """Return True if any Riot Client process is currently running."""
    try:
        for proc in psutil.process_iter(["name"]):
            name = str(proc.info.get("name") or "").casefold()
            if name in {
                "riot client.exe",
                "riotclientservices.exe",
                "riotclientux.exe",
                "riotclientuxrender.exe",
            }:
                return True
    except (psutil.Error, OSError):
        pass
    return False


def _launch_riot_client(
    riot_path: str,
    *,
    launch_league: bool,
    force_accessibility: bool = False,
) -> bool:
    """Start RiotClientServices.exe, optionally immediately launching LoL."""
    path = Path(riot_path)
    if not path.is_file():
        LOGGER.error("Riot Client executable was not found: %s", path)
        return False

    arguments = [str(path)]
    if force_accessibility:
        # Chromium does not expose its login form through UIA without this.
        arguments.append("--force-renderer-accessibility")
    if launch_league:
        arguments.extend(
            [
                "--launch-product=league_of_legends",
                "--launch-patchline=live",
            ]
        )

    creationflags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )

    try:
        process = subprocess.Popen(
            arguments,
            cwd=str(path.parent),
            env=_clean_riot_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creationflags,
        )
    except (OSError, ValueError) as exc:
        LOGGER.exception("Unable to start Riot Client: %s", exc)
        return False

    LOGGER.info("Started Riot Client with PID %s", process.pid)
    return True


def _attempt_session_launch(
    session_path: Path,
    riot_path: str,
    *,
    timeout: float,
    skip_initial_kill: bool = False,
) -> str:
    """Restore session YAML, start Riot Client and return wait status."""
    if not skip_initial_kill:
        kill_riot_processes()

    try:
        RIOT_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        LOGGER.exception(
            "Unable to create Riot settings directory: %s",
            RIOT_SETTINGS_PATH.parent,
        )
        return "ERROR"

    if not _copy_file_with_retries(session_path, RIOT_SETTINGS_PATH):
        LOGGER.error("Session restore failed; Riot Client was not started")
        return "ERROR"

    if not _launch_riot_client(
        riot_path,
        launch_league=True,
        force_accessibility=True,
    ):
        return "ERROR"

    try:
        desktop = Desktop(backend="uia")
    except Exception:
        LOGGER.exception("Unable to initialize UIA desktop access")
        return "ERROR"

    window_started_at = time.monotonic()
    window_deadline = window_started_at + _WINDOW_TIMEOUT
    window_or_league_ready = False
    warmup_retried = False
    while time.monotonic() < window_deadline:
        summoner_id, ban_type = _probe_lcu_state()
        if summoner_id > 0:
            return "READY"
        if ban_type != "NONE":
            return "BANNED"
        if _league_client_running() or _visible_riot_windows(desktop):
            window_or_league_ready = True
            break
        if (
            not warmup_retried
            and (time.monotonic() - window_started_at) >= 10.0
            and not _riot_process_running()
        ):
            warmup_retried = True
            LOGGER.warning(
                "Riot Client exited before opening on cold start; retrying plain launch"
            )
            _launch_riot_client(
                riot_path,
                launch_league=False,
                force_accessibility=True,
            )
        time.sleep(0.5)

    if not window_or_league_ready:
        LOGGER.warning(
            "Riot Client window or League Client did not appear within %.1f seconds",
            _WINDOW_TIMEOUT,
        )
        return "ERROR"

    return _launch_league_and_wait_status(desktop, timeout=timeout)


def login_with_session_status(
    account_id: int,
    *,
    timeout: float = _LCU_READY_TIMEOUT,
) -> str:
    """Restore a saved Riot session and return ``OK``, ``BANNED`` or ``ERROR``.

    Includes one automatic retry if League Client hangs on a blank screen
    (LeagueClientUx.exe running without summonerId and without a ban error).
    """
    try:
        normalized_id = int(account_id)
        if normalized_id < 0:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        LOGGER.error("Invalid account id for session login: %r", account_id)
        return "ERROR"

    session_path = Path(SESSIONS_DIR) / f"{normalized_id}.yaml"
    if not session_path.is_file():
        LOGGER.error("Saved session not found: %s", session_path)
        return "ERROR"

    riot_path = find_riot_client_path()
    if not riot_path:
        LOGGER.error("Riot Client installation was not found")
        return "ERROR"

    for attempt in (1, 2):
        status = _attempt_session_launch(
            session_path,
            riot_path,
            timeout=timeout,
            skip_initial_kill=(attempt == 2),
        )
        if status == "READY":
            return "OK"
        if status == "BANNED":
            return "BANNED"
        if status == "BLANK_SCREEN" and attempt == 1:
            LOGGER.warning(
                "League Client hung on blank screen during session login "
                "(no summonerId and no ban); restarting Riot processes and retrying once"
            )
            kill_riot_processes()
            time.sleep(_BLANK_SCREEN_RETRY_PAUSE)
            continue
        return "ERROR"

    return "ERROR"


def login_with_session(
    account_id: int,
    *,
    timeout: float = _LCU_READY_TIMEOUT,
) -> bool:
    """Restore a saved Riot session and start League of Legends."""
    return login_with_session_status(account_id, timeout=timeout) in {"OK", "BANNED"}


def _visible_riot_windows(desktop: Desktop) -> list[Any]:
    """Return visible top-level windows whose title identifies Riot Client."""
    try:
        windows = desktop.windows()
    except Exception as exc:  # pywinauto/COM errors vary by Windows build
        LOGGER.debug("Riot Client window discovery error: %s", exc)
        return []

    candidates: list[Any] = []
    for window in windows:
        try:
            title = str(window.window_text() or "").casefold()
            if "riot client" in title and window.is_visible():
                candidates.append(window)
        except Exception:
            continue

    candidates.sort(key=_window_area, reverse=True)
    return candidates


def _wait_for_riot_window(
    desktop: Desktop,
    timeout: float,
    *,
    riot_path: str = "",
    force_accessibility: bool = True,
) -> Any | None:
    """Poll UIA top-level windows until a visible Riot Client window appears."""
    started_at = time.monotonic()
    deadline = started_at + timeout
    warmup_retried = False

    while time.monotonic() < deadline:
        candidates = _visible_riot_windows(desktop)
        if candidates:
            return candidates[0]
        if (
            riot_path
            and not warmup_retried
            and (time.monotonic() - started_at) >= 10.0
            and not _riot_process_running()
        ):
            warmup_retried = True
            LOGGER.warning(
                "Riot Client did not stay open on cold start; retrying plain launch"
            )
            _launch_riot_client(
                riot_path,
                launch_league=False,
                force_accessibility=force_accessibility,
            )
        time.sleep(0.5)

    LOGGER.warning("Riot Client window did not appear within %.1f seconds", timeout)
    return None


def _window_area(window: Any) -> int:
    try:
        rectangle = window.rectangle()
        width = max(int(rectangle.right - rectangle.left), 0)
        height = max(int(rectangle.bottom - rectangle.top), 0)
        return width * height
    except Exception:
        return 0


def _login_fields_for_window(window: Any) -> tuple[Any, Any] | None:
    """Find the username and password Edit controls of one login window."""
    try:
        controls = window.descendants(control_type="Edit")
    except Exception:
        return None

    usable: list[Any] = []
    for control in controls:
        try:
            if not control.is_visible() or not control.is_enabled():
                continue
            automation_id = str(control.automation_id() or "").casefold()
            if automation_id in {"username", "password"}:
                usable.append(control)
            elif len(usable) < 2:
                usable.append(control)
        except Exception:
            continue

    by_id: dict[str, Any] = {}
    for control in usable:
        try:
            by_id[str(control.automation_id() or "").casefold()] = control
        except Exception:
            continue

    username_field = by_id.get("username")
    password_field = by_id.get("password")
    if username_field is not None and password_field is not None:
        return username_field, password_field

    if len(usable) >= 2:
        return usable[0], usable[1]
    return None


def _wait_for_login_form(
    desktop: Desktop,
    timeout: float,
) -> tuple[Any, tuple[Any, Any]] | None:
    """Reacquire the login window until both editable fields are available."""
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        for window in _visible_riot_windows(desktop):
            fields = _login_fields_for_window(window)
            if fields is not None:
                return window, fields
        time.sleep(0.4)

    LOGGER.warning("Riot Client login fields were not exposed through UIA")
    return None


def _focus_login_field(window: Any, field: Any) -> None:
    try:
        window.set_focus()
    except Exception:
        LOGGER.debug("Unable to focus the Riot Client window", exc_info=True)

    try:
        field.click_input()
        time.sleep(0.2)
        return
    except Exception:
        LOGGER.debug("Unable to click the username field", exc_info=True)

    try:
        field.set_focus()
        time.sleep(0.2)
        return
    except Exception:
        LOGGER.debug("Unable to focus the username field", exc_info=True)

    raise RuntimeError("Unable to focus Riot Client username field")


def _copy_to_clipboard(value: str) -> None:
    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            pyperclip.copy(value)
            return
        except Exception as exc:
            last_error = exc
            LOGGER.warning("Clipboard copy attempt %d/3 failed: %s", attempt, exc)
            time.sleep(0.1)

    raise RuntimeError(f"Unable to copy credentials to clipboard: {last_error}")


def _clear_clipboard() -> None:
    for attempt in range(1, 4):
        try:
            pyperclip.copy("")
            return
        except Exception as exc:
            LOGGER.warning(
                "Unable to clear the clipboard (attempt %d/3): %s",
                attempt,
                exc,
            )
            if attempt < 3:
                time.sleep(0.1)
    LOGGER.error("Clipboard could not be cleared; it may contain sensitive data")


def _send_ctrl_combo(virtual_key: int) -> None:
    """Send Ctrl+<key> through Win32.

    pywinauto's high-level ``^a^v`` sequence is ignored by the Chromium login
    form in some Riot Client builds. Physical virtual-key events are layout
    independent and still paste exclusively from the clipboard.
    """
    user32 = ctypes.windll.user32
    try:
        user32.keybd_event(_VK_CONTROL, 0, 0, 0)
        time.sleep(0.03)
        user32.keybd_event(virtual_key, 0, 0, 0)
        time.sleep(0.03)
        user32.keybd_event(virtual_key, 0, _KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)
    finally:
        user32.keybd_event(_VK_CONTROL, 0, _KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)


def _enable_stay_signed_in(window: Any) -> None:
    """Check 'Stay signed in' so the saved YAML remains reusable."""
    try:
        checkboxes = window.descendants(control_type="CheckBox")
    except Exception:
        LOGGER.debug("Unable to enumerate Riot Client checkboxes", exc_info=True)
        return

    for checkbox in checkboxes:
        try:
            automation_id = str(checkbox.automation_id() or "").casefold()
            label = str(checkbox.window_text() or "").strip().casefold()
            if automation_id != "remember-me" and label not in {
                "stay signed in",
                "оставаться в системе",
                "запомнить меня",
            }:
                continue
            if int(checkbox.get_toggle_state()) == 1:
                LOGGER.info("Riot Client 'Stay signed in' is already enabled")
                return
            checkbox.click_input()
            time.sleep(0.3)
            if int(checkbox.get_toggle_state()) == 1:
                LOGGER.info("Enabled Riot Client 'Stay signed in'")
            else:
                LOGGER.warning("Riot Client 'Stay signed in' did not toggle")
            return
        except Exception:
            LOGGER.debug("Unable to toggle 'Stay signed in'", exc_info=True)

    LOGGER.warning("Riot Client 'Stay signed in' checkbox was not found")


def _submit_credentials(
    window: Any,
    username_field: Any,
    password_field: Any,
    username: str,
    password: str,
) -> None:
    """Paste credentials using the clipboard; never type unicode characters."""
    try:
        _enable_stay_signed_in(window)
        _focus_login_field(window, username_field)

        _copy_to_clipboard(username)
        _send_ctrl_combo(_VK_A)
        _send_ctrl_combo(_VK_V)
        time.sleep(0.5)

        try:
            entered_username = str(username_field.get_value() or "")
        except Exception:
            entered_username = ""
        if entered_username != username:
            raise RuntimeError("Riot Client did not accept pasted username")

        window.type_keys("{TAB}", pause=0.08)
        time.sleep(0.25)

        _copy_to_clipboard(password)
        _send_ctrl_combo(_VK_A)
        _send_ctrl_combo(_VK_V)
        time.sleep(0.5)

        window.type_keys("{ENTER}", pause=0.08)
        time.sleep(0.3)
    finally:
        _clear_clipboard()


def _window_text_blob(window: Any) -> str:
    parts: list[str] = []
    try:
        parts.extend(str(text) for text in window.texts() if text)
    except Exception:
        LOGGER.debug("Unable to read Riot Client window texts", exc_info=True)

    try:
        for idx, control in enumerate(window.descendants()):
            if idx >= 250:
                break
            try:
                text = str(control.window_text() or "").strip()
                if text:
                    parts.append(text)
                name = str(getattr(control.element_info, "name", "") or "").strip()
                if name and name != text:
                    parts.append(name)
            except Exception:
                continue
    except Exception:
        LOGGER.debug("Unable to read Riot Client descendant texts", exc_info=True)

    return " ".join(parts).casefold()


def _is_still_on_login_screen(window: Any) -> bool:
    """Return True if the Riot Client window still shows username/password fields."""
    if _login_fields_for_window(window) is not None:
        return True
    try:
        controls = window.descendants(control_type="Edit")
    except Exception:
        return False

    ids: set[str] = set()
    visible_edits = 0
    for control in controls:
        try:
            aid = str(control.automation_id() or "").casefold()
            if aid in {"username", "password"}:
                ids.add(aid)
            if control.is_visible():
                visible_edits += 1
        except Exception:
            continue
    return ids == {"username", "password"} or visible_edits >= 2


def _league_client_running() -> bool:
    """Return True when any League Client process is already starting."""
    try:
        processes = psutil.process_iter(["name"])
    except (psutil.Error, OSError):
        LOGGER.debug("Unable to enumerate League processes", exc_info=True)
        return False

    for process in processes:
        try:
            name = str(process.info.get("name") or "").casefold()
            if name in {
                "leagueclient.exe",
                "leagueclientux.exe",
                "leagueclientuxrender.exe",
            }:
                return True
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
        ):
            continue
    return False


def _probe_lcu_state() -> tuple[int, str]:
    """Return ``(summoner_id, ban_type)`` from Riot Client lockfile and LCU.

    On banned accounts League Client often never initializes an LCU session
    (returning 404), so the Riot Client lockfile API is checked first even
    when LeagueClientUx.exe is absent or unresponsive.
    """
    riot_ban_type, _ = check_riot_client_ban()
    if riot_ban_type != "NONE":
        return 0, riot_ban_type

    credentials = get_lcu_credentials()
    if credentials is None:
        return 0, "NONE"

    port, token = credentials
    try:
        with LCUClient(port, token) as client:
            summoner_id = max(client.get_summoner_id(), 0)
            if summoner_id > 0:
                return summoner_id, "NONE"
            ban_type, _ = client.check_ban()
            return 0, ban_type
    except (ValueError, OSError) as exc:
        LOGGER.debug("LCU readiness check failed: %s", exc)
    except Exception:
        LOGGER.debug("Unexpected LCU readiness check error", exc_info=True)
    return 0, "NONE"


def _get_ready_summoner_id() -> int:
    """Return the LCU summoner id, or 0 while League is not fully ready."""
    summoner_id, _ = _probe_lcu_state()
    return summoner_id


def _click_play_button(desktop: Desktop, timeout: float = 20.0) -> bool:
    """Click the visible Play/Играть button on the Riot Client home screen."""
    deadline = time.monotonic() + timeout
    play_labels = frozenset({"play", "играть"})

    while time.monotonic() < deadline:
        for window in _visible_riot_windows(desktop):
            try:
                buttons = window.descendants(control_type="Button")
            except Exception:
                continue

            candidates: list[Any] = []
            for button in buttons:
                try:
                    label = str(button.window_text() or "").strip().casefold()
                    if (
                        label in play_labels
                        and button.is_visible()
                        and button.is_enabled()
                    ):
                        candidates.append(button)
                except Exception:
                    continue

            if not candidates:
                continue

            candidates.sort(key=_window_area, reverse=True)
            button = candidates[0]
            try:
                button.click_input()
                LOGGER.info("Clicked the Riot Client Play button")
                time.sleep(1.0)
                return True
            except Exception:
                LOGGER.debug("Play button click_input failed", exc_info=True)
            try:
                button.invoke()
                LOGGER.info("Invoked the Riot Client Play button")
                time.sleep(1.0)
                return True
            except Exception:
                LOGGER.warning("Unable to activate the Riot Client Play button")

        time.sleep(0.5)

    LOGGER.warning("Riot Client Play button was not found within %.1f seconds", timeout)
    return False


def _launch_league_and_wait_status(desktop: Desktop, timeout: float) -> str:
    """Click Play until League reports summonerId, a ban, or times out.

    Returns one of: ``READY``, ``BANNED``, ``INVALID``, ``2FA_REQUIRED``,
    ``BLANK_SCREEN``, ``TIMEOUT``.
    """
    timeout = max(float(timeout), 0.0)
    started_at = time.monotonic()
    deadline = started_at + timeout
    next_click_at = 0.0
    league_seen = False

    while time.monotonic() < deadline:
        summoner_id, ban_type = _probe_lcu_state()
        if summoner_id > 0:
            LOGGER.info("League Client is ready")
            return "READY"
        if ban_type != "NONE":
            LOGGER.warning("Riot/League Client reported active ban (%s)", ban_type)
            return "BANNED"

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break

        if _league_client_running():
            league_seen = True
        else:
            if time.monotonic() - started_at >= 4.0:
                early_status = _classify_desktop_markers(desktop)
                if early_status in {"BANNED", "INVALID", "2FA_REQUIRED"}:
                    LOGGER.warning(
                        "Riot Client reported %s before Play button appeared",
                        early_status,
                    )
                    return early_status

            if time.monotonic() >= next_click_at:
                clicked = _click_play_button(
                    desktop,
                    timeout=min(4.0, remaining),
                )
                next_click_at = time.monotonic() + (8.0 if clicked else 2.0)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(2.0, remaining))

    summoner_id, ban_type = _probe_lcu_state()
    if summoner_id > 0:
        LOGGER.info("League Client is ready")
        return "READY"
    if ban_type != "NONE":
        LOGGER.warning("Riot/League Client reported active ban (%s)", ban_type)
        return "BANNED"

    if league_seen or _league_client_running():
        LOGGER.warning(
            "LeagueClientUx.exe is running without summonerId after %.1f seconds (blank screen)",
            timeout,
        )
        return "BLANK_SCREEN"

    LOGGER.warning("League Client did not become ready within %.1f seconds", timeout)
    return "TIMEOUT"


def _launch_league_and_wait(desktop: Desktop, timeout: float) -> bool:
    """Backward-compatible boolean wrapper for _launch_league_and_wait_status."""
    return _launch_league_and_wait_status(desktop, timeout) in {"READY", "BANNED"}


def _classify_window_markers(window: Any) -> str:
    """Map visible Riot Client text messages to a supported account status."""
    blob = _window_text_blob(window)
    if not blob:
        return ""

    ban_markers = (
        "permanently suspended",
        "account has been suspended",
        "account is suspended",
        "permanently banned",
        "account is banned",
        "навсегда заблокирован",
        "учетная запись заблокирована",
        "аккаунт заблокирован",
    )
    invalid_markers = (
        "invalid username",
        "invalid password",
        "invalid credentials",
        "incorrect username",
        "incorrect password",
        "wrong password",
        "doesn't match",
        "does not match",
        "don't match",
        "do not match",
        "couldn't find",
        "could not find",
        "no account with",
        "username or password is incorrect",
        "неверн",
        "неправильн",
        "некорректн",
        "не найден",
        "не совпадают",
    )
    two_factor_markers = (
        "verification code",
        "security code",
        "two-step",
        "2-step",
        "two factor",
        "2-factor",
        "2fa",
        "verify your identity",
        "check your email",
        "captcha",
        "enter the code",
        "6-digit",
        "authenticator",
        "email code",
        "код подтверждения",
        "двухэтап",
        "двухфактор",
        "проверьте почту",
        "верификац",
        "введите код",
        "код из письма",
        "аутентификатор",
    )

    if any(marker in blob for marker in ban_markers):
        return "BANNED"
    if any(marker in blob for marker in invalid_markers):
        return "INVALID"
    if any(marker in blob for marker in two_factor_markers):
        return "2FA_REQUIRED"
    return ""


def _classify_desktop_markers(desktop: Desktop) -> str:
    """Inspect all visible Riot Client windows for explicit error/MFA markers."""
    for win in _visible_riot_windows(desktop):
        status = _classify_window_markers(win)
        if status:
            return status
    return ""


def _classify_login_failure(
    window: Any,
    desktop: Desktop | None = None,
) -> str:
    """Classify why RPA login did not launch League Client.

    Distinguishes wrong credentials (login fields still visible or error text)
    from 2FA/verification (login fields disappeared).
    """
    windows = _visible_riot_windows(desktop) if desktop is not None else []
    if not windows and window is not None:
        windows = [window]

    for win in windows:
        status = _classify_window_markers(win)
        if status:
            return status

    for win in windows:
        if _is_still_on_login_screen(win):
            LOGGER.warning(
                "Riot Client remained on login screen after submit; classifying as INVALID"
            )
            return "INVALID"

    return ""


def wait_for_lol_ready(
    timeout: float = _LCU_READY_TIMEOUT,
    interval: float = _LCU_POLL_INTERVAL,
) -> bool:
    """Wait until LCU credentials exist and current-summoner has a summonerId."""
    timeout = max(float(timeout), 0.0)
    interval = max(float(interval), 0.1)
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        summoner_id = _get_ready_summoner_id()
        if summoner_id > 0:
            LOGGER.info("League Client is ready; summonerId=%d", summoner_id)
            return True

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))

    LOGGER.warning("League Client did not become ready within %.1f seconds", timeout)
    return False


def _attempt_rpa_login(
    riot_path: str,
    username: str,
    password: str,
    *,
    timeout: float,
    skip_initial_kill: bool = False,
) -> str:
    """Run one full RPA login attempt.

    Returns ``OK``, ``BANNED``, ``BLANK_SCREEN``, ``INVALID``,
    ``2FA_REQUIRED`` or ``ERROR``.
    """
    if not skip_initial_kill:
        kill_riot_processes()

    if not _remove_file_with_retries(RIOT_SETTINGS_PATH):
        LOGGER.error("Riot settings file remained locked; RPA login aborted")
        return "ERROR"

    if not _launch_riot_client(
        riot_path,
        launch_league=True,
        force_accessibility=True,
    ):
        return "ERROR"

    try:
        desktop = Desktop(backend="uia")
    except Exception:
        LOGGER.exception("Unable to initialize UIA desktop access")
        return "ERROR"

    window = _wait_for_riot_window(
        desktop,
        _WINDOW_TIMEOUT,
        riot_path=riot_path,
        force_accessibility=True,
    )
    if window is None:
        return "ERROR"

    form = _wait_for_login_form(desktop, _LOGIN_FIELDS_TIMEOUT)
    if form is None:
        return "ERROR"

    active_window = window
    submitted = False
    for attempt in (1, 2):
        active_window, (username_field, password_field) = form
        try:
            _submit_credentials(
                active_window,
                username_field,
                password_field,
                username,
                password,
            )
            submitted = True
            break
        except Exception:
            LOGGER.exception(
                "RPA credential entry attempt %d/2 failed", attempt
            )
            _clear_clipboard()
            if attempt == 2:
                break
            time.sleep(0.5)
            refreshed = _wait_for_login_form(desktop, _LOGIN_FIELDS_TIMEOUT)
            if refreshed is None:
                break
            form = refreshed

    if not submitted:
        return "ERROR"

    wait_status = _launch_league_and_wait_status(desktop, timeout=timeout)
    if wait_status == "READY":
        return "OK"
    if wait_status in {"BANNED", "INVALID", "2FA_REQUIRED", "BLANK_SCREEN"}:
        return wait_status

    failure_status = _classify_login_failure(active_window, desktop=desktop)
    if failure_status:
        LOGGER.warning("Riot login failed with status %s", failure_status)
        return failure_status

    LOGGER.warning(
        "League Client did not start after RPA login; assuming 2FA/verification"
    )
    return "2FA_REQUIRED"


def login_with_rpa(
    username: str,
    password: str,
    *,
    timeout: float = _LCU_READY_TIMEOUT,
) -> str:
    """Log into Riot Client through UIA and clipboard-based credential entry.

    Includes one automatic retry if League Client opens with a blank screen
    (process running without summonerId and without a ban error).

    Returns one of: ``OK``, ``BANNED``, ``INVALID``, ``2FA_REQUIRED`` or ``ERROR``.
    """
    if not isinstance(username, str) or not username.strip():
        LOGGER.error("RPA login requires a non-empty username")
        return "ERROR"
    if not isinstance(password, str) or not password:
        LOGGER.error("RPA login requires a non-empty password")
        return "ERROR"

    username = username.strip()
    riot_path = find_riot_client_path()
    if not riot_path:
        LOGGER.error("Riot Client installation was not found")
        return "ERROR"

    for attempt in (1, 2):
        result = _attempt_rpa_login(
            riot_path,
            username,
            password,
            timeout=timeout,
            skip_initial_kill=(attempt == 2),
        )
        if result == "BLANK_SCREEN" and attempt == 1:
            LOGGER.warning(
                "League Client hung on blank screen during RPA login for %s; "
                "killing Riot processes, waiting %.0fs and retrying once",
                username,
                _BLANK_SCREEN_RETRY_PAUSE,
            )
            kill_riot_processes()
            time.sleep(_BLANK_SCREEN_RETRY_PAUSE)
            continue
        if result == "BLANK_SCREEN":
            return "ERROR"
        return result

    return "ERROR"


class BatchScanner(threading.Thread):
    """Background scanner for accounts in NEW status (or explicit IDs).

    The UI can poll :meth:`get_status` for thread-safe progress and call
    :meth:`stop` to interrupt pauses and finish after the current account.
    """

    def __init__(
        self,
        database: Database,
        crypto: CryptoManager,
        skins_db: SkinsDB,
        *,
        account_ids: list[int] | None = None,
        pause_seconds: float = _BATCH_PAUSE_SECONDS,
    ) -> None:
        super().__init__(name="BatchScanner", daemon=True)
        self._database = database
        self._crypto = crypto
        self._skins_db = skins_db
        self._account_ids = list(account_ids) if account_ids is not None else None
        self._pause_seconds = max(float(pause_seconds), 0.0)
        self._stop_event = threading.Event()
        self._status_lock = threading.Lock()
        self._status: dict[str, Any] = {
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

    def get_status(self) -> dict[str, Any]:
        with self._status_lock:
            return dict(self._status)

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self._update_status(stopping=True, message="Stopping scan...")

    def _update_status(self, **changes: Any) -> None:
        with self._status_lock:
            self._status.update(changes)

    def _load_accounts(self) -> list[dict[str, Any]]:
        if self._account_ids is None:
            return self._database.get_accounts_by_status("NEW")

        accounts: list[dict[str, Any]] = []
        for account_id in self._account_ids:
            account = self._database.get_account(account_id)
            if account is not None:
                accounts.append(account)
        return accounts

    def _scan_account(self, account: dict[str, Any]) -> tuple[str, str]:
        account_id = int(account["id"])
        username = str(account["username"])

        try:
            password = self._crypto.decrypt(str(account["password_enc"]))
        except Exception as exc:
            LOGGER.exception("Unable to decrypt password for account %s", username)
            self._database.update_account(
                account_id,
                status="ERROR",
                last_updated=_utc_now(),
            )
            return "ERROR", f"Password decrypt error: {exc}"

        result = login_with_rpa(username, password)
        if result not in {"OK", "BANNED"}:
            if result not in VALID_ACCOUNT_STATUSES:
                result = "ERROR"
            try:
                self._database.update_account(
                    account_id,
                    status=result,
                    last_updated=_utc_now(),
                )
            except Exception:
                LOGGER.exception("Unable to save scan status for %s", username)
            return result, f"RPA login returned {result}"

        if result == "BANNED":
            riot_ban_type, riot_ban_until = check_riot_client_ban()
            if riot_ban_type == "NONE":
                riot_ban_type = "TEMP"
            credentials = get_lcu_credentials()
            if credentials is None:
                self._database.update_account(
                    account_id,
                    status="BANNED",
                    ban_type=riot_ban_type,
                    ban_until=riot_ban_until,
                    last_updated=_utc_now(),
                )
                return "BANNED", ""

        if self._stop_event.wait(_POST_LOGIN_LOAD_DELAY):
            return "STOPPED", "Scan stopped after sign-in"

        data: dict[str, Any] | None = None
        try:
            credentials = get_lcu_credentials()
            if credentials is None:
                raise RuntimeError("LCU credentials unavailable")

            port, token = credentials
            with LCUClient(port, token) as client:
                data = client.fetch_account_data(
                    self._skins_db,
                    wait_for_inventory=(result != "BANNED"),
                    stop_event=self._stop_event,
                )
            if self._stop_event.is_set():
                return "STOPPED", "Scan stopped while waiting for inventory"
        except Exception as exc:
            LOGGER.exception("Unable to read LCU data for %s", username)
            riot_ban_type, riot_ban_until = check_riot_client_ban()
            if result == "BANNED" or riot_ban_type != "NONE":
                self._database.update_account(
                    account_id,
                    status="BANNED",
                    ban_type=riot_ban_type if riot_ban_type != "NONE" else "TEMP",
                    ban_until=riot_ban_until,
                    last_updated=_utc_now(),
                )
                return "BANNED", ""
            self._database.update_account(
                account_id,
                status="ERROR",
                last_updated=_utc_now(),
            )
            return "ERROR", f"Unable to read LCU data: {exc}"

        ban_type = str(data.get("ban_type") or "NONE").upper()
        ban_until = str(data.get("ban_until") or "")
        if ban_type == "NONE":
            riot_ban_type, riot_ban_until = check_riot_client_ban()
            if riot_ban_type != "NONE":
                ban_type, ban_until = riot_ban_type, riot_ban_until
        if result == "BANNED" and ban_type == "NONE":
            ban_type = "TEMP"

        final_status = "BANNED" if (result == "BANNED" or ban_type != "NONE") else "OK"
        session_saved = save_session(account_id) if final_status == "OK" else False

        update_fields: dict[str, Any] = {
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
            "has_session": session_saved,
            "last_updated": _utc_now(),
        }
        if data.get("riot_id"):
            update_fields["riot_id"] = data["riot_id"]
        if data.get("region"):
            update_fields["region"] = data["region"]

        try:
            self._database.update_account(account_id, **update_fields)
        except Exception as exc:
            LOGGER.exception("Unable to save scanned data for %s", username)
            return "ERROR", f"Database save error: {exc}"

        return final_status, ""

    def run(self) -> None:
        started_at = _utc_now()
        self._update_status(
            running=True,
            stopping=False,
            current_account_id=None,
            current_username="",
            processed=0,
            total=0,
            ok=0,
            banned=0,
            failed=0,
            message="Loading accounts to scan...",
            last_error="",
            started_at=started_at,
            finished_at="",
        )

        fatal_error = ""
        stopped = False

        try:
            accounts = self._load_accounts()
            total = len(accounts)
            self._update_status(
                total=total,
                message=(
                    f"Queued {total} accounts"
                    if total
                    else "No accounts to scan"
                ),
            )

            for index, account in enumerate(accounts):
                if self._stop_event.is_set():
                    stopped = True
                    break

                account_id = int(account["id"])
                username = str(account["username"])
                self._update_status(
                    current_account_id=account_id,
                    current_username=username,
                    message=f"Scanning {username} ({index + 1}/{total})...",
                )

                try:
                    result, error_text = self._scan_account(account)
                except Exception as exc:
                    LOGGER.exception("Unexpected account scan failure for %s", username)
                    result = "ERROR"
                    error_text = str(exc)

                if result == "STOPPED":
                    stopped = True
                    self._update_status(
                        current_account_id=None,
                        current_username="",
                        message="Scan stopped after sign-in",
                    )
                    break

                status = self.get_status()
                processed = int(status["processed"]) + 1
                ok_count = int(status["ok"]) + (1 if result == "OK" else 0)
                banned_count = int(status["banned"]) + (1 if result == "BANNED" else 0)
                failed_count = int(status["failed"]) + (
                    0 if result in {"OK", "BANNED"} else 1
                )

                self._update_status(
                    current_account_id=None,
                    current_username="",
                    processed=processed,
                    ok=ok_count,
                    banned=banned_count,
                    failed=failed_count,
                    last_error=(
                        error_text
                        if result not in {"OK", "BANNED"}
                        else status["last_error"]
                    ),
                    message=(
                        f"Scanned {processed}/{total} "
                        f"(OK: {ok_count}, Banned: {banned_count}, Failed: {failed_count})"
                    ),
                )

                if self._stop_event.is_set():
                    stopped = True
                    break

                if index < total - 1 and self._pause_seconds > 0:
                    self._update_status(
                        message=(
                            f"Cooldown {self._pause_seconds:.0f}s "
                            f"before next account ({processed}/{total})"
                        )
                    )
                    if self._stop_event.wait(self._pause_seconds):
                        stopped = True
                        break

        except Exception as exc:
            LOGGER.exception("Batch scanner stopped because of a fatal error")
            fatal_error = str(exc)
            self._update_status(
                last_error=fatal_error,
                message=f"Scanner fatal error: {fatal_error}",
            )
        finally:
            finished_at = _utc_now()
            if fatal_error:
                message = f"Scan failed: {fatal_error}"
            elif stopped:
                message = "Scan stopped"
            else:
                st = self.get_status()
                message = (
                    f"Scan complete: {st['ok']} OK, "
                    f"{st['banned']} banned, {st['failed']} failed"
                )

            self._update_status(
                running=False,
                stopping=False,
                current_account_id=None,
                current_username="",
                finished_at=finished_at,
                message=message,
            )
            LOGGER.info("Batch scanner finished: %s", message)
