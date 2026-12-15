"""角色移动与点击逻辑。

流程中的移动改成「抓取一次坐标，长期通用」：
- 进入副本后点击「NPC 旁边」坐标，再识图确认 NPC 名字；
- 开启挑战后点击「刷怪点」坐标，然后开始自动战斗。
坐标全部以游戏窗口客户区左上角为原点，窗口移动后自动重新换算。
"""

from __future__ import annotations

from typing import Callable

import window_manager
from capture import CaptureError, ScreenCapturer
from config_manager import AssetConfig
from image_matcher import MatchResult
from input_controller import InputController
from ocr_engine import AssetRecognizer


class Navigation:
    def __init__(
        self,
        capturer: ScreenCapturer,
        input_ctrl: InputController,
        recognizer: AssetRecognizer,
        assets: dict[str, AssetConfig],
        log: Callable[[str], None],
    ) -> None:
        self.capturer = capturer
        self.input = input_ctrl
        self.recognizer = recognizer
        self.assets = assets
        self.log = log

    def click_client(self, hwnd: int, client_x: int, client_y: int) -> None:
        """点击前重新读取客户区原点，避免为坐标换算额外取帧。"""
        info = window_manager.get_window_info(hwnd)
        if not (0 <= client_x < info.width and 0 <= client_y < info.height):
            raise CaptureError("点击坐标超出当前客户区，请重新抓取")
        screen_x, screen_y = info.to_screen(client_x, client_y)
        self.input.click(screen_x, screen_y, "left")
        self.log(f"点击地面坐标 客户区({client_x},{client_y}) 屏幕({screen_x},{screen_y})")

    def click_match(
        self, hwnd: int, asset: AssetConfig, result: MatchResult, frame_size: tuple[int, int]
    ) -> None:
        """按素材配置的偏移量与点击方式点击匹配目标。"""
        center_x, center_y = result.center
        client_x = center_x + asset.offset_x
        client_y = center_y + asset.offset_y
        info = window_manager.get_window_info(hwnd)
        if (info.width, info.height) != frame_size:
            raise CaptureError("识别后窗口尺寸已改变，已取消点击")
        if not (0 <= client_x < info.width and 0 <= client_y < info.height):
            raise CaptureError("匹配位置加上点击偏移后超出客户区")
        screen_x, screen_y = info.to_screen(client_x, client_y)
        self.input.click(screen_x, screen_y, asset.click_type)
        self.log(
            f"点击 {asset.name} 客户区({client_x},{client_y}) "
            f"屏幕({screen_x},{screen_y}) 类型={asset.click_type}"
        )

    def find_asset(self, hwnd: int, asset: AssetConfig) -> MatchResult | None:
        capture = self.capturer.capture(hwnd, after=self.input.last_input_at)
        result = self.recognizer.match(capture.image, asset)
        if result.found:
            self.log(f"识别到「{asset.name}」：{result.describe()}")
            return result
        return None
