"""副本流程有限状态机。

阶段顺序：
    打开功能菜单 -> 点击「转生副本」-> 点击「进入」-> 等待地图加载
    -> 移动到 NPC -> 点击 NPC -> 点击「全部就绪，开启挑战」-> 自动战斗
    -> 按 0 打开传送 -> 选择桃源村【VIP】-> 点击「出发」-> 等待返回桃源村

每一步都通过识图确认，不使用固定延迟推进整体流程。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable

import window_manager
from app_paths import SCREENSHOTS_DIR
from capture import CaptureResult, ScreenCapturer, prune_screenshots, save_image
from combat import CombatScheduler
from config_manager import AppConfig, AssetConfig
from exception_handler import (
    AbortRequested,
    AssetMissingError,
    ExceptionHandler,
    FocusLostError,
    StepTimeoutError,
    WindowLostError,
)
from image_matcher import ImageMatcher, MatchResult
from input_controller import InputController
from navigation import Navigation
from ocr_engine import AssetRecognizer, normalize_text

_BOSS_LEVEL_RE = re.compile(r"(?:lv\.?\s*)?(\d{1,3})\s*[级級]", re.IGNORECASE)
# 目标框上显示的是「100转BOSS」这种写法（没有“级”字），同样要能认出是 BOSS
_BOSS_TURN_RE = re.compile(r"(\d{1,3})\s*转\s*boss", re.IGNORECASE)
_FINISH_KEY = "100转证明"
_FINISH_ABSENT_SAMPLES = 3  # 连续这么多次都没看到 BOSS 名字，才认为副本已结束
_FINISH_DEAD_SAMPLES = 2  # 血条非绿也要连续确认两次，避免技能特效遮住血条时误判


def _parse_boss_level(text: str) -> int | None:
    """从「96级BOSS」「100转BOSS」这类文字里取出等级，超出 1-100 视为不是目标框。

    目标框上的文字很短（整段就是「100转BOSS」），而聊天/公告里常出现
    「XXX击败47转BOSS，获得…」这种长句；如果不加长度限制，就会把别人击杀
    公告误判成自己的目标框，进而以为 BOSS 已死而提前回城。
    """
    normalized = normalize_text(text)
    if not normalized or len(normalized) > 10:
        return None
    for pattern in (_BOSS_LEVEL_RE, _BOSS_TURN_RE):
        match = pattern.match(normalized)  # 必须从第一个字开始，避免句中命中
        if not match:
            continue
        level = int(match.group(1))
        if 1 <= level <= 100:
            return level
    return None


class Stage(Enum):
    IDLE = "空闲"
    OPEN_MENU = "打开功能菜单"
    CLICK_DUNGEON = "点击转生副本"
    CLICK_ENTER = "点击进入按钮"
    WAIT_MAP = "等待副本地图加载"
    MOVE_NPC = "移动到挑战仙官"
    CLICK_NPC = "点击挑战仙官"
    CLICK_START = "开启挑战"
    MOVE_COMBAT = "移动到刷怪点"
    WAIT_BATTLE = "等待战斗开始"
    BATTLE = "自动战斗"
    TELEPORT = "打开传送界面"
    SELECT_VIP = "选择桃源村"
    CLICK_DEPART = "点击出发"
    WAIT_HOME = "等待返回桃源村"
    ROUND_DONE = "本轮完成"


@dataclass
class BotContext:
    hwnd: int
    config: AppConfig
    capturer: ScreenCapturer
    matcher: ImageMatcher
    recognizer: AssetRecognizer
    input_ctrl: InputController
    navigator: Navigation
    handler: ExceptionHandler
    logger: logging.Logger
    stop_event: threading.Event
    pause_event: threading.Event
    on_stage: Callable[[Stage], None] | None = None


class DungeonStateMachine:
    def __init__(self, ctx: BotContext) -> None:
        self.ctx = ctx
        self.stage = Stage.IDLE
        self._resume = False
        self._focus_warned = False
        self._focus_wait = 0.0
        self._fresh_after = 0.0
        self._frame_info: tuple[int, int, str] | None = None
        self._boss_cache: tuple[float, bool, str] = (0.0, False, "")

    # ---------- 对外接口 ----------
    def run_round(self, start: Stage = Stage.OPEN_MENU) -> None:
        """执行一轮副本流程，任何失败都会抛出对应异常。

        start 用于失败后从当前阶段重试，重试前状态机会重新截图确认画面。
        """
        self._resume = False
        for stage, handler in self._sequence():
            if stage == start:
                self._resume = True
            if not self._resume:
                continue
            handler()
        self._resume = False
        self._set_stage(Stage.ROUND_DONE)

    def _sequence(self):
        return [
            (Stage.OPEN_MENU, self._stage_open_menu),
            (Stage.CLICK_DUNGEON, self._stage_click_dungeon),
            (Stage.CLICK_ENTER, self._stage_click_enter),
            (Stage.WAIT_MAP, self._stage_wait_map),
            (Stage.MOVE_NPC, self._stage_move_npc),
            (Stage.CLICK_NPC, self._stage_click_npc),
            (Stage.CLICK_START, self._stage_click_start),
            (Stage.MOVE_COMBAT, self._stage_move_combat),
            (Stage.WAIT_BATTLE, self._stage_wait_battle),
            (Stage.BATTLE, self._stage_battle),
            (Stage.TELEPORT, self._stage_teleport),
            (Stage.SELECT_VIP, self._stage_select_vip),
            (Stage.CLICK_DEPART, self._stage_depart),
            (Stage.WAIT_HOME, self._stage_wait_home),
        ]

    def detect_stage(self) -> tuple[Stage, str]:
        """识别当前画面进行到哪一步，用于中断后从该步骤继续。

        顺序按“越靠后的阶段越先判断”，避免在副本里误判成村里。
        """
        capture = self._capture()
        finish, finish_detail = self._finish_confirmed(capture)
        in_dungeon = self._match("map", capture).found

        if in_dungeon:
            # 只有确认在副本内，完成标志才可信，避免在村里被聊天残留带跑
            if finish:
                return Stage.TELEPORT, finish_detail
            if finish_detail.startswith("FINISH_TEXT"):
                return Stage.BATTLE, finish_detail.split("：", 1)[-1]
            start = self._match("start", capture)
            if start.found:
                return Stage.CLICK_START, f"挑战对话框已打开（{start.describe()}）"
            alive, detail = self._boss_alive(capture)
            if alive:
                return Stage.BATTLE, f"已在副本内且 BOSS 可打（{detail}）"
            dead, dead_detail = self._boss_frame_dead(capture)
            if dead:
                return Stage.TELEPORT, f"已在副本内且目标框血条已空（{dead_detail}），按已打完继续"
            return Stage.MOVE_NPC, f"已在副本内但未见可打的 BOSS（{detail}），先走到 NPC 再开启挑战"

        checks = [
            ("vip", Stage.SELECT_VIP, "传送列表已可见"),
            ("teleport", Stage.SELECT_VIP, "传送界面已打开"),
            ("home", Stage.OPEN_MENU, "已在桃源村"),
        ]
        for key, stage, label in checks:
            result = self._match(key, capture)
            if result.found:
                return stage, f"{label}（{result.describe()}）"

        return Stage.OPEN_MENU, "未识别到已知界面，按从头开始"

    def _finish_confirmed(self, capture: CaptureResult) -> tuple[bool, str]:
        """判定副本是否真的完成：出现完成文字，且 BOSS 已经确实不可打。

        两道闸门：
        1. 完成文字必须严格包含「100转证明」，模糊匹配会把
           「您获得物品:[1转证明]x3」误判成完成；
        2. BOSS 必须“确认已死”（血条非绿连续两次，或连续三次都读不到名字），
           仅仅“这一帧没读到 BOSS 名字”不算，否则 OCR 抖动就会提前收工。
        """
        result = self._match("finish", capture)
        if not result.found:
            return False, ""
        asset = self.ctx.config.get("finish")
        key = normalize_text((asset.ocr_text if asset else "") or _FINISH_KEY)
        matched = normalize_text(result.image_name)
        if key and key not in matched:
            return False, f"FINISH_TEXT：文字「{result.image_name}」不含「{key}」，忽略本次"

        dead, detail = self._boss_finished(capture)
        if not dead:
            return False, f"FINISH_TEXT：识别到「{result.image_name}」但 BOSS 仍可打（{detail}），忽略本次"
        return True, f"已出现副本完成标志（{result.image_name}；{detail}）"

    def _boss_finished(self, capture: CaptureResult) -> tuple[bool, str]:
        """判断 BOSS 是否已经彻底打完（用于“副本完成”这一步的唯一依据）。"""
        absent = 0
        dead_by_color = 0
        detail = ""
        for attempt in range(_FINISH_ABSENT_SAMPLES):
            if attempt:
                self._sleep(0.4)
                capture = self._capture()
            alive, found_level, detail = self._scan_boss(capture)
            if alive:
                return False, detail
            if found_level:
                dead_by_color += 1
                if dead_by_color >= _FINISH_DEAD_SAMPLES:
                    return True, detail
                continue
            absent += 1
        if absent >= _FINISH_ABSENT_SAMPLES:
            return True, f"连续 {_FINISH_ABSENT_SAMPLES} 次未见 BOSS 名字（{detail}），按已结束处理"
        return False, f"BOSS 状态不稳定（{detail}），暂不判完成"

    def _boss_frame_dead(self, capture: CaptureResult) -> tuple[bool, str]:
        """目标框可见（如「100转BOSS」）但血条非绿，说明最后一个 BOSS 已被击杀。

        只认“看到目标框且血条空了”这种正面证据，不看“没读到名字”，
        因此可以当作「100转证明」之外的第二个完成判据。
        """
        detail = ""
        for attempt in range(_FINISH_DEAD_SAMPLES):
            if attempt:
                self._sleep(0.4)
                capture = self._capture()
            alive, found_level, detail = self._scan_boss(capture)
            if alive:
                return False, detail
            if not found_level:
                return False, f"目标框不可见（{detail}）"
        return True, detail

    def _boss_alive(self, capture: CaptureResult, max_age: float = 0.0) -> tuple[bool, str]:
        """判断是否已有可打的 BOSS：等级文字 1-100 + 名称下方血条为绿色。

        max_age > 0 时复用该秒数内的结果，避免战斗循环里反复 OCR。
        """
        now = time.monotonic()
        cached_at, cached_alive, cached_detail = self._boss_cache
        if max_age > 0 and now - cached_at <= max_age:
            return cached_alive, cached_detail

        alive, found_level, detail = self._scan_boss(capture)
        if not alive and not found_level:
            # 目标框刚出现/特效遮挡时可能漏读，隔一点时间再补两次
            for _ in range(2):
                self._sleep(0.25)
                capture = self._capture()
                alive, found_level, detail = self._scan_boss(capture)
                if alive or found_level:
                    break
        self._boss_cache = (time.monotonic(), alive, detail)
        return alive, detail

    def _scan_boss(self, capture: CaptureResult) -> tuple[bool, bool, str]:
        """返回 (血条是否绿色、是否读到等级文字、说明)。

        同时扫描所有候选文字：只要有一个等级文字对应绿色血条就视为可打，
        避免第一个候选恰好是普通怪时把 BOSS 漏掉。
        """
        try:
            items = self.ctx.recognizer.texts(capture.image)
        except Exception as exc:
            # OCR 不可用时退回参考模板（boss名称.png）兜底
            fallback = self._match("boss", capture)
            if fallback.found:
                return True, True, f"OCR 不可用（{exc}），模板命中 BOSS 目标框"
            return False, False, f"OCR 不可用（{exc}），且模板未命中"

        best: tuple[float, bool, str] | None = None
        for item in items:
            if _parse_boss_level(item.text) is None:
                continue
            ratio = self._green_ratio(capture.image, item)
            if ratio >= 0.25:
                return True, True, f"识别到「{item.text}」，血条绿色占比 {ratio:.0%}"
            if best is None or ratio > best[0]:
                best = (ratio, True, item.text)
        if best is not None:
            ratio, _found, text = best
            return False, True, f"识别到「{text}」，血条绿色占比仅 {ratio:.0%}（未开始或已死亡）"
        return False, False, "未识别到 1-100 级的 BOSS 名称"


    @staticmethod
    def _green_ratio(image, item) -> float:
        """统计文字框下方区域的绿色像素占比，作为血条颜色判据。

        血条在名字下方，但间隔可能有几个像素的浮动，因此在下方 40 像素内
        逐条扫描取最大值，避免取样位置偏一点就判成“没血条”。
        """
        height, width = image.shape[:2]
        x0 = min(max(item.left - 60, 0), width - 1)
        x1 = min(max(item.right + 240, x0 + 40), width)
        best = 0.0
        for offset in range(2, 40, 4):
            y0 = min(max(item.bottom + offset, 0), height - 1)
            y1 = min(y0 + 8, height)
            region = image[y0:y1, x0:x1]
            if region.size == 0:
                continue
            blue = region[..., 0].astype("int16")
            green = region[..., 1].astype("int16")
            red = region[..., 2].astype("int16")
            mask = (green > 90) & (green > red + 30) & (green > blue + 30)
            best = max(best, float(mask.mean()))
        return best

    # ---------- 各阶段 ----------
    def _stage_open_menu(self) -> None:
        self._set_stage(Stage.OPEN_MENU)
        self._wait_asset("menu", click=True)

    def _stage_click_dungeon(self) -> None:
        self._set_stage(Stage.CLICK_DUNGEON)
        self._wait_asset("dungeon", click=True, timeout_ms=8000)

    def _stage_click_enter(self) -> None:
        self._set_stage(Stage.CLICK_ENTER)
        self._wait_asset("enter", click=True, timeout_ms=10000)

    def _stage_wait_map(self) -> None:
        self._set_stage(Stage.WAIT_MAP)
        self._wait_asset("map", click=False, timeout_ms=self._settings.map_load_timeout_ms)

    def _stage_move_npc(self) -> None:
        self._set_stage(Stage.MOVE_NPC)
        asset = self._require_asset("npc")
        point = self._settings.npc_click_point or {}
        try:
            base_x = int(point.get("x", 0) or 0)
            base_y = int(point.get("y", 0) or 0)
            delay = max(0.2, int(point.get("delay_ms", 1500) or 1500) / 1000.0)
        except (TypeError, ValueError):
            base_x = base_y = 0
            delay = 1.5
        short_ms = 2500

        def click_at(offset: int) -> None:
            target_y = max(1, base_y + offset)
            self._click_point({"x": base_x, "y": target_y}, "NPC 旁边")

        if base_x <= 0 and base_y <= 0:
            self._log("未设置「NPC 旁边」坐标，直接在原地识别 NPC（可在参数设置中抓取坐标）")
            self._wait_asset("npc", click=False, timeout_ms=self._settings.npc_find_timeout_ms)
            self._snapshot("ok")
            return

        # 透视投影下“远近”只体现在屏幕竖直方向，抓点有偏差时先上下补偿各试一次
        for offset in (0, -40, 40):
            if offset:
                self._log(
                    f"{short_ms / 1000:.1f} 秒内未见「{asset.name}」，"
                    f"按竖直 {offset:+d}px 补偿再点一次"
                )
            click_at(offset)
            self._sleep(delay)
            try:
                self._wait_asset("npc", click=False, timeout_ms=short_ms)
                self._log(f"已确认「{asset.name}」位置")
                self._snapshot("ok")
                return
            except StepTimeoutError:
                continue

        # 补偿都无效时先存一张现场图（避免后面 30 秒等待被打断后没有证据）
        self._snapshot("miss")
        # 补偿都无效时回到原始坐标做一次完整等待，覆盖“角色走得很慢”的情况
        self._log(
            f"补偿点击后仍未识别到「{asset.name}」，回到原坐标等待 "
            f"{self._settings.npc_find_timeout_ms / 1000:.0f} 秒"
        )
        click_at(0)
        try:
            self._wait_asset("npc", click=False, timeout_ms=self._settings.npc_find_timeout_ms)
        except StepTimeoutError:
            # 失败时留下现场：截图 + 画面全部文字，便于和成功帧对比
            self._snapshot("fail")
            raise
        self._log(f"已确认「{asset.name}」位置")
        self._snapshot("ok")

    def _snapshot(self, kind: str) -> None:
        """保存当前画面并打印 OCR 全部文字。

        kind=ok 表示已识别到 NPC，kind=fail 表示没识别到；两张图放在一起
        就能看出差距（名字是否在画面、位置、是否被遮挡）。
        """
        try:
            capture = self._capture()
        except Exception as exc:
            self._log(f"诊断截图失败：{exc}")
            return
        path = SCREENSHOTS_DIR / f"npc_{kind}_{time.strftime('%Y%m%d_%H%M%S')}.png"
        try:
            save_image(capture.image, path)
            self._log(f"诊断截图已保存：screenshots\\{path.name}")
            prune_screenshots(20)  # 只保留最近 20 张，避免目录越积越大
        except Exception as exc:
            self._log(f"诊断截图保存失败：{exc}")
        try:
            texts = [item.text for item in self.ctx.recognizer.texts(capture.image)]
        except Exception as exc:
            self._log(f"诊断 OCR 失败：{exc}")
            return
        self._log(f"诊断：画面文字共 {len(texts)} 段 → {' / '.join(texts) if texts else '无'}")

    def _stage_click_npc(self) -> None:
        """点 NPC 名字本身，并确认挑战对话框真的弹出来了。

        原来点的是「名字下方 40px」，容易点到地面导致对话框不开；改成点名字框
        中心（略偏下 10px），并在点击后检查「全部就绪」对话框，没出现就再点一次
        名字，仍然没有才按超时处理。
        """
        self._set_stage(Stage.CLICK_NPC)
        asset = self._require_asset("npc")
        for attempt in (1, 2):
            match = self._wait_asset("npc", click=False, timeout_ms=6000)
            center_x, center_y = match.center
            click_y = center_y + 10
            if not self._can_input():
                self._invalidate_frame()
                self._check_abort()
                continue
            self.ctx.navigator.click_client(self.ctx.hwnd, center_x, click_y)
            self._invalidate_frame()
            self._log(f"点击「{asset.name}」名字位置 客户区({center_x},{click_y})")
            self._sleep(0.6)
            if self._dialog_ready():
                return
            if attempt == 1:
                self._log("点击后未出现「全部就绪」对话框，重新点一次 NPC 名字")
        raise StepTimeoutError(f"点击「{asset.name}」后仍未打开挑战对话框")

    def _dialog_ready(self, timeout_ms: int = 3000) -> bool:
        """等待「全部就绪，开启挑战」对话框出现；素材缺失时视为已就绪。"""
        asset = self.ctx.config.get("start")
        if asset is None or not asset.is_available():
            return True
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            self._check_abort()
            if self._match("start", self._capture()).found:
                return True
            if time.monotonic() >= deadline:
                return False
            self._sleep(0.4)

    def _stage_click_start(self) -> None:
        self._set_stage(Stage.CLICK_START)
        self._wait_asset("start", click=True, timeout_ms=10000)

    def _stage_move_combat(self) -> None:
        self._set_stage(Stage.MOVE_COMBAT)
        point = self._settings.combat_click_point or {}
        if self._click_point(point, "刷怪点"):
            self._sleep(max(0.2, int(point.get("delay_ms", 1200)) / 1000.0))
        else:
            self._log("未设置「刷怪点」坐标，开启挑战后原地开始战斗（可在参数设置中抓取坐标）")

    def _stage_wait_battle(self) -> None:
        self._set_stage(Stage.WAIT_BATTLE)
        asset = self.ctx.config.get("battle")
        if asset is None or not asset.is_available():
            self._log("战斗开始标志素材缺失，直接进入战斗阶段")
            self._sleep(1.0)
            return
        try:
            self._wait_asset("battle", click=False, timeout_ms=asset.timeout_ms or 8000)
        except StepTimeoutError:
            self._log("未识别到战斗开始标志，继续执行自动战斗")

    def _stage_battle(self) -> None:
        self._set_stage(Stage.BATTLE)
        settings = self._settings
        combat = CombatScheduler(
            self.ctx.input_ctrl,
            tab_interval_ms=settings.tab_interval_ms,
            skill_interval_ms=settings.skill_interval_ms,
            skill_keys=list(settings.skill_keys),
            z_key=settings.z_key,
            z_interval_ms=settings.z_interval_ms,
            key_hold_ms=settings.key_hold_ms,
            can_press=self._can_input,
        )
        deadline = time.monotonic() + settings.battle_timeout_ms / 1000.0
        self._log(
            f"开始自动战斗：Tab {settings.tab_interval_ms}ms / "
            f"技能 {settings.skill_interval_ms}ms / Z {settings.z_interval_ms}ms，"
            f"超时 {settings.battle_timeout_ms / 1000:.0f}s"
        )
        combat.start()
        battle_started = time.monotonic()
        min_finish_seconds = 15.0  # 刚开挑战不可能秒完成，防止聊天残留文字导致提前结束
        try:
            while True:
                if self.ctx.pause_event.is_set():
                    combat.stop()
                    self._log("战斗已暂停，等待继续")
                    self._check_abort()
                    self._log("战斗已继续")
                    combat.start()
                self._check_abort()
                capture = self._capture()
                if time.monotonic() - battle_started >= min_finish_seconds:
                    finish, detail = self._finish_confirmed(capture)
                    if finish:
                        self._log(f"检测到副本完成标志：{detail}")
                        combat.stop()
                        self._log(
                            f"战斗按键统计：Tab {combat.counts['tab']} 次，"
                            f"技能 {combat.counts['skill']} 次，Z {combat.counts['z']} 次"
                        )
                        return
                    # 兜底：最后一个 BOSS 打死后，目标框仍显示「100转BOSS」但血条已空，
                    # 即使没读到「100转证明」也能确认通关（需打过 60 秒，避免开场误判）
                    if time.monotonic() - battle_started >= 60.0:
                        dead, dead_detail = self._boss_frame_dead(capture)
                        if dead:
                            self._log(f"目标框已判定 BOSS 击杀（{dead_detail}），本轮副本完成")
                            combat.stop()
                            self._log(
                                f"战斗按键统计：Tab {combat.counts['tab']} 次，"
                                f"技能 {combat.counts['skill']} 次，Z {combat.counts['z']} 次"
                            )
                            return
                if time.monotonic() >= deadline:
                    raise StepTimeoutError(
                        f"战斗超时（{settings.battle_timeout_ms / 1000:.0f} 秒）"
                    )
                self._sleep(settings.battle_check_interval_ms / 1000.0)
        finally:
            combat.stop()
            self.ctx.input_ctrl.release_all()

    def _stage_teleport(self) -> None:
        self._set_stage(Stage.TELEPORT)
        key = self._settings.teleport_key or "0"
        self._check_abort()
        self._ensure_window()
        self._log(f"按下 {key} 打开传送界面")
        self.ctx.input_ctrl.press(key, self._settings.key_hold_ms)
        self._invalidate_frame()
        teleport = self.ctx.config.get("teleport")
        if teleport is not None and teleport.is_available():
            try:
                self._wait_asset("teleport", click=False, timeout_ms=4000)
            except StepTimeoutError:
                self._log("未能通过整图确认传送界面，改为通过桃源村列表项判断")

    def _stage_select_vip(self) -> None:
        self._set_stage(Stage.SELECT_VIP)
        self._wait_asset("vip", click=True, timeout_ms=self._settings.map_load_timeout_ms)

    def _stage_depart(self) -> None:
        self._set_stage(Stage.CLICK_DEPART)
        self._wait_asset("depart", click=True, timeout_ms=10000)

    def _stage_wait_home(self) -> None:
        self._set_stage(Stage.WAIT_HOME)
        self._wait_asset("home", click=False, timeout_ms=self._settings.map_load_timeout_ms)

    # ---------- 公共工具 ----------
    @property
    def _settings(self):
        return self.ctx.config.settings

    def _asset(self, key: str) -> AssetConfig:
        asset = self.ctx.config.get(key)
        if asset is None:
            raise AssetMissingError(f"{key} 未在配置中定义")
        return asset

    def _require_asset(self, key: str) -> AssetConfig:
        asset = self._asset(key)
        if not asset.is_available():
            missing = "、".join(asset.missing_images()) or "未配置图片"
            raise AssetMissingError(f"{asset.name}：{missing}")
        return asset

    def _match(self, key: str, capture: CaptureResult) -> MatchResult:
        asset = self.ctx.config.get(key)
        if asset is None or not asset.is_available():
            return MatchResult(key=key, found=False, message="素材缺失")
        return self.ctx.recognizer.match(capture.image, asset)

    def _wait_asset(
        self,
        key: str,
        click: bool = True,
        timeout_ms: int | None = None,
    ) -> MatchResult:
        asset = self._require_asset(key)
        limit = asset.timeout_ms if timeout_ms is None else timeout_ms
        # OCR 素材判定用的是 ocr_fuzzy，日志里也按它打印，避免和模板阈值混淆
        threshold = asset.ocr_fuzzy if asset.method == "ocr" else asset.threshold
        deadline = time.monotonic() + max(0.2, limit / 1000.0)
        last = MatchResult(key=key)
        while True:
            self._check_abort()
            capture = self._capture()
            if self._focus_wait:
                # 等窗口回到前台的时间不算进识别超时，否则实测会被吞掉 20 多秒
                deadline += self._focus_wait
                self._focus_wait = 0.0
            last = self.ctx.recognizer.match(capture.image, asset)
            if last.found:
                if click and not self._can_input():
                    # 窗口不在前台时不要空转截图/OCR，稍等再试
                    self._sleep(0.2)
                    continue
                self._log(f"识别到「{asset.name}」 {last.describe()}")
                if click:
                    self.ctx.navigator.click_match(
                        self.ctx.hwnd, asset, last, (capture.width, capture.height)
                    )
                    self._invalidate_frame()
                    self._sleep(asset.click_wait_ms / 1000.0)
                return last
            if time.monotonic() >= deadline:
                detail = f"；{last.message}" if last.message else ""
                raise StepTimeoutError(
                    f"等待「{asset.name}」超时（{limit / 1000:.1f}s，"
                    f"最高相似度 {last.score:.3f}，阈值 {threshold:.2f}{detail}）"
                )
            self._sleep(max(0.05, asset.interval_ms / 1000.0))

    def _invalidate_frame(self) -> None:
        self._fresh_after = time.perf_counter()
        self._frame_info = None

    def _can_input(self) -> bool:
        return (
            not self.ctx.stop_event.is_set()
            and not self.ctx.pause_event.is_set()
            and window_manager.is_alive(self.ctx.hwnd)
            and (not self._settings.respect_focus or window_manager.is_foreground(self.ctx.hwnd))
        )

    def _capture(self) -> CaptureResult:
        self._ensure_window()
        try:
            capture = self.ctx.capturer.capture(
                self.ctx.hwnd, after=max(self._fresh_after, self.ctx.input_ctrl.last_input_at)
            )
        except Exception as exc:
            raise WindowLostError(str(exc)) from exc
        info = (capture.width, capture.height, capture.source)
        if self._frame_info != info:
            self.ctx.recognizer.engine.clear_cache()
            self._boss_cache = (0.0, False, "")
            self._frame_info = info
        return capture

    def _ensure_window(self) -> None:
        if not window_manager.is_alive(self.ctx.hwnd):
            raise WindowLostError("游戏窗口已关闭")
        if self._settings.respect_focus and not window_manager.is_foreground(self.ctx.hwnd):
            if not self._focus_warned:
                self._focus_warned = True
                self._log("游戏窗口不在前台，已暂停键鼠操作，等待窗口激活")
            started = time.monotonic()
            deadline = started + 30.0
            tried_focus = False
            while not window_manager.is_foreground(self.ctx.hwnd):
                self._check_abort()
                waited = time.monotonic() - started
                if not tried_focus and waited >= 5.0:
                    # 只是等的话可能一直等到超时，主动把游戏窗口拉到前台
                    tried_focus = True
                    self._log("游戏窗口 5 秒未回到前台，尝试自动激活窗口")
                    window_manager.focus_window(self.ctx.hwnd)
                if time.monotonic() >= deadline:
                    self._focus_wait += time.monotonic() - started
                    raise FocusLostError("游戏窗口长时间未激活")
                time.sleep(0.2)
            self._focus_wait += time.monotonic() - started
            self._invalidate_frame()
        self._focus_warned = False

    def _click_point(self, point: dict, label: str) -> bool:
        """点击配置里的客户区坐标；未设置（0,0）时返回 False。"""
        try:
            client_x = int(point.get("x", 0))
            client_y = int(point.get("y", 0))
        except (TypeError, ValueError):
            return False
        if client_x <= 0 and client_y <= 0:
            return False
        # 窗口不在前台时点击可能落到别的窗口上，导致角色没走动、NPC 名字不出现
        self._check_abort()
        self._ensure_window()
        self.ctx.navigator.click_client(self.ctx.hwnd, client_x, client_y)
        self._invalidate_frame()
        self._log(f"点击{label} 客户区({client_x},{client_y})")
        return True

    def _check_abort(self) -> None:
        if self.ctx.stop_event.is_set():
            raise AbortRequested("用户已停止")
        self._wait_resume()

    def _wait_resume(self) -> None:
        if not self.ctx.pause_event.is_set():
            return
        while self.ctx.pause_event.is_set():
            if self.ctx.stop_event.is_set():
                raise AbortRequested("用户已停止")
            time.sleep(0.1)
        self._invalidate_frame()

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while True:
            self._check_abort()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.05, remaining))

    def _set_stage(self, stage: Stage) -> None:
        self.stage = stage
        if self.ctx.on_stage:
            self.ctx.on_stage(stage)

    def _log(self, message: str) -> None:
        self.ctx.logger.info("[%s] %s", self.stage.value, message)
