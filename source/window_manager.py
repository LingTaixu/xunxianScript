"""游戏窗口管理。

负责枚举窗口、获取客户区尺寸与屏幕位置、判断窗口是否存活/是否前台。
所有识图与点击坐标都以游戏窗口客户区左上角为原点。
"""

from __future__ import annotations

from dataclasses import dataclass

import win32api
import win32con
import win32gui
import win32process


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    class_name: str
    pid: int
    origin_x: int = 0  # 客户区左上角屏幕坐标
    origin_y: int = 0
    width: int = 0
    height: int = 0

    @property
    def is_valid(self) -> bool:
        return bool(self.hwnd) and self.width > 0 and self.height > 0

    def label(self) -> str:
        title = self.title or "（未命名窗口）"
        return f"{title}  [{self.width}x{self.height}]  hwnd={self.hwnd}"

    def to_screen(self, client_x: int, client_y: int) -> tuple[int, int]:
        return self.origin_x + client_x, self.origin_y + client_y


def _client_rect(hwnd: int) -> tuple[int, int, int, int]:
    """返回客户区在屏幕上的 (x, y, w, h)，已考虑窗口边框与 DPI 缩放。"""
    left, top, right, bottom = win32gui.GetClientRect(hwnd)
    origin_x, origin_y = win32gui.ClientToScreen(hwnd, (left, top))
    return origin_x, origin_y, right - left, bottom - top


def get_window_info(hwnd: int) -> WindowInfo:
    title = win32gui.GetWindowText(hwnd)
    class_name = win32gui.GetClassName(hwnd)
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
    except Exception:
        pid = 0
    origin_x, origin_y, width, height = _client_rect(hwnd)
    return WindowInfo(hwnd, title, class_name, pid, origin_x, origin_y, width, height)


EXCLUDED_CLASSES = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow",
    "IME",
    "Default IME",
    "MSCTFIME UI",
}
EXCLUDED_TITLES = {"Program Manager", "Microsoft Text Input Application", "Default IME", "NVIDIA GeForce Overlay"}


def list_windows(min_width: int = 640, min_height: int = 480) -> list[WindowInfo]:
    """枚举可作为目标的顶层窗口（有足够大的客户区，排除桌面/输入法等系统窗口）。"""
    result: list[WindowInfo] = []

    def _callback(hwnd: int, _extra) -> bool:  # noqa: ANN001
        if not win32gui.IsWindowVisible(hwnd):
            return True
        if win32gui.IsIconic(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd).strip()
        if title in EXCLUDED_TITLES:
            return True
        try:
            if win32gui.GetClassName(hwnd) in EXCLUDED_CLASSES:
                return True
        except Exception:
            return True
        try:
            info = get_window_info(hwnd)
        except Exception:
            return True
        if info.width < min_width or info.height < min_height:
            return True
        result.append(info)
        return True

    win32gui.EnumWindows(_callback, None)
    result.sort(key=lambda item: (item.title == "", item.title))
    return result


def guess_game_window(min_width: int = 800, min_height: int = 600) -> WindowInfo | None:
    """在未手动选择窗口时自动猜一个最可能的游戏窗口。"""
    candidates = list_windows(min_width, min_height)
    if not candidates:
        candidates = list_windows(640, 480)
    if not candidates:
        return None

    own_pid = win32api.GetCurrentProcessId()

    def score(info: WindowInfo) -> float:
        value = float(info.width * info.height)
        if (info.width, info.height) == (1920, 1080):
            value += 5e7  # 与你设置的窗口化分辨率一致，优先
        if "寻仙" in info.title and "自动副本" not in info.title:
            value += 1e7
        if info.pid == own_pid:
            value -= 1e9  # 排除本软件自己的窗口
        return value

    return max(candidates, key=score)


def is_alive(hwnd: int) -> bool:
    return bool(hwnd) and win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd)


def is_foreground(hwnd: int) -> bool:
    if not hwnd:
        return False
    return win32gui.GetForegroundWindow() == hwnd


def focus_window(hwnd: int) -> bool:
    """把目标窗口切到前台，用于截图/点击前避免被本软件遮挡。"""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return False
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
        return True
    except Exception:
        # 前台锁定时 SetForegroundWindow 可能抛异常，尝试 Alt 键绕过
        try:
            win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
            win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
            win32gui.SetForegroundWindow(hwnd)
            return True
        except Exception:
            return False


def process_path(hwnd: int) -> str:
    """返回窗口所属进程的可执行文件路径，用于辅助确认目标窗口。"""
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        handle = win32api.OpenProcess(
            win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ, False, pid
        )
        try:
            return win32process.GetModuleFileNameEx(handle, 0)
        finally:
            win32api.CloseHandle(handle)
    except Exception:
        return ""
