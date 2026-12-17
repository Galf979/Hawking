"""Import an authenticated Galf Desk transfer into fresh Windows user storage.

No changes to system environment variables, and no calls to model services.
"""

import argparse
import json
import re
import sys
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from galfdesk import config, qwen_config

SCHEMA = "galfdesk.services.v1"
VARIABLES = {
    "VOLC_SPEECH_APP_ID",
    "VOLC_SPEECH_TOKEN",
    "VOLCENGINE_SPEECH_API_KEY",
    "ARK_API_KEY",
    "DASHSCOPE_API_KEY",
    "DASHSCOPE_WORKSPACE_ID",
}


def unpack(bundle, keyfile):
    if not (0 < bundle.stat().st_size < 32768 and keyfile.stat().st_size < 256):
        raise ValueError
    raw = Fernet(keyfile.read_bytes().strip()).decrypt(bundle.read_bytes().strip())
    doc = json.loads(raw)
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise ValueError
    env = doc.get("services")
    if not isinstance(env, dict) or not env or set(env) - VARIABLES:
        raise ValueError
    if any(
        not isinstance(v, str) or not v.isprintable() or v != v.strip() or not v for v in env.values()
    ):
        raise ValueError
    app = env.get("VOLC_SPEECH_APP_ID")
    token = env.get("VOLC_SPEECH_TOKEN")
    voice = env.get("VOLCENGINE_SPEECH_API_KEY")
    if bool(app) != bool(token) or (app and voice) or (voice and ":" in voice):
        raise ValueError
    if app:
        voice = app + ":" + token
    ark = env.get("ARK_API_KEY")
    if voice and (config.problem(voice) or voice.startswith("ark-")):
        raise ValueError
    if ark and (config.problem(ark) or ":" in ark):
        raise ValueError
    qwen = env.get("DASHSCOPE_API_KEY")
    ws = env.get("DASHSCOPE_WORKSPACE_ID")
    if bool(qwen) != bool(ws):
        raise ValueError
    if qwen and (
        not re.fullmatch(r"sk-[a-zA-Z0-9_.-]{12,480}", qwen) or qwen_config.workspace_id(ws) != ws
    ):
        raise ValueError
    return env


def install(env):
    import win32crypt

    entries = {}
    if "VOLC_SPEECH_APP_ID" in env:
        entries["speech-pair.dpapi"] = env["VOLC_SPEECH_APP_ID"] + ":" + env["VOLC_SPEECH_TOKEN"]
    if "VOLCENGINE_SPEECH_API_KEY" in env:
        entries["speech.dpapi"] = env["VOLCENGINE_SPEECH_API_KEY"]
    if "ARK_API_KEY" in env:
        entries["vision.dpapi"] = env["ARK_API_KEY"]
    if "DASHSCOPE_API_KEY" in env:
        entries["qwen-realtime.dpapi"] = json.dumps(
            {"key": env["DASHSCOPE_API_KEY"], "workspace": env["DASHSCOPE_WORKSPACE_ID"]}
        )
    folder = config.VAULT.parent
    if (
        folder != config.BASE / ".local"
        or folder.is_symlink()
        or (folder.exists() and folder.resolve() != config.BASE.resolve() / ".local")
    ):
        raise FileExistsError
    if (config.BASE / ".env").exists() or any(config._env(k) for k in VARIABLES):
        raise FileExistsError
    folder.mkdir(exist_ok=True)
    if any(
        (folder / p).exists()
        for p in ("speech.dpapi", "speech-pair.dpapi", "vision.dpapi", "qwen-realtime.dpapi")
    ):
        raise FileExistsError
    sealed = {
        field: win32crypt.CryptProtectData(value.encode(), "Galf Desk", None, None, None, 1)
        for field, value in entries.items()
    }
    written = []
    try:
        for name, encrypted in sealed.items():
            path = folder / name
            with path.open("xb") as stream:
                written.append(path)
                stream.write(encrypted)
        if any(config._read(folder / name) != value for name, value in entries.items()):
            raise ValueError
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise


def choose_files():
    from PySide6.QtWidgets import QApplication, QFileDialog

    app = QApplication.instance() or QApplication([])
    data = QFileDialog.getOpenFileName(None, "选择加密配置包", "", "Galf Desk (*.gdesk)")[0]
    if not data:
        return None
    key = QFileDialog.getOpenFileName(None, "选择单独保管的解锁文件", "", "Galf Desk key (*.gdkey)")[0]
    return (Path(data), Path(key)) if key and app else None


def main():
    parser = argparse.ArgumentParser(description="Galf Desk 本机凭据导入")
    parser.add_argument("files", type=Path, nargs="*")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="仅检查配置包")
    mode.add_argument("--view", action="store_true", help="仅在本机交互终端显示明文")
    args = parser.parse_args()
    if args.files and len(args.files) != 2:
        parser.error("按顺序指定 .gdesk 和 .gdkey 文件，或不传文件参数。")
    try:
        files = args.files or choose_files()
        if not files:
            return 1
        env = unpack(*files)
        print("已验证的配置项", ", ".join(sorted(env)))
        if args.view:
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise ValueError
            if input("请先暂停录屏、共享屏幕和语音助手。输入 VIEW 仅在本机显示密钥 >> ") != "VIEW":
                return 1
            for name, value in sorted(env.items()):
                print(f"{name}={value}")
        elif not args.check:
            install(env)
            print("已导入并完成本机加密回读。可运行 start-realtime.cmd 或 start-qwen.cmd。")
        return 0
    except FileExistsError:
        print("检测到现有配置或非标准保存位置，未覆盖。请在干净副本中运行并核对环境变量。")
    except (InvalidToken, ValueError, OSError, RuntimeError, TypeError):
        print("导入未完成。请检查文件配对、完整性和当前 Windows 用户权限。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
