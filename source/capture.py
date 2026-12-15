"""游戏窗口截图。

使用 MSS 截取指定窗口客户区，返回 BGR 格式的 NumPy 数组。
每次截图都会重新读取窗口客户区位置，因此窗口移动后坐标自动生效。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

import mss
import numpy as np

import window_manager
from window_manager import WindowInfo


class CaptureError(RuntimeError):
    """截图失败（窗口不存在、被遮挡且无法抓取等）。"""


@dataclass
class CaptureResult:
    image: np.ndarray  # BGR
    origin_x: int
    origin_y: int
    width: int
    height: int
    window: WindowInfo

    def to_screen(self, client_x: int, client_y: int) -> tuple[int, int]:
        return self.origin_x + client_x, self.origin_y + client_y


class ScreenCapturer:
    """线程安全的窗口截图器（每个线程持有独立的 MSS 实例）。"""

    def __init__(self) -> None:
        self._local = threading.local()

    def _sct(self) -> mss.mss:
        sct = getattr(self._local, "sct", None)
        if sct is None:
            sct = mss.mss()
            self._local.sct = sct
        return sct

    def capture(self, hwnd: int) -> CaptureResult:
        if not window_manager.is_alive(hwnd):
            raise CaptureError("游戏窗口不存在或已关闭")
        info = window_manager.get_window_info(hwnd)
        if not info.is_valid:
            raise CaptureError("无法获取游戏窗口客户区尺寸")
        region = {
            "left": info.origin_x,
            "top": info.origin_y,
            "width": info.width,
            "height": info.height,
        }
        try:
            raw = self._sct().grab(region)
        except Exception as exc:  # pragma: no cover - 依赖系统环境
            raise CaptureError(f"截图失败：{exc}") from exc
        frame = np.asarray(raw, dtype=np.uint8)
        image = frame[:, :, :3].copy()  # BGRA -> BGR
        return CaptureResult(image, info.origin_x, info.origin_y, info.width, info.height, info)


def save_image(image: np.ndarray, path: Path) -> Path:
    """保存截图（支持中文路径）。"""
    import cv2

    path.parent.mkdir(parents=True, exist_ok=True)
    ok, buffer = cv2.imencode(".png", image)
    if not ok:
        raise CaptureError(f"截图编码失败：{path}")
    buffer.tofile(str(path))
    return path


def prune_screenshots(keep: int = 20) -> int:
    """只保留 screenshots 目录里最新的 keep 张 PNG，返回删除数量。"""
    from app_paths import SCREENSHOTS_DIR

    if keep < 0 or not SCREENSHOTS_DIR.is_dir():
        return 0
    files = sorted(
        SCREENSHOTS_DIR.glob("*.png"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    removed = 0
    for path in files[keep:]:
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed
