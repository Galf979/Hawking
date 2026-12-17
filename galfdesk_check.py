"""Compatibility entry point, created for this build. The original ZIP was unavailable."""

from seed_check import main

if __name__ == "__main__":
    print("此版本主模型已切换至豆包 Seed Realtime。执行新版自检。")
    raise SystemExit(main())
