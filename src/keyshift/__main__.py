"""Launch with python -m keyshift from the src directory."""

import atexit
import ctypes
from ctypes import wintypes
import os
import signal
import sys
import threading
from PySide6.QtWidgets import QApplication

from .engine.routing import AutoRouter
from .ui.window import Window

_CTRL_HANDLER_REF = None


def install_exit_hooks(router: AutoRouter, app: QApplication | None = None) -> None:
    """Ensure router.restore() runs on signals, exceptions, console events, and shutdown."""
    atexit.register(router.restore)

    prev_sys_hook = sys.excepthook

    def handle_exception(exc_type, exc_value, exc_tb) -> None:
        try:
            router.restore()
        finally:
            prev_sys_hook(exc_type, exc_value, exc_tb)

    sys.excepthook = handle_exception

    prev_thread_hook = threading.excepthook

    def handle_thread_exception(args) -> None:
        try:
            router.restore()
        finally:
            prev_thread_hook(args)

    threading.excepthook = handle_thread_exception

    def handle_signal(_signum, _frame) -> None:
        router.restore()
        if app is not None:
            app.quit()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, handle_signal)
            except (OSError, ValueError):
                pass

    if os.name == "nt":
        global _CTRL_HANDLER_REF
        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def on_ctrl(ctrl_type: int) -> bool:
            # CTRL_C(0), CTRL_BREAK(1), CTRL_CLOSE(2), CTRL_LOGOFF(5), CTRL_SHUTDOWN(6)
            if ctrl_type in (0, 1, 2, 5, 6):
                router.restore()
                if app is not None:
                    app.quit()
            return False

        _CTRL_HANDLER_REF = handler_type(on_ctrl)
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_CTRL_HANDLER_REF, True)

    if app is not None:
        app.aboutToQuit.connect(router.restore)
        app.commitDataRequest.connect(lambda _session: router.restore())


def main() -> int:
    router = AutoRouter()
    app = QApplication(sys.argv)
    app.setApplicationName("KEYSHIFT")
    install_exit_hooks(router, app)
    window = Window(router=router)
    window.show()
    try:
        return app.exec()
    finally:
        router.restore()


if __name__ == "__main__":
    sys.exit(main())
