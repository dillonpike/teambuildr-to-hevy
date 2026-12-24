"""Browser-agnostic cookie extraction (Chromium on macOS + browser-cookie3) and interactive login."""

from __future__ import annotations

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
from pathlib import Path
from urllib.parse import unquote

from Crypto.Cipher import AES
from Crypto.Hash import SHA1
from Crypto.Protocol.KDF import PBKDF2

STORE = Path(__file__).resolve().parent.parent
HEVY_TOKEN_FILE = STORE / "hevy-tokens.json"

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
        input(f"Sign in to {service_name} in your browser, then press Enter to continue (Ctrl-C to cancel)...")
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


def _derive_key(password: str) -> bytes:
    return PBKDF2(
        password.encode(),
        b"saltysalt",
        dkLen=16,
        count=1003,
        hmac_hash_module=SHA1,
    )


def _aes_decrypt(enc: bytes, key: bytes) -> bytes:
    raw = AES.new(key, AES.MODE_CBC, b" " * 16).decrypt(enc[3:])
    return raw[: -raw[-1]]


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


def load_teambuildr_token(*, browser: str = "auto") -> str | None:
    env_tok = os.environ.get("TEAMBUILDR_ACCESS_TOKEN")
    if env_tok:
        return env_tok.strip()

    if sys.platform == "darwin":
        for spec in _selected_chromium_browsers(browser):
            for plain, enc, key in _read_chromium_cookies(spec, ".teambuildr.com", "accessToken"):
                if plain:
                    return plain
                if enc:
                    if enc[:3] not in (b"v10", b"v11"):
                        try:
                            return enc.decode("utf-8")
                        except UnicodeDecodeError:
                            continue
                    raw = _aes_decrypt(enc, key)
                    m = re.search(rb"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", raw)
                    if m:
                        return m.group().decode()

    for val in _read_browser_cookie3(browser, "teambuildr.com", "accessToken"):
        if val:
            return val
    return None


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
                    idx = raw.find(b"%7B")
                    if idx == -1:
                        idx = raw.find(b"{")
                    if idx != -1:
                        _parse_json_token(raw[idx:].decode("utf-8", "replace"))

    for val in _read_browser_cookie3(browser, "hevy.com", "auth2.0-token"):
        _parse_json_token(val)

    return found


def load_cached_hevy_tokens() -> dict | None:
    if not HEVY_TOKEN_FILE.is_file():
        return None
    try:
        tok = json.loads(HEVY_TOKEN_FILE.read_text())
        if isinstance(tok, dict) and tok.get("access_token"):
            return tok
    except json.JSONDecodeError:
        pass
    return None


def save_hevy_tokens(tokens: dict) -> None:
    HEVY_TOKEN_FILE.write_text(json.dumps(tokens, indent=2) + "\n")
    try:
        HEVY_TOKEN_FILE.chmod(0o600)
    except OSError:
        pass
