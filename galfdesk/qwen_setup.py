"""Interactive, local-only credential replacement. Never accept keys in argv."""

import getpass
import sys

from .qwen_config import load_workspace, save_qwen


def main():
    if not sys.stdin.isatty():
        print("请双击 setup-qwen.cmd，在本机终端里配置。")
        return 1
    previous = load_workspace()
    try:
        workspace = (
            input(
                "输入百炼北京业务空间 ID 或 wss 地址"
                + ("（回车沿用已有空间）" if previous else "")
                + " > "
            ).strip()
            or previous
        )
        key = getpass.getpass("输入新的百炼 API Key（输入时隐藏） > ")
        save_qwen(key, workspace)
    except (EOFError, KeyboardInterrupt):
        return 1
    except ValueError as exc:
        print(str(exc))
        return 1
    print("已用 Windows 当前用户身份加密保存。请重新启动千问会话。系统环境变量优先于本机加密设置。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
