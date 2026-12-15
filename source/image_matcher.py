"""图像识别引擎。

基于 OpenCV 模板匹配：
- 支持整个客户区搜索或指定 ROI；
- 支持同一目标配置多张模板图片，取相似度最高的一张；
- 返回相似度、匹配坐标、耗时，并可生成标记图用于调试。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import cv2
import numpy as np

from app_paths import IMAGES_DIR
from config_manager import AssetConfig


@dataclass
class MatchResult:
    key: str
    image_name: str = ""
    found: bool = False
    score: float = 0.0
    threshold: float = 0.0
    left: int = 0
    top: int = 0
    width: int = 0
    height: int = 0
    elapsed_ms: float = 0.0
    message: str = ""

    @property
    def center(self) -> tuple[int, int]:
        return self.left + self.width // 2, self.top + self.height // 2

    def describe(self) -> str:
        if self.found:
            cx, cy = self.center
            return (
                f"识别成功 相似度={self.score:.3f} 坐标=({cx},{cy}) "
                f"耗时={self.elapsed_ms:.0f}ms 模板={self.image_name}"
            )
        return f"识别失败 最高相似度={self.score:.3f} 耗时={self.elapsed_ms:.0f}ms {self.message}".strip()


class TemplateCache:
    """模板图片缓存，按文件修改时间自动失效，支持中文路径。"""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, np.ndarray]] = {}

    def clear(self) -> None:
        self._cache.clear()

    def load(self, path: Path) -> np.ndarray | None:
        key = str(path)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        cached = self._cache.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
        data = np.fromfile(str(path), dtype=np.uint8)
        if data.size == 0:
            return None
        image = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if image is None:
            return None
        self._cache[key] = (mtime, image)
        return image


class ImageMatcher:
    def __init__(self, cache: TemplateCache | None = None) -> None:
        self.cache = cache or TemplateCache()

    def match(
        self,
        screen: np.ndarray,
        asset: AssetConfig,
        threshold: float | None = None,
    ) -> MatchResult:
        started = time.perf_counter()
        limit = asset.threshold if threshold is None else threshold
        result = MatchResult(key=asset.key, threshold=limit)
        region, offset_x, offset_y = self._crop(screen, asset.roi)
        if region is None:
            result.message = "ROI 超出画面范围"
            result.elapsed_ms = (time.perf_counter() - started) * 1000
            return result

        if asset.grayscale:
            search = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
        else:
            search = region

        best_score = -1.0
        best_meta: tuple[int, int, int, int, str] | None = None
        missing: list[str] = []

        for name in asset.images:
            path = IMAGES_DIR / name
            template = self.cache.load(path)
            if template is None:
                missing.append(name)
                continue
            tpl = cv2.cvtColor(template, cv2.COLOR_BGR2GRAY) if asset.grayscale else template
            if tpl.shape[0] > search.shape[0] or tpl.shape[1] > search.shape[1]:
                missing.append(f"{name}(模板大于ROI)")
                continue
            response = cv2.matchTemplate(search, tpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(response)
            if max_val > best_score:
                best_score = float(max_val)
                best_meta = (max_loc[0], max_loc[1], tpl.shape[1], tpl.shape[0], name)

        result.elapsed_ms = (time.perf_counter() - started) * 1000
        if best_meta is None:
            result.message = "无可用模板：" + "、".join(missing) if missing else "未配置模板"
            return result

        left, top, width, height, name = best_meta
        result.score = best_score
        result.image_name = name
        result.left = offset_x + left
        result.top = offset_y + top
        result.width = width
        result.height = height
        result.found = best_score >= limit
        if missing:
            result.message = "部分模板缺失：" + "、".join(missing)
        return result

    def match_many(
        self,
        screen: np.ndarray,
        assets: Iterable[AssetConfig],
        only_found: bool = False,
    ) -> list[MatchResult]:
        results = [self.match(screen, asset) for asset in assets]
        return [item for item in results if item.found] if only_found else results

    @staticmethod
    def _crop(
        screen: np.ndarray, roi: list[int] | None
    ) -> tuple[np.ndarray | None, int, int]:
        if not roi or len(roi) != 4:
            return screen, 0, 0
        height, width = screen.shape[:2]
        x, y, w, h = (int(value) for value in roi)
        x = max(0, min(x, width - 1))
        y = max(0, min(y, height - 1))
        w = max(1, min(w, width - x))
        h = max(1, min(h, height - y))
        return screen[y : y + h, x : x + w], x, y


def annotate(image: np.ndarray, results: Iterable[MatchResult]) -> np.ndarray:
    """在截图上标记匹配结果，返回新图像（含相似度与坐标文字）。"""
    canvas = image.copy()
    for result in results:
        if not result.found:
            continue
        color = (0, 220, 0) if result.score >= result.threshold else (0, 165, 255)
        cv2.rectangle(
            canvas,
            (result.left, result.top),
            (result.left + result.width, result.top + result.height),
            color,
            2,
        )
        cx, cy = result.center
        cv2.circle(canvas, (cx, cy), 4, (0, 0, 255), -1)
        text = f"{result.key} {result.score:.3f} ({cx},{cy})"
        org = (result.left, max(16, result.top - 6))
        cv2.putText(canvas, text, org, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(canvas, text, org, cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)
    return canvas


def bgr_to_qimage(image: np.ndarray):
    """把 BGR 数组转换为 QImage（供 GUI 显示）。"""
    from PySide6.QtGui import QImage

    rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    height, width, channels = rgb.shape
    return QImage(
        rgb.data, width, height, channels * width, QImage.Format.Format_RGB888
    ).copy()
