#!/usr/bin/env python3
"""
MELODI Launcher Desktop: Application native PySide6 + qasync pour l'orchestration de MELODI ERP.
"""

import sys
import asyncio
from PySide6.QtWidgets import QApplication, QDialog
from qasync import QEventLoop
from app.ui.app_context import AppContext
from app.ui.dialogs.login_dialog import LoginDialog
from app.ui.main_window import MainWindow
from app.ui.theme import build_stylesheet


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("MELODI Control Center")

    ctx = AppContext()
    app.setStyleSheet(build_stylesheet(ctx.theme_name))

    login_dlg = LoginDialog(ctx)
    if login_dlg.exec() != QDialog.DialogCode.Accepted:
        sys.exit(0)

    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    window = MainWindow(ctx=ctx)
    window.show()

    with loop:
        loop.run_forever()


if __name__ == "__main__":
    main()
