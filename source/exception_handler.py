"""异常定义与处理策略。

原则：
- 可安全重试的操作按配置次数重试，重试前由状态机重新确认当前画面状态；
- 死亡、掉线、窗口丢失、素材缺失等无法自动处理的情况立即停止并等待人工；
- 所有异常都会保存当时截图并记录阶段与原因；
- 暂停/停止后统一释放模拟按下的按键。
"""

from __future__ import annotations

import logging
from datetime import datetime
from enum import Enum
from pathlib import Path

from app_paths import SCREENSHOTS_DIR
from capture import CaptureError, ScreenCapturer, prune_screenshots, save_image
from input_controller import InputController


class BotError(Exception):
    """自动化流程异常基类。"""


class AbortRequested(BotError):
    """用户主动停止/紧急停止，不算运行失败。"""


class WindowLostError(BotError):
    """游戏窗口关闭或无法截图。"""


class AssetMissingError(BotError):
    """所需识图素材缺失。"""


class StepTimeoutError(BotError):
    """某个步骤在超时时间内未完成（可重试）。"""


class FocusLostError(BotError):
    """游戏窗口不在前台。"""


class RoundAbandoned(BotError):
    """本轮无法继续（例如长时间锁不到怪），已离开副本，任务继续下一轮。"""


class ErrorAction(Enum):
    RETRY = "retry"
    STOP = "stop"


class ExceptionHandler:
    def __init__(
        self,
        capturer: ScreenCapturer,
        input_ctrl: InputController,
        logger: logging.Logger,
        save_screenshot: bool = True,
        max_retry: int = 3,
    ) -> None:
        self.capturer = capturer
        self.input = input_ctrl
        self.log = logger
        self.save_screenshot = save_screenshot
        self.max_retry = max(0, max_retry)

    def save_error_screenshot(self, hwnd: int, stage: str, reason: str) -> Path | None:
        if not self.save_screenshot:
            return None
        try:
            capture = self.capturer.capture(hwnd)
        except (CaptureError, Exception) as exc:  # 截图失败不应再抛异常
            self.log.warning("异常截图失败：%s", exc)
            return None
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_stage = "".join(ch for ch in stage if ch.isalnum() or ch in "-_") or "unknown"
        path = SCREENSHOTS_DIR / f"error_{stamp}_{safe_stage}.png"
        try:
            save_image(capture.image, path)
            self.log.info("异常截图已保存：%s", path)
            prune_screenshots(20)  # 只保留最近 20 张
            return path
        except Exception as exc:
            self.log.warning("异常截图保存失败：%s", exc)
            return None

    def handle(
        self,
        error: BaseException,
        stage: str,
        retries_used: int,
        hwnd: int,
        reason: str = "",
    ) -> tuple[ErrorAction, str]:
        """返回 (处理动作, 描述)。"""
        name = stage
        if isinstance(error, AbortRequested):
            return ErrorAction.STOP, "用户停止"

        if isinstance(error, (WindowLostError, CaptureError)):
            self.save_error_screenshot(hwnd, name, "窗口丢失")
            return ErrorAction.STOP, "游戏窗口不存在或无法截图"

        if isinstance(error, AssetMissingError):
            self.save_error_screenshot(hwnd, name, "素材缺失")
            return ErrorAction.STOP, f"识图素材缺失：{error}"

        if isinstance(error, FocusLostError):
            return ErrorAction.STOP, "游戏窗口失去焦点"

        if isinstance(error, StepTimeoutError):
            if retries_used < self.max_retry:
                return (
                    ErrorAction.RETRY,
                    f"重试第 {retries_used + 1}/{self.max_retry} 次：{error}",
                )
            self.save_error_screenshot(hwnd, name, str(error))
            return ErrorAction.STOP, f"重试次数已达上限：{error}"

        self.save_error_screenshot(hwnd, name, reason or str(error))
        return ErrorAction.STOP, f"未预期错误：{error}"

    def release_inputs(self) -> None:
        try:
            self.input.release_all()
        except Exception as exc:  # pragma: no cover
            self.log.warning("释放按键失败：%s", exc)

    def missing_asset_message(self, missing: list[str]) -> str:
        if not missing:
            return ""
        return "缺少识图素材：" + "、".join(missing) + "，请放入 images 目录后重试"
