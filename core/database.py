"""Thread-safe SQLite persistence for accounts and application metadata."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Mapping

from config import DB_PATH

LOGGER = logging.getLogger(__name__)

VALID_ACCOUNT_STATUSES = frozenset(
    {"NEW", "OK", "BANNED", "INVALID", "2FA_REQUIRED", "ERROR"}
)
VALID_BAN_TYPES = frozenset({"NONE", "TEMP", "PERM"})

_ACCOUNT_FIELDS = (
    "id",
    "username",
    "password_enc",
    "riot_id",
    "region",
    "rank_tier",
    "rank_division",
    "rank_lp",
    "level",
    "blue_essence",
    "riot_points",
    "skins_json",
    "status",
    "ban_type",
    "ban_until",
    "has_session",
    "last_updated",
)
_UPDATABLE_FIELDS = frozenset(_ACCOUNT_FIELDS) - {"id"}
_INTEGER_FIELDS = frozenset(
    {"rank_lp", "level", "blue_essence", "riot_points", "has_session"}
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_enc TEXT NOT NULL,
    riot_id TEXT DEFAULT '',
    region TEXT DEFAULT '',
    rank_tier TEXT DEFAULT 'UNRANKED',
    rank_division TEXT DEFAULT '',
    rank_lp INTEGER DEFAULT 0,
    level INTEGER DEFAULT 0,
    blue_essence INTEGER DEFAULT 0,
    riot_points INTEGER DEFAULT 0,
    skins_json TEXT DEFAULT '[]',
    status TEXT DEFAULT 'NEW',
    ban_type TEXT DEFAULT 'NONE',
    ban_until TEXT DEFAULT '',
    has_session INTEGER DEFAULT 0,
    last_updated TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status);
CREATE INDEX IF NOT EXISTS idx_accounts_riot_id ON accounts(riot_id);
"""

_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("ban_type", "TEXT DEFAULT 'NONE'", "NONE"),
    ("ban_until", "TEXT DEFAULT ''", ""),
)


class DatabaseError(RuntimeError):
    """Base error for database-layer failures."""


class AccountAlreadyExistsError(DatabaseError):
    """Raised when a username violates the unique constraint."""


def _non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        value = int(value)
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Field {field_name} must be an integer") from exc
    if result < 0:
        raise ValueError(f"Field {field_name} cannot be negative")
    return result


def _required_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Field {field_name} must be a string")
    result = value.strip()
    if not result:
        raise ValueError(f"Field {field_name} cannot be empty")
    return result


def _text(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Field {field_name} must be a string")
    return value


def _ban_type(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Field ban_type must be a string")
    normalized = value.strip().upper() or "NONE"
    if normalized not in VALID_BAN_TYPES:
        raise ValueError(f"Invalid ban_type: {value}")
    return normalized


def _skins_json(value: Any) -> str:
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError) as exc:
            raise ValueError("Field skins_json contains invalid JSON") from exc
        if not isinstance(decoded, list):
            raise ValueError("Field skins_json must contain a JSON array")
        return value

    if not isinstance(value, (list, tuple)):
        raise ValueError("Field skins_json must be a list or JSON string")
    try:
        return json.dumps(list(value), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("Unable to serialize skins list") from exc


class Database:
    """A single shared SQLite connection protected by a lock.

    The connection is safe to use from the UI thread and background worker
    threads. Every read/write operation is serialized by ``_lock``.
    """

    def __init__(self, db_path: str | Path = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._connection: sqlite3.Connection | None = None

        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(
                str(self.db_path),
                timeout=30.0,
                check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=30000")
            self._connection = connection
            self.initialize()
        except Exception:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
            raise

    def initialize(self) -> None:
        """Create the schema if missing and run safe column migrations."""
        with self._lock:
            connection = self._require_connection()
            try:
                connection.executescript(_SCHEMA)
                self._run_migrations(connection)
                connection.commit()
            except Exception:
                connection.rollback()
                LOGGER.exception("Failed to initialize the database schema")
                raise

    @staticmethod
    def _run_migrations(connection: sqlite3.Connection) -> None:
        existing_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(accounts)").fetchall()
        }
        for column_name, column_def, default_value in _MIGRATIONS:
            if column_name not in existing_columns:
                LOGGER.info("Migrating accounts table: adding column %s", column_name)
                connection.execute(
                    f"ALTER TABLE accounts ADD COLUMN {column_name} {column_def}"
                )
            connection.execute(
                f"UPDATE accounts SET {column_name} = ? WHERE {column_name} IS NULL",
                (default_value,),
            )

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            if self._connection is None:
                return
            try:
                self._connection.close()
            finally:
                self._connection = None

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def _require_connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise DatabaseError("Database connection is already closed")
        return self._connection

    @staticmethod
    def _row_to_account(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        account = {field: row[field] for field in _ACCOUNT_FIELDS}
        if not account.get("ban_type"):
            account["ban_type"] = "NONE"
        if account.get("ban_until") is None:
            account["ban_until"] = ""
        return account

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        key = _required_text(key, "key")
        with self._lock:
            connection = self._require_connection()
            row = connection.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        key = _required_text(key, "key")
        value = _text(value, "value")
        with self._lock:
            connection = self._require_connection()
            try:
                connection.execute(
                    """
                    INSERT INTO meta (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, value),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                LOGGER.exception("Failed to write metadata key %s", key)
                raise

    def set_meta_many(self, values: Mapping[str, str]) -> None:
        if not isinstance(values, Mapping) or not values:
            raise ValueError("Metadata mapping cannot be empty")

        normalized: dict[str, str] = {}
        for key, value in values.items():
            normalized[_required_text(key, "key")] = _text(value, "value")

        with self._lock:
            connection = self._require_connection()
            try:
                connection.executemany(
                    """
                    INSERT INTO meta (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    list(normalized.items()),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                LOGGER.exception("Failed to write metadata")
                raise

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------
    def add_account(
        self,
        username: str,
        password_enc: str,
        *,
        riot_id: str = "",
        region: str = "",
        rank_tier: str = "UNRANKED",
        rank_division: str = "",
        rank_lp: int = 0,
        level: int = 0,
        blue_essence: int = 0,
        riot_points: int = 0,
        skins_json: Any = None,
        status: str = "NEW",
        ban_type: str = "NONE",
        ban_until: str = "",
        has_session: bool | int = False,
        last_updated: str = "",
    ) -> int:
        username = _required_text(username, "username")
        password_enc = _required_text(password_enc, "password_enc")
        if status not in VALID_ACCOUNT_STATUSES:
            raise ValueError(f"Invalid account status: {status}")

        values = (
            username,
            password_enc,
            _text(riot_id, "riot_id"),
            _text(region, "region"),
            _text(rank_tier or "UNRANKED", "rank_tier"),
            _text(rank_division, "rank_division"),
            _non_negative_int(rank_lp, "rank_lp"),
            _non_negative_int(level, "level"),
            _non_negative_int(blue_essence, "blue_essence"),
            _non_negative_int(riot_points, "riot_points"),
            _skins_json([] if skins_json is None else skins_json),
            status,
            _ban_type(ban_type),
            _text(ban_until, "ban_until"),
            _non_negative_int(has_session, "has_session"),
            _text(last_updated, "last_updated"),
        )

        with self._lock:
            connection = self._require_connection()
            try:
                cursor = connection.execute(
                    """
                    INSERT INTO accounts (
                        username, password_enc, riot_id, region,
                        rank_tier, rank_division, rank_lp, level,
                        blue_essence, riot_points, skins_json, status,
                        ban_type, ban_until, has_session, last_updated
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    values,
                )
                connection.commit()
            except sqlite3.IntegrityError as exc:
                connection.rollback()
                LOGGER.warning("Duplicate account username: %s", username)
                raise AccountAlreadyExistsError(
                    f"Account with username {username!r} already exists"
                ) from exc
            except Exception:
                connection.rollback()
                LOGGER.exception("Failed to add account %s", username)
                raise

            lastrowid = cursor.lastrowid
            if lastrowid is None:
                raise DatabaseError("SQLite did not return a row ID for the new account")
            return int(lastrowid)

    def get_account(self, account_id: int) -> dict[str, Any] | None:
        account_id = _non_negative_int(account_id, "account_id")
        with self._lock:
            connection = self._require_connection()
            row = connection.execute(
                "SELECT * FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            return self._row_to_account(row)

    def get_account_by_username(self, username: str) -> dict[str, Any] | None:
        username = _required_text(username, "username")
        with self._lock:
            connection = self._require_connection()
            row = connection.execute(
                "SELECT * FROM accounts WHERE username = ?", (username,)
            ).fetchone()
            return self._row_to_account(row)

    def list_accounts(self, status: str | None = None) -> list[dict[str, Any]]:
        if status is not None and status not in VALID_ACCOUNT_STATUSES:
            raise ValueError(f"Invalid account status: {status}")

        with self._lock:
            connection = self._require_connection()
            if status is None:
                rows = connection.execute(
                    "SELECT * FROM accounts ORDER BY id ASC"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM accounts WHERE status = ? ORDER BY id ASC",
                    (status,),
                ).fetchall()
            return [
                account
                for row in rows
                if (account := self._row_to_account(row)) is not None
            ]

    def get_accounts_by_status(self, status: str) -> list[dict[str, Any]]:
        return self.list_accounts(status=status)

    def count_accounts(self) -> int:
        with self._lock:
            connection = self._require_connection()
            row = connection.execute("SELECT COUNT(*) AS total FROM accounts").fetchone()
            return int(row["total"]) if row is not None else 0

    def update_account(self, account_id: int, **fields: Any) -> bool:
        account_id = _non_negative_int(account_id, "account_id")
        if not fields:
            raise ValueError("No fields provided for update")

        unknown = set(fields) - _UPDATABLE_FIELDS
        if unknown:
            raise ValueError(
                "Invalid update fields: " + ", ".join(sorted(unknown))
            )

        normalized: dict[str, Any] = {}
        for field, value in fields.items():
            if field == "status":
                if value not in VALID_ACCOUNT_STATUSES:
                    raise ValueError(f"Invalid account status: {value}")
                normalized[field] = value
            elif field == "ban_type":
                normalized[field] = _ban_type(value)
            elif field in _INTEGER_FIELDS:
                normalized[field] = _non_negative_int(value, field)
            elif field == "skins_json":
                normalized[field] = _skins_json(value)
            elif field in {"username", "password_enc"}:
                normalized[field] = _required_text(value, field)
            else:
                normalized[field] = _text(value, field)

        assignments = ", ".join(f"{field} = ?" for field in normalized)
        parameters = list(normalized.values())
        parameters.append(account_id)

        with self._lock:
            connection = self._require_connection()
            try:
                cursor = connection.execute(
                    f"UPDATE accounts SET {assignments} WHERE id = ?",
                    parameters,
                )
                connection.commit()
            except sqlite3.IntegrityError as exc:
                connection.rollback()
                LOGGER.warning("Account update violated a constraint: %s", account_id)
                raise AccountAlreadyExistsError(
                    "Update violates username uniqueness"
                ) from exc
            except Exception:
                connection.rollback()
                LOGGER.exception("Failed to update account %s", account_id)
                raise

            return cursor.rowcount > 0

    def update_account_status(self, account_id: int, status: str) -> bool:
        return self.update_account(account_id, status=status)

    def set_has_session(self, account_id: int, has_session: bool | int) -> bool:
        return self.update_account(account_id, has_session=has_session)

    def delete_account(self, account_id: int) -> bool:
        account_id = _non_negative_int(account_id, "account_id")
        with self._lock:
            connection = self._require_connection()
            try:
                cursor = connection.execute(
                    "DELETE FROM accounts WHERE id = ?", (account_id,)
                )
                connection.commit()
            except Exception:
                connection.rollback()
                LOGGER.exception("Failed to delete account %s", account_id)
                raise
            return cursor.rowcount > 0
