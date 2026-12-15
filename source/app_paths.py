"""运行目录管理。

统一解析程序根目录，保证源码运行与 EXE 打包后都能在程序所在目录
读写 images / config / logs / screenshots，且完全支持中文路径。
"""

from __future__ import annotations

import sys
from pathlib import Path


def app_root() -> Path:
    """返回程序根目录（EXE 所在目录或源码项目的上级目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


ROOT = app_root()
IMAGES_DIR = ROOT / "images"
CONFIG_DIR = ROOT / "config"
LOGS_DIR = ROOT / "logs"
SCREENSHOTS_DIR = ROOT / "screenshots"
CONFIG_FILE = CONFIG_DIR / "config.json"


def ensure_dirs() -> None:
    """确保运行所需目录存在。"""
    for directory in (IMAGES_DIR, CONFIG_DIR, LOGS_DIR, SCREENSHOTS_DIR):
        directory.mkdir(parents=True, exist_ok=True)
