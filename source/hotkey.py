"""全局快捷键管理。

使用 Win32 RegisterHotKey 注册系统级热键，在独立线程的消息循环中分发，
因此游戏处于前台时同样生效。紧急停止拥有最高优先级。
"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from ctypes import wintypes
from typing import Callable

import win32gui

from input_controller import key_to_vk

user32 = ctypes.windll.user32
PM_REMOVE = 0x0001
WM_HOTKEY = 0x0312


class HotkeyManager:
    def __init__(
        self,
        bindings: dict[str, str],
        callbacks: dict[str, Callable[[], None]],
        logger: logging.Logger,
    ) -> None:
        self.bindings = dict(bindings)
        self.callbacks = callbacks
        self.logger = logger
        self._thread: threading.Thread | None = None
        self._running = threading.Event()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._running.set()
        self._thread = threading.Thread(target=self._loop, name="hotkeys", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running.clear()
        if self._thread and self._thread.is_alive():
            self._thread.join(1.0)
        self._thread = None

    def _loop(self) -> None:
        registered: dict[int, str] = {}
        used: set[int] = set()
        hotkey_id = 0x4000
        for action, key in self.bindings.items():
            if not key:
                continue
            try:
                vk = key_to_vk(key)
            except ValueError as exc:
                self.logger.warning("快捷键 %s 无效：%s", key, exc)
                continue
            if vk in used:
                self.logger.warning("快捷键 %s 重复，已跳过", key)
                continue
            hotkey_id += 1
            try:
                # pywin32 注册成功时返回 None，失败时抛出 1409 等异常
                win32gui.RegisterHotKey(None, hotkey_id, 0, vk)
            except Exception as exc:
                self.logger.warning("快捷键 %s 注册失败（可能被其他程序占用）：%s", key, exc)
                continue
            registered[hotkey_id] = action
            used.add(vk)

        if registered:
            self.logger.info(
                "全局快捷键已注册：%s",
                "，".join(f"{self.bindings[a]}={a}" for a in registered.values()),
            )
        else:
            self.logger.warning("没有可用的全局快捷键，请在「参数设置」中更换按键")

        message = wintypes.MSG()
        try:
            while self._running.is_set():
                while self._running.is_set() and user32.PeekMessageW(
                    ctypes.byref(message), 0, 0, 0, PM_REMOVE
                ):
                    if message.message != WM_HOTKEY:
                        continue
                    action = registered.get(int(message.wParam))
                    callback = self.callbacks.get(action or "")
                    if callback:
                        try:
                            callback()
                        except Exception as exc:  # 快捷键回调异常不应影响热键线程
                            self.logger.error("快捷键回调异常：%s", exc)
                time.sleep(0.02)
        finally:
            for hotkey_id in registered:
                try:
                    win32gui.UnregisterHotKey(None, hotkey_id)
                except Exception:
                    pass
