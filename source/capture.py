"""从本地窗口视频流读取客户区画面，流不可用时用 MSS 采集。"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import mss
import numpy as np

import window_manager
from video_stream import VideoStream, client_image
from window_manager import WindowInfo

_log = logging.getLogger("autobot")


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
    source: str = "MSS"

    def to_screen(self, client_x: int, client_y: int) -> tuple[int, int]:
        return self.origin_x + client_x, self.origin_y + client_y


class ScreenCapturer:
    """任务和界面各自管理采集会话，单次调用仍可直接用 MSS。"""

    def __init__(self) -> None:
        self._local = threading.local()

    @contextmanager
    def session(self, hwnd: int, video_stream: bool = True) -> Iterator[None]:
        stream = None
        if video_stream:
            try:
                stream = VideoStream(hwnd)
            except Exception as exc:
                _log.warning("无法启动窗口视频流，改用本机 MSS 截图：%s", exc)
        self._local.stream = stream
        self._local.source = ""
        try:
            yield
        finally:
            self._local.stream = None
            if stream is not None:
                try:
                    stream.close()
                except Exception as exc:
                    _log.warning("关闭窗口视频流失败：%s", exc)
            sct = getattr(self._local, "sct", None)
            if sct is not None:
                self._local.sct = None
                sct.close()

    def capture(self, hwnd: int, *, after: float = 0.0) -> CaptureResult:
        if not window_manager.is_alive(hwnd):
            raise CaptureError("游戏窗口不存在或已关闭")
        stream = getattr(self._local, "stream", None)
        frame = None
        if stream is not None and stream.hwnd == hwnd:
            try:
                frame = stream.latest(after)
            except Exception as exc:
                _log.warning("读取视频流失败，本次会话改用 MSS：%s", exc)
                self._local.stream = None
        info = window_manager.get_window_info(hwnd)
        if not info.is_valid:
            raise CaptureError("无法获取游戏窗口客户区尺寸")
        image = client_image(frame, info) if frame is not None else None
        if image is not None:
            source = "本地视频流"
        else:
            source = "MSS"
            image = self._screenshot(info)
        if source != getattr(self._local, "source", ""):
            self._local.source = source
            if source == "MSS" and stream is not None:
                # 视频流会间歇性断帧，这里只在每分钟提示一次，避免刷满日志
                warned = getattr(self._local, "warn_at", 0.0)
                if time.monotonic() - warned >= 60.0:
                    self._local.warn_at = time.monotonic()
                    _log.warning("视频帧过期、缺失或窗口尺寸变化，暂用本机 MSS 截图")
            else:
                _log.info("画面来源：%s，客户区 %dx%d", source, info.width, info.height)
        return CaptureResult(image, info.origin_x, info.origin_y, info.width, info.height, info, source)

    def _screenshot(self, info: WindowInfo) -> np.ndarray:
        region = {
            "left": info.origin_x,
            "top": info.origin_y,
            "width": info.width,
            "height": info.height,
        }
        try:
            sct = getattr(self._local, "sct", None)
            if sct is None:
                sct = self._local.sct = mss.mss()
            raw = sct.grab(region)
        except Exception as exc:  # pragma: no cover - 依赖系统环境
            raise CaptureError(f"截图失败：{exc}") from exc
        frame = np.asarray(raw, dtype=np.uint8)
        return frame[:, :, :3].copy()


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
