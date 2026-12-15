"""程序入口。

启动顺序：开启 DPI 感知 -> 准备目录与日志 -> 创建界面。
"""

from __future__ import annotations

import sys

from input_controller import enable_dpi_awareness

enable_dpi_awareness()

from PySide6.QtWidgets import QApplication  # noqa: E402

from app_paths import LOGS_DIR, ROOT, ensure_dirs  # noqa: E402
from config_manager import AppConfig  # noqa: E402
from gui import MainWindow  # noqa: E402
from logger import get_logger, setup_logging  # noqa: E402


def install_crash_logging(logger) -> None:
    """把未捕获异常和原生崩溃写入 logs/fatal.log。

    窗口模式下没有控制台，异常直接退出时看不到任何提示，这里统一落盘。
    """
    import faulthandler
    import threading
    import traceback

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    fatal = open(LOGS_DIR / "fatal.log", "a", encoding="utf-8", buffering=1)
    faulthandler.enable(file=fatal, all_threads=True)
    # faulthandler.register() 只在 Unix 上存在，Windows 下跳过即可
    if hasattr(faulthandler, "register"):
        try:
            faulthandler.register(3, file=fatal, all_threads=True)
        except (ValueError, OSError):
            pass

    def hook(exc_type, exc_value, exc_tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        logger.error("未捕获异常：\n%s", text)
        fatal.write(text)
        fatal.flush()

    def thread_hook(args) -> None:
        text = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        logger.error("线程 %s 未捕获异常：\n%s", getattr(args.thread, "name", "?"), text)
        fatal.write(f"[thread {getattr(args.thread, 'name', '?')}]\n{text}")
        fatal.flush()

    sys.excepthook = hook
    threading.excepthook = thread_hook


def video_selftest() -> int:
    """命令行自检：验证本地视频流采集是否可用（--video-selftest）。"""
    import time

    import window_manager
    from capture import client_image
    from video_stream import VideoStream

    ensure_dirs()
    logger = setup_logging()
    logger.info("===== 视频流自检开始 =====")
    info = window_manager.guess_game_window()
    if info is None:
        logger.error("未找到候选窗口")
        return 2
    logger.info("目标窗口：%s（客户区 %dx%d）", info.label(), info.width, info.height)
    stream = VideoStream(info.hwnd)
    logger.info("视频流已启动")
    for _ in range(10):
        time.sleep(0.2)
        frame = stream.latest()
        if frame is not None:
            image = client_image(frame, info)
            logger.info("取到帧 %s，裁剪后 %s", frame.shape,
                        None if image is None else image.shape)
            stream.close()
            logger.info("===== 视频流自检通过 =====")
            return 0
    stream.close()
    logger.error("===== 视频流自检失败：1 秒内没有帧 =====")
    return 3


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
    if "--video-selftest" in sys.argv:
        return video_selftest()

    logger = setup_logging()
    try:
        install_crash_logging(logger)
    except Exception as exc:  # 诊断代码自身不能影响启动
        logger.warning("崩溃日志初始化失败：%s", exc)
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
