"""程序入口。

启动顺序：开启 DPI 感知 -> 准备目录与日志 -> 创建界面。
"""

from __future__ import annotations

import sys

from input_controller import enable_dpi_awareness

enable_dpi_awareness()

from PySide6.QtWidgets import QApplication  # noqa: E402

from app_paths import ROOT, ensure_dirs  # noqa: E402
from config_manager import AppConfig  # noqa: E402
from gui import MainWindow  # noqa: E402
from logger import get_logger, setup_logging  # noqa: E402


def ocr_selftest() -> int:
    """命令行自检：验证微信 OCR 是否可用（自动副本助手.exe --ocr-selftest）。"""
    import cv2

    from app_paths import IMAGES_DIR
    from ocr_engine import WeChatOcrEngine

    ensure_dirs()
    logger = setup_logging()
    engine = WeChatOcrEngine(logger=logger)
    logger.info("===== 微信 OCR 自检开始 =====")
    logger.info("运行时目录：%s", engine.data_dir())
    if not engine.start():
        logger.error("微信 OCR 启动失败：%s", engine.error)
        return 2
    sample = IMAGES_DIR / "02_dungeon.png"
    if not sample.is_file():
        logger.error("缺少自检图片：%s", sample)
        engine.stop()
        return 3
    image = cv2.imdecode(__import__("numpy").fromfile(str(sample), dtype=__import__("numpy").uint8), cv2.IMREAD_COLOR)
    try:
        items = engine.recognize(image, None, use_cache=False)
    except Exception as exc:
        logger.error("OCR 识别失败：%s", exc)
        engine.stop()
        return 4
    texts = [item.text for item in items]
    logger.info("识别结果：%s", " / ".join(texts) or "无文字")
    engine.stop()
    if any("转生副本" in text for text in texts):
        logger.info("===== 微信 OCR 自检通过 =====")
        return 0
    logger.error("===== 微信 OCR 自检未通过：未识别到预期文字 =====")
    return 5


def main() -> int:
    ensure_dirs()
    if "--ocr-selftest" in sys.argv:
        return ocr_selftest()

    logger = setup_logging()
    logger.info("========== 寻仙自动副本助手启动 ==========")
    logger.info("程序目录：%s", ROOT)

    app = QApplication(sys.argv)
    app.setApplicationName("寻仙自动副本助手")
    app.setQuitOnLastWindowClosed(True)

    config = AppConfig.load()
    window = MainWindow(config, logger)
    window.show()

    code = app.exec()
    try:
        window.runner.shutdown()
    finally:
        get_logger().info("程序退出，退出码 %s", code)
    return code


if __name__ == "__main__":
    sys.exit(main())
