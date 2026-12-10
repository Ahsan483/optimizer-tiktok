from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtWidgets import QApplication, QMessageBox


def _configure_logging() -> None:
    log_dir = Path.home() / "AppData" / "Local" / "TikTokMP4Optimizer" / "logs"
    if sys.platform != "win32":
        log_dir = Path.home() / ".local" / "share" / "tiktok-mp4-optimizer" / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_dir / "optimizer.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            handlers=[handler],
        )
    except OSError as error:
        logging.basicConfig(level=logging.INFO)
        logging.getLogger(__name__).error("Could not configure file logging: %s", error)


def main() -> int:
    _configure_logging()
    app = QApplication(sys.argv)
    try:
        from .gui import MainWindow

        window = MainWindow()
    except ImportError as error:
        QMessageBox.critical(None, "Application startup failed", str(error))
        return 1
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
