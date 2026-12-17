"""Beijing workspace credentials. No API key or workspace is shipped with the project."""

import json
import os
import re
import tempfile
from urllib.parse import urlsplit

from .config import VAULT, _env, _read

MODEL = "qwen3.8-omni-flash-realtime"
STORE = VAULT.with_name("qwen-realtime.dpapi")
DOMAIN = ".cn-beijing.maas.aliyuncs.com"
PATH = "/api-ws/v1/realtime"


def workspace_id(value):
    value = (value or "").strip().lower()
    if value.startswith("wss://"):
        parsed = urlsplit(value)
        if (
            not parsed.netloc.endswith(DOMAIN)
            or parsed.path.rstrip("/") != PATH
            or parsed.fragment
            or parsed.query not in ("", "model=" + MODEL)
        ):
            raise ValueError("请使用百炼北京业务空间的实时 WebSocket 地址。")
        value = parsed.netloc[: -len(DOMAIN)]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,60}[a-z0-9]", value):
        raise ValueError("缺少有效的百炼业务空间标识。")
    return value


def _pair():
    try:
        data = json.loads(_read(STORE) or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def load_qwen():
    return (_env("DASHSCOPE_API_KEY") or _pair().get("key") or "").strip()


def load_workspace():
    return (_env("DASHSCOPE_WORKSPACE_ID") or _pair().get("workspace") or "").strip()


def endpoint(workspace=None):
    return "wss://" + workspace_id(workspace or load_workspace()) + DOMAIN + PATH + "?model=" + MODEL


def save_qwen(key, workspace):
    import win32crypt

    value = key.strip()
    if not re.fullmatch(r"sk-[a-zA-Z0-9_.-]{12,480}", value):
        raise ValueError("百炼密钥格式不正确。")
    raw = json.dumps({"key": value, "workspace": workspace_id(workspace)}).encode()
    sealed = win32crypt.CryptProtectData(raw, "Galf Desk Qwen", None, None, None, 1)
    STORE.parent.mkdir(parents=True, exist_ok=True)
    if STORE.parent.is_symlink() or STORE.is_symlink():
        raise ValueError("无法安全保存。")
    with tempfile.NamedTemporaryFile(dir=STORE.parent, delete=False) as f:
        f.write(sealed)
    os.replace(f.name, STORE)
