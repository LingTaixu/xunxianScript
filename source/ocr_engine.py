"""微信 OCR 识别引擎。

基于微信自带的 OCR 运行时（wx_ocr 封装的 WeChatOCR 服务），可识别游戏画面中的
文字并返回文字内容与坐标框，用于替代/补充模板匹配：
- 文字类目标（提示语、聊天行、NPC 名字）背景会随镜头变化，模板匹配不稳定，
  改用 OCR 直接读文字更可靠；
- 支持全窗口或 ROI 识别，结果按 ROI 缓存，避免高频调用拖慢战斗检测；
- 未安装/未启动时不会崩溃，按“未命中”处理并记录原因。
"""

from __future__ import annotations

import difflib
import logging
import queue
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from config_manager import AssetConfig
from image_matcher import ImageMatcher, MatchResult


def _to_int(value, default: int = 0) -> int:
    """微信 OCR 偶尔会返回 null 的坐标字段，这里统一做容错转换。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass
class OcrItem:
    text: str
    left: int
    top: int
    right: int
    bottom: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.right) // 2, (self.top + self.bottom) // 2

    @property
    def width(self) -> int:
        return max(1, self.right - self.left)

    @property
    def height(self) -> int:
        return max(1, self.bottom - self.top)


@dataclass
class OcrTextMatch:
    found: bool = False
    text: str = ""
    score: float = 0.0
    left: int = 0
    top: int = 0
    width: int = 0
    height: int = 0
    all_texts: list[str] = field(default_factory=list)
    message: str = ""

    @property
    def center(self) -> tuple[int, int]:
        return self.left + self.width // 2, self.top + self.height // 2


class OcrEngineError(RuntimeError):
    """OCR 运行时不可用或识别失败。"""


class WeChatOcrEngine:
    """微信 OCR 引擎封装（懒启动、线程安全、按 ROI 缓存）。"""

    def __init__(
        self,
        runtime_dir: str = "",
        min_interval_ms: int = 500,
        logger: logging.Logger | None = None,
        scale: float = 2.0,
    ) -> None:
        self.runtime_dir = runtime_dir.strip()
        self.min_interval = max(0, min_interval_ms) / 1000.0
        # 游戏里的 NPC/BOSS 名字是白色小字，1 倍图容易被读错（实测「封」读成「过」、
        # 「仙官」读成「们」），放大 2 倍后同一帧能读对，识别耗时约 230ms → 460ms。
        self.scale = max(1.0, float(scale))
        self.logger = logger or logging.getLogger("autobot")
        self._lock = threading.RLock()
        self._manager = None
        self._ready = False
        self._error = ""
        self._pending: dict[str, tuple[dict, threading.Event]] = {}
        self._queue: "queue.Queue[tuple[str, dict, threading.Event]]" = queue.Queue()
        self._worker: threading.Thread | None = None
        self._stop_flag = threading.Event()
        self._init_done = threading.Event()
        self._cache: dict[str, tuple[float, list[OcrItem]]] = {}
        self._temp_dir = Path(tempfile.gettempdir()) / "xianxia_autobot_ocr"
        self._counter = 0

    # ---------- 状态 ----------
    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def error(self) -> str:
        return self._error

    def data_dir(self) -> Path | None:
        """返回包含 WeChatOCR.exe 的运行时目录。"""
        if self.runtime_dir:
            path = Path(self.runtime_dir)
            if (path / "WeChatOCR.exe").is_file():
                return path
        try:
            import wx_ocr

            path = Path(wx_ocr.__file__).resolve().parent / "wco_data"
            if (path / "WeChatOCR.exe").is_file():
                return path
        except Exception:
            pass
        return None

    def status_text(self) -> str:
        if self._ready:
            return f"微信 OCR 已就绪（{self.data_dir()}）"
        directory = self.data_dir()
        if directory is None:
            return "未找到微信 OCR 运行时（WeChatOCR.exe）"
        if self._error:
            return f"微信 OCR 不可用：{self._error}"
        return f"微信 OCR 待启动（{directory}）"

    # ---------- 生命周期 ----------
    def start(self) -> bool:
        """启动专属 OCR 线程（mmmojo 要求初始化与调用在同一线程）。"""
        with self._lock:
            if self._worker and self._worker.is_alive():
                return self._ready
            self._stop_flag.clear()
            self._init_done.clear()
            self._worker = threading.Thread(target=self._worker_loop, name="wx-ocr", daemon=True)
            self._worker.start()
        self._init_done.wait(20)
        return self._ready

    def _worker_loop(self) -> None:
        self._ready = self._init_manager()
        self._init_done.set()
        try:
            while not self._stop_flag.is_set():
                try:
                    path, holder, event = self._queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                if not self._ready:
                    holder["error"] = self._error or "OCR 未就绪"
                    event.set()
                    continue
                key = str(Path(path))
                self._pending[key] = (holder, event)
                try:
                    self._manager.DoOCRTask(key)
                except Exception as exc:
                    self._pending.pop(key, None)
                    holder["error"] = f"OCR 任务提交失败：{exc}"
                    event.set()
                    continue
                if not event.wait(12):
                    self._pending.pop(key, None)
                    holder["error"] = "OCR 识别超时"
                    event.set()
        finally:
            if self._manager is not None:
                try:
                    self._manager.KillWeChatOCR()
                except Exception:
                    pass
            self._manager = None
            self._ready = False

    def _init_manager(self) -> bool:
        directory = self.data_dir()
        if directory is None:
            self._error = "未找到 WeChatOCR.exe，请检查 OCR 运行时目录"
            return False
        try:
            from wx_ocr.ocr_manager import OcrManager

            manager = OcrManager(str(directory))
            manager.SetExePath(str(directory / "WeChatOCR.exe"))
            manager.SetUsrLibDir(str(directory))
            manager.SetOcrResultCallback(self._on_result)
            manager.StartWeChatOCR()
            deadline = time.monotonic() + 15
            while not manager.m_connect_state.value and time.monotonic() < deadline:
                time.sleep(0.1)
            if not manager.m_connect_state.value:
                manager.KillWeChatOCR()
                self._error = "OCR 服务连接失败（可能被安全软件拦截）"
                return False
            self._manager = manager
            self._error = ""
            self.logger.info("微信 OCR 已启动：%s", directory)
            return True
        except Exception as exc:
            self._error = str(exc)
            self.logger.warning("微信 OCR 启动失败：%s", exc)
            return False

    def stop(self) -> None:
        self._stop_flag.set()
        if self._worker and self._worker.is_alive():
            self._worker.join(3.0)
        self._worker = None
        self._ready = False
        self.clear_cache()

    def clear_cache(self) -> None:
        self._cache.clear()

    # ---------- 识别 ----------
    def _on_result(self, pic_path: str, result: dict) -> None:
        entry = self._pending.pop(str(pic_path), None)
        if entry is None:
            return
        holder, event = entry
        holder["result"] = result or {}
        event.set()

    def _submit(self, path: Path) -> dict:
        if not self._ready:
            self.start()
        if not self._ready:
            raise OcrEngineError(self._error or "OCR 未就绪")
        holder: dict = {"result": None, "error": None}
        event = threading.Event()
        self._queue.put((str(path), holder, event))
        if not event.wait(20):
            raise OcrEngineError("OCR 请求排队超时")
        if holder["error"]:
            raise OcrEngineError(str(holder["error"]))
        payload = holder["result"] or {}
        items: list[OcrItem] = []
        for raw in payload.get("ocrResult", []) or []:
            text = str(raw.get("text", "")).strip()
            if not text:
                continue
            location = raw.get("location", {}) or {}
            items.append(
                OcrItem(
                    text=text,
                    left=_to_int(location.get("left")),
                    top=_to_int(location.get("top")),
                    right=_to_int(location.get("right")),
                    bottom=_to_int(location.get("bottom")),
                )
            )
        return items

    def recognize(
        self,
        image: np.ndarray,
        roi: list[int] | None = None,
        cache_key: str = "",
        use_cache: bool = True,
    ) -> list[OcrItem]:
        """识别图像（可指定 ROI），返回客户区坐标系下的文字块。"""
        region, offset_x, offset_y = crop_roi(image, roi)
        key = cache_key or f"roi:{roi}"
        now = time.monotonic()
        if use_cache:
            cached = self._cache.get(key)
            if cached and now - cached[0] < self.min_interval:
                return cached[1]

        if self.scale != 1.0:
            region = cv2.resize(
                region, None, fx=self.scale, fy=self.scale, interpolation=cv2.INTER_CUBIC
            )

        self._temp_dir.mkdir(parents=True, exist_ok=True)
        self._counter += 1
        path = self._temp_dir / f"ocr_{int(now * 1000)}_{self._counter % 1000}.png"
        try:
            ok, buffer = cv2.imencode(".png", region)
            if not ok:
                raise OcrEngineError("截图编码失败")
            buffer.tofile(str(path))
            items = self._submit(path)
        finally:
            try:
                path.unlink()
            except OSError:
                pass

        factor = self.scale
        shifted = [
            OcrItem(item.text, int(item.left / factor) + offset_x,
                    int(item.top / factor) + offset_y,
                    int(item.right / factor) + offset_x,
                    int(item.bottom / factor) + offset_y)
            for item in items
        ]
        if use_cache:
            self._cache[key] = (now, shifted)
        return shifted


def crop_roi(
    image: np.ndarray, roi: list[int] | None
) -> tuple[np.ndarray, int, int]:
    if not roi or len(roi) != 4:
        return image, 0, 0
    height, width = image.shape[:2]
    x, y, w, h = (int(value) for value in roi)
    x = max(0, min(x, width - 1))
    y = max(0, min(y, height - 1))
    w = max(1, min(w, width - x))
    h = max(1, min(h, height - y))
    return image[y : y + h, x : x + w], x, y


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _fuzzy_score(wanted: str, candidate: str) -> float:
    """模糊相似度：整段比对之外再滑一遍子串，避免被漏字/多字拉低。

    OCR 经常把「封魔台挑战仙官」读成「魔台挑战仙」（丢掉首尾字），整段
    SequenceMatcher 只有 0.667，会低于 0.7 阈值导致漏识别；这里取等长附近
    子串里的最高相似度作为得分，同一情况下能到 0.857。
    """
    if wanted in candidate:
        return 1.0
    score = difflib.SequenceMatcher(None, wanted, candidate).ratio()
    low = max(1, len(wanted) - 2)
    high = min(len(candidate), len(wanted) + 2)
    for size in range(low, high + 1):
        for start in range(0, len(candidate) - size + 1):
            piece = candidate[start : start + size]
            ratio = difflib.SequenceMatcher(None, wanted, piece).ratio()
            if ratio > score:
                score = ratio
                if score >= 0.999:
                    return 1.0
    return score


def match_text(
    items: list[OcrItem],
    target: str,
    mode: str = "fuzzy",
    fuzzy_threshold: float = 0.75,
) -> OcrTextMatch:
    """在 OCR 结果中查找目标文字，返回匹配到的文字块与相似度。

    OCR 可能把一行文字拆成多段，或把个别字识别错（如「封魔台」识别成「封魔合」），
    因此同时支持：单段包含、连续多段拼接包含、模糊相似度、正则表达式。
    """
    result = OcrTextMatch(all_texts=[item.text for item in items])
    wanted = normalize_text(target)
    if not wanted:
        result.message = "未配置目标文字"
        return result
    if not items:
        result.message = "画面中未识别到任何文字"
        return result

    best_item: OcrItem | None = None
    best_score = 0.0

    for item in items:
        candidate = normalize_text(item.text)
        if not candidate:
            continue
        if mode == "equals":
            score = 1.0 if candidate == wanted else 0.0
        elif mode == "regex":
            try:
                score = 1.0 if re.search(target, item.text) else 0.0
            except re.error:
                score = 1.0 if wanted in candidate else 0.0
        elif mode == "contains":
            # 目标文字可以用 | 分隔多个关键字，命中任意一个就算识别到
            # 例如「魔台|挑战仙|挑战官」可以容忍 OCR 把「封」「仙官」读错
            keys = [k for k in (normalize_text(part) for part in target.split("|")) if k]
            score = 1.0 if any(k in candidate for k in keys) else 0.0
        else:  # fuzzy：整段包含直接判满，否则按子串取最高相似度
            score = _fuzzy_score(wanted, candidate)
        if score > best_score:
            best_score, best_item = score, item

    if best_item is not None and best_score >= (fuzzy_threshold if mode == "fuzzy" else 0.99):
        result.found = True
        result.score = best_score
        result.text = best_item.text
        result.left, result.top = best_item.left, best_item.top
        result.width, result.height = best_item.width, best_item.height
        return result

    # 连续多段拼接后再匹配（OCR 拆行的情况）
    found_span = _find_span(items, wanted)
    if found_span is not None:
        span = items[found_span[0] : found_span[1] + 1]
        result.found = True
        result.score = max(best_score, 1.0)
        result.text = "".join(item.text for item in span)
        result.left = min(item.left for item in span)
        result.top = min(item.top for item in span)
        right = max(item.right for item in span)
        bottom = max(item.bottom for item in span)
        result.width = max(1, right - result.left)
        result.height = max(1, bottom - result.top)
        return result

    result.score = best_score
    if best_item is not None:
        result.text = best_item.text
        result.left, result.top = best_item.left, best_item.top
        result.width, result.height = best_item.width, best_item.height
    result.message = f"未匹配到「{target}」（最高相似度 {best_score:.2f}）"
    return result


def _find_span(items: list[OcrItem], wanted: str) -> tuple[int, int] | None:
    """查找能拼出目标文字的连续文字块区间。"""
    for start in range(len(items)):
        acc = ""
        for end in range(start, len(items)):
            acc += normalize_text(items[end].text)
            if wanted in acc:
                return start, end
            if len(acc) > len(wanted) * 3 + 8:
                break
    return None


def annotate_ocr(
    image: np.ndarray,
    items: list[OcrItem],
    highlight: OcrTextMatch | None = None,
) -> np.ndarray:
    """在截图上标记 OCR 文字框（命中目标用绿色加粗）。"""
    canvas = image.copy()
    for item in items:
        hit = bool(
            highlight
            and highlight.found
            and abs(item.left - highlight.left) <= 2
            and abs(item.top - highlight.top) <= 2
        )
        color = (0, 220, 0) if hit else (200, 160, 0)
        thickness = 2 if hit else 1
        cv2.rectangle(canvas, (item.left, item.top), (item.right, item.bottom), color, thickness)
        cv2.putText(
            canvas,
            item.text[:24],
            (item.left, max(14, item.top - 4)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (0, 0, 0),
            3,
            cv2.LINE_AA,
        )
        cv2.putText(
            canvas,
            item.text[:24],
            (item.left, max(14, item.top - 4)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            color,
            1,
            cv2.LINE_AA,
        )
    return canvas


class AssetRecognizer:
    """按素材配置选择「模板匹配」或「微信 OCR 文字识别」。"""

    def __init__(
        self,
        matcher: ImageMatcher,
        engine: WeChatOcrEngine,
        ocr_enabled: bool = True,
    ) -> None:
        self.matcher = matcher
        self.engine = engine
        self.ocr_enabled = ocr_enabled

    def match(self, image: np.ndarray, asset: AssetConfig) -> MatchResult:
        if asset.method == "ocr" and self.ocr_enabled:
            result = self.match_ocr(image, asset)
            # 文字读不准时，用素材图做模板兜底（NPC 名字是白色小字，实测
            # OCR 会把「封魔台挑战仙官」读成「过魔台挑战们」，模板匹配更稳）
            if not result.found and asset.template_fallback and asset.existing_images:
                if self.matcher is not None:
                    fallback = self.matcher.match(image, asset)
                    if fallback.found:
                        fallback.message = f"OCR 未命中，模板兜底命中（{fallback.describe()}）"
                        fallback.elapsed_ms += result.elapsed_ms
                        return fallback
            return result
        return self.matcher.match(image, asset)

    def texts(self, image: np.ndarray, roi: list[int] | None = None) -> list[OcrItem]:
        """返回画面中的全部文字块，供自定义判定（如 BOSS 目标框）使用。"""
        if not self.ocr_enabled:
            raise OcrEngineError("微信 OCR 未启用")
        return self.engine.recognize(image, roi, cache_key=f"all:{roi}")

    def match_ocr(self, image: np.ndarray, asset: AssetConfig) -> MatchResult:
        started = time.perf_counter()
        result = MatchResult(key=asset.key, threshold=asset.threshold)
        try:
            items = self.engine.recognize(image, asset.roi, cache_key=f"{asset.key}:{asset.roi}")
        except OcrEngineError as exc:
            result.message = str(exc)
            result.elapsed_ms = (time.perf_counter() - started) * 1000
            return result
        text_match = match_text(items, asset.ocr_text, asset.ocr_match, asset.ocr_fuzzy)
        result.found = text_match.found
        result.score = text_match.score
        result.image_name = text_match.text
        result.left, result.top = text_match.left, text_match.top
        result.width, result.height = text_match.width, text_match.height
        result.elapsed_ms = (time.perf_counter() - started) * 1000
        if not text_match.found:
            result.message = text_match.message + (
                f"；画面文字：{'/'.join(text_match.all_texts[:10])}" if text_match.all_texts else ""
            )
        return result
