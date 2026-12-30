# PinSync-EDA

**嘉立创 EDA 原理图 ↔ 嵌入式固件「软硬一致性校验、引脚体检与 BSP 自动生成」AI Agent**

> 参赛话题：`#嘉立创EDA AI生态热身赛`  
> 参赛赛道：AI Agent 赛道（对应官方选题 #11：嵌入式开发 AI 助手）  
> 目标版本：嘉立创 EDA 专业版（JLCEDA Pro）v4.1.118+（已实测 v4.1.148）

---

## 为什么做 PinSync-EDA？

在做 ESP32 / STM32 / RP2040 等 MCU 硬件开发时，最常见、最耗时的翻车点往往不是原理图画不出来，而是**软硬脱节与芯片隐藏引脚陷阱**：

1. **原理图改版或分版本后与代码对不上**：例如同一款产品有线版与蓝牙版的 I²C（`SDA/SCL`）或 SPI（`MOSI/MISO`）引脚互换，焊好板子烧录固件却屏幕不亮、SD 卡读不出。
2. **MCU 隐性电气约束普通 ERC 查不出来**：如 ESP32 的仅输入引脚（GPIO34–39）误接输出、Strapping 启动引导脚（GPIO0/2/12/15）被外设拉偏、Wi-Fi 启用时占用 ADC2、I²C 总线遗漏上拉电阻等。
3. **重复手抄引脚表与自检固件**：每画一块板都要手抄引脚映射、编写 `board_pins.h` 与 I²C 扫描 / SPI 探活自检程序。

**PinSync-EDA** 采用 **「确定性工程引擎底座 + AI Agent 推理与闭环修复」** 架构：

- **双通道实质接入嘉立创 EDA**：支持离线直读 `.eprj3` 文本工程目录，以及通过 `lceda-pro` CLI（Source API / 扩展 API）实时提取网表、执行原理图 ECO 修改并运行 `sch_Drc.check` 复验；
- **零幻觉确定性体检与双向 Diff**：基于可扩展的 MCU 约束规则库，精准检出硬件隐患与固件引脚错配；
- **真闭环自动验证**：自动生成 `board_pins.h` 与上电自检固件并调用真实编译器（`arduino-cli` 等）编译通过；支持由 AI Agent 规划修复方案（固件 Patch 或原理图 ECO 写回）后二次校验归零。

---

## 系统架构

```mermaid
flowchart LR
    A[".eprj3 离线工程 / lceda-pro CLI"] --> B["拓扑提取器 → Hardware IR (JSON)"]
    C["嵌入式固件源码 (Arduino / ESP-IDF / HAL)"] --> E["软硬双向 Diff 校验器"]
    B --> D["MCU 约束静态体检器 (ESP32 / STM32 / RP2040)"]
    B --> E
    D --> F["AI Agent 规划器 (SKILL.md / Workflow CLI)"]
    E --> F
    F --> G["固件修复 Patch & BSP/自检代码生成 → 编译器验证"]
    F --> H["原理图 ECO 脚本写回 lceda-pro → ERC/DRC 复验"]
```

---

## 实机闭环演示（JLCEDA Pro v4.1.148 真机 ECO 回写 + 固件实编译）

在一块 **嘉立创原生 DRC 报 0 错 0 警告** 的真实 `ESP32-WROOM-32E + BME280` 原理图（`PinSync_ESP32_TrapDemo_511762`）上，一键执行：

```bash
pinsync agent-fix --live --wifi \
  --provider-config benchmarks/providers.example.json --vendor DeepSeek \
  --apply-live-eco --verify-bsp --out tmp/live_eco_demo/agent_out
```

- **实时检出**：3 个致命 MCU 引脚错误（`IO34` 仅输入脚驱动 LED、`IO12` MTDI Strapping 脚驱动继电器、`IO4` ADC2 与 Wi-Fi 冲突）+ 2 个 I²C 缺失上拉警告；
- **AI 规划 + 安全护栏**：`DeepSeek (deepseek-chat)` 1 轮（3.49s）给出全合法方案，0 次护栏驳回；
- **真机 Source API ECO 回写（4.11s）**：自动拆除旧线、给腾空引脚打 No-Connect、把 3 根信号迁移到安全引脚（`IO14` / `IO13` / `IO32`），并在右上角空白区按 10 格点放置 2 颗立创基础库 4.7kΩ 电阻（`R5/R6`, `C17673`）接 `3V3`；
- **真机复检 & 实编译**：回读改后实时网表 **PinSync Lint `0 Error / 0 Warning`**、**JLCEDA `sch_Drc.check` `0 违规`**，自动生成的 [board_pins.h](./examples/case3_esp32_traps/generated_board_pins.h) 与自检固件经 `arduino-cli`（ESP32 Core 4.0.0）**实编译通过**（完整实机报告见 [live_eco_report.json](./examples/case3_esp32_traps/live_eco_report.json)）。

| 修复前（原生 DRC=0，暗藏 5 处 ESP32 陷阱） | 修复后（AI 自动 ECO 回写：迁移 3 脚 + 补 2 颗 4.7kΩ 上拉，DRC=0） |
|---|---|
| ![修复前原理图](./docs/images/live_eco_before.png) | ![修复后原理图](./docs/images/live_eco_after.png) |

### 反向闭环：码生图（Code-to-Schematic，`pinsync synth-sch`）

不仅能“从原理图生成固件”，还支持直接输入嵌入式固件引脚定义（如仅 19 行的 [board_pins.h](./examples/case1_lx_player_esp32/firmware/board_pins.h)），自动先体检纠错，再通过嘉立创 Source API **一键画出完整 0-DRC 规范原理图**（自动补齐 ESP32 最小系统退耦 + EN 复位 RC、I²C 4.7kΩ 上拉电阻、SPI/I²S/OLED/EC11 模块化分区与未使用引脚 NC）：

```bash
pinsync synth-sch --firmware examples/case1_lx_player_esp32/firmware --name MusicPlayer --out tmp/live_synth_demo --apply-live
```

- **真机实测结果**（`PinSync_Synth_MusicPlayerClean_750653`，遵循 [drafting_standards.yaml](./rules/drafting_standards.yaml) 防遮挡绘图规范，详见 [live_synth_report.json](./examples/case1_lx_player_esp32/live_synth_report.json)）：
  - 嘉立创原生 `sch_Drc.check`：**`0 违规`**（单源命名防重复字 + 左侧动态引线长度防压框 + L 型水平引出 + RC 水平桥接零 T 型悬空）
  - 回读实时网表 PinSync Lint：**`0 Error / 0 Warning`**
  - 回读实时网表与源码双向 Diff：**`12/12 引脚 100% 匹配，0 差异`**

![码生图真机生成原理图](./docs/images/live_synth_music_player.png)

### 存量原理图一键防遮挡优化（`pinsync tidy`）

对**任意已有**嘉立创原理图（如 555 锂电呼吸灯板 `555锂电呼吸灯板_569892`），一键执行 `pinsync tidy --out tmp/tidy_out`：自动清除电源/直连导线上的重影文字、拉长左侧易压框短引线、将窄通道冲突标签通过 L 型折线自动避让、对齐离格节点，并在优化前后**数学比对全板网表连通性（0 处断线）+ `sch_Drc.check` 归零（6 警告 → 0 违规）**：

| 优化前（6 项离格警告 + 多处标签压芯片/压电源符号/压三极管） | 优化后（`pinsync tidy`：0 DRC + 100% 电气等价 + 零文字压框） |
|---|---|
| ![555优化前](./docs/images/live_tidy_555_before.png) | ![555优化后](./docs/images/live_tidy_555_after.png) |

---

## 目标验收表

详见 [ACCEPTANCE.md](./ACCEPTANCE.md)（与官网立项验收指标严格一致）：

| 编号 | 核心目标 | 权重 | 状态 |
|---|---|---|---|
| **G1** | `.eprj3` 与 `lceda-pro` CLI 双通道工程提取（Hardware IR） | 20% | ✅ 已实现并实测通过 |
| **G2** | MCU 硬件电气约束静态体检（ESP32 / STM32F103 / RP2040） | 20% | ✅ 已实现并实测通过 |
| **G3** | 原理图 ↔ 嵌入式固件双向一致性 Diff 校验 | 20% | ✅ 已实现并实测通过 |
| **G4** | BSP 引脚头文件 & 上电自检固件自动生成 + 编译闭环 | 15% | ✅ 已实现并实测编译通过 |
| **G5** | AI 驱动异常自愈与 `lceda-pro` 原理图 ECO 写回闭环 | 15% | ✅ 已实现并实测收敛归零 |
| **G6** | 标准 `SKILL.md` + 多厂商大模型统一评测与复现报告 | 10% | ✅ 框架就绪（已实测 DeepSeek 5/5，持续扩展更多厂商） |

---

## 快速安装与使用

### 环境要求
- **Python 3.10+**
- **嘉立创 EDA 专业版（JLCEDA Pro）v4.1.118+**（在线 CLI 模式需启动桌面客户端；离线 `.eprj3` 体检模式无需启动）
- 可选：`arduino-cli`（用于 G4/G5 生成固件的真实编译验证）

### 安装（零第三方必需依赖，支持 `pip install -e .` 与常规 `pip install .`）

```bash
git clone https://github.com/guojiyan66-ctrl/pinsync-eda.git
cd pinsync-eda
pip install -e .
```

### 常用命令（规划与逐步落地）

```bash
# 0. 检查本机嘉立创 EDA 专业版 CLI 桥接与工具链状态
pinsync doctor

# 1a. 离线通道：从 .eprj3 工程目录或 Protel2 .net 提取标准化 Hardware IR
pinsync extract --source examples/case1_lx_player_esp32/project.eprj3 --out tmp/case1_ir.json

# 1b. 在线通道：直接从运行中的嘉立创 EDA 专业版实时采集当前原理图（多窗口时可用 --project 精准锁定）
pinsync extract --live --project 555 --out tmp/live_ir.json

# 2. 执行 MCU 硬件约束静态体检（示例：检测 Case 3 的 4 类 ESP32 硬件陷阱）
pinsync lint --source examples/case3_esp32_traps/project.eprj3 --wifi --format markdown

# 3. 原理图与嵌入式固件双向一致性校验（Case 2 检出 4 处引脚互换，支持 --fix 自动修复）
pinsync diff --source examples/case1_lx_player_esp32/project.eprj3 --firmware examples/case2_pin_mismatch/firmware

# 4. 生成 BSP 与上电自检固件并自动调用真实编译器（arduino-cli）验证
pinsync gen-bsp --source examples/case1_lx_player_esp32/project.eprj3 --out tmp/case1_bsp --verify

# 5. 启动 AI Agent 自愈闭环（支持离线确定性兜底或接入多厂商大模型 + 可选真机 ECO 写回）
pinsync agent-fix --source examples/case3_esp32_traps/project.eprj3 --wifi --out tmp/case3_fix --verify-bsp

# 6. 码生图（Code-to-Schematic）：从固件引脚定义一键在嘉立创 EDA 生成 0-DRC 规范原理图
pinsync synth-sch --firmware examples/case1_lx_player_esp32/firmware --name MusicPlayer --out tmp/synth_out --apply-live

# 7. 存量原理图一键防遮挡优化（单源命名 + 动态引线 + 碰撞避让 + 电气等价校验 + 0 DRC）
pinsync tidy --out tmp/tidy_out

# 8. 运行 5 案例多厂商大模型统一评测矩阵（自动输出 benchmarks/RESULTS.md）
python benchmarks/run_matrix.py --deterministic --verify-compile
```

---

## 目录结构

```text
pinsync-eda/
├── src/pinsync_eda/       # 核心引擎：.eprj3/CLI 提取、MCU 体检、固件 Diff、BSP 生成、AI ECO、码生图
├── rules/                 # 声明式 MCU 约束规则库（ESP32 / STM32F103 / RP2040）与防遮挡绘图规范（drafting_standards.yaml）
├── skills/pinsync-eda/    # 通用 Agent Skill（SKILL.md，适配 Antigravity / Claude Code / Codex / Trae）
├── examples/              # 5 个可运行测试案例（含正常工程、软硬错配、引脚陷阱、跨芯片、残缺异常）
├── benchmarks/            # 多模型统一评测脚本与各厂商实测日志/报告
├── tests/                 # 单元测试与端到端回归测试
├── ACCEPTANCE.md          # 立项目标验收表与验证命令
└── README.md
```

---

## 开源协议

MIT License
