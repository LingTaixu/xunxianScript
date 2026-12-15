"""日志系统。

- 同时输出到控制台、logs/ 下的滚动日志文件，以及 GUI 日志面板。
- 战斗按键属于高频日志，走独立通道（autobot.combat），默认不进入
  GUI 面板，可通过界面开关控制，避免刷屏。
"""

from __future__ import annotations

import logging
from datetime import datetime
from logging.handlers import RotatingFileHandler
from typing import Callable

from app_paths import LOGS_DIR, ensure_dirs

FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
DATEFMT = "%H:%M:%S"

_gui_sinks: list[Callable[[str, int], None]] = []
_show_combat = False
_initialized = False


class _GuiHandler(logging.Handler):
    """把日志转发到 GUI 面板的回调，供 Qt 信号使用。"""

    def __init__(self, channel: str) -> None:
        super().__init__()
        self.channel = channel

    def emit(self, record: logging.LogRecord) -> None:
        if self.channel == "combat" and not _show_combat:
            return
        try:
            text = self.format(record)
        except Exception:  # pragma: no cover - 格式化失败不影响主流程
            return
        for sink in list(_gui_sinks):
            try:
                sink(text, record.levelno)
            except Exception:
                continue


def add_gui_sink(sink: Callable[[str, int], None]) -> None:
    _gui_sinks.append(sink)


def remove_gui_sink(sink: Callable[[str, int], None]) -> None:
    if sink in _gui_sinks:
        _gui_sinks.remove(sink)


def set_show_combat(value: bool) -> None:
    global _show_combat
    _show_combat = value


def setup_logging() -> logging.Logger:
    """初始化日志，返回主 logger。重复调用不会重复添加 handler。"""
    global _initialized
    ensure_dirs()
    logger = logging.getLogger("autobot")
    logger.setLevel(logging.DEBUG)
    if _initialized:
        return logger

    log_file = LOGS_DIR / f"run_{datetime.now():%Y%m%d_%H%M%S}.log"
    file_handler = RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(FORMAT, DATEFMT))

    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(logging.Formatter(FORMAT, DATEFMT))

    gui = _GuiHandler("main")
    gui.setLevel(logging.INFO)
    gui.setFormatter(logging.Formatter(FORMAT, DATEFMT))

    logger.addHandler(file_handler)
    logger.addHandler(console)
    logger.addHandler(gui)

    combat = logging.getLogger("autobot.combat")
    combat.setLevel(logging.DEBUG)
    combat_file = _GuiHandler("combat")
    combat_file.setLevel(logging.DEBUG)
    combat_file.setFormatter(logging.Formatter(FORMAT, DATEFMT))
    combat.propagate = False
    combat.addHandler(file_handler)
    combat.addHandler(combat_file)

    _initialized = True
    logger.info("日志文件：%s", log_file)
    return logger


def get_logger() -> logging.Logger:
    return logging.getLogger("autobot")


def get_combat_logger() -> logging.Logger:
    return logging.getLogger("autobot.combat")
