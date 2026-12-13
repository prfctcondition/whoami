"""Windows DPAPI-backed Fernet encryption for local account credentials."""

from __future__ import annotations

import base64
import binascii
import ctypes
import logging
import sys
from ctypes import wintypes
from typing import Final

from cryptography.fernet import Fernet, InvalidToken

from core.database import Database

LOGGER = logging.getLogger(__name__)

_META_DPAPI_KEY: Final[str] = "crypto_dpapi_key"
_META_LEGACY_SALT: Final[str] = "crypto_salt"
_DPAPI_ENTROPY: Final[bytes] = b"whoami-lol-account-manager-dpapi-v1"
_CRYPTPROTECT_UI_FORBIDDEN: Final[int] = 0x01


class CryptoError(RuntimeError):
    """Raised when encrypted data cannot be read or configured."""


class CryptoLockedError(CryptoError):
    """Raised when encryption is attempted while no key is loaded."""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _make_blob(data: bytes) -> tuple[_DATA_BLOB, ctypes.Array[ctypes.c_char]]:
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = _DATA_BLOB(
        cbData=len(data),
        pbData=ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)),
    )
    return blob, buffer


def _win32_apis() -> tuple[ctypes.WinDLL, ctypes.WinDLL]:
    if sys.platform != "win32":
        raise CryptoError("Windows DPAPI is only supported on Windows")

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    return crypt32, kernel32


def dpapi_protect(plaintext: bytes, *, entropy: bytes = _DPAPI_ENTROPY) -> bytes:
    """Encrypt bytes for the current Windows user via CryptProtectData."""
    if not isinstance(plaintext, (bytes, bytearray)) or not plaintext:
        raise ValueError("DPAPI plaintext must be non-empty bytes")

    crypt32, kernel32 = _win32_apis()
    in_blob, _in_buf = _make_blob(bytes(plaintext))
    entropy_blob, _entropy_buf = _make_blob(entropy)
    out_blob = _DATA_BLOB()

    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "whoami-fernet-key",
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        error_code = ctypes.get_last_error()
        raise CryptoError(
            f"DPAPI CryptProtectData failed (WinError {error_code})"
        )

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def dpapi_unprotect(ciphertext: bytes, *, entropy: bytes = _DPAPI_ENTROPY) -> bytes:
    """Decrypt bytes for the current Windows user via CryptUnprotectData."""
    if not isinstance(ciphertext, (bytes, bytearray)) or not ciphertext:
        raise ValueError("DPAPI ciphertext must be non-empty bytes")

    crypt32, kernel32 = _win32_apis()
    in_blob, _in_buf = _make_blob(bytes(ciphertext))
    entropy_blob, _entropy_buf = _make_blob(entropy)
    out_blob = _DATA_BLOB()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        error_code = ctypes.get_last_error()
        raise CryptoError(
            f"DPAPI CryptUnprotectData failed (WinError {error_code})"
        )

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


class CryptoManager:
    """Manages a Fernet key automatically protected by Windows DPAPI.

    On first launch, a random Fernet key is generated, protected with
    CryptProtectData for the current Windows account, and stored in the
    SQLite ``meta`` table. Subsequent launches unwrap the key automatically
    without asking for a master password.
    """

    def __init__(self, database: Database, *, auto_init: bool = True) -> None:
        self._database = database
        self._fernet: Fernet | None = None
        if auto_init:
            self.ensure_ready()

    @property
    def is_unlocked(self) -> bool:
        return self._fernet is not None

    def is_initialized(self) -> bool:
        """Return whether a DPAPI-protected Fernet key exists in metadata."""
        return bool(self._database.get_meta(_META_DPAPI_KEY))

    def ensure_ready(self) -> None:
        """Load the existing DPAPI key or generate and persist a new one."""
        stored_b64 = self._database.get_meta(_META_DPAPI_KEY)
        if stored_b64:
            try:
                protected_blob = base64.b64decode(stored_b64.encode("ascii"))
                raw_key = dpapi_unprotect(protected_blob)
                self._fernet = Fernet(raw_key)
                LOGGER.info("Loaded DPAPI-protected encryption key")
                return
            except (binascii.Error, ValueError, TypeError, CryptoError) as exc:
                self._fernet = None
                LOGGER.exception("Failed to unwrap DPAPI encryption key")
                raise CryptoError(
                    "Unable to decrypt local DPAPI key. "
                    "It may belong to another Windows user or machine."
                ) from exc

        if self._database.get_meta(_META_LEGACY_SALT):
            LOGGER.warning(
                "Legacy master-password metadata detected; initializing a fresh "
                "DPAPI key. Previously encrypted accounts must be re-imported."
            )

        try:
            raw_key = Fernet.generate_key()
            fernet = Fernet(raw_key)
            protected_blob = dpapi_protect(raw_key)
            encoded_blob = base64.b64encode(protected_blob).decode("ascii")
            self._database.set_meta(_META_DPAPI_KEY, encoded_blob)
            self._fernet = fernet
            LOGGER.info("Generated and stored new DPAPI-protected encryption key")
        except Exception as exc:
            self._fernet = None
            LOGGER.exception("Failed to initialize DPAPI encryption key")
            if isinstance(exc, CryptoError):
                raise
            raise CryptoError(f"Failed to initialize DPAPI key: {exc}") from exc

    def lock(self) -> None:
        """Clear the in-memory Fernet instance."""
        self._fernet = None

    def encrypt(self, text: str) -> str:
        """Encrypt UTF-8 text and return a Fernet token."""
        if not isinstance(text, str):
            raise ValueError("Plaintext value must be a string")
        fernet = self._require_unlocked()
        try:
            return fernet.encrypt(text.encode("utf-8")).decode("ascii")
        except Exception as exc:
            LOGGER.exception("Failed to encrypt a value")
            raise CryptoError("Failed to encrypt value") from exc

    def decrypt(self, token: str) -> str:
        """Decrypt a Fernet token into UTF-8 text."""
        if not isinstance(token, str) or not token:
            raise ValueError("Encrypted token must be a non-empty string")
        fernet = self._require_unlocked()
        try:
            return fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError, binascii.Error) as exc:
            LOGGER.warning("Failed to decrypt a value")
            raise CryptoError(
                "Failed to decrypt value: invalid key or corrupted token"
            ) from exc

    def _require_unlocked(self) -> Fernet:
        if self._fernet is None:
            raise CryptoLockedError("Encryption key is not loaded")
        return self._fernet
