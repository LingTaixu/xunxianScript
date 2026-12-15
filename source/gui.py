"""软件主界面。

界面分为控制面板、参数设置、素材管理、运行日志四个页签，
自动化任务运行在独立线程中，界面通过信号接收阶段与日志更新，不会卡死。
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

import window_manager
from app_paths import IMAGES_DIR, ROOT
from capture import CaptureResult
from config_manager import AppConfig, AssetConfig, Settings
from dialogs import CoordinatePickerDialog, ImageTestDialog, RoiSelectorDialog
from hotkey import HotkeyManager
from image_matcher import ImageMatcher
from logger import add_gui_sink, remove_gui_sink, set_show_combat
from task_manager import TaskRunner

MODE_LABELS = [("单次副本", "single"), ("指定次数", "count"), ("无限循环", "infinite")]
CLICK_TYPES = [("左键单击", "left"), ("左键双击", "double"), ("右键", "right")]


def _fmt_seconds(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


class MainWindow(QMainWindow):
    sig_log = Signal(str)
    sig_stage = Signal(str)
    sig_status = Signal(str)
    sig_hotkey = Signal(str)

    def __init__(self, config: AppConfig, logger) -> None:  # noqa: ANN001
        super().__init__()
        self.config = config
        self.logger = logger
        self.matcher = ImageMatcher()
        self.current_asset_key: str | None = None
        self._form_asset_key: str | None = None
        self.windows: list[window_manager.WindowInfo] = []

        self.runner = TaskRunner(
            config,
            logger,
            on_stage=lambda stage: self.sig_stage.emit(stage.value),
            on_status=lambda text: self.sig_status.emit(text),
        )
        self.hotkeys = HotkeyManager(
            {
                "start": config.settings.hotkey_start,
                "pause": config.settings.hotkey_pause,
                "stop": config.settings.hotkey_stop,
                "emergency": config.settings.hotkey_emergency,
            },
            {
                "start": lambda: self.sig_hotkey.emit("start"),
                "pause": lambda: self.sig_hotkey.emit("pause"),
                "stop": lambda: self.sig_hotkey.emit("stop"),
                "emergency": lambda: self.sig_hotkey.emit("emergency"),
            },
            logger,
        )

        self.setWindowTitle("寻仙自动副本助手")
        self.resize(1280, 860)
        self._build_ui()
        self._connect_signals()

        add_gui_sink(self._log_sink)
        set_show_combat(config.settings.log_combat_keys)
        self.refresh_windows()
        self.load_settings_to_ui()
        self.reload_asset_table()
        self.runner.apply_settings()
        self.refresh_ocr_state()
        self.hotkeys.start()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh_status)
        self.timer.start(500)

        self.logger.info("界面已启动，请选择游戏窗口后按 F8 开始")

    # ---------------- UI 构建 ----------------
    def _build_ui(self) -> None:
        tabs = QTabWidget()
        tabs.addTab(self._build_control_tab(), "控制面板")
        tabs.addTab(self._build_settings_tab(), "参数设置")
        tabs.addTab(self._build_assets_tab(), "素材管理")
        tabs.addTab(self._build_log_tab(), "运行日志")
        self.setCentralWidget(tabs)
        self.setStyleSheet(
            """
            QGroupBox { font-weight: bold; border: 1px solid #c8c8c8; border-radius: 4px;
                        margin-top: 8px; padding-top: 10px; }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
            QPushButton { padding: 6px 14px; }
            QLabel#valueLabel { font-weight: normal; color: #1a5fb4; }
            QLabel#hintLabel { color: #666666; font-weight: normal; }
            """
        )

    def _build_control_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        window_box = QGroupBox("游戏窗口")
        window_layout = QHBoxLayout(window_box)
        self.cmb_window = QComboBox()
        self.cmb_window.setMinimumWidth(520)
        self.btn_refresh = QPushButton("刷新窗口")
        self.btn_refresh.clicked.connect(self.refresh_windows)
        self.lbl_window_info = QLabel("未选择窗口")
        self.lbl_window_info.setObjectName("hintLabel")
        window_layout.addWidget(QLabel("目标窗口："))
        window_layout.addWidget(self.cmb_window, 1)
        window_layout.addWidget(self.btn_refresh)
        window_layout.addWidget(self.lbl_window_info, 1)
        layout.addWidget(window_box)

        control_box = QGroupBox("运行控制")
        control_layout = QHBoxLayout(control_box)
        self.btn_start = QPushButton("开始运行 (F8)")
        self.btn_pause = QPushButton("暂停 (F9)")
        self.btn_resume = QPushButton("继续 (F9)")
        self.btn_stop = QPushButton("停止 (F10)")
        self.btn_emergency = QPushButton("紧急停止 (F12)")
        self.btn_emergency.setStyleSheet("background-color:#c01c28; color:white; font-weight:bold;")
        for button in (
            self.btn_start,
            self.btn_pause,
            self.btn_resume,
            self.btn_stop,
            self.btn_emergency,
        ):
            control_layout.addWidget(button)
        control_layout.addStretch(1)
        layout.addWidget(control_box)

        status_box = QGroupBox("运行状态")
        grid = QGridLayout(status_box)
        self.lbl_status = QLabel("空闲")
        self.lbl_stage = QLabel("空闲")
        self.lbl_elapsed = QLabel("00:00:00")
        self.lbl_success = QLabel("0")
        self.lbl_fail = QLabel("0")
        self.lbl_avg = QLabel("0.0 秒")
        for widget in (
            self.lbl_status,
            self.lbl_stage,
            self.lbl_elapsed,
            self.lbl_success,
            self.lbl_fail,
            self.lbl_avg,
        ):
            widget.setObjectName("valueLabel")
        items = [
            ("当前状态", self.lbl_status),
            ("当前阶段", self.lbl_stage),
            ("运行时长", self.lbl_elapsed),
            ("副本成功次数", self.lbl_success),
            ("副本失败次数", self.lbl_fail),
            ("平均副本耗时", self.lbl_avg),
        ]
        for index, (title, widget) in enumerate(items):
            row, col = divmod(index, 3)
            grid.addWidget(QLabel(f"{title}："), row, col * 2)
            grid.addWidget(widget, row, col * 2 + 1)
        layout.addWidget(status_box)
        layout.addStretch(1)
        return page

    def _build_settings_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        mode_box = QGroupBox("运行模式")
        mode_form = QFormLayout(mode_box)
        self.cmb_mode = QComboBox()
        for label, value in MODE_LABELS:
            self.cmb_mode.addItem(label, value)
        self.spn_count = QSpinBox()
        self.spn_count.setRange(1, 9999)
        self.spn_round_wait = QSpinBox()
        self.spn_round_wait.setRange(0, 600000)
        self.spn_round_wait.setSuffix(" 毫秒")
        self.spn_round_wait.setSingleStep(500)
        mode_form.addRow("运行模式：", self.cmb_mode)
        mode_form.addRow("副本运行次数：", self.spn_count)
        mode_form.addRow("每轮结束等待：", self.spn_round_wait)
        layout.addWidget(mode_box)

        battle_box = QGroupBox("战斗按键")
        battle_form = QFormLayout(battle_box)
        self.spn_tab = self._ms_spin(50, 60000, 50)
        self.spn_skill = self._ms_spin(20, 60000, 20)
        self.txt_skill_keys = QLineEdit()
        self.txt_skill_keys.setPlaceholderText("例如：1,2,3,4")
        self.txt_z_key = QLineEdit()
        self.spn_z = self._ms_spin(20, 60000, 10)
        self.spn_hold = self._ms_spin(0, 1000, 5)
        self.txt_teleport_key = QLineEdit()
        battle_form.addRow("Tab 按键间隔：", self.spn_tab)
        battle_form.addRow("技能循环间隔：", self.spn_skill)
        battle_form.addRow("技能按键序列：", self.txt_skill_keys)
        battle_form.addRow("Z 按键：", self.txt_z_key)
        battle_form.addRow("Z 按键间隔：", self.spn_z)
        battle_form.addRow("按键按下持续时间：", self.spn_hold)
        battle_form.addRow("退出副本按键：", self.txt_teleport_key)
        layout.addWidget(battle_box)

        timeout_box = QGroupBox("超时与重试")
        timeout_form = QFormLayout(timeout_box)
        self.spn_check = self._ms_spin(100, 5000, 50)
        self.spn_battle_timeout = self._ms_spin(10000, 7200000, 30000)
        self.spn_map_timeout = self._ms_spin(3000, 300000, 1000)
        self.spn_npc_timeout = self._ms_spin(3000, 600000, 1000)
        self.spn_retry = QSpinBox()
        self.spn_retry.setRange(0, 10)
        timeout_form.addRow("战斗状态检测间隔：", self.spn_check)
        timeout_form.addRow("战斗超时时间：", self.spn_battle_timeout)
        timeout_form.addRow("地图加载超时：", self.spn_map_timeout)
        timeout_form.addRow("NPC 寻找超时：", self.spn_npc_timeout)
        timeout_form.addRow("最大失败重试次数：", self.spn_retry)
        layout.addWidget(timeout_box)

        point_box = QGroupBox("流程坐标（客户区像素，在游戏里抓一次即可长期通用）")
        point_layout = QVBoxLayout(point_box)

        self.spn_npc_x = QSpinBox()
        self.spn_npc_y = QSpinBox()
        self.spn_npc_delay = self._ms_spin(0, 60000, 100)
        btn_npc_pick = QPushButton("抓取坐标")
        btn_npc_test = QPushButton("测试点击")
        for spin in (self.spn_npc_x, self.spn_npc_y):
            spin.setRange(0, 10000)
        btn_npc_pick.clicked.connect(lambda: self._pick_point("npc"))
        btn_npc_test.clicked.connect(lambda: self._test_click("npc"))
        npc_row = QHBoxLayout()
        npc_row.addWidget(QLabel("进入副本后点击 NPC 旁边："))
        npc_row.addWidget(QLabel("X"))
        npc_row.addWidget(self.spn_npc_x)
        npc_row.addWidget(QLabel("Y"))
        npc_row.addWidget(self.spn_npc_y)
        npc_row.addWidget(QLabel("延迟"))
        npc_row.addWidget(self.spn_npc_delay)
        npc_row.addWidget(btn_npc_pick)
        npc_row.addWidget(btn_npc_test)
        npc_row.addStretch(1)

        self.spn_combat_x = QSpinBox()
        self.spn_combat_y = QSpinBox()
        self.spn_combat_delay = self._ms_spin(0, 60000, 100)
        btn_combat_pick = QPushButton("抓取坐标")
        btn_combat_test = QPushButton("测试点击")
        for spin in (self.spn_combat_x, self.spn_combat_y):
            spin.setRange(0, 10000)
        btn_combat_pick.clicked.connect(lambda: self._pick_point("combat"))
        btn_combat_test.clicked.connect(lambda: self._test_click("combat"))
        combat_row = QHBoxLayout()
        combat_row.addWidget(QLabel("开启挑战后点击刷怪点："))
        combat_row.addWidget(QLabel("X"))
        combat_row.addWidget(self.spn_combat_x)
        combat_row.addWidget(QLabel("Y"))
        combat_row.addWidget(self.spn_combat_y)
        combat_row.addWidget(QLabel("延迟"))
        combat_row.addWidget(self.spn_combat_delay)
        combat_row.addWidget(btn_combat_pick)
        combat_row.addWidget(btn_combat_test)
        combat_row.addStretch(1)

        point_hint = QLabel(
            "说明：先选好游戏窗口，点「抓取坐标」会弹出当前游戏画面，在画面上点一下即记录坐标；"
            "坐标为 0,0 时该步骤自动跳过。"
        )
        point_hint.setObjectName("hintLabel")
        point_hint.setWordWrap(True)
        point_layout.addLayout(npc_row)
        point_layout.addLayout(combat_row)
        point_layout.addWidget(point_hint)
        layout.addWidget(point_box)

        option_box = QGroupBox("其他选项")
        option_layout = QVBoxLayout(option_box)
        self.chk_video = QCheckBox("使用本地窗口视频流识别（无可用帧时自动回退到 MSS 截图）")
        self.chk_focus = QCheckBox("游戏窗口失去焦点时暂停键鼠操作")
        self.chk_resume = QCheckBox("启动时自动识别当前阶段（中断后从当前步骤继续，不重跑前面）")
        self.chk_combat_log = QCheckBox("在界面日志中显示战斗按键（默认关闭，避免刷屏）")
        self.chk_error_shot = QCheckBox("异常时自动保存游戏截图到 screenshots 目录")
        option_layout.addWidget(self.chk_video)
        option_layout.addWidget(self.chk_focus)
        option_layout.addWidget(self.chk_resume)
        option_layout.addWidget(self.chk_combat_log)
        option_layout.addWidget(self.chk_error_shot)
        layout.addWidget(option_box)

        ocr_box = QGroupBox("微信 OCR（文字类素材可不用模板，直接读文字）")
        ocr_form = QFormLayout(ocr_box)
        self.chk_ocr = QCheckBox("启用微信 OCR 文字识别")
        self.spn_ocr_interval = self._ms_spin(100, 5000, 100)
        self.txt_ocr_runtime = QLineEdit()
        self.txt_ocr_runtime.setPlaceholderText("留空则自动使用内置/已安装的微信 OCR 运行时")
        btn_ocr_dir = QPushButton("选择目录")
        btn_ocr_check = QPushButton("检测状态")
        btn_ocr_dir.clicked.connect(self._choose_ocr_dir)
        btn_ocr_check.clicked.connect(self.refresh_ocr_state)
        runtime_row = QHBoxLayout()
        runtime_row.addWidget(self.txt_ocr_runtime, 1)
        runtime_row.addWidget(btn_ocr_dir)
        runtime_row.addWidget(btn_ocr_check)
        runtime_widget = QWidget()
        runtime_widget.setLayout(runtime_row)
        self.lbl_ocr_state = QLabel("未检测")
        self.lbl_ocr_state.setObjectName("hintLabel")
        self.lbl_ocr_state.setWordWrap(True)
        ocr_form.addRow("全局开关：", self.chk_ocr)
        ocr_form.addRow("识别结果缓存间隔：", self.spn_ocr_interval)
        ocr_form.addRow("OCR 运行时目录：", runtime_widget)
        ocr_form.addRow("运行状态：", self.lbl_ocr_state)
        ocr_hint = QLabel(
            "说明：微信 OCR 用于识别画面文字（如「封魔台挑战仙官」「[100转证明]」）。"
            "文字类素材建议在「素材管理」把识别方式改为「微信 OCR」并填写目标文字；"
            "缓存间隔越大越省性能，越小响应越及时。"
        )
        ocr_hint.setObjectName("hintLabel")
        ocr_hint.setWordWrap(True)
        ocr_form.addRow(ocr_hint)
        layout.addWidget(ocr_box)

        hotkey_box = QGroupBox("全局快捷键（可自定义，如 F8、F9、ctrl+F10）")
        hotkey_form = QFormLayout(hotkey_box)
        self.txt_hk_start = QLineEdit()
        self.txt_hk_pause = QLineEdit()
        self.txt_hk_stop = QLineEdit()
        self.txt_hk_emergency = QLineEdit()
        hotkey_form.addRow("开始运行：", self.txt_hk_start)
        hotkey_form.addRow("暂停/继续：", self.txt_hk_pause)
        hotkey_form.addRow("停止运行：", self.txt_hk_stop)
        hotkey_form.addRow("紧急停止：", self.txt_hk_emergency)
        layout.addWidget(hotkey_box)

        buttons = QHBoxLayout()
        btn_save = QPushButton("保存设置")
        btn_reload = QPushButton("重新加载配置")
        btn_save.clicked.connect(self.save_settings)
        btn_reload.clicked.connect(self.reload_config)
        buttons.addStretch(1)
        buttons.addWidget(btn_save)
        buttons.addWidget(btn_reload)
        layout.addLayout(buttons)
        layout.addStretch(1)

        wrapper = QScrollArea()
        wrapper.setWidget(page)
        wrapper.setWidgetResizable(True)
        return wrapper

    def _build_assets_tab(self) -> QWidget:
        page = QWidget()
        layout = QHBoxLayout(page)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        self.tbl_assets = QTableWidget(0, 4)
        self.tbl_assets.setHorizontalHeaderLabels(["素材名称", "图片", "阈值", "状态"])
        self.tbl_assets.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.tbl_assets.verticalHeader().setVisible(False)
        self.tbl_assets.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_assets.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_assets.itemSelectionChanged.connect(self._on_asset_selected)
        splitter.addWidget(self.tbl_assets)

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        self.lbl_asset_title = QLabel("请选择左侧素材")
        self.lbl_asset_title.setStyleSheet("font-size:15px; font-weight:bold;")
        detail_layout.addWidget(self.lbl_asset_title)

        image_box = QGroupBox("模板图片（可配置多张，取相似度最高的一张）")
        image_layout = QVBoxLayout(image_box)
        self.lst_images = QListWidget()
        self.lst_images.setMaximumHeight(110)
        image_buttons = QHBoxLayout()
        btn_add_img = QPushButton("添加图片")
        btn_replace_img = QPushButton("更换图片")
        btn_remove_img = QPushButton("移除图片")
        btn_add_img.clicked.connect(lambda: self._choose_image(replace=False))
        btn_replace_img.clicked.connect(lambda: self._choose_image(replace=True))
        btn_remove_img.clicked.connect(self._remove_image)
        image_buttons.addWidget(btn_add_img)
        image_buttons.addWidget(btn_replace_img)
        image_buttons.addWidget(btn_remove_img)
        image_buttons.addStretch(1)
        self.lbl_preview = QLabel("图片预览")
        self.lbl_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_preview.setMinimumHeight(120)
        self.lbl_preview.setStyleSheet("border:1px dashed #bbbbbb; background:#fafafa;")
        image_layout.addWidget(self.lst_images)
        image_layout.addLayout(image_buttons)
        image_layout.addWidget(self.lbl_preview)
        detail_layout.addWidget(image_box)

        param_box = QGroupBox("识图与点击参数")
        param_form = QFormLayout(param_box)
        self.spn_threshold = QDoubleSpinBox()
        self.spn_threshold.setRange(0.30, 1.00)
        self.spn_threshold.setSingleStep(0.01)
        self.spn_threshold.setDecimals(2)
        self.chk_gray = QCheckBox("灰度匹配")

        roi_row = QHBoxLayout()
        self.spn_roi_x = QSpinBox()
        self.spn_roi_y = QSpinBox()
        self.spn_roi_w = QSpinBox()
        self.spn_roi_h = QSpinBox()
        for spin in (self.spn_roi_x, self.spn_roi_y, self.spn_roi_w, self.spn_roi_h):
            spin.setRange(0, 10000)
        self.btn_pick_roi = QPushButton("截图框选")
        self.btn_clear_roi = QPushButton("全窗口")
        self.btn_pick_roi.clicked.connect(self._pick_roi)
        self.btn_clear_roi.clicked.connect(self._clear_roi)
        roi_row.addWidget(QLabel("X"))
        roi_row.addWidget(self.spn_roi_x)
        roi_row.addWidget(QLabel("Y"))
        roi_row.addWidget(self.spn_roi_y)
        roi_row.addWidget(QLabel("宽"))
        roi_row.addWidget(self.spn_roi_w)
        roi_row.addWidget(QLabel("高"))
        roi_row.addWidget(self.spn_roi_h)
        roi_row.addWidget(self.btn_pick_roi)
        roi_row.addWidget(self.btn_clear_roi)
        roi_widget = QWidget()
        roi_widget.setLayout(roi_row)

        self.spn_offset_x = QSpinBox()
        self.spn_offset_y = QSpinBox()
        for spin in (self.spn_offset_x, self.spn_offset_y):
            spin.setRange(-2000, 2000)
        offset_row = QHBoxLayout()
        offset_row.addWidget(QLabel("X"))
        offset_row.addWidget(self.spn_offset_x)
        offset_row.addWidget(QLabel("Y"))
        offset_row.addWidget(self.spn_offset_y)
        offset_row.addStretch(1)
        offset_widget = QWidget()
        offset_widget.setLayout(offset_row)

        self.cmb_click_type = QComboBox()
        for label, value in CLICK_TYPES:
            self.cmb_click_type.addItem(label, value)
        self.spn_click_wait = self._ms_spin(0, 60000, 100)
        self.spn_interval = self._ms_spin(20, 10000, 20)
        self.spn_timeout = self._ms_spin(0, 600000, 500)
        self.spn_asset_retry = QSpinBox()
        self.spn_asset_retry.setRange(0, 20)

        self.cmb_method = QComboBox()
        self.cmb_method.addItem("模板匹配", "template")
        self.cmb_method.addItem("微信 OCR 文字识别", "ocr")
        self.cmb_method.currentIndexChanged.connect(self._update_method_state)
        self.txt_ocr_text = QLineEdit()
        self.txt_ocr_text.setPlaceholderText("例如：封魔台挑战仙官、100转证明")
        self.cmb_ocr_match = QComboBox()
        self.cmb_ocr_match.addItem("模糊匹配", "fuzzy")
        self.cmb_ocr_match.addItem("包含", "contains")
        self.cmb_ocr_match.addItem("完全一致", "equals")
        self.cmb_ocr_match.addItem("正则表达式", "regex")
        self.spn_ocr_fuzzy = QDoubleSpinBox()
        self.spn_ocr_fuzzy.setRange(0.30, 1.00)
        self.spn_ocr_fuzzy.setSingleStep(0.05)
        self.spn_ocr_fuzzy.setDecimals(2)

        param_form.addRow("识别方式：", self.cmb_method)
        param_form.addRow("OCR 目标文字：", self.txt_ocr_text)
        param_form.addRow("文字匹配方式：", self.cmb_ocr_match)
        param_form.addRow("模糊匹配阈值：", self.spn_ocr_fuzzy)
        param_form.addRow("匹配相似度阈值：", self.spn_threshold)
        param_form.addRow("灰度匹配：", self.chk_gray)
        param_form.addRow("识图搜索范围：", roi_widget)
        param_form.addRow("点击偏移量：", offset_widget)
        param_form.addRow("点击方式：", self.cmb_click_type)
        param_form.addRow("点击后等待：", self.spn_click_wait)
        param_form.addRow("识图间隔：", self.spn_interval)
        param_form.addRow("识图超时：", self.spn_timeout)
        param_form.addRow("最大重试次数：", self.spn_asset_retry)
        detail_layout.addWidget(param_box)

        asset_buttons = QHBoxLayout()
        btn_test = QPushButton("测试识图")
        btn_save_asset = QPushButton("保存素材设置")
        btn_test.clicked.connect(self.test_asset)
        btn_save_asset.clicked.connect(self.save_asset)
        asset_buttons.addStretch(1)
        asset_buttons.addWidget(btn_test)
        asset_buttons.addWidget(btn_save_asset)
        detail_layout.addLayout(asset_buttons)

        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        layout.addWidget(splitter)
        return page

    def _build_log_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        toolbar = QHBoxLayout()
        self.chk_log_combat = QCheckBox("显示战斗按键日志")
        self.chk_log_combat.toggled.connect(self._toggle_combat_log)
        self.chk_log_autoscroll = QCheckBox("自动滚动")
        self.chk_log_autoscroll.setChecked(True)
        btn_clear = QPushButton("清空日志")
        btn_clear.clicked.connect(lambda: self.txt_log.clear())
        toolbar.addWidget(self.chk_log_combat)
        toolbar.addWidget(self.chk_log_autoscroll)
        toolbar.addStretch(1)
        toolbar.addWidget(btn_clear)

        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMaximumBlockCount(3000)
        layout.addLayout(toolbar)
        layout.addWidget(self.txt_log, 1)
        return page

    # ---------------- 工具 ----------------
    @staticmethod
    def _ms_spin(minimum: int, maximum: int, step: int) -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(minimum, maximum)
        spin.setSingleStep(step)
        spin.setSuffix(" 毫秒")
        return spin

    def _update_method_state(self) -> None:
        is_ocr = (self.cmb_method.currentData() or "template") == "ocr"
        for widget in (self.txt_ocr_text, self.cmb_ocr_match, self.spn_ocr_fuzzy):
            widget.setEnabled(is_ocr)
        self.spn_ocr_fuzzy.setEnabled(is_ocr and self.cmb_ocr_match.currentData() == "fuzzy")

    def _choose_ocr_dir(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, "选择包含 WeChatOCR.exe 的运行时目录", str(ROOT)
        )
        if not directory:
            return
        self.txt_ocr_runtime.setText(directory)
        self.collect_settings()
        self.runner.apply_settings()
        self.refresh_ocr_state()

    def refresh_ocr_state(self) -> None:
        engine = self.runner.ocr_engine
        if not self.config.settings.ocr_enabled:
            self.lbl_ocr_state.setText(f"已关闭全局 OCR（{engine.status_text()}）")
            return
        if not engine.ready:
            engine.start()
        self.lbl_ocr_state.setText(engine.status_text())

    def _connect_signals(self) -> None:
        self.btn_start.clicked.connect(self.start_run)
        self.btn_pause.clicked.connect(self.pause_run)
        self.btn_resume.clicked.connect(self.resume_run)
        self.btn_stop.clicked.connect(self.stop_run)
        self.btn_emergency.clicked.connect(self.emergency_stop)
        self.cmb_window.currentIndexChanged.connect(self._on_window_changed)
        self.sig_log.connect(self._append_log)
        self.sig_stage.connect(self._on_stage)
        self.sig_status.connect(self._on_status)
        self.sig_hotkey.connect(self._on_hotkey)

    # ---------------- 窗口 ----------------
    def refresh_windows(self) -> None:
        current = self.cmb_window.currentData()
        self.windows = window_manager.list_windows()
        self.cmb_window.blockSignals(True)
        self.cmb_window.clear()
        for info in self.windows:
            self.cmb_window.addItem(info.label(), info.hwnd)
        self.cmb_window.blockSignals(False)
        if current:
            index = self.cmb_window.findData(current)
            if index >= 0:
                self.cmb_window.setCurrentIndex(index)
        self.logger.info("已刷新窗口列表，共 %d 个候选窗口", len(self.windows))
        self._on_window_changed()

    def _on_window_changed(self) -> None:
        hwnd = self.cmb_window.currentData()
        if not hwnd:
            self.lbl_window_info.setText("未选择窗口")
            return
        try:
            info = window_manager.get_window_info(hwnd)
        except Exception:
            self.lbl_window_info.setText("窗口已失效")
            return
        self.lbl_window_info.setText(
            f"客户区 {info.width}x{info.height}　位置 ({info.origin_x},{info.origin_y})"
        )

    # ---------------- 运行控制 ----------------
    def start_run(self) -> None:
        hwnd = self.cmb_window.currentData()
        if not hwnd:
            QMessageBox.warning(self, "提示", "请先选择游戏窗口并点击「刷新窗口」")
            return
        self.save_settings(silent=True)
        if self.runner.start(hwnd):
            window_manager.focus_window(hwnd)
            self.showMinimized()
            self._on_status("运行中")

    def pause_run(self) -> None:
        self.runner.pause()

    def resume_run(self) -> None:
        self.runner.resume()

    def stop_run(self) -> None:
        self.runner.stop()

    def emergency_stop(self) -> None:
        self.runner.emergency_stop()

    def _on_hotkey(self, action: str) -> None:
        if action == "start":
            self.start_run()
        elif action == "pause":
            if self.runner.paused:
                self.resume_run()
            else:
                self.pause_run()
        elif action == "stop":
            self.stop_run()
        elif action == "emergency":
            self.emergency_stop()

    def _on_stage(self, text: str) -> None:
        self.lbl_stage.setText(text)

    def _on_status(self, text: str) -> None:
        self.lbl_status.setText(text)
        # 运行中已最小化，结束后自动还原窗口，方便查看结果
        if text != "运行中" and self.isMinimized():
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _refresh_status(self) -> None:
        stats = self.runner.stats
        self.lbl_elapsed.setText(_fmt_seconds(stats.elapsed))
        self.lbl_success.setText(str(stats.success))
        self.lbl_fail.setText(str(stats.fail))
        self.lbl_avg.setText(f"{stats.avg_duration:.1f} 秒")
        running = self.runner.running
        paused = self.runner.paused
        self.btn_start.setEnabled(not running)
        self.btn_pause.setEnabled(running and not paused)
        self.btn_resume.setEnabled(running and paused)
        self.btn_stop.setEnabled(running)

    # ---------------- 参数设置 ----------------
    def load_settings_to_ui(self) -> None:
        settings = self.config.settings
        index = self.cmb_mode.findData(settings.run_mode)
        self.cmb_mode.setCurrentIndex(index if index >= 0 else 0)
        self.spn_count.setValue(settings.run_count)
        self.spn_round_wait.setValue(settings.round_wait_ms)
        self.spn_tab.setValue(settings.tab_interval_ms)
        self.spn_skill.setValue(settings.skill_interval_ms)
        self.txt_skill_keys.setText(",".join(settings.skill_keys))
        self.txt_z_key.setText(settings.z_key)
        self.spn_z.setValue(settings.z_interval_ms)
        self.spn_hold.setValue(settings.key_hold_ms)
        self.txt_teleport_key.setText(settings.teleport_key)
        self.spn_check.setValue(settings.battle_check_interval_ms)
        self.spn_battle_timeout.setValue(settings.battle_timeout_ms)
        self.spn_map_timeout.setValue(settings.map_load_timeout_ms)
        self.spn_npc_timeout.setValue(settings.npc_find_timeout_ms)
        self.spn_retry.setValue(settings.max_retry)
        self.chk_video.setChecked(settings.video_stream)
        self.chk_focus.setChecked(settings.respect_focus)
        self.chk_resume.setChecked(settings.auto_resume)
        self.chk_combat_log.setChecked(settings.log_combat_keys)
        self.chk_log_combat.setChecked(settings.log_combat_keys)
        self.chk_error_shot.setChecked(settings.save_error_screenshot)
        self.chk_ocr.setChecked(settings.ocr_enabled)
        self.spn_ocr_interval.setValue(settings.ocr_interval_ms)
        self.txt_ocr_runtime.setText(settings.ocr_runtime_dir)
        self.txt_hk_start.setText(settings.hotkey_start)
        self.txt_hk_pause.setText(settings.hotkey_pause)
        self.txt_hk_stop.setText(settings.hotkey_stop)
        self.txt_hk_emergency.setText(settings.hotkey_emergency)

        npc_point = settings.npc_click_point or {}
        self.spn_npc_x.setValue(int(npc_point.get("x", 0)))
        self.spn_npc_y.setValue(int(npc_point.get("y", 0)))
        self.spn_npc_delay.setValue(int(npc_point.get("delay_ms", 1500)))
        combat_point = settings.combat_click_point or {}
        self.spn_combat_x.setValue(int(combat_point.get("x", 0)))
        self.spn_combat_y.setValue(int(combat_point.get("y", 0)))
        self.spn_combat_delay.setValue(int(combat_point.get("delay_ms", 1200)))

    def collect_settings(self) -> Settings:
        settings = self.config.settings
        settings.run_mode = self.cmb_mode.currentData() or "single"
        settings.run_count = self.spn_count.value()
        settings.round_wait_ms = self.spn_round_wait.value()
        settings.tab_interval_ms = self.spn_tab.value()
        settings.skill_interval_ms = self.spn_skill.value()
        settings.skill_keys = [
            key.strip() for key in self.txt_skill_keys.text().replace("，", ",").split(",") if key.strip()
        ] or ["1", "2", "3", "4"]
        settings.z_key = (self.txt_z_key.text().strip() or "z")
        settings.z_interval_ms = self.spn_z.value()
        settings.key_hold_ms = self.spn_hold.value()
        settings.teleport_key = (self.txt_teleport_key.text().strip() or "0")
        settings.battle_check_interval_ms = self.spn_check.value()
        settings.battle_timeout_ms = self.spn_battle_timeout.value()
        settings.map_load_timeout_ms = self.spn_map_timeout.value()
        settings.npc_find_timeout_ms = self.spn_npc_timeout.value()
        settings.max_retry = self.spn_retry.value()
        settings.video_stream = self.chk_video.isChecked()
        settings.respect_focus = self.chk_focus.isChecked()
        settings.auto_resume = self.chk_resume.isChecked()
        settings.log_combat_keys = self.chk_combat_log.isChecked()
        settings.save_error_screenshot = self.chk_error_shot.isChecked()
        settings.ocr_enabled = self.chk_ocr.isChecked()
        settings.ocr_interval_ms = self.spn_ocr_interval.value()
        settings.ocr_runtime_dir = self.txt_ocr_runtime.text().strip()
        settings.hotkey_start = self.txt_hk_start.text().strip() or "F8"
        settings.hotkey_pause = self.txt_hk_pause.text().strip() or "F9"
        settings.hotkey_stop = self.txt_hk_stop.text().strip() or "F10"
        settings.hotkey_emergency = self.txt_hk_emergency.text().strip() or "F11"
        settings.npc_click_point = {
            "x": self.spn_npc_x.value(),
            "y": self.spn_npc_y.value(),
            "delay_ms": self.spn_npc_delay.value(),
        }
        settings.combat_click_point = {
            "x": self.spn_combat_x.value(),
            "y": self.spn_combat_y.value(),
            "delay_ms": self.spn_combat_delay.value(),
        }
        return settings

    def save_settings(self, silent: bool = False) -> None:
        self.collect_settings()
        self.runner.handler.max_retry = self.config.settings.max_retry
        self.runner.handler.save_screenshot = self.config.settings.save_error_screenshot
        self.config.save()
        self.runner.apply_settings()
        self._restart_hotkeys()
        self.logger.info("设置已保存")
        if not silent:
            QMessageBox.information(self, "已保存", "参数已保存到 config/config.json")

    def reload_config(self) -> None:
        self.config = AppConfig.load()
        self.runner.config = self.config
        self.load_settings_to_ui()
        self.reload_asset_table()
        self.logger.info("配置文件已重新加载（如需生效请重新开始任务）")

    def _restart_hotkeys(self) -> None:
        self.hotkeys.stop()
        self.hotkeys = HotkeyManager(
            {
                "start": self.config.settings.hotkey_start,
                "pause": self.config.settings.hotkey_pause,
                "stop": self.config.settings.hotkey_stop,
                "emergency": self.config.settings.hotkey_emergency,
            },
            {
                "start": lambda: self.sig_hotkey.emit("start"),
                "pause": lambda: self.sig_hotkey.emit("pause"),
                "stop": lambda: self.sig_hotkey.emit("stop"),
                "emergency": lambda: self.sig_hotkey.emit("emergency"),
            },
            self.logger,
        )
        self.hotkeys.start()

    def _resolve_target_window(self) -> int:
        """取得目标窗口：优先下拉框选中项，未选中则自动猜一个并写日志。"""
        hwnd = self.cmb_window.currentData()
        if hwnd:
            return int(hwnd)
        info = window_manager.guess_game_window()
        if info is None:
            self._alert("未找到游戏窗口", "请先把游戏切换成窗口化运行，然后点「刷新窗口」并选中游戏窗口。")
            return 0
        index = self.cmb_window.findData(info.hwnd)
        if index >= 0:
            self.cmb_window.setCurrentIndex(index)
        self.logger.warning("未手动选择窗口，已自动使用：%s", info.label())
        self._alert("已自动选择窗口", f"未手动选择，已自动使用：\n{info.label()}\n\n如果不对，请在控制面板下拉框中手动选择。")
        return info.hwnd

    def _alert(self, title: str, text: str) -> None:
        """提示框强制置顶，避免弹在游戏窗口后面看不见。"""
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(text)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        box.raise_()
        box.activateWindow()
        box.exec()

    def _capture_preview(self, hwnd: int) -> CaptureResult:
        with self.runner.capturer.session(hwnd, self.chk_video.isChecked()):
            return self.runner.capturer.capture(hwnd)

    def _pick_point(self, target: str) -> None:
        """抓取流程坐标：截取游戏画面，点一下记录客户区坐标。"""
        self.raise_()
        self.activateWindow()
        hwnd = self._resolve_target_window()
        if not hwnd:
            return
        self.logger.info("开始抓取坐标（目标窗口 hwnd=%s）", hwnd)
        # 截图前先把自己隐藏并把游戏切到前台，否则抓到的画面会被本软件窗口挡住
        window_manager.focus_window(hwnd)
        self.hide()
        QApplication.processEvents()
        time.sleep(0.35)
        try:
            capture = self._capture_preview(hwnd)
        except Exception as exc:
            self.show()
            self.logger.error("抓取坐标失败：截图异常 %s", exc)
            self._alert("截图失败", str(exc))
            return
        self.show()
        self.raise_()
        self.activateWindow()
        if float(capture.image.std()) < 3.0:
            self.logger.error("抓取坐标失败：截图几乎全黑，游戏可能处于全屏独占或被遮挡")
            self._alert(
                "截图全黑",
                "截图里几乎没有画面内容。\n\n"
                "常见原因：\n"
                "1. 游戏是全屏独占模式 → 请改为窗口化（1920x1080）\n"
                "2. 游戏窗口被最小化或被其它窗口完全遮挡\n"
                "3. 游戏以管理员权限运行而本软件不是 → 两者权限改为一致",
            )
            return
        title = "NPC 旁边" if target == "npc" else "刷怪点"
        dialog = CoordinatePickerDialog(capture.image, title, self)
        dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        dialog.raise_()
        dialog.activateWindow()
        self.logger.info("已弹出坐标抓取窗口（目标：%s）", title)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.point:
            self.logger.info("已取消坐标抓取")
            return
        x, y = dialog.point
        if target == "npc":
            self.spn_npc_x.setValue(x)
            self.spn_npc_y.setValue(y)
        else:
            self.spn_combat_x.setValue(x)
            self.spn_combat_y.setValue(y)
        self.collect_settings()
        self.config.save()
        self.logger.info("已记录「%s」坐标：(%d, %d)", title, x, y)

    def _test_click(self, target: str) -> None:
        """按当前坐标点一下，用于确认坐标是否正确。"""
        hwnd = self._resolve_target_window()
        if not hwnd:
            return
        if target == "npc":
            x, y = self.spn_npc_x.value(), self.spn_npc_y.value()
            label = "NPC 旁边"
        else:
            x, y = self.spn_combat_x.value(), self.spn_combat_y.value()
            label = "刷怪点"
        if x <= 0 and y <= 0:
            self._alert("提示", f"尚未设置「{label}」坐标，请先点「抓取坐标」")
            return
        window_manager.focus_window(hwnd)
        self.hide()
        QApplication.processEvents()
        time.sleep(0.35)
        try:
            if not window_manager.is_foreground(hwnd):
                self._alert("测试点击失败", "游戏窗口未激活")
                return
            info = window_manager.get_window_info(hwnd)
            if not (0 <= x < info.width and 0 <= y < info.height):
                self._alert("测试点击失败", "坐标超出当前客户区，请重新抓取")
                return
            screen_x, screen_y = info.to_screen(x, y)
            self.runner.input_ctrl.click(screen_x, screen_y, "left")
        except Exception as exc:
            self._alert("测试点击失败", str(exc))
            return
        finally:
            self.show()
            self.raise_()
            self.activateWindow()
        self.logger.info("测试点击「%s」客户区(%d,%d) 屏幕(%d,%d)", label, x, y, screen_x, screen_y)

    # ---------------- 素材管理 ----------------
    def reload_asset_table(self) -> None:
        assets = self.config.assets
        self.tbl_assets.blockSignals(True)
        self.tbl_assets.setRowCount(len(assets))
        for row, asset in enumerate(assets):
            missing = not asset.is_available()
            if asset.method == "ocr":
                state = "OCR" if asset.ocr_text.strip() else "OCR 未配置文字"
            else:
                state = "缺失" if missing else ("未配置" if not asset.images else "模板")
            values = [
                asset.name,
                asset.images[0] if asset.images else "",
                f"{asset.threshold:.2f}",
                state,
            ]
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                if missing:
                    item.setForeground(Qt.GlobalColor.red)
                self.tbl_assets.setItem(row, col, item)
        self.tbl_assets.blockSignals(False)
        if assets:
            row = 0
            if self.current_asset_key:
                for index, asset in enumerate(assets):
                    if asset.key == self.current_asset_key:
                        row = index
                        break
            self.tbl_assets.selectRow(row)
            self._on_asset_selected()

    def _current_asset(self) -> AssetConfig | None:
        row = self.tbl_assets.currentRow()
        if row < 0 or row >= len(self.config.assets):
            return None
        return self.config.assets[row]

    def _form_asset(self) -> AssetConfig | None:
        """右侧表单当前编辑的素材（与表格选中行解耦，避免切换行时串值）。"""
        if not self._form_asset_key:
            return None
        return self.config.asset_map().get(self._form_asset_key)

    def _on_asset_selected(self) -> None:
        self._apply_asset_form()
        asset = self._current_asset()
        if asset is None:
            self.lbl_asset_title.setText("请选择左侧素材")
            return
        self.current_asset_key = asset.key
        self._form_asset_key = asset.key
        self.lbl_asset_title.setText(f"{asset.name}（{asset.key}）")
        method_index = self.cmb_method.findData(asset.method)
        self.cmb_method.setCurrentIndex(method_index if method_index >= 0 else 0)
        self.txt_ocr_text.setText(asset.ocr_text)
        match_index = self.cmb_ocr_match.findData(asset.ocr_match)
        self.cmb_ocr_match.setCurrentIndex(match_index if match_index >= 0 else 0)
        self.spn_ocr_fuzzy.setValue(asset.ocr_fuzzy)
        self._update_method_state()
        self.spn_threshold.setValue(asset.threshold)
        self.chk_gray.setChecked(asset.grayscale)
        if asset.roi and len(asset.roi) == 4:
            self.spn_roi_x.setValue(asset.roi[0])
            self.spn_roi_y.setValue(asset.roi[1])
            self.spn_roi_w.setValue(asset.roi[2])
            self.spn_roi_h.setValue(asset.roi[3])
        else:
            for spin in (self.spn_roi_x, self.spn_roi_y, self.spn_roi_w, self.spn_roi_h):
                spin.setValue(0)
        self.spn_offset_x.setValue(asset.offset_x)
        self.spn_offset_y.setValue(asset.offset_y)
        index = self.cmb_click_type.findData(asset.click_type)
        self.cmb_click_type.setCurrentIndex(index if index >= 0 else 0)
        self.spn_click_wait.setValue(asset.click_wait_ms)
        self.spn_interval.setValue(asset.interval_ms)
        self.spn_timeout.setValue(asset.timeout_ms)
        self.spn_asset_retry.setValue(asset.max_retry)
        self.lst_images.clear()
        for name in asset.images:
            exist = (IMAGES_DIR / name).is_file()
            self.lst_images.addItem(name if exist else f"{name}（缺失）")
        self._update_preview()

    def _apply_asset_form(self) -> None:
        asset = self._form_asset()
        if asset is None:
            return
        asset.method = self.cmb_method.currentData() or "template"
        asset.ocr_text = self.txt_ocr_text.text().strip()
        asset.ocr_match = self.cmb_ocr_match.currentData() or "fuzzy"
        asset.ocr_fuzzy = round(self.spn_ocr_fuzzy.value(), 2)
        asset.threshold = round(self.spn_threshold.value(), 2)
        asset.grayscale = self.chk_gray.isChecked()
        roi = [
            self.spn_roi_x.value(),
            self.spn_roi_y.value(),
            self.spn_roi_w.value(),
            self.spn_roi_h.value(),
        ]
        asset.roi = roi if roi[2] > 0 and roi[3] > 0 else None
        asset.offset_x = self.spn_offset_x.value()
        asset.offset_y = self.spn_offset_y.value()
        asset.click_type = self.cmb_click_type.currentData() or "left"
        asset.click_wait_ms = self.spn_click_wait.value()
        asset.interval_ms = self.spn_interval.value()
        asset.timeout_ms = self.spn_timeout.value()
        asset.max_retry = self.spn_asset_retry.value()

    def _update_preview(self) -> None:
        item = self.lst_images.currentItem()
        asset = self._form_asset()
        name = item.text().replace("（缺失）", "") if item else (
            asset.images[0] if asset and asset.images else ""
        )
        path = IMAGES_DIR / name if name else None
        if path and path.is_file():
            pixmap = QPixmap(str(path))
            self.lbl_preview.setPixmap(
                pixmap.scaled(
                    self.lbl_preview.width() or 320,
                    self.lbl_preview.height() or 140,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        else:
            self.lbl_preview.setPixmap(QPixmap())
            self.lbl_preview.setText("图片缺失")

    def _choose_image(self, replace: bool) -> None:
        asset = self._form_asset()
        if asset is None:
            return
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择模板图片（可多选）", str(IMAGES_DIR), "图片文件 (*.png *.jpg *.bmp)"
        )
        if not files:
            return
        names: list[str] = []
        for path in files:
            target = IMAGES_DIR / Path(path).name
            if target != Path(path):
                try:
                    shutil.copy2(path, target)
                except OSError as exc:
                    QMessageBox.warning(self, "复制失败", f"{path}\n{exc}")
                    continue
            names.append(target.name)
        if not names:
            return
        if replace:
            asset.images = names
            self.logger.info("素材「%s」模板已更换为 %s", asset.name, "、".join(names))
        else:
            for name in names:
                if name not in asset.images:
                    asset.images.append(name)
            self.logger.info("素材「%s」已添加模板 %s", asset.name, "、".join(names))
        self.config.save()
        self.reload_asset_table()
        self._on_asset_selected()

    def _remove_image(self) -> None:
        asset = self._form_asset()
        if asset is None or self.lst_images.currentRow() < 0:
            return
        name = self.lst_images.currentItem().text().replace("（缺失）", "")
        if name in asset.images:
            asset.images.remove(name)
            self.config.save()
            self.reload_asset_table()
            self._on_asset_selected()

    def _pick_roi(self) -> None:
        asset = self._form_asset()
        hwnd = self.cmb_window.currentData()
        if asset is None:
            return
        if not hwnd:
            QMessageBox.warning(self, "提示", "请先选择游戏窗口")
            return
        try:
            capture = self._capture_preview(hwnd)
        except Exception as exc:
            QMessageBox.warning(self, "截图失败", str(exc))
            return
        dialog = RoiSelectorDialog(capture.image, self)
        if dialog.exec() == RoiSelectorDialog.DialogCode.Accepted and dialog.roi:
            roi = dialog.roi
            self.spn_roi_x.setValue(roi[0])
            self.spn_roi_y.setValue(roi[1])
            self.spn_roi_w.setValue(roi[2])
            self.spn_roi_h.setValue(roi[3])
            self._apply_asset_form()
            self.config.save()
            self.logger.info("素材「%s」识图范围已设置为 %s", asset.name, roi)

    def _clear_roi(self) -> None:
        for spin in (self.spn_roi_x, self.spn_roi_y, self.spn_roi_w, self.spn_roi_h):
            spin.setValue(0)
        asset = self._form_asset()
        if asset is not None:
            asset.roi = None
            self.config.save()
            self.logger.info("素材「%s」识图范围已恢复为全窗口", asset.name)

    def save_asset(self) -> None:
        self._apply_asset_form()
        self.config.save()
        self.reload_asset_table()
        self.logger.info("素材设置已保存")
        QMessageBox.information(self, "已保存", "素材参数已保存到 config/config.json")

    def test_asset(self) -> None:
        self._apply_asset_form()
        asset = self._form_asset() or self._current_asset()
        hwnd = self.cmb_window.currentData()
        if asset is None:
            return
        if not hwnd:
            QMessageBox.warning(self, "提示", "请先选择游戏窗口")
            return
        self.config.save()
        with self.runner.capturer.session(hwnd, self.chk_video.isChecked()):
            dialog = ImageTestDialog(
                hwnd,
                asset,
                self.runner.capturer,
                self.matcher,
                self.runner.ocr_engine,
                self.config.settings.ocr_enabled,
                self,
            )
            dialog.exec()

    # ---------------- 日志 ----------------
    def _log_sink(self, text: str, level: int) -> None:  # noqa: ANN001
        self.sig_log.emit(text)

    def _append_log(self, text: str) -> None:
        self.txt_log.appendPlainText(text)
        if self.chk_log_autoscroll.isChecked():
            self.txt_log.verticalScrollBar().setValue(self.txt_log.verticalScrollBar().maximum())

    def _toggle_combat_log(self, checked: bool) -> None:
        set_show_combat(checked)
        self.config.settings.log_combat_keys = checked
        self.chk_combat_log.setChecked(checked)

    # ---------------- 关闭 ----------------
    def closeEvent(self, event) -> None:  # noqa: ANN001
        self.timer.stop()
        self.hotkeys.stop()
        remove_gui_sink(self._log_sink)
        self.runner.shutdown()
        try:
            self._apply_asset_form()
            self.collect_settings()
            self.config.save()
        except Exception:
            pass
        event.accept()
