"""Start one Galf Desk island per interactive Windows session."""

import argparse
import asyncio
import sys

import win32api
import win32event
import winerror

_MUTEX_NAME = r"Local\GalfDesk.Desktop.Singleton"


def _model_options(argv):
    from galfdesk.island import PLANNER_PROFILES

    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--qwen", action="store_true")
    choice.add_argument(
        "--planner-profile",
        choices=("legacy", *PLANNER_PROFILES),
        help="realtime 使用豆包实时优先，复杂任务和键盘指令使用 DeepSeek。",
    )
    args, _ = parser.parse_known_args(argv)
    if args.qwen:
        return {"qwen": True}
    if args.planner_profile:
        return {"planner_profile": args.planner_profile}
    return {}


def _run():
    import qasync
    from PySide6.QtWidgets import QApplication

    from galfdesk import displays
    from galfdesk.island import Island, application_icon

    app = QApplication([sys.argv[0]])
    screens = displays.install(app)
    app.setApplicationName("Galf Desk")
    app.setApplicationDisplayName("Galf Desk")
    app.setWindowIcon(application_icon())
    app.setQuitOnLastWindowClosed(False)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    with loop:
        island = Island(**_model_options(sys.argv[1:]))
        if "--background-pointer" in sys.argv[1:]:
            island.system_pointer.setChecked(False)
        if "--show-controls" in sys.argv[1:]:
            # Leave room for the connection bar in a full-screen remote session.
            island.top_inset = 72
        island.enable_history()
        if screens:
            screens.changed.connect(island.align_display)
        island.present()
        if "--show-controls" in sys.argv[1:]:
            island.reveal()
        loop.run_forever()


def main():
    # Hold a handle, not ownership. Windows discards the name on the last close,
    # including after a crash. A second launch does not import Qt or take focus.
    instance = win32event.CreateMutex(None, False, _MUTEX_NAME)
    try:
        if win32api.GetLastError() != winerror.ERROR_ALREADY_EXISTS:
            _run()
    finally:
        instance.Close()


if __name__ == "__main__":
    main()
