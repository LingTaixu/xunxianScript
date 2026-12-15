"""鼠标与键盘模拟。

全部通过 Windows 消息层面的正常输入事件完成，不读写游戏内存、不注入 DLL。
所有按下过的按键都会被记录，停止/暂停时统一释放，避免按键卡住。
"""

from __future__ import annotations

import ctypes
import threading
import time

import win32api
import win32con

VK_MAP: dict[str, int] = {
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "shift": 0x10,
    "ctrl": 0x11,
    "alt": 0x12,
}
for _i in range(1, 13):
    VK_MAP[f"f{_i}"] = 0x6F + _i
for _ch in "0123456789":
    VK_MAP[_ch] = 0x30 + int(_ch)
for _ch in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_ch] = ord(_ch.upper())


def key_to_vk(key: str) -> int:
    name = (key or "").strip().lower()
    if name in VK_MAP:
        return VK_MAP[name]
    if len(name) == 1 and name.isprintable():
        vk = win32api.VkKeyScan(name)
        if vk != -1:
            return vk & 0xFF
    raise ValueError(f"不支持的按键：{key}")


class InputController:
    """线程安全的键鼠操作封装。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pressed: set[int] = set()
        self.last_input_at = 0.0
        self.enabled = True

    # ---------- 鼠标 ----------
    def click(
        self,
        screen_x: int,
        screen_y: int,
        click_type: str = "left",
        hold_ms: int = 20,
    ) -> None:
        with self._lock:
            if not self.enabled:
                return
            win32api.SetCursorPos((int(screen_x), int(screen_y)))
            time.sleep(0.02)
            if click_type == "right":
                self._mouse(win32con.MOUSEEVENTF_RIGHTDOWN, win32con.MOUSEEVENTF_RIGHTUP, hold_ms)
            elif click_type == "double":
                for _ in range(2):
                    self._mouse(
                        win32con.MOUSEEVENTF_LEFTDOWN, win32con.MOUSEEVENTF_LEFTUP, hold_ms
                    )
                    time.sleep(0.05)
            else:
                self._mouse(win32con.MOUSEEVENTF_LEFTDOWN, win32con.MOUSEEVENTF_LEFTUP, hold_ms)
            self.last_input_at = time.perf_counter()

    @staticmethod
    def _mouse(down_flag: int, up_flag: int, hold_ms: int) -> None:
        win32api.mouse_event(down_flag, 0, 0, 0, 0)
        if hold_ms > 0:
            time.sleep(hold_ms / 1000.0)
        win32api.mouse_event(up_flag, 0, 0, 0, 0)

    # ---------- 键盘 ----------
    def press(self, key: str, hold_ms: int = 30) -> None:
        vk = key_to_vk(key)
        with self._lock:
            if not self.enabled:
                return
            self._key_down(vk)
            if hold_ms > 0:
                time.sleep(hold_ms / 1000.0)
            self._key_up(vk)

    def key_down(self, key: str) -> None:
        vk = key_to_vk(key)
        with self._lock:
            if self.enabled:
                self._key_down(vk)

    def key_up(self, key: str) -> None:
        vk = key_to_vk(key)
        with self._lock:
            self._key_up(vk)

    def _key_down(self, vk: int) -> None:
        win32api.keybd_event(vk, 0, 0, 0)
        self._pressed.add(vk)

    def _key_up(self, vk: int) -> None:
        win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
        self.last_input_at = time.perf_counter()
        self._pressed.discard(vk)

    def release_all(self) -> None:
        """释放所有由本程序按下的按键（暂停/停止/异常时调用）。"""
        with self._lock:
            for vk in list(self._pressed):
                try:
                    win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
                except Exception:
                    continue
            self._pressed.clear()

    # ---------- 工具 ----------
    @staticmethod
    def move_cursor(screen_x: int, screen_y: int) -> None:
        win32api.SetCursorPos((int(screen_x), int(screen_y)))


def enable_dpi_awareness() -> None:
    """在创建窗口前调用，保证截图与点击使用物理像素坐标。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
