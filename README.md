# RiftAssist v1.0

![Version](https://img.shields.io/badge/version-1.0-blue)
![Platform](https://img.shields.io/badge/platform-Windows-lightgrey)
![Python](https://img.shields.io/badge/python-3.11%2B-green)

面向国服《英雄联盟》人机对局的桌面自动化辅助与监控工具。采用**纯视觉识别 + 官方本地接口（LCU / LiveClientData）**双轨驱动，不读写游戏内存、不做进程注入或 Hook。

## 核心特性

- **零注入双轨感知**：结合 `mss` + OpenCV 实时屏幕分析与本地 `LCU` / `2999 LiveClientData` 接口，获取血量、金币、技能点、防御塔状态与小地图兵线态势。
- **全流程自动化引擎**：
  - 自动建房、匹配、接受对局、按英雄池顺位选人、自动配置专属符文页与召唤师技能。
  - 局内自主分路推进、走砍拉扯、技能条件释放、精确槽位消耗品使用、推荐栏自动买装、残血防御塔爆破推进、高地危急回防与结算自动再来一局。
- **稳定性与异常处理**：内置断线重连检测、卡死与低活跃自检纠偏、LCU 无响应熔断保护、内存占用看门狗，支持按目标局数 / 通行证等级自动停机或关机。
- **多端控制与战报推送**：
  - 桌面 GUI 控制台（全局热键 `F9` 暂停 / `F10` 紧急停止）。
  - 内置 Web 控制台（默认端口 `8080`），支持热改 `config.json`、查看实时画面与导出诊断包。
  - 配套宿主机独立监控台（`ops/rift_monitor.py`），提供经验账本统计、看门狗自愈及 PushPlus / 飞书 / 企微 / 钉钉战报推送。

## 目录结构

| 文件 / 目录 | 说明 |
| --- | --- |
| `gui.py` | Tkinter 桌面主界面与全局热键控制 |
| `bot_engine.py` | 核心人机自动化状态机与战斗/推塔决策引擎 |
| `vision.py` | 基于 OpenCV 的血条、小地图兵线、商店、防御塔与弹窗视觉识别 |
| `lcu.py` | LCU 本地 HTTPS API 封装（匹配、选人、符文、召唤师技能、结算） |
| `live_data.py` | 本地 `LiveClientData`（端口 2999）实时对局数据轮询器 |
| `input_driver.py` | 键盘鼠标输入驱动封装 |
| `config_manager.py` / `config.json` | 配置文件原子读写与默认参数 |
| `web_console.py` | 内置局域网 Web 控制台与诊断接口 |
| `match_monitor.py` / `telemetry.py` | 局内数据记录、战报归档与诊断导出 |
| `notifier.py` | PushPlus / 飞书 / 企业微信 / 钉钉消息推送 |
| `watchdog.py` | 进程健康与内存看门狗 |
| `ops/` | 宿主机独立监控台（`rift_monitor.py`、`xp_tracker.py`、`monitor_ui.html`）与 VM 运维脚本 |
| `test_smoke.py` / `tests/` | 视觉与状态机核心单元测试 |

## 快速开始

### 1. 环境准备

- Windows 10 / 11
- Python 3.11+

安装依赖：

```powershell
pip install -r requirements.txt
```

### 2. 启动桌面端

以管理员权限运行（用于向游戏窗口发送输入及读取客户端状态）：

```powershell
python gui.py
```

或直接运行 `启动人机助手.bat`。

### 3. 运行测试与打包

```powershell
# 运行冒烟与核心逻辑测试
python test_smoke.py

# 使用 PyInstaller 打包为单文件 EXE
pyinstaller LoLBotCoop.spec
```

### 4. 启动宿主机独立监控台（可选）

如果你在虚拟机中运行主程序，可在宿主机复制配置模板并填入自己的 VM 信息：

```powershell
Copy-Item ops\vm_config.example.json ops\vm_config.json
# 编辑 ops\vm_config.json 后运行：
python ops\rift_monitor.py
```

## 常用配置（`config.json`）

| 字段 | 说明 | 默认值 |
| --- | --- | --- |
| `difficulty` | 人机难度（`intro` / `beginner` / `intermediate`） | `intro` |
| `lane` | 首选分路（`bot` / `mid` / `top`） | `bot` |
| `preferred_champions` | 顺位英雄 ID 列表 | `[18, 51, 21, ...]` |
| `max_games` | 达到指定局数后停止（`0` 为不限） | `0` |
| `auto_runes` / `auto_summoners` | 选人阶段自动配符文 / 召唤师技能 | `true` |
| `web_console_port` | 本地 Web 控制台端口 | `8080` |
| `push_channel` / `push_target` | 战报推送渠道与目标地址/Token | `""` |

## 免责声明

本项目仅供个人技术学习与自动化研究使用，请勿用于任何违反游戏服务条款或影响他人体验的用途，使用者需自行承担相应风险。
