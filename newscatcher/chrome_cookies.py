"""Import allowlisted cookies from the desktop Chrome profile into Playwright."""

from __future__ import annotations

import hashlib
import logging
import shutil
import sqlite3
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

_CHROME_EPOCH_DELTA = 11_644_473_600  # seconds between 1601-01-01 and 1970-01-01
_SAMESITE = {-1: "Lax", 0: "None", 1: "Lax", 2: "Strict"}


def default_chrome_cookie_db() -> Path:
    return Path.home() / ".config" / "google-chrome" / "Default" / "Cookies"


def _chrome_safe_storage_password() -> bytes | None:
    try:
        import secretstorage
    except ImportError:
        logger.debug("secretstorage not installed; cannot import Chrome cookies")
        return None
    try:
        conn = secretstorage.dbus_init()
        collection = secretstorage.get_default_collection(conn)
        if collection.is_locked():
            collection.unlock()
        for item in collection.get_all_items():
            if item.get_label() == "Chrome Safe Storage":
                secret = item.get_secret()
                return secret or None
    except Exception:
        logger.debug("Could not read Chrome Safe Storage password", exc_info=True)
    return None


def _decrypt_chrome_value(encrypted: bytes, password: bytes, host_key: str) -> str | None:
    if not encrypted:
        return None
    if encrypted[:3] not in (b"v10", b"v11"):
        try:
            return encrypted.decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        from cryptography.hazmat.backends import default_backend
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    except ImportError:
        return None
    try:
        key = PBKDF2HMAC(
            algorithm=hashes.SHA1(),
            length=16,
            salt=b"saltysalt",
            iterations=1,
            backend=default_backend(),
        ).derive(password)
        decryptor = Cipher(
            algorithms.AES(key), modes.CBC(b" " * 16), backend=default_backend()
        ).decryptor()
        padded = decryptor.update(encrypted[3:]) + decryptor.finalize()
        pad = padded[-1]
        if not (1 <= pad <= 16) or padded[-pad:] != bytes([pad]) * pad:
            return None
        plain = padded[:-pad]
        # Chrome 127+ prefixes SHA256(host_key) on Linux cookie values.
        host_hash = hashlib.sha256(host_key.encode("utf-8")).digest()
        if len(plain) >= 32 and plain[:32] == host_hash:
            plain = plain[32:]
        return plain.decode("utf-8")
    except Exception:
        return None


def _host_matches_allowlist(host_key: str, allowed_domains: set[str]) -> bool:
    host = (host_key or "").lower().lstrip(".")
    if not host:
        return False
    for domain in allowed_domains:
        d = domain.lower().lstrip(".")
        if host == d or host.endswith("." + d):
            return True
    return False


def load_chrome_cookies_for_domains(
    allowed_domains: set[str],
    *,
    cookie_db: Path | None = None,
) -> list[dict]:
    """
    Return Playwright cookie dicts for allowlisted hosts from desktop Chrome.

    Values are decrypted locally via Chrome Safe Storage. Cookie values are
    never logged.
    """
    db_path = cookie_db or default_chrome_cookie_db()
    if not db_path.is_file() or not allowed_domains:
        return []
    password = _chrome_safe_storage_password()
    if not password:
        return []

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        shutil.copy2(db_path, tmp_path)
        con = sqlite3.connect(str(tmp_path))
        try:
            rows = con.execute(
                "SELECT host_key, name, encrypted_value, value, path, expires_utc, "
                "is_secure, is_httponly, samesite FROM cookies"
            ).fetchall()
        finally:
            con.close()
    except Exception:
        logger.debug("Could not read Chrome cookie DB", exc_info=True)
        return []
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    cookies: list[dict] = []
    for (
        host_key,
        name,
        encrypted_value,
        plain_value,
        path,
        expires_utc,
        is_secure,
        is_httponly,
        samesite,
    ) in rows:
        if not _host_matches_allowlist(str(host_key or ""), allowed_domains):
            continue
        value = (plain_value or "").strip()
        if not value:
            decrypted = _decrypt_chrome_value(
                encrypted_value or b"", password, str(host_key or "")
            )
            if not decrypted:
                continue
            value = decrypted
        cookie: dict = {
            "name": str(name),
            "value": value,
            "domain": str(host_key),
            "path": str(path or "/"),
            "secure": bool(is_secure),
            "httpOnly": bool(is_httponly),
            "sameSite": _SAMESITE.get(int(samesite) if samesite is not None else -1, "Lax"),
        }
        if expires_utc:
            unix = int(expires_utc) / 1_000_000 - _CHROME_EPOCH_DELTA
            if unix > 0:
                cookie["expires"] = unix
        cookies.append(cookie)
    logger.info(
        "Loaded %s desktop Chrome cookies for allowlisted domains",
        len(cookies),
    )
    return cookies
