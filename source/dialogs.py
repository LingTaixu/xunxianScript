"""识图辅助对话框：ROI 区域截取、模板匹配 / 微信 OCR 测试预览。"""

from __future__ import annotations

import time
from datetime import datetime

import numpy as np
from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRubberBand,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from app_paths import SCREENSHOTS_DIR
from capture import ScreenCapturer, save_image
from config_manager import AssetConfig
from image_matcher import ImageMatcher, annotate, bgr_to_qimage
from ocr_engine import WeChatOcrEngine, annotate_ocr, match_text


class _RoiCanvas(QLabel):
    """显示游戏截图并允许用鼠标拖拽框选区域。"""

    def __init__(self, scale: float, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.scale = scale
        self.start: QPoint | None = None
        self.band = QRubberBand(QRubberBand.Shape.Rectangle, self)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def mousePressEvent(self, event) -> None:  # noqa: ANN001
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self.start = event.position().toPoint()
        self.band.setGeometry(QRect(self.start, self.start))
        self.band.show()

    def mouseMoveEvent(self, event) -> None:  # noqa: ANN001
        if self.start is None:
            return
        self.band.setGeometry(QRect(self.start, event.position().toPoint()).normalized())

    def mouseReleaseEvent(self, event) -> None:  # noqa: ANN001
        if self.start is None:
            return
        rect = QRect(self.start, event.position().toPoint()).normalized()
        self.start = None
        if rect.width() < 4 or rect.height() < 4:
            self.band.hide()
            return
        self.band.setGeometry(rect)

    def roi(self) -> list[int] | None:
        geometry = self.band.geometry()
        if geometry.width() < 4 or geometry.height() < 4:
            return None
        scale = self.scale or 1.0
        return [
            max(0, int(geometry.x() / scale)),
            max(0, int(geometry.y() / scale)),
            max(1, int(geometry.width() / scale)),
            max(1, int(geometry.height() / scale)),
        ]


class RoiSelectorDialog(QDialog):
    """在游戏截图上框选识图范围。"""

    def __init__(self, image: np.ndarray, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("框选识图区域（鼠标拖拽）")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self._roi: list[int] | None = None

        qimage = bgr_to_qimage(image)
        pixmap = QPixmap.fromImage(qimage)
        max_width, max_height = 1200, 760
        scale = min(1.0, max_width / pixmap.width(), max_height / pixmap.height())
        display = pixmap.scaled(
            int(pixmap.width() * scale),
            int(pixmap.height() * scale),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )

        self.canvas = _RoiCanvas(scale, self)
        self.canvas.setPixmap(display)
        self.canvas.resize(display.size())

        hint = QLabel(
            "在下方截图中按住鼠标左键框选识图区域，确定后该区域会写入素材配置。\n"
            f"截图尺寸：{image.shape[1]}x{image.shape[0]}，坐标以客户区左上角为原点。"
        )
        hint.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)

        scroll = QScrollArea()
        scroll.setWidget(self.canvas)
        scroll.setWidgetResizable(False)
        scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout = QVBoxLayout(self)
        layout.addWidget(hint)
        layout.addWidget(scroll, 1)
        layout.addWidget(buttons)
        self.resize(min(1240, display.width() + 60), min(880, display.height() + 160))

    def _on_accept(self) -> None:
        roi = self.canvas.roi()
        if roi is None:
            QMessageBox.information(self, "提示", "请先在截图上拖拽出一个区域")
            return
        self._roi = roi
        self.accept()

    @property
    def roi(self) -> list[int] | None:
        return self._roi


class CoordinatePickerDialog(QDialog):
    """在游戏截图上点一下，抓取客户区坐标（用于 NPC 旁、刷怪点）。"""

    def __init__(
        self, image: np.ndarray, title: str, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"抓取坐标 - {title}")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self._point: tuple[int, int] | None = None
        self._image = image
        self._scale = 1.0

        qimage = bgr_to_qimage(image)
        pixmap = QPixmap.fromImage(qimage)
        max_width, max_height = 1200, 760
        self._scale = min(1.0, max_width / pixmap.width(), max_height / pixmap.height())
        display = pixmap.scaled(
            int(pixmap.width() * self._scale),
            int(pixmap.height() * self._scale),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )

        self.canvas = _PointCanvas(self._scale, self)
        self.canvas.setPixmap(display)
        self.canvas.resize(display.size())
        self.canvas.picked.connect(self._on_picked)

        self.info = QLabel(
            "在下方游戏画面上点一下要记录的位置，确定后写入「" + title + "」坐标。\n"
            f"截图尺寸：{image.shape[1]}x{image.shape[0]}，坐标以客户区左上角为原点。"
        )
        self.info.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)

        scroll = QScrollArea()
        scroll.setWidget(self.canvas)
        scroll.setWidgetResizable(False)
        scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout = QVBoxLayout(self)
        layout.addWidget(self.info)
        layout.addWidget(scroll, 1)
        layout.addWidget(buttons)
        self.resize(min(1240, display.width() + 60), min(880, display.height() + 160))

    def _on_picked(self, point: tuple[int, int]) -> None:
        self._point = point
        self.info.setText(
            f"已选择：客户区坐标 ({point[0]}, {point[1]})\n"
            "点击「确定」写入配置；如需改选，直接在画面上再点一次。"
        )

    def _on_accept(self) -> None:
        if self._point is None:
            QMessageBox.information(self, "提示", "请先在游戏画面上点选一个位置")
            return
        self.accept()

    @property
    def point(self) -> tuple[int, int] | None:
        return self._point


class _PointCanvas(QLabel):
    """显示截图并记录单击位置（换算回原图坐标）。"""

    picked = Signal(tuple)

    def __init__(self, scale: float, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.scale = scale
        self.setCursor(Qt.CursorShape.CrossCursor)

    def mousePressEvent(self, event) -> None:  # noqa: ANN001
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position().toPoint()
        x = int(pos.x() / (self.scale or 1.0))
        y = int(pos.y() / (self.scale or 1.0))
        height, width = 0, 0
        pixmap = self.pixmap()
        if pixmap is not None:
            width = int(pixmap.width() / (self.scale or 1.0))
            height = int(pixmap.height() / (self.scale or 1.0))
        x = max(0, min(x, max(0, width - 1)))
        y = max(0, min(y, max(0, height - 1)))
        self.picked.emit((x, y))


class ImageTestDialog(QDialog):
    """测试识别：只识别不点击，展示标记图、相似度/文字、坐标与耗时。"""

    def __init__(
        self,
        hwnd: int,
        asset: AssetConfig,
        capturer: ScreenCapturer,
        matcher: ImageMatcher,
        ocr_engine: WeChatOcrEngine | None = None,
        ocr_enabled: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.hwnd = hwnd
        self.asset = asset
        self.capturer = capturer
        self.matcher = matcher
        self.ocr_engine = ocr_engine
        self.ocr_enabled = ocr_enabled
        self._annotated: np.ndarray | None = None

        self.setWindowTitle(f"测试识别 - {asset.name}")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.info = QLabel("正在识别…")
        self.info.setWordWrap(True)
        self.texts = QPlainTextEdit()
        self.texts.setReadOnly(True)
        self.texts.setMaximumHeight(110)
        self.texts.setPlaceholderText("点击「识别全部文字」可查看微信 OCR 读到的全部文字")
        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)

        scroll = QScrollArea()
        scroll.setWidget(self.preview)
        scroll.setWidgetResizable(True)
        scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)

        retry_btn = QPushButton("重新测试")
        retry_btn.clicked.connect(self.run_test)
        all_btn = QPushButton("识别全部文字")
        all_btn.clicked.connect(self.recognize_all)
        save_btn = QPushButton("保存标记截图")
        save_btn.clicked.connect(self.save_screenshot)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)

        buttons = QHBoxLayout()
        buttons.addWidget(retry_btn)
        buttons.addWidget(all_btn)
        buttons.addWidget(save_btn)
        buttons.addStretch(1)
        buttons.addWidget(close_btn)

        layout = QVBoxLayout(self)
        layout.addWidget(self.info)
        layout.addWidget(scroll, 1)
        layout.addWidget(QLabel("OCR 识别到的文字："))
        layout.addWidget(self.texts)
        layout.addLayout(buttons)
        self.resize(1180, 860)

        self.run_test()

    # ---------- 内部 ----------
    def _show_image(self, image: np.ndarray) -> None:
        self._annotated = image
        pixmap = QPixmap.fromImage(bgr_to_qimage(image))
        self.preview.setPixmap(
            pixmap.scaled(
                1100,
                620,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _ocr_ready(self) -> bool:
        return bool(self.ocr_engine) and self.ocr_enabled

    def run_test(self) -> None:
        try:
            capture = self.capturer.capture(self.hwnd)
        except Exception as exc:
            self.info.setText(f"截图失败：{exc}")
            return
        self.setWindowTitle(f"测试识别 - {self.asset.name}（{capture.source}）")
        image = capture.image
        roi_text = "全窗口" if not self.asset.roi else f"ROI {self.asset.roi}"

        if self.asset.method == "ocr" and self._ocr_ready():
            started = time.perf_counter()
            try:
                items = self.ocr_engine.recognize(
                    image, self.asset.roi, cache_key=f"test:{self.asset.key}", use_cache=False
                )
            except Exception as exc:
                self.info.setText(f"微信 OCR 识别失败：{exc}")
                return
            elapsed = (time.perf_counter() - started) * 1000
            matched = match_text(
                items, self.asset.ocr_text, self.asset.ocr_match, self.asset.ocr_fuzzy
            )
            self._show_image(annotate_ocr(image, items, matched))
            self.texts.setPlainText("\n".join(f"{i.text}    ({i.center[0]},{i.center[1]})" for i in items))
            status = "命中" if matched.found else "未命中"
            cx, cy = matched.center
            self.info.setText(
                f"识别方式：微信 OCR　目标文字：「{self.asset.ocr_text}」"
                f"（匹配模式 {self.asset.ocr_match}，阈值 {self.asset.ocr_fuzzy:.2f}）\n"
                f"结果：{status}　相似度 {matched.score:.3f}　命中文字：{matched.text or '无'}\n"
                f"匹配坐标：({cx}, {cy})　搜索范围：{roi_text}　耗时：{elapsed:.0f} ms"
                + (f"\n备注：{matched.message}" if matched.message else "")
            )
            return

        if not self.asset.is_available():
            self.info.setText(f"素材不可用：{'、'.join(self.asset.missing_images()) or '未配置图片'}")
            self.preview.setText("无可用模板")
            return

        started = time.perf_counter()
        result = self.matcher.match(image, self.asset)
        elapsed = (time.perf_counter() - started) * 1000
        self._show_image(annotate(image, [result]))
        status = "命中" if result.found else "未命中"
        cx, cy = result.center
        self.info.setText(
            f"识别方式：模板匹配　结果：{status}　相似度 {result.score:.4f}"
            f"（阈值 {result.threshold:.2f}）\n"
            f"匹配坐标：({cx}, {cy})　匹配模板：{result.image_name or '无'}\n"
            f"耗时：{elapsed:.0f} ms　搜索范围：{roi_text}　点击偏移："
            f"({self.asset.offset_x}, {self.asset.offset_y})　点击方式：{self.asset.click_type}"
            + (f"\n备注：{result.message}" if result.message else "")
            + ("\n提示：该素材已设为 OCR 方式，但全局 OCR 开关未启用，当前使用模板匹配"
               if self.asset.method == "ocr" else "")
        )

    def recognize_all(self) -> None:
        if not self.ocr_engine:
            QMessageBox.information(self, "提示", "未初始化微信 OCR 引擎")
            return
        try:
            capture = self.capturer.capture(self.hwnd)
        except Exception as exc:
            QMessageBox.warning(self, "截图失败", str(exc))
            return
        try:
            items = self.ocr_engine.recognize(capture.image, None, cache_key="all", use_cache=False)
        except Exception as exc:
            QMessageBox.warning(self, "OCR 识别失败", str(exc))
            return
        self.setWindowTitle(f"识别全部文字（{capture.source}）")
        self._show_image(annotate_ocr(capture.image, items))
        if not items:
            self.texts.setPlainText("未识别到任何文字")
            return
        self.texts.setPlainText(
            "\n".join(f"{item.text}    ({item.center[0]},{item.center[1]})" for item in items)
        )

    def save_screenshot(self) -> None:
        if self._annotated is None:
            return
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = SCREENSHOTS_DIR / f"test_{stamp}_{self.asset.key}.png"
        try:
            save_image(self._annotated, path)
        except Exception as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        QMessageBox.information(self, "已保存", f"标记截图已保存：\n{path}")
