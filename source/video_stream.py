"""按窗口句柄接收 Windows Graphics Capture 的本地视频帧。"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes

import cv2
import numpy as np
import win32gui

from window_manager import WindowInfo


DWMWA_EXTENDED_FRAME_BOUNDS = 9
MAX_FRAME_AGE = 0.5


def client_image(frame: np.ndarray, info: WindowInfo) -> np.ndarray | None:
    """仅在帧尺寸与实际窗口边界一致时裁出客户区，避免把标题栏算入坐标。"""
    height, width = frame.shape[:2]
    if (width, height) == (info.width, info.height):
        return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)

    bounds = wintypes.RECT()
    result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
        wintypes.HWND(info.hwnd), DWMWA_EXTENDED_FRAME_BOUNDS,
        ctypes.byref(bounds), ctypes.sizeof(bounds),
    )
    if result == 0 and (bounds.right - bounds.left, bounds.bottom - bounds.top) == (width, height):
        left, top = bounds.left, bounds.top
    else:
        left, top, right, bottom = win32gui.GetWindowRect(info.hwnd)
        if (right - left, bottom - top) != (width, height):
            return None

    offset_x = info.origin_x - left
    offset_y = info.origin_y - top
    if not (0 <= offset_x <= width - info.width and 0 <= offset_y <= height - info.height):
        return None
    region = frame[offset_y : offset_y + info.height, offset_x : offset_x + info.width]
    return cv2.cvtColor(region, cv2.COLOR_BGRA2BGR)


class VideoStream:
    """回调只保留最新一帧，识别线程按需读取，不排队。"""

    def __init__(self, hwnd: int) -> None:
        from windows_capture import WindowsCapture

        self.hwnd = hwnd
        self._condition = threading.Condition()
        self._frame: np.ndarray | None = None
        self._timestamp = 0.0
        self._closed = False
        build = sys.getwindowsversion().build
        capture = WindowsCapture(
            window_hwnd=hwnd,
            cursor_capture=False if build >= 19041 else None,
            minimum_update_interval=50 if build >= 26100 else None,
        )
        capture.event(self.on_frame_arrived)
        capture.event(self.on_closed)
        try:
            self._control = capture.start_free_threaded()
        except Exception:
            capture.frame_handler = None
            capture.closed_handler = None
            raise
        self._capture = capture
        self._startup_deadline = time.perf_counter() + 0.3

    def on_frame_arrived(self, frame, _control) -> None:
        """WGC 的系统时间戳以 100 纳秒为单位，与 Windows 性能计数器同源。"""
        timestamp = frame.timespan / 10_000_000
        image = frame.frame_buffer.copy()
        with self._condition:
            if not self._closed and timestamp > self._timestamp:
                self._frame = image
                self._timestamp = timestamp
                self._condition.notify_all()

    def on_closed(self) -> None:
        with self._condition:
            self._closed = True
            self._frame = None
            self._condition.notify_all()

    def latest(self, after: float = 0.0) -> np.ndarray | None:
        if self._control.is_finished():
            return None
        with self._condition:
            deadline = self._startup_deadline if self._frame is None else time.perf_counter() + 0.08
            while not self._closed:
                now = time.perf_counter()
                if self._timestamp > after and 0 <= now - self._timestamp <= MAX_FRAME_AGE:
                    return self._frame
                if now >= deadline:
                    break
                self._condition.wait(deadline - now)
            return None

    def close(self) -> None:
        self.on_closed()
        try:
            self._control.stop()
        finally:
            self._capture.frame_handler = None
            self._capture.closed_handler = None
