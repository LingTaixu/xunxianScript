"""任务循环管理。

负责启动/暂停/继续/停止、轮次统计（成功、失败、平均耗时），以及
单次 / 指定次数 / 无限循环三种运行模式。异常重试统一从这里调度。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from capture import ScreenCapturer
from config_manager import AppConfig
from exception_handler import AbortRequested, ErrorAction, ExceptionHandler, RoundAbandoned
from image_matcher import ImageMatcher
from input_controller import InputController
from navigation import Navigation
from ocr_engine import AssetRecognizer, WeChatOcrEngine
from state_machine import BotContext, DungeonStateMachine, Stage


@dataclass
class Stats:
    success: int = 0
    fail: int = 0
    durations: list[float] = field(default_factory=list)
    started_at: float | None = None
    finished_at: float | None = None

    @property
    def avg_duration(self) -> float:
        return sum(self.durations) / len(self.durations) if self.durations else 0.0

    @property
    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.finished_at or time.monotonic()
        return end - self.started_at


class TaskRunner:
    def __init__(
        self,
        config: AppConfig,
        logger: logging.Logger,
        on_stage: Callable[[Stage], None] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.logger = logger
        self.on_stage = on_stage
        self.on_status = on_status

        self.capturer = ScreenCapturer()
        self.matcher = ImageMatcher()
        self.ocr_engine = WeChatOcrEngine(
            runtime_dir=config.settings.ocr_runtime_dir,
            min_interval_ms=config.settings.ocr_interval_ms,
            logger=logger,
        )
        self.input_ctrl = InputController()
        self.handler = ExceptionHandler(
            self.capturer,
            self.input_ctrl,
            logger,
            save_screenshot=config.settings.save_error_screenshot,
            max_retry=config.settings.max_retry,
        )
        self.stats = Stats()
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.hwnd = 0
        self._thread: threading.Thread | None = None
        self._fsm: DungeonStateMachine | None = None

    # ---------- 状态 ----------
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def paused(self) -> bool:
        return self.pause_event.is_set()

    # ---------- 控制 ----------
    def start(self, hwnd: int) -> bool:
        if self.running:
            self.logger.warning("任务已在运行中")
            return False
        if not hwnd:
            self.logger.error("未选择游戏窗口，无法开始")
            return False

        missing = self._missing_assets()
        if missing:
            self.logger.error("缺少关键识图素材：%s，请先补充 images 目录", "、".join(missing))
            return False

        self.hwnd = hwnd
        self.stats = Stats(started_at=time.monotonic())
        self.stop_event.clear()
        self.pause_event.clear()
        self.input_ctrl.enabled = True
        self.input_ctrl.release_all()
        self._thread = threading.Thread(target=self._run, name="task-runner", daemon=True)
        self._thread.start()
        return True

    def pause(self) -> None:
        if self.running and not self.paused:
            self.pause_event.set()
            self.input_ctrl.release_all()
            self.logger.info("已暂停，按键已全部释放")
            self._status("已暂停")

    def resume(self) -> None:
        if self.running and self.paused:
            self.pause_event.clear()
            self.logger.info("已继续运行")
            self._status("运行中")

    def stop(self) -> None:
        if self.running:
            self.stop_event.set()
            self.pause_event.clear()
            self.input_ctrl.release_all()
            self.logger.info("正在停止任务…")

    def emergency_stop(self) -> None:
        """紧急停止：最高优先级，立即关闭输入并终止流程。"""
        self.input_ctrl.enabled = False
        self.input_ctrl.release_all()
        self.stop_event.set()
        self.pause_event.clear()
        self.logger.warning("紧急停止已触发")
        self._status("已紧急停止")

    def shutdown(self) -> None:
        self.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(3.0)
        self.input_ctrl.release_all()
        self.ocr_engine.stop()

    def apply_settings(self) -> None:
        """参数保存后同步 OCR 配置（运行时目录、缓存间隔）。"""
        settings = self.config.settings
        runtime = settings.ocr_runtime_dir.strip()
        if runtime != self.ocr_engine.runtime_dir:
            self.ocr_engine.stop()
            self.ocr_engine.runtime_dir = runtime
        self.ocr_engine.min_interval = max(0, settings.ocr_interval_ms) / 1000.0

    # ---------- 内部 ----------
    def _run(self) -> None:
        with self.capturer.session(self.hwnd, self.config.settings.video_stream):
            self._run_task()

    def _run_task(self) -> None:
        settings = self.config.settings
        mode = settings.run_mode
        target = 0
        if mode == "single":
            target = 1
        elif mode == "count":
            target = max(1, int(settings.run_count))

        self._status("运行中")
        self.logger.info(
            "任务开始：模式=%s，目标次数=%s",
            {"single": "单次", "count": "指定次数", "infinite": "无限循环"}.get(mode, mode),
            target or "无限",
        )

        recognizer = AssetRecognizer(self.matcher, self.ocr_engine, settings.ocr_enabled)
        navigator = Navigation(
            self.capturer,
            self.input_ctrl,
            recognizer,
            self.config.asset_map(),
            lambda msg: self.logger.info("%s", msg),
        )
        ctx = BotContext(
            hwnd=self.hwnd,
            config=self.config,
            capturer=self.capturer,
            matcher=self.matcher,
            recognizer=recognizer,
            input_ctrl=self.input_ctrl,
            navigator=navigator,
            handler=self.handler,
            logger=self.logger,
            stop_event=self.stop_event,
            pause_event=self.pause_event,
            on_stage=self._stage_changed,
        )
        self._fsm = DungeonStateMachine(ctx)

        first_start = Stage.OPEN_MENU
        if settings.auto_resume:
            try:
                stage, reason = self._fsm.detect_stage()
                first_start = stage
                self.logger.info(
                    "断点识别：当前处于「%s」（%s），第 1 轮从该阶段开始",
                    stage.value,
                    reason,
                )
            except AbortRequested:
                self.logger.info("任务已停止")
                self._status("已停止")
                return
            except Exception as exc:  # 识别失败不影响正常跑，从头开始即可
                self.logger.warning("断点识别失败：%s；第 1 轮从第一步开始", exc)

        while not self.stop_event.is_set():
            if target and self.stats.success >= target:
                self.logger.info("已达到目标次数 %d，任务结束", target)
                break

            round_no = self.stats.success + self.stats.fail + 1
            self.logger.info("===== 第 %d 轮开始 =====", round_no)
            round_started = time.monotonic()
            try:
                self._run_round_with_retry(first_start if round_no == 1 else Stage.OPEN_MENU)
            except AbortRequested:
                self.logger.info("任务已停止")
                break
            except RoundAbandoned as exc:
                # 自己放弃了这一轮（例如长时间锁不到怪），但人已经回到桃源村，继续下一轮
                self.stats.fail += 1
                self.logger.warning("第 %d 轮放弃：%s", round_no, exc)
                self._status("本轮放弃，继续下一轮")
            except Exception as exc:  # 未恢复的异常，直接结束任务
                self.stats.fail += 1
                self.logger.error("第 %d 轮失败，任务停止：%s", round_no, exc)
                self._status("已停止（异常）")
                break
            else:
                self.stats.success += 1
                duration = time.monotonic() - round_started
                self.stats.durations.append(duration)
                self.logger.info(
                    "===== 第 %d 轮完成，耗时 %.1f 秒，累计成功 %d 次 =====",
                    round_no,
                    duration,
                    self.stats.success,
                )
            finally:
                self.input_ctrl.release_all()

            if self.stop_event.is_set():
                break
            if target and self.stats.success >= target:
                continue
            self._interruptible_sleep(settings.round_wait_ms / 1000.0)

        self.stats.finished_at = time.monotonic()
        self.input_ctrl.release_all()
        if self.stop_event.is_set():
            self._status("已停止")
        else:
            self._status("运行完成")
        self.logger.info(
            "任务结束：成功 %d 次，失败 %d 次，总耗时 %.1f 秒",
            self.stats.success,
            self.stats.fail,
            self.stats.elapsed,
        )

    def _run_round_with_retry(self, start_stage: Stage = Stage.OPEN_MENU) -> None:
        assert self._fsm is not None
        retries = 0
        start = start_stage
        while True:
            try:
                self._fsm.run_round(start)
                return
            except AbortRequested:
                raise
            except RoundAbandoned:
                raise
            except Exception as exc:
                action, reason = self.handler.handle(
                    exc, self._fsm.stage.value, retries, self.hwnd
                )
                self.logger.warning("阶段「%s」异常：%s；处理结果：%s", self._fsm.stage.value, exc, reason)
                if action is ErrorAction.RETRY:
                    retries += 1
                    self.input_ctrl.release_all()
                    self._interruptible_sleep(0.8)
                    start = self._fsm.stage
                    continue
                raise

    def _interruptible_sleep(self, seconds: float) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            if self.stop_event.is_set():
                return
            if self.pause_event.is_set():
                time.sleep(0.1)
                continue
            time.sleep(min(0.05, max(0.0, end - time.monotonic())))

    def _missing_assets(self) -> list[str]:
        required = ["menu", "dungeon", "enter", "map", "npc", "start", "vip", "depart", "home", "finish"]
        missing: list[str] = []
        for key in required:
            asset = self.config.get(key)
            if asset is None or not asset.is_available():
                missing.append(asset.name if asset else key)
        return missing

    def _stage_changed(self, stage: Stage) -> None:
        if self.on_stage:
            self.on_stage(stage)

    def _status(self, text: str) -> None:
        if self.on_status:
            self.on_status(text)
