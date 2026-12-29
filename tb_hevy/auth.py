"""Token file bootstrap, expiry inspection, secret redaction, and optional browser cookie extraction."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from tb_hevy.state import REPO_ROOT, StatePaths, atomic_write_json

# Kept for backwards compatibility with imports referencing STORE (repo config dir)
STORE = REPO_ROOT

TEAMBUILDR_LOGIN_URL = "https://app-v3.teambuildr.com/workouts"
HEVY_LOGIN_URL = "https://hevy.com"

SUPPORTED_BROWSERS = (
    "auto",
    "dia",
    "arc",
    "chrome",
    "brave",
    "edge",
    "vivaldi",
    "firefox",
    "safari",
    "cursor",
)

_BEARER_RE = re.compile(r"(?i)(Authorization\s*:\s*Bearer\s+|Bearer\s+)[A-Za-z0-9._~+/=-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")


class AuthError(RuntimeError):
    """Raised when TeamBuildr or Hevy authentication is missing, invalid, or expired."""


def redact_secrets(text: str) -> str:
    """Scrub Authorization headers, Bearer tokens, and JWTs from error/log strings."""
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", text)
    cleaned = _JWT_RE.sub("[REDACTED_JWT]", cleaned)
    return cleaned


@dataclass(frozen=True)
class _ChromiumBrowser:
    name: str
    rel_user_data: tuple[str, ...]
    keychain_service: str
    keychain_account: str
    env_var: str
    direct_cookie_rel: tuple[str, ...] | None = None


_MACOS_CHROMIUM_BROWSERS: tuple[_ChromiumBrowser, ...] = (
    _ChromiumBrowser("dia", ("Dia", "User Data"), "Dia Safe Storage", "Dia", "DIA_COOKIE_DB"),
    _ChromiumBrowser("arc", ("Arc", "User Data"), "Arc Safe Storage", "Arc", "ARC_COOKIE_DB"),
    _ChromiumBrowser("chrome", ("Google", "Chrome"), "Chrome Safe Storage", "Chrome", "CHROME_COOKIE_DB"),
    _ChromiumBrowser(
        "brave",
        ("BraveSoftware", "Brave-Browser"),
        "Brave Safe Storage",
        "Brave",
        "BRAVE_COOKIE_DB",
    ),
    _ChromiumBrowser(
        "edge",
        ("Microsoft Edge",),
        "Microsoft Edge Safe Storage",
        "Microsoft Edge",
        "EDGE_COOKIE_DB",
    ),
    _ChromiumBrowser("vivaldi", ("Vivaldi",), "Vivaldi Safe Storage", "Vivaldi", "VIVALDI_COOKIE_DB"),
    _ChromiumBrowser(
        "cursor",
        ("Cursor",),
        "Cursor Safe Storage",
        "Cursor",
        "CURSOR_COOKIE_DB",
        direct_cookie_rel=("Cursor", "Partitions", "molten-browser", "Cookies"),
    ),
)

_CHROMIUM_BY_NAME = {b.name: b for b in _MACOS_CHROMIUM_BROWSERS}


def prompt_browser_login(service_name: str, url: str) -> bool:
    """Open login URL in default browser and wait for Enter if running interactively."""
    if not sys.stdin.isatty():
        return False
    print(f"\n[{service_name}] Session missing or expired. Opening {url} in your browser...")
    webbrowser.open(url)
    try:
        input(
            f"Sign in to {service_name} in your browser, then press Enter to continue (Ctrl-C to cancel)..."
        )
    except (EOFError, KeyboardInterrupt):
        return False
    return True


def _discover_cookie_dbs(spec: _ChromiumBrowser) -> list[Path]:
    override = os.environ.get(spec.env_var) or os.environ.get("COOKIE_DB")
    if override:
        p = Path(override).expanduser()
        try:
            return [p] if p.is_file() else []
        except OSError:
            return []
    app_support = Path.home() / "Library" / "Application Support"
    if spec.direct_cookie_rel is not None:
        direct = app_support.joinpath(*spec.direct_cookie_rel)
        try:
            return [direct] if direct.is_file() else []
        except OSError:
            return []
    base = app_support.joinpath(*spec.rel_user_data)
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return []
    dbs: list[Path] = []
    for sub in entries:
        cookies = sub / "Cookies"
        try:
            if cookies.is_file():
                dbs.append(cookies)
        except OSError:
            continue
    return dbs


def _keychain_password(service: str, account: str) -> str | None:
    try:
        return subprocess.check_output(
            ["security", "find-generic-password", "-w", "-s", service, "-a", account],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def _derive_key(password: str) -> bytes | None:
    try:
        from Crypto.Hash import SHA1
        from Crypto.Protocol.KDF import PBKDF2
    except ImportError:
        return None
    return PBKDF2(
        password.encode(),
        b"saltysalt",
        dkLen=16,
        count=1003,
        hmac_hash_module=SHA1,
    )


def _aes_decrypt(enc: bytes, key: bytes) -> bytes | None:
    try:
        from Crypto.Cipher import AES
    except ImportError:
        return None
    raw = AES.new(key, AES.MODE_CBC, b" " * 16).decrypt(enc[3:])
    if not raw:
        return None
    pad = raw[-1]
    if 1 <= pad <= 16:
        return raw[:-pad]
    return raw


def _read_chromium_cookies(
    spec: _ChromiumBrowser, host_key: str, cookie_name: str
) -> list[tuple[str | None, bytes | None, bytes]]:
    dbs = _discover_cookie_dbs(spec)
    if not dbs:
        return []
    pw = _keychain_password(spec.keychain_service, spec.keychain_account)
    if not pw:
        return []
    key = _derive_key(pw)
    if key is None:
        return []
    rows: list[tuple[str | None, bytes | None, bytes]] = []
    for db in dbs:
        tmp_dir = Path(tempfile.mkdtemp())
        tmp = tmp_dir / "Cookies"
        try:
            shutil.copy2(db, tmp)
            conn = sqlite3.connect(tmp)
            try:
                row = conn.execute(
                    "SELECT value, encrypted_value FROM cookies WHERE host_key = ? AND name = ?",
                    (host_key, cookie_name),
                ).fetchone()
            finally:
                conn.close()
        except OSError:
            row = None
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        if row:
            rows.append((row[0], row[1], key))
    return rows


def _decode_chromium_cookie_text(plain: str | None, enc: bytes | None, key: bytes) -> str | None:
    if plain:
        return plain
    if not enc:
        return None
    if enc[:3] not in (b"v10", b"v11"):
        try:
            return enc.decode("utf-8")
        except UnicodeDecodeError:
            return None
    raw = _aes_decrypt(enc, key)
    if not raw:
        return None
    # Chromium v10+ on macOS prepends a 32-byte SHA-256 domain hash before the cookie value.
    # For JWTs, locate 'eyJ'; for numeric/plain values, strip the 32-byte prefix if present.
    m = re.search(rb"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", raw)
    if m:
        return m.group().decode("ascii")
    tail = raw[32:] if len(raw) > 32 else raw
    return tail.decode("utf-8", "replace").strip("\x00\r\n ")


def _read_browser_cookie3(browser: str, domain: str, cookie_name: str) -> list[str]:
    try:
        import browser_cookie3
    except ImportError:
        return []

    loaders = {
        "firefox": [browser_cookie3.firefox],
        "safari": [browser_cookie3.safari],
        "chrome": [browser_cookie3.chrome],
        "brave": [browser_cookie3.brave],
        "edge": [browser_cookie3.edge],
        "vivaldi": [browser_cookie3.vivaldi],
        "auto": [
            browser_cookie3.firefox,
            browser_cookie3.safari,
            browser_cookie3.chrome,
            browser_cookie3.brave,
            browser_cookie3.edge,
            browser_cookie3.vivaldi,
        ],
    }.get(browser, [])

    values: list[str] = []
    for fn in loaders:
        try:
            cj = fn(domain_name=domain)
            for c in cj:
                if c.name == cookie_name and c.value:
                    values.append(c.value)
        except Exception:
            continue
    return values


def _selected_chromium_browsers(browser: str) -> list[_ChromiumBrowser]:
    if browser == "auto":
        return list(_MACOS_CHROMIUM_BROWSERS)
    spec = _CHROMIUM_BY_NAME.get(browser)
    return [spec] if spec else []


def decode_jwt_claims(token: str) -> dict[str, Any]:
    """Decode non-secret JWT payload claims without verifying signature (for iat/exp inspection)."""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def parse_iso_utc(raw: str | int | float | None) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:  # epoch milliseconds (e.g. TeamBuildr tokenExpiration)
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    s = str(raw).strip()
    if not s:
        return None
    if s.isdigit():
        return parse_iso_utc(int(s))
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def inspect_token_expiry(
    token_data: dict[str, Any],
    *,
    now: datetime | None = None,
    warn_within_seconds: int = 3 * 86400,
) -> dict[str, Any]:
    """Return non-secret expiry status for a token dict (checks expires_at and JWT exp/iat)."""
    now = now or datetime.now(timezone.utc)
    access_token = str(token_data.get("access_token") or "")
    claims = decode_jwt_claims(access_token) if access_token else {}

    exp_dt = parse_iso_utc(token_data.get("expires_at"))
    if exp_dt is None and isinstance(claims.get("exp"), (int, float)):
        exp_dt = datetime.fromtimestamp(claims["exp"], tz=timezone.utc)

    iat_dt = None
    if isinstance(claims.get("iat"), (int, float)):
        iat_dt = datetime.fromtimestamp(claims["iat"], tz=timezone.utc)

    info: dict[str, Any] = {
        "has_refresh_token": bool(token_data.get("refresh_token")),
        "issued_at": iat_dt.isoformat() if iat_dt else None,
        "expires_at": exp_dt.isoformat() if exp_dt else None,
        "seconds_remaining": None,
        "expired": False,
        "expiring_soon": False,
    }
    if exp_dt is not None:
        rem = int((exp_dt - now).total_seconds())
        info["seconds_remaining"] = rem
        info["expired"] = rem <= 0
        info["expiring_soon"] = 0 < rem <= warn_within_seconds
    return info


def load_cached_tb_tokens(paths: StatePaths) -> dict[str, Any] | None:
    if not paths.tb_token_file.is_file():
        return None
    try:
        raw = paths.tb_token_file.read_text().strip()
        if not raw:
            return None
        if raw.startswith("{"):
            tok = json.loads(raw)
            if isinstance(tok, dict) and tok.get("access_token"):
                return tok
        else:
            return {"access_token": raw}
    except (json.JSONDecodeError, OSError):
        pass
    return None


def save_tb_tokens(paths: StatePaths, tokens: dict[str, Any]) -> None:
    paths.ensure_dirs()
    atomic_write_json(paths.tb_token_file, tokens, mode=0o600)


def load_teambuildr_cookie_bundle(*, browser: str = "auto") -> dict[str, Any] | None:
    """Read TeamBuildr accessToken (+ optional refreshToken, tokenExpiration) from browser cookies."""
    if sys.platform == "darwin":
        for spec in _selected_chromium_browsers(browser):
            access_rows = _read_chromium_cookies(spec, ".teambuildr.com", "accessToken")
            for plain, enc, key in access_rows:
                access = _decode_chromium_cookie_text(plain, enc, key)
                if not access:
                    continue
                bundle: dict[str, Any] = {"access_token": access}
                for r_plain, r_enc, r_key in _read_chromium_cookies(spec, ".teambuildr.com", "refreshToken"):
                    refresh = _decode_chromium_cookie_text(r_plain, r_enc, r_key)
                    if refresh:
                        bundle["refresh_token"] = refresh
                        break
                for e_plain, e_enc, e_key in _read_chromium_cookies(spec, ".teambuildr.com", "tokenExpiration"):
                    exp_raw = _decode_chromium_cookie_text(e_plain, e_enc, e_key)
                    exp_dt = parse_iso_utc(exp_raw)
                    if exp_dt:
                        bundle["expires_at"] = exp_dt.isoformat()
                        break
                return bundle

    for val in _read_browser_cookie3(browser, "teambuildr.com", "accessToken"):
        if val:
            bundle = {"access_token": val}
            refreshes = _read_browser_cookie3(browser, "teambuildr.com", "refreshToken")
            if refreshes:
                bundle["refresh_token"] = refreshes[0]
            exps = _read_browser_cookie3(browser, "teambuildr.com", "tokenExpiration")
            if exps:
                exp_dt = parse_iso_utc(exps[0])
                if exp_dt:
                    bundle["expires_at"] = exp_dt.isoformat()
            return bundle
    return None


def load_teambuildr_token_bundle(
    *,
    paths: StatePaths | None = None,
    browser: str = "auto",
) -> tuple[dict[str, Any] | None, str]:
    """Return (token_bundle, source) checking env -> state file -> browser cookies."""
    env_tok = os.environ.get("TEAMBUILDR_ACCESS_TOKEN")
    if env_tok and env_tok.strip():
        bundle: dict[str, Any] = {"access_token": env_tok.strip()}
        env_ref = os.environ.get("TEAMBUILDR_REFRESH_TOKEN")
        if env_ref and env_ref.strip():
            bundle["refresh_token"] = env_ref.strip()
        return bundle, "env"

    if paths is not None:
        cached = load_cached_tb_tokens(paths)
        if cached:
            return cached, f"file:{paths.tb_token_file}"

    cookie_bundle = load_teambuildr_cookie_bundle(browser=browser)
    if cookie_bundle:
        return cookie_bundle, f"browser:{browser}"

    return None, "none"


def load_teambuildr_token(
    *,
    paths: StatePaths | None = None,
    browser: str = "auto",
) -> str | None:
    bundle, _ = load_teambuildr_token_bundle(paths=paths, browser=browser)
    return bundle.get("access_token") if bundle else None


def load_hevy_cookie_tokens(*, browser: str = "auto") -> list[dict]:
    """Return candidate Hevy token dicts from browser cookies."""
    found: list[dict] = []

    def _parse_json_token(text: str) -> None:
        try:
            tok = json.loads(unquote(text))
            if isinstance(tok, dict) and tok.get("access_token"):
                found.append(tok)
        except json.JSONDecodeError:
            pass

    if sys.platform == "darwin":
        for spec in _selected_chromium_browsers(browser):
            for plain, enc, key in _read_chromium_cookies(spec, "hevy.com", "auth2.0-token"):
                if plain:
                    _parse_json_token(plain)
                elif enc and enc[:3] in (b"v10", b"v11"):
                    raw = _aes_decrypt(enc, key)
                    if not raw:
                        continue
                    idx = raw.find(b"%7B")
                    if idx == -1:
                        idx = raw.find(b"{")
                    if idx != -1:
                        _parse_json_token(raw[idx:].decode("utf-8", "replace"))

    for val in _read_browser_cookie3(browser, "hevy.com", "auth2.0-token"):
        _parse_json_token(val)

    return found


def load_cached_hevy_tokens(paths: StatePaths) -> dict[str, Any] | None:
    if not paths.hevy_token_file.is_file():
        return None
    try:
        tok = json.loads(paths.hevy_token_file.read_text())
        if isinstance(tok, dict) and tok.get("access_token"):
            return tok
    except (json.JSONDecodeError, OSError):
        pass
    return None


def save_hevy_tokens(paths: StatePaths, tokens: dict[str, Any]) -> None:
    paths.ensure_dirs()
    atomic_write_json(paths.hevy_token_file, tokens, mode=0o600)
