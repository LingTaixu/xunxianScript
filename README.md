# 寻仙自动副本助手（xunxian）

> 本文说明现有实现。需求和视频流验收场景见 `docs/开发需求.md`，操作步骤见 `使用说明.txt`。

下文路径相对于仓库根目录。打包输出到 `dist\自动副本助手`，若同级 `..\脚本` 已存在，`build.bat` 会尝试同步。

---

## 1. 一句话摘要

助手在本机持续采集选定的寻仙窗口，从最新视频帧识别按钮、NPC 和通关提示，再用 Windows 键鼠输入完成进副本、开启挑战、战斗、回村和循环。采集和识别均在本机运行，不上传画面，不录制视频，不读写游戏内存、不注入 DLL、不修改封包。

| 项 | 值 |
|---|---|
| 语言 / 运行时 | Windows 10 / 11 64 位，Python 3.10+ |
| GUI 框架 | PySide6（Qt6 Widgets） |
| 图像处理 | opencv-python（`cv2.matchTemplate`, `TM_CCOEFF_NORMED`） |
| 画面采集 | Windows Graphics Capture（`windows-capture==2.0.1`），无有效帧时回退至本机 MSS |
| 窗口/输入 | pywin32（`win32gui` / `win32api`） |
| OCR | wx-ocr 内置 WeChatOCR 运行时（无需本机装微信、无需联网） |
| 打包 | PyInstaller，`--onedir --windowed` |
| 入口 | `source/main.py`（`--ocr-selftest` 走命令行自检分支） |
| 远程仓库 | `git@gitee.com:lingtaixu_admin/xunxian.git`，主分支 `main` |
| 目标游戏分辨率 | 窗口化 1920×1080（客户区） |

---

## 2. 改动前必读：不变量与硬约束

这些是代码里已经成立、改动时**必须保持**的前提，违反会导致识别/点击错位或流程卡死：

1. **所有坐标都是「游戏窗口客户区坐标」**，原点为客户区左上角。屏幕坐标必须经 `CaptureResult.to_screen()` / `WindowInfo.to_screen()` 换算，禁止直接写屏幕坐标。
2. **取帧、点击前重新读取客户区位置**。窗口移动后更新屏幕原点。匹配后若客户区尺寸变化，取消该次点击。分辨率或 UI 缩放变化仍需重新校准素材和坐标。
3. **流程推进不能靠 sleep 猜时间**，必须靠识别结果（`_wait_asset` 命中才进入下一阶段）。现有固定 `sleep` 只用于「点了之后等人物走过去」这类无法识别的小间隙。
4. **进程必须是 DPI 感知的**：`main.py` 在任何 Qt / cv2 使用前调用 `enable_dpi_awareness()`，否则 125% 缩放下坐标会错。
5. **任何按下的键都必须能被释放**：`InputController` 内部维护 `_pressed` 集合，暂停/停止/异常/战斗结束都调用 `release_all()`。
6. **模板匹配使用 `threshold`，OCR 模糊匹配使用 `ocr_fuzzy`**。关闭全局 OCR 时使用模板阈值。
7. **副本内的判定必须带「在副本内」前提**（`detect_stage` 里 `in_dungeon = self._match("map")`），否则村里的聊天残留文字会把流程带跑。
8. **完成判定必须交叉校验**。`_finish_confirmed()` 检查完成标志和 BOSS 状态。战斗循环另有 15 秒门限，启动时的断点识别没有该门限。
9. 配置文件写入是「临时文件 + `replace`」的原子写法，不要改成直接覆盖。
10. 中文路径必须支持：图片读写统一用 `np.fromfile` + `cv2.imdecode` / `cv2.imencode` + `tofile`，不要用 `cv2.imread/imwrite`。

---

## 3. 术语表

| 术语 | 含义 |
|---|---|
| 客户区坐标 | 相对游戏窗口客户区左上角的像素坐标，本项目唯一坐标体系 |
| 素材（Asset） | 一条识别配置，key 唯一，如 `npc`、`finish`；包含图片/OCR 文字、阈值、ROI、点击偏移等 |
| 阶段（Stage） | 状态机的一个步骤枚举，见第 6 节 |
| 断点识别 | 启动时先判断当前画面处于哪个 Stage，再从该阶段继续（`detect_stage`） |
| BOSS 可打 | 画面里存在「1~100 级」文字，且该文字框下方血条为绿色（`_boss_alive`） |
| 完成标志 | 「100转证明」文字 + BOSS 不可打，战斗循环在开打 15 秒后才检查 |
| 流程坐标 | 手工抓取的两个点：`npc_click_point`（NPC 旁边）、`combat_click_point`（刷怪点） |

---

## 4. 目录结构

### 4.1 源码仓库结构

```
源码/
├── source/                     18 个 Python 模块（无子包）
│   ├── main.py                 入口：DPI → 目录/日志 → QApplication → MainWindow
│   ├── app_paths.py            程序根目录解析（源码运行 / EXE 运行都正确）+ 目录常量
│   ├── config_manager.py       AppConfig / Settings / AssetConfig 数据类、默认值与迁移
│   ├── gui.py                  主窗口：控制面板 / 参数设置 / 素材管理 / 运行日志
│   ├── dialogs.py              坐标抓取、ROI 框选、识图测试预览三个对话框
│   ├── task_manager.py         TaskRunner：启停/暂停/统计/重试调度/断点续跑
│   ├── state_machine.py        DungeonStateMachine：14 个阶段 + 断点识别 + BOSS/完成判定
│   ├── navigation.py           点击封装：客户区坐标 → 屏幕坐标 → 点击
│   ├── combat.py               CombatScheduler：Tab / 技能 / Z 三路独立时间片按键线程
│   ├── video_stream.py         按 HWND 接收窗口视频帧、检查时间戳、裁出客户区
│   ├── capture.py              采集会话、MSS 回退、CaptureResult、按需保存截图
│   ├── window_manager.py       窗口枚举、客户区矩形、前台判断、抢前台
│   ├── image_matcher.py        模板匹配 + MatchResult + annotate 可视化
│   ├── ocr_engine.py           WeChatOcrEngine + AssetRecognizer + match_text + annotate_ocr
│   ├── input_controller.py     键鼠模拟、VK 映射、按键释放、DPI 感知
│   ├── hotkey.py               RegisterHotKey 全局热键（独立消息循环线程）
│   ├── exception_handler.py    异常分类、重试策略、异常截图
│   └── logger.py               日志：文件(轮转) + 控制台 + GUI 面板 + 战斗专用通道
├── images/                     13 张识图素材（PNG）
├── config/config.json          全部参数与素材配置（已入库，含调好的坐标）
├── docs/开发需求.md            功能要求和视频流验收场景
├── build.bat                   打包并尝试同步到已有的同级「脚本」目录
├── requirements.txt            依赖清单
├── 使用说明.txt                面向最终用户的简明说明（与 README 互补）
└── .gitignore                  忽略 build/ dist/ *.spec __pycache__ logs/ screenshots/ 等
```

### 4.2 运行目录结构（`dist\自动副本助手` 或已有的 `..\脚本`）

```
脚本/
├── 自动副本助手.exe
├── _internal/                  PyInstaller 运行时（含 wx_ocr/wco_data/WeChatOCR.exe）
├── images/                     识图素材（可直接替换，无需重新打包）
├── config/config.json          参数（同步时保留现场，不覆盖）
├── logs/run_YYYYmmdd_HHMMSS.log
├── screenshots/                error_<时间>_<阶段>.png 与识图测试标记图
├── requirements.txt
└── 使用说明.txt
```

`app_paths.ROOT` 的解析规则：`sys.frozen` 为真取 `exe` 所在目录，否则取 `source` 的上一级目录。因此源码运行与 EXE 运行都会读写自己旁边的 `images/config/logs/screenshots`。

---

## 5. 架构总览

### 5.1 模块依赖方向（只允许向下依赖）

```
                     main.py
                        │
                    gui.py ──────────────┐
                        │                │
                  task_manager.py        │ (直接用 capturer/input_ctrl 做抓坐标、测试点击)
        ┌───────────────┼───────────────┐│
        │               │               ││
state_machine.py   combat.py      exception_handler.py
        │               │               │
        ├── navigation.py               │
        ├── image_matcher.py            │
        ├── ocr_engine.py               │
        ├── capture.py ─────────────────┘
        │     └── video_stream.py
        ├── window_manager.py
        ├── input_controller.py
        ├── config_manager.py
        └── logger.py / app_paths.py
```

`state_machine.py` 是流程唯一决策中心；`gui.py` 只做界面与线程边界上的调用，不含流程逻辑。

### 5.2 线程模型

| 线程 | 创建位置 | 职责 |
|---|---|---|
| Qt 主线程 | `main.py` | 界面、定时刷新状态（`_refresh_status`）、快捷键回调派发 |
| `task-runner` | `TaskRunner.start()` | `_run()` 管理采集会话，`_run_task()` 处理断点识别、轮次循环和重试 |
| 窗口视频流 | `VideoStream` → `start_free_threaded()` | 系统回调提供 BGRA 帧，按采集时间替换最新帧 |
| `combat` | `CombatScheduler.start()` | 战斗期间 Tab/技能/Z 定时按键，不阻塞识图 |
| `hotkeys` | `HotkeyManager.start()` | 独立 `PeekMessage` 循环接收 `WM_HOTKEY` |
| `wx-ocr` | `WeChatOcrEngine.start()` | 独占 OCR 运行时（mmmojo 要求初始化与调用同线程），通过队列串行处理任务 |

视频帧通过 `threading.Condition` 在采集回调与识别线程间交接。任务控制用 `threading.Event`，界面更新用回调和 Qt 信号，OCR 任务用 `queue.Queue` 和 `Event` 同步。

### 5.3 本地视频流与识别

`settings.video_stream` 默认为 `true`。每次任务按选定的窗口句柄创建会话，所有轮次共用。停止或出错时由 `ScreenCapturer.session()` 释放资源。抓坐标、选 ROI、测试识图用独立的短期会话，测试对话框关闭时释放。

1. Windows Graphics Capture 持续提供窗口画面。回调只保存最新一帧及其系统采集时间。识别按素材轮询间隔或战斗检测间隔取帧，跳过中间帧。
2. `VideoStream.latest()` 拒绝超过 500 毫秒的帧和早于最近一次模拟输入的帧。使用系统采集时间可以排除操作后才送达的旧画面。
3. `client_image()` 对照窗口边界和客户区尺寸裁去标题栏与边框，输出 BGR 图像。无有效新帧或边界不符时，`ScreenCapturer` 回退到 MSS，后续有有效帧时恢复使用视频流。若视频流初始化失败，本次会话使用 MSS。
4. 按钮和地图特征仍用 `images/` 中的参考模板。OpenCV 直接读取内存帧。微信 OCR 的 `DoOCRTask` 接受文件路径，按需把当前帧或 ROI 编码成临时 PNG，识别结束后尝试删除。流程点击、传送、恢复焦点或暂停后继续时清除识别缓存。
5. 「测试识图」标题栏和运行日志显示实际画面来源。关闭「参数设置 → 其他选项 → 使用本地窗口视频流识别」可在下次任务中只使用 MSS，不改变素材参数。

```
_wait_asset(key)
  └─ _capture()                       # 最新窗口帧 → 裁出客户区（必要时 MSS 回退）→ BGR ndarray
      └─ AssetRecognizer.match()
          ├─ method == "ocr"  → WeChatOcrEngine.recognize()   # 落盘临时 PNG → 队列 → WeChatOCR.exe
          │     └─ match_text(items, ocr_text, ocr_match, ocr_fuzzy)
          └─ method == "template" → ImageMatcher.match()      # cv2.matchTemplate 取最高分
              └─ MatchResult(found, score, left/top/width/height)
  └─ 需要点击且命中 → Navigation.click_match()（核对尺寸 → 匹配中心 + offset → 屏幕 → click）
```

---

## 6. 主流程与状态机

`Stage` 枚举（`state_machine.py`）与执行顺序即 `_sequence()` 的返回顺序：

| # | Stage 枚举 | 中文 | 处理函数 | 识别素材 | 超时 | 动作 |
|---|---|---|---|---|---|---|
| 1 | `OPEN_MENU` | 打开功能菜单 | `_stage_open_menu` | `menu`(模板) | 8000ms | 点击右上角图标 |
| 2 | `CLICK_DUNGEON` | 点击转生副本 | `_stage_click_dungeon` | `dungeon`(模板) | 8000ms | 点击「转生副本」 |
| 3 | `CLICK_ENTER` | 点击进入 | `_stage_click_enter` | `enter`(模板) | 10000ms | 点击「进入」 |
| 4 | `WAIT_MAP` | 等待副本地图 | `_stage_wait_map` | `map`(模板) | `map_load_timeout_ms`=30000 | 只确认，不点击 |
| 5 | `MOVE_NPC` | 移动到挑战仙官 | `_stage_move_npc` | `npc`(OCR「挑战仙官」) | `npc_find_timeout_ms`=30000，最多 3 轮 | 点 `npc_click_point` → 等识别 → 失败再点再等 |
| 6 | `CLICK_NPC` | 点击挑战仙官 | `_stage_click_npc` | `npc`(OCR) | 6000ms | 点击名字下方（`offset_y=40`） |
| 7 | `CLICK_START` | 开启挑战 | `_stage_click_start` | `start`(OCR「全部就绪」) | 10000ms | 点击该对话框 |
| 8 | `MOVE_COMBAT` | 移动到刷怪点 | `_stage_move_combat` | 无 | — | 点 `combat_click_point`（未设置则原地开打） |
| 9 | `WAIT_BATTLE` | 等待战斗开始 | `_stage_wait_battle` | `battle`(OCR「挑战已开始」) | 素材 timeout（默认 10000） | 失败不报错，直接进战斗 |
| 10 | `BATTLE` | 自动战斗 | `_stage_battle` | `finish`、BOSS 状态 | `battle_timeout_ms`=1800000 | 启动 `CombatScheduler`，按检测间隔取帧判定完成 |
| 11 | `TELEPORT` | 打开传送界面 | `_stage_teleport` | `teleport`(模板，可选) | 4000ms | 按 `teleport_key`（默认 `0`） |
| 12 | `SELECT_VIP` | 选择桃源村 | `_stage_select_vip` | `vip`(模板) | `map_load_timeout_ms` | 点击「桃源村【VIP】」 |
| 13 | `CLICK_DEPART` | 点击出发 | `_stage_depart` | `depart`(模板) | 10000ms | 点击「出发」 |
| 14 | `WAIT_HOME` | 等待回桃源村 | `_stage_wait_home` | `home`(模板) | `map_load_timeout_ms` | 只确认，不点击 |

`IDLE` 与 `ROUND_DONE` 只是状态展示，不参与流程。

`run_round(start)` 从 `start` 阶段开始执行后续所有阶段（用于异常重试与断点续跑）；重试时 `start` 取「出错时所在阶段」，即先重做当前阶段。

---

## 7. 关键判定规则（最容易出问题的地方）

### 7.1 断点识别 `detect_stage()`

按以下固定顺序判断，BOSS 等级缺失时可能补取新帧。

```
capture = 当前客户区画面
finish, finish_detail = _finish_confirmed(capture)
in_dungeon = _match("map").found

若 in_dungeon:                        # 只有确认在副本内，才相信副本内的判定
    finish 为真                → TELEPORT（去按 0 回村）
    finish_detail 以 FINISH_TEXT 开头 → BATTLE（吃错文字，继续打）
    start 命中                 → CLICK_START
    _boss_alive 为真           → BATTLE
    否则                       → MOVE_NPC（先走到 NPC 再开挑战）
否则:
    vip 命中      → SELECT_VIP
    teleport 命中 → SELECT_VIP
    home 命中     → OPEN_MENU（已在村里，从头开始）
    都不命中      → OPEN_MENU（按从头开始）
```

可达阶段只有：`OPEN_MENU / MOVE_NPC / CLICK_START / BATTLE / TELEPORT / SELECT_VIP`。

### 7.2 BOSS 是否可打 `_boss_alive(capture, max_age)`

1. 全屏 OCR 取所有文字块（`AssetRecognizer.texts`）。
2. 用正则 `(?:lv\.?\s*)?(\d{1,3})\s*[级級]` 找等级，只接受 1~100（`_parse_boss_level`）。
3. 对第一个命中的文字块做血条颜色判定 `_green_ratio`：在文字框下方 2~40px 内、每 4px 取一条 8px 高的横带，横向范围为 `[left-60, right+240]`，统计满足 `g>90 且 g>r+30 且 g>b+30` 的像素占比，取所有横带中的最大值；**≥ 0.25 视为血条为绿（可打）**。
4. 未识别到等级文字时，间隔 0.25s 补采 2 次（目标框刚出现、特效遮挡时容易漏读）。
5. 结果写入 `_boss_cache=(时间, alive, detail)`；`max_age>0` 时在缓存有效期内直接复用（战斗循环用 `max_age=1.5`，避免高频 OCR）。
6. OCR 完全不可用时，退化为模板匹配 `boss名称.png`（仅兜底）。

### 7.3 完成判定 `_finish_confirmed(capture)`

- 没命中 `finish`（OCR「100转证明」）→ `(False, "")`
- 命中但 `_boss_alive` 仍为真 → `(False, "FINISH_TEXT：…忽略本次")`（聊天框残留）
- 只有文字命中且 BOSS 不可打 → `(True, 详情)`
- 战斗中另加门限：开打后 **15 秒内不做完成判定**（`min_finish_seconds=15.0`）

### 7.4 NPC 查找（`_stage_move_npc`）

```
最多 3 轮：
  点击「NPC 旁边」坐标（未设置则跳过点击，仅原地识别）→ 等 delay_ms（默认 1500）
  _wait_asset("npc", timeout=npc_find_timeout_ms=30000)
    成功 → 记录并返回
    超时 → 若还有轮次且坐标已设置，重新点一次坐标再找（日志会写“重新点击…”）
    都没成功 → 抛 StepTimeoutError（进入异常重试）
```

### 7.5 焦点与等待时间

- `respect_focus=true` 时，窗口不在前台会阻塞等待最多 30 秒（日志「游戏窗口不在前台，已暂停键鼠操作」）。
- 这段等待时间会累计到 `_focus_wait`，并在 `_wait_asset` 里顺延 deadline —— **等前台的时间不计入识别超时**。
- `_click_point` 点击前也会先 `_ensure_window()`，避免点击落到别的窗口上。

---

## 8. 识别子系统

### 8.1 模板匹配（`image_matcher.py`）

- `cv2.matchTemplate(search, tpl, TM_CCOEFF_NORMED)`，同一素材可配多张图，取最高分。
- 支持 `roi=[x,y,w,h]` 局部搜索、`grayscale` 灰度匹配。
- 命中条件：`score >= asset.threshold`（默认 0.85）。
- `TemplateCache` 按文件 mtime 缓存模板，改图后自动失效。
- `annotate()` 生成带框和相似度的调试图（GUI 测试识图用）。

### 8.2 微信 OCR（`ocr_engine.py`）

- 运行时：优先 `settings.ocr_runtime_dir`，否则 `wx_ocr` 包内 `wco_data/WeChatOCR.exe`。
- 专属线程 `_worker_loop`：`OcrManager.StartWeChatOCR()` → 队列取任务 → `DoOCRTask(图片路径)` → 回调 `_on_result` 唤醒等待者。
- 识别前把画面（或 ROI）编码成临时 PNG 落盘，识别后立即删除；返回坐标为**客户区坐标**（ROI 会自动加回偏移）。
- 结果缓存：`cache_key`（默认 `"{asset.key}:{roi}"`）+ TTL = `ocr_interval_ms`（默认 500ms）。
- 文本匹配 `match_text(items, target, mode, fuzzy_threshold)` 四种模式：
  - 单个文字块先按 `equals` 完全相同、`contains` 子串包含或 `regex` 正则搜索判断。
  - `fuzzy`：先整段包含判 1.0，否则 `_fuzzy_score()`。
- `_fuzzy_score()` 细节（重要）：整段 `SequenceMatcher` 相似度之外，还会在候选文字里滑动长度 `len(target)-2 … len(target)+2` 的子串，取最高相似度。目的：OCR 常把「封魔台挑战仙官」读成「魔台挑战仙」（漏首尾字），整段只有 0.667，滑动子串可得 0.857。
- 单块匹配失败后，所有模式都会调用 `_find_span()`，按子串查找一个或多个连续文字块。因此 `equals` 也可能命中含目标文字的较长文本。

### 8.3 素材清单（`config_manager.default_assets()`）

| key | 名称 | 方式 | 目标文字 / 图片 | 关键参数 |
|---|---|---|---|---|
| `menu` | 右上角功能图标 | 模板 | `01_menu.png` | timeout 8000 |
| `dungeon` | 转生副本选项 | 模板 | `02_dungeon.png` | click_wait 800 |
| `enter` | 进入按钮 | 模板 | `03_enter.png` | click_wait 1500 |
| `map` | 副本地图特征 | 模板 | `04_map.png` | timeout 30000 |
| `npc` | 封魔台挑战仙官 | OCR | `挑战仙官`（fuzzy 0.7） | `offset_y=40`，参考图 `05_npc_ref.png` |
| `start` | 全部就绪，开启挑战 | OCR | `全部就绪`（fuzzy 0.75） | click_wait 1200，参考图 `06_start.png` |
| `battle` | 战斗开始标志 | OCR | `挑战已开始`（fuzzy 0.75） | timeout 10000，参考图 `07_battle.png` |
| `finish` | 副本完成标志 | OCR | `100转证明`（fuzzy 0.75） | 关闭 OCR 后使用 `08_finish.png`，模板阈值 0.8 |
| `teleport` | 传送界面特征 | 模板 | `09_teleport.png` | timeout 10000 |
| `vip` | 桃源村【VIP】 | 模板 | `10_vip.png` | click_wait 500 |
| `depart` | 出发按钮 | 模板 | `11_depart.png` | click_wait 1500 |
| `home` | 桃源村地图特征 | 模板 | `12_home.png` | timeout 30000 |
| `boss` | BOSS 目标框 | 模板 | `boss名称.png` | 仅 OCR 不可用时兜底 |

---

## 9. 配置系统（`config_manager.py`）

- 存储：`config/config.json`，UTF-8，缩进 2；写入用 `temp.replace()` 原子替换。
- 加载：缺字段用默认值补齐；`AppConfig.from_dict` 对旧配置做 `method/ocr_text/ocr_match/ocr_fuzzy` 四个字段的迁移；未知 key 忽略，缺失素材用默认素材补。
- GUI 保存走 `collect_settings()` → `Settings(...)` → `config.save()`。

### 9.1 `Settings` 全字段

| 字段 | 默认 | 说明 |
|---|---|---|
| `run_mode` | `single` | `single` / `count` / `infinite` |
| `run_count` | 1 | `count` 模式的目标轮数 |
| `round_wait_ms` | 5000 | 两轮之间等待 |
| `tab_interval_ms` | 1000 | Tab 切目标间隔 |
| `skill_interval_ms` | 200 | 技能循环间隔 |
| `skill_keys` | `["4","3","2","1"]` | 技能循环顺序 |
| `z_key` / `z_interval_ms` | `z` / 100 | 连按 Z |
| `key_hold_ms` | 30 | 单次按下保持时长 |
| `teleport_key` | `0` | 打开传送界面 |
| `battle_check_interval_ms` | 300 | 战斗中的判定循环间隔 |
| `battle_timeout_ms` | 1800000 | 战斗超时（30 分钟） |
| `map_load_timeout_ms` | 30000 | 地图加载/回村等待 |
| `npc_find_timeout_ms` | 30000 | NPC 名字等待（每轮） |
| `max_retry` | 3 | 单轮副本累计异常重试次数，NPC 阶段内部尝试另计 |
| `video_stream` | True | 按窗口句柄采集本地视频流，无有效帧时回退到 MSS |
| `respect_focus` | True | 窗口不在前台就暂停键鼠 |
| `auto_resume` | True | 启动时断点识别当前阶段 |
| `log_combat_keys` | False | 战斗按键日志是否进 GUI 面板 |
| `save_error_screenshot` | True | 异常时保存截图 |
| `ocr_enabled` | True | OCR 总开关（关掉后全部退回模板匹配） |
| `ocr_runtime_dir` | `""` | 自定义 WeChatOCR 运行时目录 |
| `ocr_interval_ms` | 500 | OCR 结果缓存间隔 |
| `hotkey_start/pause/stop/emergency` | `F8/F9/F10/F11` | 全局快捷键（F12 常被占用） |
| `npc_click_point` | `{x:0,y:0,delay_ms:1500}` | 进副本后要站的点（现配置 `961,294`） |
| `combat_click_point` | `{x:0,y:0,delay_ms:1200}` | 开挑战后冲的点（现配置 `908,273`） |

### 9.2 `AssetConfig` 全字段

| 字段 | 默认 | 说明 |
|---|---|---|
| `key` / `name` | — | 唯一标识 / 中文显示名 |
| `images` | `[]` | 模板文件名列表（可多张，取最高分） |
| `method` | `template` | `template` 或 `ocr` |
| `threshold` | 0.85 | 模板相似度阈值 |
| `grayscale` | False | 灰度匹配 |
| `roi` | None | `[x,y,w,h]` 客户区坐标 |
| `offset_x` / `offset_y` | 0 | 命中后点击偏移（`npc` 用 40 点名字下方） |
| `click_type` | `left` | `left` / `double` / `right` |
| `click_wait_ms` | 600 | 点击后等待 |
| `interval_ms` | 200 | 未命中时轮询间隔 |
| `timeout_ms` | 10000 | 单次等待上限（阶段里可显式覆盖） |
| `max_retry` | 3 | 预留（当前重试由 `ExceptionHandler` 统一管理） |
| `ocr_text` | `""` | OCR 目标文字 |
| `ocr_match` | `fuzzy` | `contains` / `equals` / `regex` / `fuzzy` |
| `ocr_fuzzy` | 0.75 | OCR 模糊阈值 |

---

## 10. GUI（`gui.py` / `dialogs.py`）

四个 Tab：

1. **控制面板**：选择游戏窗口（`刷新窗口` 枚举可截图窗口，显示标题/客户区尺寸/句柄）、开始/暂停/继续/停止、状态与统计（已运行时长、成功、失败、平均每轮耗时）、当前阶段显示。
    - 开始任务时必须选中窗口。只有抓取坐标和测试点击在无选中项时会调用 `_resolve_target_window()` 尝试自动选择。
   - 开始后 `focus_window` + `showMinimized()`；运行结束 `_on_status` 自动还原窗口。
2. **参数设置**涵盖运行模式、战斗按键与间隔、超时与重试、流程坐标、其他选项（本地视频流、焦点、断点续跑、异常截图）、微信 OCR 和全局快捷键。
3. **素材管理**：素材列表 + 图片列表 + 参数表单（识别方式、阈值、ROI、偏移、点击方式、间隔、超时、OCR 目标文字与匹配方式与阈值）；`测试识图` 生成带标记的预览；可框选 ROI、替换/新增/删除图片。
4. **运行日志**显示画面来源、回退提示和任务日志，可勾选显示战斗按键日志。

抓取坐标时，助手激活游戏、隐藏自身、等待 0.35 秒后取帧并恢复窗口。若 `image.std() < 3.0`，提示画面近乎全黑。正常情况下在 `CoordinatePickerDialog` 中点选客户区坐标，按「确定」后写入配置。

`测试点击` 与抓取一致：先聚焦、隐藏自身、点一下、恢复窗口。

---

## 11. 异常处理与重试（`exception_handler.py`）

| 异常 | 处理 |
|---|---|
| `AbortRequested` | 用户停止，不算失败，直接结束 |
| `WindowLostError` / `CaptureError` | 保存截图 → 停止任务 |
| `AssetMissingError` | 保存截图 → 停止（提示补素材） |
| `FocusLostError` | 停止（窗口 30 秒没回到前台） |
| `StepTimeoutError` | `retries_used < max_retry` → 重试（从当前阶段重做）；否则保存截图 → 停止 |
| 其他异常 | 保存截图 → 停止 |

重试由 `TaskRunner._run_round_with_retry()` 调度：捕获异常 → `handler.handle()` → `RETRY` 时 `start = self._fsm.stage`、`release_all()`、等 0.8s 再跑。

异常截图命名：`screenshots/error_YYYYmmdd_HHMMSS_<阶段名>.png`。

---

## 12. 键鼠与快捷键

- 鼠标：`SetCursorPos` + `mouse_event`；键盘：`keybd_event`，按下记录到 `_pressed`，`release_all()` 统一抬起。
- VK 映射支持：`tab/enter/esc/space/backspace/shift/ctrl/alt`、`f1~f12`、`0-9`、`a-z`，其他字符走 `VkKeyScan`。
- 全局热键：`RegisterHotKey` + 独立线程 `PeekMessage` 循环；默认 `F8` 开始、`F9` 暂停/继续、`F10` 停止、`F11` 紧急停止（`F12` 常被其他软件占用）。注册失败会在日志中明确提示。
- 游戏若以管理员运行而本程序不是，Windows 会拦截键鼠模拟 → 需同权限运行。

---

## 13. 构建与发布（`build.bat`）

六步，`--auto` 参数用于无人值守（不加会 `pause`）：

| 步骤 | 内容 |
|---|---|
| 1/6 | 查找 Python 3.10+（`py -3` → `python` → 常见安装路径） |
| 2/6 | 检查依赖和 `windows-capture` 版本，缺失或版本不符时执行 `pip install -r requirements.txt` |
| 3/6 | **保留现场配置**：若 `dist` 里的 `config.json`/`images` 比工程目录新，先 `xcopy /D` 回同步，再删除 `build`、`dist` |
| 4/6 | PyInstaller：`--onedir --windowed --name 自动副本助手 --paths source --hidden-import win32timezone --collect-all wx_ocr --collect-submodules google.protobuf`，排除 Qt WebEngine/Qml/Quick/Multimedia/Charts/Pdf/Designer/tkinter |
| 5/6 | 把 `images`、`config.json`、`使用说明.txt`、`requirements.txt` 分发进 `dist\自动副本助手` |
| 6/6 | 若 `..\脚本` 不存在则跳过同步。已有目录用 `robocopy /E` 同步，排除 `config logs screenshots images`。图片通过 `xcopy /D` 单独更新 |

打包成功后请整体移动 `dist\自动副本助手\`，保留 `_internal`、配置和素材目录。

自检命令（验证 OCR 运行时是否可用）：

```bat
自动副本助手.exe --ocr-selftest
```

预期日志：`识别结果：转生副本` + `===== 微信 OCR 自检通过 =====`。

从仓库根目录安装依赖并运行源码

```bat
python -m pip install -r requirements.txt
python source\main.py
```

---

## 14. 日志

- 文件：`logs/run_YYYYmmdd_HHMMSS.log`，`RotatingFileHandler`（5 MB × 5），UTF-8，DEBUG 全量。
- 控制台：INFO。
- GUI 面板：INFO（战斗按键走独立 logger `autobot.combat`，默认不进面板）。
- 日志前缀 `[阶段中文名]`，例如 `[移动到挑战仙官] 点击NPC 旁边 客户区(961,294)`。
- 等待超时时会记录最后一次识别的相似度和阈值。OCR 未命中时最多显示 10 段画面文字。关闭全局 OCR 时，原 OCR 素材实际使用模板阈值。

---

## 15. 开发者指南：要改某个行为，看哪里

| 想改的东西 | 位置 | 注意 |
|---|---|---|
| 流程步骤 / 顺序 | `state_machine.py` 的 `_sequence()` + 对应 `_stage_*` | 新阶段要加 `Stage` 枚举 |
| 某个素材的目标文字 | `config_manager.default_assets()` + `config/config.json`（两处都要改） | 旧配置只迁移 4 个 OCR 字段，其他字段以配置文件为准 |
| 识别阈值 | `AssetConfig.threshold`（模板）/ `ocr_fuzzy`（模糊 OCR） | 关闭 OCR 后使用模板匹配 |
| 血条判绿规则 | `state_machine._green_ratio()` | 采样范围：下方 2~40px，每 4px 一条 8px 高横带 |
| BOSS 等级判定 | `_BOSS_LEVEL_RE` / `_parse_boss_level()` | 只接受 1~100 |
| 完成判定 | `_finish_confirmed()` + `_stage_battle` 的 `min_finish_seconds` | 15 秒门限只用于战斗循环 |
| 断点识别顺序 | `detect_stage()` | 先判 `in_dungeon`，再判副本内状态 |
| NPC 等待时长 / 重试次数 | `Settings.npc_find_timeout_ms`、`_stage_move_npc` 的 `attempts` | 默认 30000ms / 3 次 |
| 点击坐标 | `Settings.npc_click_point` / `combat_click_point`，界面可抓取 | 单位为客户区像素 |
| 战斗按键 | `Settings.skill_keys` 等 + `combat.py` | 三路独立计时，在同一线程串行发键 |
| 本地视频采集 | `video_stream.py`、`capture.py` | 保持原始客户区尺寸、BGR 格式和 `CaptureResult` 接口 |
| 全局快捷键 | `Settings.hotkey_*` + `hotkey.py` | 注册失败会记录日志 |
| 打包内容 | `build.bat` | 新增运行时文件要在 5/6 分发 |
| 用户文档 | `使用说明.txt` | 面向最终用户，改动行为后同步更新 |

### 15.1 新增一个阶段的最小步骤

1. `Stage` 加枚举；2. `_sequence()` 插入位置；3. 写 `_stage_xxx`（尽量用 `_wait_asset`）；4. 若需要断点续跑，在 `detect_stage()` 加判断；5. 若新增素材，在 `default_assets()` 与 `config.json` 同时加；6. 更新 `使用说明.txt` 与本 README 的阶段表。

### 15.2 调试识别的推荐做法

- 在「素材管理 → 测试识图」查看画面来源、相似度、坐标和标记图。点击「保存标记截图」后写入 `screenshots/`。
- 失败看日志：`最高相似度 x.xxx，阈值 y.yy；画面文字：…`。
  - 文字列表里**没有**目标文字 → 画面本身没渲染（角色没到位 / 窗口被遮挡 / 分辨率不对）。
  - 有文字但相似度不够 → 调 `ocr_fuzzy` 或缩短 `ocr_text`（模糊匹配带滑动子串，短目标更稳）。
- 模板素材：把裁剪图贴到 GUI 预览对比，注意游戏光效/昼夜变化，必要时多配几张图。
- 离线验证：可直接 `sys.path.insert(0, "source")` 后对 `match_text`、`_finish_confirmed`、`_boss_alive`、`_stage_move_npc` 写桩测试（用假的 capturer/recognizer/navigator）。

---

## 16. 已知限制与风险

1. 保持游戏窗口化、可见、未最小化且在前台。视频流按窗口采集，键鼠作用于前台，回退的 MSS 读取屏幕实际像素，遮挡时可能采到其他窗口。
2. 若游戏使用管理员权限而本程序不是，键鼠模拟会被 UIPI 拦截。
3. OCR 对 3D 世界内文字（NPC 头顶名字）识别率受距离与特效影响，因此 NPC 名字通常要角色靠近才出现；代码用「点击坐标 + 多次重试 + 30 秒等待」兜底。
4. 聊天框可能残留「100转证明」。断点识别没有 15 秒门限，若同时漏识别 BOSS，可能误判已完成。
5. 分辨率/UI 缩放变化会让模板失配（1920×1080 基准）；改分辨率需要重新裁素材并重新校准流程坐标。
6. 打包需包含 `windows_capture.windows_capture` 原生扩展。若只使用 MSS，检查视频流开关和启动日志。
7. 仓库内 `config/config.json` 含本机调好的坐标，换机器/分辨率需要重新抓取。

---

## 17. 排障速查（FAQ）

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 进图不识别 NPC | ①目标文字与 OCR 输出差太多 ②角色没走到位（点了坐标但窗口不在前台） ③等待时间不够 | 看日志「画面文字」；确认 `npc_click_point`；`npc_find_timeout_ms` 至少 30000 |
| 点「抓取坐标」不弹游戏画面 / 全黑 | 全屏独占、被自身窗口遮挡、权限不一致 | 改窗口化；程序已自动隐藏自身后再截图；两边同权限 |
| 日志显示 MSS | 视频流关闭、接口不可用、帧过期或尺寸不符 | 查看流启动日志、确认依赖版本和窗口状态，重新测试识图 |
| 战斗很久不结束 | 完成标志未命中，或仍判定 BOSS 可打 | 检查 `finish` 的识别结果和 `_green_ratio` 采样位置 |
| 刚启动就按 0 回村 | 断点识别读到旧奖励文字且未检测到可打的 BOSS | 核对断点识别日志，清理聊天残留或在村里关闭断点续跑后重新开始 |
| 脚本突然停止 | 窗口丢失/焦点丢失超 30 秒/重试 3 次耗尽 | 看日志异常原因；保持游戏窗口前台 |
| 快捷键无效 | 被其他软件占用（F12 常见） | 换键；日志会提示注册失败 |
| 点击没反应 | 权限不一致或坐标过期 | 用「测试点击」验证；同权限运行 |

---

## 18. 版本与提交约定

- 主分支 `main`，远程 `origin` = `git@gitee.com:lingtaixu_admin/xunxian.git`。
- 提交信息用中文，格式：`<模块>: <做了什么>`，例如 `state_machine: NPC 查找改为 30 秒内三次重试`。
- 打包产物（`build/`、`dist/`、`*.spec`）与运行产物（`logs/`、`screenshots/`）不入库。
- 行为变更同步三处：代码 / `config_manager` 默认值 / `使用说明.txt`（必要时加本 README）。

---

*本地视频流的实机与打包验证待完成。验收项见 `docs/开发需求.md` 第十四节。*
