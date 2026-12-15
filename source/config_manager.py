"""配置与素材参数管理。

- 全部参数保存在 config/config.json，可在界面修改并保存/重新加载。
- 单个识图素材拥有独立的阈值、ROI、点击偏移、重试、等待时间等参数。
- 字段缺失时自动用默认值补齐，旧配置文件不会导致程序启动失败。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from app_paths import CONFIG_FILE, IMAGES_DIR, ensure_dirs

DEFAULT_THRESHOLD = 0.85


@dataclass
class AssetConfig:
    """单个识图素材的配置。"""

    key: str
    name: str
    images: list[str] = field(default_factory=list)
    method: str = "template"  # template = 模板匹配；ocr = 微信文字识别
    threshold: float = DEFAULT_THRESHOLD
    grayscale: bool = False
    roi: list[int] | None = None  # [x, y, w, h]，游戏客户区坐标，None 表示全窗口
    offset_x: int = 0
    offset_y: int = 0
    click_type: str = "left"  # left / double / right
    click_wait_ms: int = 600
    interval_ms: int = 200
    timeout_ms: int = 10000
    max_retry: int = 3
    ocr_text: str = ""  # OCR 目标文字
    ocr_match: str = "fuzzy"  # contains / equals / regex / fuzzy
    ocr_fuzzy: float = 0.75
    template_fallback: bool = False  # OCR 没命中时，是否再用 images 里的模板兜底匹配

    @property
    def existing_images(self) -> list[str]:
        return [name for name in self.images if (IMAGES_DIR / name).is_file()]

    def is_available(self) -> bool:
        if self.method == "ocr":
            return bool(self.ocr_text.strip())
        return bool(self.existing_images)

    def missing_images(self) -> list[str]:
        return [name for name in self.images if not (IMAGES_DIR / name).is_file()]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AssetConfig":
        known = {f.name for f in fields(cls)}
        payload = {k: v for k, v in data.items() if k in known}
        payload.setdefault("key", "unknown")
        payload.setdefault("name", payload["key"])
        return cls(**payload)


@dataclass
class Settings:
    """全局运行参数。"""

    run_mode: str = "single"  # single / count / infinite
    run_count: int = 1
    round_wait_ms: int = 5000

    tab_interval_ms: int = 1000
    skill_interval_ms: int = 200
    skill_keys: list[str] = field(default_factory=lambda: ["4", "3", "2", "1"])
    z_key: str = "z"
    z_interval_ms: int = 100
    key_hold_ms: int = 30
    teleport_key: str = "0"

    battle_check_interval_ms: int = 300
    battle_timeout_ms: int = 1800000
    map_load_timeout_ms: int = 30000
    npc_find_timeout_ms: int = 30000
    max_retry: int = 3

    video_stream: bool = True
    respect_focus: bool = True
    auto_resume: bool = True
    log_combat_keys: bool = False
    save_error_screenshot: bool = True

    ocr_enabled: bool = True
    ocr_runtime_dir: str = ""
    ocr_interval_ms: int = 500

    hotkey_start: str = "F8"
    hotkey_pause: str = "F9"
    hotkey_stop: str = "F10"
    hotkey_emergency: str = "F11"

    # 流程坐标：进入副本后先点 NPC 旁边，再点刷怪点（客户区像素，x、y 均为 0 表示未设置）
    npc_click_point: dict[str, Any] = field(
        default_factory=lambda: {"x": 0, "y": 0, "delay_ms": 1500}
    )
    combat_click_point: dict[str, Any] = field(
        default_factory=lambda: {"x": 0, "y": 0, "delay_ms": 1200}
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Settings":
        known = {f.name for f in fields(cls)}
        payload = {k: v for k, v in data.items() if k in known}
        return cls(**payload)


def default_assets() -> list[AssetConfig]:
    """按需求文档给出的素材清单建立默认配置。"""
    return [
        AssetConfig("menu", "右上角功能图标", ["01_menu.png"], timeout_ms=8000),
        AssetConfig("dungeon", "转生副本选项", ["02_dungeon.png"], click_wait_ms=800),
        AssetConfig("enter", "进入按钮", ["03_enter.png"], click_wait_ms=1500),
        AssetConfig("map", "副本地图特征", ["04_map.png"], timeout_ms=30000),
        AssetConfig(
            "npc", "封魔台挑战仙官", ["05_npc_name.png"], offset_y=40, timeout_ms=60000,
            method="ocr", ocr_text="魔台|挑战仙|挑战官", ocr_match="contains", ocr_fuzzy=0.7,
            threshold=0.72, grayscale=True, template_fallback=True,
        ),
        AssetConfig(
            "start", "全部就绪，开启挑战", ["06_start.png"], click_wait_ms=1200,
            method="ocr", ocr_text="全部就绪", ocr_match="fuzzy", ocr_fuzzy=0.75,
        ),
        AssetConfig(
            "battle", "战斗开始标志", ["07_battle.png"], timeout_ms=10000,
            method="ocr", ocr_text="挑战已开始", ocr_match="fuzzy", ocr_fuzzy=0.75,
        ),
        AssetConfig(
            "finish", "副本结束提示", ["08_finish.png"], threshold=0.8, timeout_ms=0,
            method="ocr", ocr_text="本场挑战完成", ocr_match="contains", ocr_fuzzy=0.9,
        ),
        AssetConfig("teleport", "传送界面特征", ["09_teleport.png"], timeout_ms=10000),
        # 画面右上角常驻地名「桃源村【VIP】」，roi 限定到面板左侧列表，避免误点地名
        AssetConfig(
            "vip", "桃源村【VIP】", ["10_vip.png"], click_wait_ms=500,
            roi=[20, 320, 420, 420],
            method="ocr", ocr_text="桃源村", ocr_match="contains", ocr_fuzzy=0.9,
            threshold=0.72, grayscale=True, template_fallback=True,
        ),
        AssetConfig(
            "depart", "出发按钮", ["11_depart.png"], click_wait_ms=1500,
            roi=[20, 730, 420, 60],
            method="ocr", ocr_text="出发", ocr_match="contains", ocr_fuzzy=0.9,
            threshold=0.70, grayscale=True, template_fallback=True,
        ),
        AssetConfig("home", "桃源村地图特征", ["12_home.png"], timeout_ms=30000),
        AssetConfig("boss", "BOSS 目标框", ["boss名称.png"], threshold=0.8, timeout_ms=0),
    ]


@dataclass
class AppConfig:
    settings: Settings = field(default_factory=Settings)
    assets: list[AssetConfig] = field(default_factory=default_assets)

    def asset_map(self) -> dict[str, AssetConfig]:
        return {asset.key: asset for asset in self.assets}

    def get(self, key: str) -> AssetConfig | None:
        return self.asset_map().get(key)

    def to_dict(self) -> dict[str, Any]:
        return {
            "settings": self.settings.to_dict(),
            "assets": [asset.to_dict() for asset in self.assets],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        settings = Settings.from_dict(data.get("settings", {}) or {})
        stored = {item.get("key"): item for item in data.get("assets", []) or [] if isinstance(item, dict)}
        assets: list[AssetConfig] = []
        # 旧配置文件缺少新增字段时，用默认素材的取值补齐（例如识别方式与 OCR 文字）
        migrate_fields = ("method", "ocr_text", "ocr_match", "ocr_fuzzy", "template_fallback")
        for default in default_assets():
            merged = stored.get(default.key)
            if not merged:
                assets.append(default)
                continue
            asset = AssetConfig.from_dict(merged)
            asset.key = default.key
            if not asset.name:
                asset.name = default.name
            for field_name in migrate_fields:
                if field_name not in merged:
                    setattr(asset, field_name, getattr(default, field_name))
            assets.append(asset)
        return cls(settings=settings, assets=assets)

    def save(self, path: Path | None = None) -> Path:
        ensure_dirs()
        target = path or CONFIG_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(target)
        return target

    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        ensure_dirs()
        target = path or CONFIG_FILE
        if not target.is_file():
            config = cls()
            config.save(target)
            return config
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            config = cls()
            config.save(target)
            return config
        return cls.from_dict(data)
