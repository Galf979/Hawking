"""Credentials are read only by the real Doubao transport. Never place them in a URL."""

import os
import sys
import uuid
from pathlib import Path

from dotenv import dotenv_values

MODEL = "1.3.0.0"
ENDPOINT = "wss://openspeech.bytedance.com/api/v3/realtime"
CONSOLE = "https://console.volcengine.com/speech/new/setting/apikeys?projectName=default."
BASE = Path(__file__).resolve().parents[1]
_work = BASE.parent.parent / "work"
_PRIVATE = (
    _work / "credentials"
    if Path(sys.prefix).resolve() == (_work / ".venv").resolve()
    else BASE / ".local"
)
VAULT = _PRIVATE / "speech.dpapi"


def _env(name):
    if value := os.environ.get(name):
        return value
    if os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as h:
                return winreg.QueryValueEx(h, name)[0]
        except OSError:
            pass
    return ""


PAIR_VAULT = VAULT.with_name("speech-pair.dpapi")
ARK_VAULT = VAULT.with_name("vision.dpapi")


def _read(path):
    if os.name != "nt" or not path.is_file():
        return ""
    import win32crypt

    try:
        return win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 1)[1].decode().strip()
    except Exception:
        return ""


def load_ark():
    """Migrate the former Ark-only slot logically, without copying credentials."""
    env = dotenv_values(BASE / ".env", interpolate=False, encoding="utf-8-sig")
    value = (_env("ARK_API_KEY") or env.get("ARK_API_KEY") or _read(ARK_VAULT) or "").strip()
    if value and not problem(value) and ":" not in value:
        return value
    old = _read(VAULT)
    return old if old.startswith("ark-") else ""


def load_key():
    saved = [p for p in (VAULT, PAIR_VAULT) if p.is_file()]
    for source in sorted(saved, key=lambda path: path.stat().st_mtime_ns, reverse=True):
        value = _read(source)
        if value and not value.startswith("ark-"):
            return value
    env = dotenv_values(BASE / ".env", interpolate=False, encoding="utf-8-sig")
    name = "VOLCENGINE_SPEECH_API_KEY"
    app = (_env("VOLC_SPEECH_APP_ID") or env.get("VOLC_SPEECH_APP_ID") or "").strip()
    token = (_env("VOLC_SPEECH_TOKEN") or env.get("VOLC_SPEECH_TOKEN") or "").strip()
    if app and token:
        return app + ":" + token
    return (_env(name) or env.get(name) or "").strip()


def problem(key):
    if not key:
        return "请配置火山引擎豆包语音 API Key"
    if ":" in key and not key.startswith("http"):
        app, token = key.split(":", 1)
        if not app.isdigit() or not 12 <= len(token) <= 256 or ":" in token:
            return "请检查旧版语音 APP ID 和 Access Token。"
    if key.startswith("sk-sp-") or key.startswith("http"):
        return "需要豆包语音专用 API Key，不能使用 Token Plan 或接口网址。"
    if (
        len(key) < 12
        or len(key) > 512
        or not key.isascii()
        or any(ord(c) < 33 or ord(c) > 126 for c in key)
    ):
        return "密钥格式有误，请检查空格或换行。"
    return ""


def save_key(key, *, ark=False):
    import win32crypt

    if message := problem(key):
        raise ValueError(message)
    protected = win32crypt.CryptProtectData(
        key.encode(), "Galf Desk - " + ("Ark" if ark else "Speech"), None, None, None, 1
    )
    VAULT.parent.mkdir(exist_ok=True)
    target = ARK_VAULT if ark else PAIR_VAULT if ":" in key else VAULT
    if target == VAULT and not ARK_VAULT.exists():
        legacy = _read(VAULT)
        if legacy.startswith("ark-"):
            save_key(legacy, ark=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_bytes(protected)
    tmp.replace(target)


def auth_headers(key):
    if message := problem(key):
        raise ValueError(message)
    if ":" not in key:
        return {"X-Api-Key": key}
    app, token = key.split(":", 1)
    # Documented fixed app-key for all legacy speech dialogue clients, not a user secret.
    return {
        "X-Api-App-Id": app,
        "X-Api-Access-Key": token,
        "X-Api-Resource-Id": "volc.speech.dialog",
        "X-Api-App-Key": "PlgvMymc7f3tQnJ6",
        "X-Api-Request-Id": str(uuid.uuid4()),
    }
