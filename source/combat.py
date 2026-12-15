"""自动战斗按键调度。

Tab、技能 1234、Z 三组按键使用互相独立的时间片，在独立线程中运行，
不会阻塞主流程的图像识别；任意时刻只有一个按键在执行，避免键位冲突。
"""

from __future__ import annotations

import threading
import time
from typing import Callable

from logger import get_combat_logger
from input_controller import InputController


class CombatScheduler:
    def __init__(
        self,
        input_ctrl: InputController,
        tab_interval_ms: int,
        skill_interval_ms: int,
        skill_keys: list[str],
        z_key: str,
        z_interval_ms: int,
        key_hold_ms: int,
        on_event: Callable[[str], None] | None = None,
        can_press: Callable[[], bool] | None = None,
    ) -> None:
        self.input = input_ctrl
        self.tab_interval = max(50, tab_interval_ms) / 1000.0
        self.skill_interval = max(20, skill_interval_ms) / 1000.0
        self.skill_keys = [key for key in skill_keys if key] or ["1"]
        self.z_key = z_key
        self.z_interval = max(20, z_interval_ms) / 1000.0
        self.key_hold_ms = max(0, key_hold_ms)
        self.on_event = on_event
        self.can_press = can_press
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._counts = {"tab": 0, "skill": 0, "z": 0}
        self._log = get_combat_logger()

    # ---------- 生命周期 ----------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="combat", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout)
        self._thread = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def counts(self) -> dict[str, int]:
        return dict(self._counts)

    # ---------- 内部 ----------
    def _loop(self) -> None:
        now = time.monotonic()
        next_tab = now
        next_skill = now
        next_z = now
        skill_index = 0

        while not self._stop.is_set():
            now = time.monotonic()

            if now >= next_tab:
                self._press("tab", "Tab 切换目标")
                next_tab = now + self.tab_interval

            if now >= next_skill:
                key = self.skill_keys[skill_index % len(self.skill_keys)]
                skill_index += 1
                self._press(key, f"技能 {key}")
                next_skill = now + self.skill_interval

            if now >= next_z:
                self._press(self.z_key, f"连按 {self.z_key}")
                next_z = now + self.z_interval

            self._stop.wait(0.005)

    def _press(self, key: str, label: str) -> None:
        if self._stop.is_set() or (self.can_press is not None and not self.can_press()):
            return
        try:
            self.input.press(key, self.key_hold_ms)
        except Exception as exc:  # 单个按键失败不应中断战斗
            self._log.warning("按键 %s 失败：%s", key, exc)
            return
        if key == "tab":
            self._counts["tab"] += 1
        elif key == self.z_key:
            self._counts["z"] += 1
        else:
            self._counts["skill"] += 1
        self._log.debug("%s", label)
        if self.on_event:
            self.on_event(label)
