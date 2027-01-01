# PinSync-EDA

**嘉立创 EDA 原理图 ↔ 嵌入式固件「软硬一致性校验、引脚体检、码生图、自动重排与电气/几何双门禁」AI Agent & MCP Server**

> 参赛话题：`#嘉立创EDA AI生态热身赛`  
> 参赛赛道：AI Agent 赛道（对应官方选题 #11：嵌入式开发 AI 助手）  
> 目标版本：嘉立创 EDA 专业版（JLCEDA Pro）v4.1.118+（已全链路实测 v4.1.148）  
> 回归测试：**80/80 单元测试通过**（含全量 13 个 JLCEDA JS 模板 `node --check` 语法与 Stage-1→Stage-2 严序门禁 + 13 项原理图几何门禁 + 15 项 PCB DFM/走线拐角审计、DevKit 双排母座机械锁距、HPWL 旋转预布局与 GND 覆铜/生产包闭环测试） · **零第三方必需依赖** · **原生 stdio MCP Server（14 个工具）** · **5 大厂商模型 5/5 实测通过**

---

## 为什么做 PinSync-EDA？

在做 ESP32 / STM32 / RP2040 等嵌入式硬件开发时，最常见、最耗时的翻车点往往不是原理图画不出来，而是**软硬脱节、MCU 隐性引脚陷阱、以及 AI 画图难以过审的排版瑕疵**：

1. **原理图改版后与代码对不上**：例如 I²C（`SDA/SCL`）或 SPI（`MOSI/MISO`）引脚互换，焊好板子烧录固件却屏幕不亮、SD 卡读不出。
2. **MCU 隐性电气约束普通 ERC 查不出来**：如 ESP32 仅输入脚（GPIO34–39）误接输出、Strapping 启动引导脚（GPIO0/2/12/15）被外设拉偏、Wi-Fi 启用时占用 ADC2、I²C 总线遗漏上拉电阻等。
3. **AI 自动画图常出现文字压线、边框重叠与悬空节点**：只看电气 DRC 往往漏检视觉与工程规范瑕疵（如感性负载缺续流二极管、模块框越界压 A4 红边等）。

**PinSync-EDA** 采用 **「确定性工程引擎底座 + AI Agent 推理修复 + 电气/几何双质检门禁」** 架构：

- **双通道实质接入嘉立创 EDA（支持多页 `--page`）**：离线通道直读 `.eprj3` / Protel2 `.net` 及原生 `.esch2` **二维几何 Union-Find 连通性求解**（支持端点相连、T 型交点与全局网络合并）；在线通道通过 `lceda-pro` CLI（Source API）实时提取网表、执行 ECO 写回并运行 `sch_Drc.check` 复验；
- **零幻觉确定性体检 + 语义电压域 ERC（5 大主流 MCU）**：覆盖 **ESP32 / ESP32-S3 / ESP32-C3 / STM32F103C8T6 / RP2040** 规则库；借鉴 `embassy-rs/stm32-data` 内置 **STM32 硬件外设复用矩阵（AF / AFIO Remap 合法性与混用校验）** 与 **5V 耐压（FT）引脚表**，并借鉴 `atopile` / `easyeda-mcp-pro` 实现 **跨电压域语义 ERC**（自动拦截 5V 上拉/过压信号直连 3.3V 非 FT 引脚、ESP32-S3 USB-JTAG 与 Octal PSRAM 冲突及 `--strict-power` 去耦检查）；
- **可编译 BSP 与真机自愈闭环**：自动生成 `board_pins.h` 与上电自检固件，并调用真实 `arduino-cli` 编译器验证；
- **双向规范出图 + 13 项几何质检门禁 & PMARS 自动 Refine 自愈闭环（`audit-layout`）**：支持从固件一键生成 0-DRC 规范原理图（`synth-sch`）、存量图美化（`tidy`）、杂乱图全画布模块化重排（`tidy --relayout`）；借鉴 `tscircuit/pmars-layout` 引入 **13 项全量几何门禁（含导线覆盖元器件引脚杆身 `WIRE_PIN_OVERLAP`、电源符号撞器件、长型号名捅穿模块框与 32u 中文标题净高）+ 自动 Refine 自愈重试闭环**，输出前强制收敛至 **0 DRC + 0 Lint + 0 网表差异 + 0 几何违规**。

---

## 系统架构

```mermaid
flowchart LR
    A[".eprj3 / .esch2 几何求解 / lceda-pro CLI"] --> B["双通道拓扑提取 → Hardware IR (JSON)"]
    C["嵌入式固件源码 (Arduino / ESP-IDF / STM32 HAL / RP2040)"] --> E["软硬双向 Diff 与自动修复"]
    B --> D["MCU 约束静态体检 (ESP32 / STM32 / RP2040)"]
    B --> E
    D --> F["AI Agent & 原生 MCP Server (SKILL.md / pinsync mcp)"]
    E --> F
    F --> G["BSP / 自检固件生成 → arduino-cli 真编译"]
    F --> H["真机 ECO 写回 / 码生图 (synth-sch) / 模块重排 (tidy --relayout)"]
    H --> I["电气 + 几何双质检门禁 (0 DRC + 网表等价 + audit-layout)"]
```

---

## 真机闭环成果展示（JLCEDA Pro v4.1.148 实测截图）

### 1. 真机 AI 闭环 ECO 回写 + `arduino-cli` 实编译（G1–G5）

在一块 **嘉立创原生 DRC 报 0 错 0 警告** 的真实 `ESP32-WROOM-32E + BME280` 原理图（`PinSync_ESP32_TrapDemo_511762`）上，一键执行：

```bash
pinsync agent-fix --live --wifi \
  --provider-config benchmarks/providers.example.json --vendor DeepSeek \
  --apply-live-eco --verify-bsp --out tmp/live_eco_demo/agent_out
```

- **实时检出**：3 个致命 MCU 引脚错误（`IO34` 仅输入脚驱动 LED、`IO12` Strapping 脚驱动继电器、`IO4` ADC2 与 Wi-Fi 冲突）+ 2 个 I²C 缺失上拉警告；
- **AI 规划 + 确定性护栏**：`DeepSeek (deepseek-chat)` 1 轮（3.49s）给出全合法方案，0 次护栏驳回；
- **真机 Source API ECO 回写（4.11s）**：自动拆除旧线、给腾空引脚打 No-Connect、把 3 根信号迁移到安全引脚（`IO14` / `IO13` / `IO32`），并在空白区按 10 格点放置 2 颗立创基础库 4.7kΩ 上拉电阻（`R5/R6`, `C17673`）接 `3V3`；
- **真机复检 & 实编译**：回读实时网表 **PinSync Lint `0 Error / 0 Warning`**、**JLCEDA `sch_Drc.check` `0 违规`**，自动生成的 [board_pins.h](./examples/case3_esp32_traps/generated_board_pins.h) 与自检固件经 `arduino-cli`（ESP32 Core 4.0.0）**实编译通过**（详见 [live_eco_report.json](./examples/case3_esp32_traps/live_eco_report.json)）。

| 修复前（原生 DRC=0，暗藏 5 处 ESP32 陷阱） | 修复后（AI 自动 ECO 回写：迁移 3 脚 + 补 2 颗 4.7kΩ 上拉，DRC=0） |
|---|---|
| ![修复前原理图](./docs/images/live_eco_before.png) | ![修复后原理图](./docs/images/live_eco_after.png) |

---

### 2. 反向闭环：5-MCU 可打板级码生图 + 动态两行 A4 黄金网格（`pinsync synth-sch --board-ready`）

直接输入嵌入式固件引脚定义（支持 **ESP32 / ESP32-S3 / ESP32-C3 / STM32F103C8T6 / RP2040**），自动先体检并重映射不安全引脚，再调用 JLCEDA Source API 一键绘制规范原理图；所有立创料号均已抽离至可配置声明式器件库 [rules/lcsc_parts.yaml](./rules/lcsc_parts.yaml)（优先选用免换料费的 JLCPCB 基础库，支持 `pinsync search-part` 检索）：
- **动态两行 A4 网格布局引擎**：严格 `20u` 等距通道、跨行垂直列对齐、底边严格避让 A4 标题栏（`Y >= 205`）；
- **可打板完整最小系统（`--board-ready` / `--with-power` / `--with-clock`）**：
  - **Type-C 5V → 3.3V 完整电源树**：Type-C 16P（`C2765186`）+ 双 `5.1kΩ` CC 下拉（`C27834`）+ `AMS1117-3.3`（`C6186`）+ `10µF / 22µF` 滤波电容；
  - **芯片专属时钟与启动存储**：STM32 自动加挂 **8MHz 外部晶振（`C115962`）+ 双 22pF 负载电容** 与 **`BOOT0` 10kΩ 下拉**；RP2040 自动加挂 **12MHz 晶振（`C9002`）+ 1kΩ 阻尼电阻** 与 **W25Q128 16MB QSPI 启动 Flash（`C97521`）**；
  - **工程级电路细节**：共母线去耦电容（`C1 // C2`）、竖向堆叠 RC/分压电路（真实红点 T-junction）、标准 Power T-bar 与 Ground 符号、双 I²C 共存（`BME280 + OLED`）、自动 **4P SWD 调试口**、蜂鸣器/继电器自动升级为 **NPN S8050 低边驱动 + 并联 `SS14 (C2480)` 续流二极管**；
- **全流程真机验收**：以下两块跨芯片练习板均达成 **`0 DRC`、`0 Lint`、`0 Diff`、外向标签 `100%` 对齐（ESP32 `20/20`，STM32 `31/31`）**。

```bash
# ESP32 气象站（BME280 + EC11 编码器 + 电池 ADC 分压 + 蜂鸣器 S8050/SS14 驱动）
pinsync synth-sch --firmware examples/case6_esp32_weather_station/weather_station.h --name WeatherStation --out tmp/ws --apply-live

# STM32F103 智能温控与继电器板（双 I2C BME280+OLED + 4P SWD + BOOT0 10k 下拉 + 继电器 S8050/SS14 驱动）
pinsync synth-sch --firmware examples/case7_stm32_smart_controller/stm32_controller.h --name STM32_Controller --out tmp/stm32 --apply-live
```

| ESP32 气象站（7 模块对齐网格 · 20/20 标签对齐 · 0 DRC） | STM32F103 智能控制器（双 I²C + SWD + BOOT0 + SS14 续流 · 31/31 对齐 · 0 DRC） |
|---|---|
| ![ESP32气象站](./docs/images/live_synth_weather_station.png) | ![STM32智能控制器](./docs/images/live_synth_stm32_controller.png) |

**可打板级 `--board-ready` 真机实测（`STM32F103 + Type-C 5V→3.3V AMS1117 电源树 + 8MHz 外部晶振 + 双 I²C + SWD + VBUS_5V 继电器 S8050/SS14`，26 器件 / 9 模块 · `audit-layout` 13/13 PASS · 0 轮额外重试首轮直接收敛 · `0 DRC` · `0 Lint --strict-power` · `0 Diff`）**：

```bash
# 一键生成可打板完整最小系统并联动 PCB 导入 + 15 项 DFM 审计
pinsync synth-sch --firmware examples/case7_stm32_smart_controller/stm32_controller.h --name STM32_BoardReady --board-ready --out tmp/stm32_br --apply-live
pinsync pcb-audit --live --schematic tmp/stm32_br/synth_ir.json --format markdown
```

| STM32F103 `--board-ready`（26 器件 / 9 模块 · Pass-0 收敛 · 0 DRC · 0 Diff） | RP2040 `--board-ready`（57 脚 + 12MHz + W25Q128 · Pass-0 收敛 · 0 DRC · 0 Diff） |
|---|---|
| ![STM32可打板级码生图真机实测](./docs/images/live_synth_stm32_boardready.png) | ![RP2040可打板级码生图真机实测](./docs/images/live_synth_rp2040_boardready.png) |

> 同步真机实测 **完整 1-Click PCB 闭环**（在 `STM32可打板智能控制板_PinSync` 与 `LXPlayer_蓝牙音乐盒底板` 两块真实板卡上全程零手调坐标）：`pinsync pcb-place --live --apply-live --board-outline --mounting-holes --tidy-silkscreen`（USB-C 自动 `180°` 贴顶边开口朝外 + DevKit 双排母座 `J1A/J1B` 自动同心平行锁死标准 `25.40 mm` 排距并禁放高大接插件 + 晶振与双 22pF 负载电容紧贴 MCU OSC 引脚 + 去耦电容紧贴 VDD 焊盘 + 布局后 **Auto-Fit 自动紧致板框与水平居中** + 完整封装包络丝印避黄框）→ `pinsync pcb-finish --autoroute --clear-routing --pour-gnd --export-preview --export-fab`（嘉立创 `ULTRA_FAST` 引擎 100% 布通 + **Rule 15 锐角/90° 走线带 DRC 回滚自动修平** + 双层实心 GND 铺铜与 Clearance 冲突自动自愈 + 内置 IPC-2221 载流/LDO 热核算 + 15 文件 Gerber 发布包自动核验 → 两块板 **15 项 PCB DFM 审计全部 `PASS`：`0 Errors · 0 原生 DRC · 0 未布飞线 · 0 锐角走线`**，其中 `LXPlayer_蓝牙音乐盒底板` 达成 **`0 Errors · 0 Warnings`**）。
>
> ![STM32全流程自动布局布线PCB真机实测](./docs/images/live_pcb_stm32_routed.png)

---

### 3. 存量原理图一键美化与模块化分框（`pinsync tidy`）

对**任意已有**嘉立创原理图（如 555 锂电呼吸灯板 `555锂电呼吸灯板_569892`），一键执行 `pinsync tidy --project 555 --out tmp/tidy_out`：单源去重影、外向标签避让、自动避碰器件属性、按拓扑聚类绘制等距模块化虚线边框与标题，并**数学证明优化前后全板网表 100% 电气等价（`0 diff`）+ `sch_Drc.check` 归零（6 警告 → 0 违规）**：

| 优化前（6 项离格警告 + 多处标签压芯片/压电源符号/无模块划分） | 优化后（`pinsync tidy`：4 模块等距分框 · 0 DRC · 100% 电气等价） |
|---|---|
| ![555优化前](./docs/images/live_tidy_555_before.png) | ![555优化后](./docs/images/live_tidy_555_after.png) |

---

### 4. 杂乱原理图全画布模块化重排（`pinsync tidy --relayout`）+ 13 项几何质检门禁与 PMARS 自动 Refine 自愈（`pinsync audit-layout`）

针对器件散乱堆砌的存量原理图，支持通过 `pinsync tidy --relayout` 直接基于纯网表拓扑自动聚类模块、采用纯 Source API 重排至两行 A4 对齐网格（保留全部 LCSC 封装与 BOM 属性），并自动执行 **13 项全量几何质检门禁**；若首轮检出可修复几何违规，自动触发 **PMARS Refine 自愈闭环**（动态收紧/扩张框边距与标签间隙并原地重绘复验）：
- 同排模块框间距 `>= 15u`（`FRAME_OVERLAP_OR_TIGHT_GUTTER`）
- 上下排模块垂直留白不压标题（`FRAME_VERTICAL_OVERLAP`）
- 所有框严格位于 A4 安全内边界 `X: 20..1142`（`FRAME_A4_BORDER_VIOLATION`）
- 右半区严格避让 A4 标题栏 `Y >= 205`（`FRAME_TITLE_BLOCK_VIOLATION`）
- 外向 `NetLabel` 100% 对齐校验（`NETLABEL_ALIGNMENT_INCOMPLETE`）
- `NetLabel` 与器件本体碰撞扫描（`TEXT_COLLISION_DETECTED`）
- `NetLabel` 与 `NetLabel` 两两遮挡扫描（`NETLABEL_TEXT_OVERLAP`）
- 器件 `Designator/Name/Value` 属性与绿线/邻近器件碰撞扫描（`COMPONENT_ATTR_COLLISION`）
- 器件本体越出所属模块虚线框扫描（`COMPONENT_OUTSIDE_FRAME`）
- 电气 `0 DRC`（`DRC_NON_ZERO`）

```bash
# 10 器件散乱演示板一键模块化重排（实测 37s 完成：4 框严丝合缝 20u 中缝 + 离 A4 右红边留白 15u + 0 DRC + NETLIST_DIFFS: []）
pinsync tidy --project PinSync_Relayout_Demo --relayout --out tmp/relayout_out

# 独立只读几何质检门禁
pinsync audit-layout --project PinSync_Relayout_Demo --format markdown
```

![杂乱原理图自动模块化重排真机结果](./docs/images/live_relayout_after.png)

---

## 原生零依赖 MCP Server（`pinsync mcp`）

PinSync-EDA 内置零第三方依赖的 stdio JSON-RPC 2.0 MCP Server（同时兼容 `Content-Length` 帧协议与 NDJSON），可直接接入 **Antigravity / Claude Code / Codex / Cursor / Trae** 等任意 MCP 客户端：

```json
{
  "mcpServers": {
    "pinsync-eda": {
      "command": "pinsync",
      "args": ["mcp"]
    }
  }
}
```

暴露的 **14 个标准 MCP 工具**：

| MCP 工具名 | 核心能力 |
|---|---|
| `pinsync_doctor` | 探测本机 `lceda-pro` CLI 桥接、运行中会话窗口与 `arduino-cli` 工具链 |
| `pinsync_extract` | 离线 `.eprj3`/`.esch2`/`.net` 或在线 JLCEDA 多页（`--page`）拓扑提取 |
| `pinsync_lint` | 5-MCU 引脚、STM32 AF 复用矩阵与跨电压域语义 ERC 体检 |
| `pinsync_diff` | 原理图 ↔ 嵌入式固件（支持 `#ifdef`/宏嵌套/`enum`/`platformio.ini`）双向 Diff 与 `--fix` |
| `pinsync_sch_diff` | 原理图改版语义 Diff（剥离 UUID/坐标噪声，输出 BOM/改线/ERC 增量/固件波及行号） |
| `pinsync_gen_bsp` | 自动生成 `board_pins.h` + 上电自检固件并可选真编译验证 |
| `pinsync_agent_fix` | AI 闭环自愈规划、确定性安全护栏与真机 Source API ECO 写回 |
| `pinsync_synth_sch` | 5-MCU 可打板级码生图（支持 `--board-ready` 全贴片最小系统与 `--devkit-baseboard` 路线 A 插接底板模式） |
| `pinsync_search_part` | 检索声明式立创/JLCPCB 器件库（`rules/lcsc_parts.yaml`，支持按基础库/分类过滤） |
| `pinsync_tidy` | 存量原理图原地美化或 `--relayout` 全画布重排（含电气等价证明 + PMARS Refine 自愈） |
| `pinsync_audit_layout` | 只读 13 项几何与视觉质检门禁（框间距、标题实高、A4 边界、标题栏、标签/属性/电源符号碰撞、器件与文字出框、导线覆盖引脚杆身 `WIRE_PIN_OVERLAP`、电气 DRC 分级校验） |
| `pinsync_pcb_audit` | 只读 15 项 PCB DFM、布局、走线拐角与 DRC 审计（原生 DRC 树、未布飞线、去耦电容/晶振/晶振负载电容距离、安装孔碰撞、USB-C 接口贴边、丝印压焊盘/出板边、JLCPCB 线宽/过孔/板边安全距、封装重叠、锐角 `<85°` 酸蚀陷阱与 `90°` 走线拐角自动检测，及原理图 BOM 核对与分房建议） |
| `pinsync_pcb_place` | PCB 侧一键引脚重心模块化布局（USB-C 自动贴顶边朝外、顶/侧/底边接插件对齐与竖贴旋转、晶振与负载电容配对紧贴 MCU OSC 脚、去耦电容竖向紧贴 VDD 焊盘、Auto-Fit 自动紧致居中板框、HPWL `0°/90°/180°/270°` 最短飞线优化、幂等 4× M3 安装孔与完整封装包络丝印避黄框） |
| `pinsync_pcb_finish` | PCB 侧一键收尾管线：默认 `ULTRA_FAST` 极速自动布线（宽电源线类 + `ignoreNets`）、双层实心 GND 铺铜（大小写无关幂等清理 + `objs[0]` 槽孔冲突冗余 GND 线段自动自愈）、IPC-2221 载流与 LDO 热核算、矢量 SVG 视觉预览、以及带**未布飞线/碰撞安全门禁 + Gerber 发布包图层核验**的 JLCPCB 打板三件套导出 |

---

## 多厂商大模型统一实测矩阵（G6）

在同一代码版本（`8d53af2`）与同一组 5 个标准测试案例（Case 1–Case 5，含真实 `arduino-cli` ESP32 编译校验）下，实测 **5 家国内外主流大模型厂商 + 离线确定性引擎基线**，全部达成 **5/5（100%）通过**（完整报告与逐厂商原始 JSON 日志见 [benchmarks/RESULTS.md](./benchmarks/RESULTS.md) 与 [benchmarks/runs/20261230T152746Z](./benchmarks/runs/20261230T152746Z)）：

| 厂商 | 模型名称 / 版本 | Case 1 (正常ESP32+实编译) | Case 2 (错配自愈) | Case 3 (陷阱ECO+实编译) | Case 4 (STM32) | Case 5 (残缺鲁棒) | 总通过 | 轮数 / 护栏驳回 | Case 3 耗时 |
|---|---|---|---|---|---|---|---|---|---|
| **Deterministic** | `pinsync-core-0.1.0` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | — | — |
| **DeepSeek** | `deepseek-chat` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | 1 轮 / 0 驳回 | 2.51s |
| **Google** | `gemini-3.5-flash-lite` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | 1 轮 / 0 驳回 | 3.48s |
| **Anthropic** | `claude-sonnet-4-6` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | 1 轮 / 0 驳回 | 6.14s |
| **OpenAI** | `gpt-6.1-sol` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | 1 轮 / 0 驳回 | 13.34s |
| **Zhipu-GLM** | `glm-4-flash` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | **2 轮 / 1 驳回** | 17.26s |

> **关键亮点（确定性安全护栏真实生效）**：轻量模型 `glm-4-flash` 在 Case 3 第 1 轮给出了 1 处不合规引脚提案，被 PinSync 确定性护栏实时拦截并回传违规原因，第 2 轮随即自我修正并收敛至 `0 Lint Error / 0 Warning / 实编译通过`——直接证明了「确定性规则底座 + LLM 闭环」在跨模型、跨尺寸场景下的工程可靠性。

---

## 目标验收表

详见 [ACCEPTANCE.md](./ACCEPTANCE.md)（与官网立项验收指标严格一致，**加权完成度 100%**）：

| 编号 | 核心目标 | 权重 | 状态 |
|---|---|---|---|
| **G1** | `.eprj3`（含 `.esch2` 几何求解）与 `lceda-pro` CLI 多页双通道工程提取 | 20% | ✅ 已实现并真机实测通过 |
| **G2** | MCU 硬件电气约束静态体检（ESP32 / STM32F103 / RP2040） | 20% | ✅ 已实现并真机实测通过 |
| **G3** | 原理图 ↔ 嵌入式固件双向一致性 Diff 校验与自动修复 | 20% | ✅ 已实现并真机实测通过 |
| **G4** | BSP 引脚头文件 & 上电自检固件自动生成 + `arduino-cli` 编译闭环 | 15% | ✅ 已实现并真机编译通过 |
| **G5** | AI 驱动异常自愈、`lceda-pro` ECO 写回与电气/几何双门禁收敛 | 15% | ✅ 已实现并真机收敛归零 |
| **G6** | 标准 `SKILL.md` + 原生 12 工具 MCP Server + 5 大厂商模型统一实测矩阵 | 10% | ✅ 已完成（5 大厂商 5/5 实测通过 + 实编译） |

---

## 快速安装与常用命令

### 环境要求
- **Python 3.10+**（零第三方必需依赖）
- **嘉立创 EDA 专业版（JLCEDA Pro）v4.1.118+**（在线 CLI 模式需启动桌面客户端；离线 `.eprj3`/`.esch2` 体检模式无需启动）
- 可选：`arduino-cli`（用于 G4/G5 生成固件的真实编译验证）

### 安装

```bash
git clone https://github.com/guojiyan66-ctrl/pinsync-eda.git
cd pinsync-eda
pip install -e .
```

### 全命令速查

```bash
# 0. 检查本机嘉立创 EDA 专业版 CLI 桥接、运行窗口与编译工具链状态
pinsync doctor

# 1a. 离线通道：从 .eprj3（含原生 .esch2 几何解析）或 Protel2 .net 提取 Hardware IR
pinsync extract --source examples/case1_lx_player_esp32/project.eprj3 --out tmp/case1_ir.json

# 1b. 在线通道：从运行中的 JLCEDA Pro 实时采集指定工程/图页
pinsync extract --live --project 555 --page P1 --out tmp/live_ir.json

# 2. 执行 MCU 硬件约束静态体检（示例：检测 Case 3 的 4 类 ESP32 硬件陷阱）
pinsync lint --source examples/case3_esp32_traps/project.eprj3 --wifi --format markdown

# 3. 原理图与嵌入式固件双向一致性校验（支持 -D 条件宏、PlatformIO build_flags 与 --fix 自动修复）
pinsync diff --source examples/case1_lx_player_esp32/project.eprj3 --firmware examples/case2_pin_mismatch/firmware

# 3b. 原理图改版语义 Diff（对比两版 .eprj3/.net/IR 或 --after-live，输出 BOM/改线/ERC 增量/固件波及行号）
pinsync sch-diff --before rev1.eprj3 --after rev2.eprj3 --firmware ./firmware --fail-on-regression

# 4. 生成 BSP 与上电自检固件并自动调用真实编译器（arduino-cli）验证
pinsync gen-bsp --source examples/case1_lx_player_esp32/project.eprj3 --out tmp/case1_bsp --verify

# 5. 启动 AI Agent 自愈闭环（支持离线确定性兜底或多厂商大模型 + 真机 ECO 写回）
pinsync agent-fix --source examples/case3_esp32_traps/project.eprj3 --wifi --out tmp/case3_fix --verify-bsp

# 6. 可打板级码生图（支持 --board-ready 自动加 Type-C 电源树 + 晶振 + RP2040 QSPI Flash）
pinsync synth-sch --firmware examples/case7_stm32_smart_controller/stm32_controller.h --name STM32_Controller --board-ready --out tmp/stm32 --apply-live

# 6b. 检索声明式立创/JLCPCB 基础件库
pinsync search-part AMS1117 --basic-only

# 7a. 存量原理图原地美化与模块化分框（0 DRC + 电气等价 + 几何门禁）
pinsync tidy --project 555 --out tmp/tidy_out

# 7b. 杂乱原理图全画布模块化自动重排（两行 A4 网格 + 0 DRC + 电气等价 + 几何门禁）
pinsync tidy --project PinSync_Relayout_Demo --relayout --out tmp/relayout_out

# 8. 只读几何与视觉质检门禁（检查框间距、A4 边界、标题栏、文字碰撞与 DRC）
pinsync audit-layout --project PinSync_Relayout_Demo --format markdown

# 8b. PCB 侧 15 项 DFM/布局/走线拐角/丝印/板边/DRC 审计（支持在线 --live 或离线 .eprj3/.epcb2/.json + --schematic BOM 核对与分房）
pinsync pcb-audit --live --project MyBoard --schematic tmp/ir.json --format markdown

# 8c. PCB 模块化自动预布局（HPWL 朝向优化 + 圆角板框 + 4x M3 定位孔 + 丝印避焊盘）
pinsync pcb-place --live --apply-live --import-changes --board-outline --mounting-holes --tidy-silkscreen --project MyBoard --out tmp/pcb_place

# 8d. PCB 一键收尾（双层 GND 覆铜 + 可选 --autoroute 异步自动布线 + 导出 JLCPCB Gerber/BOM/CPL 生产包）
pinsync pcb-finish --pour-gnd --export-fab --project MyBoard --out tmp/pcb_finish

# 9. 启动原生零依赖 stdio MCP Server（14 个原生工具）
pinsync mcp

# 10. 运行单元测试（80/80，含全模板 Node 语法校验、15 项 PCB 审计、DevKit 双排母座锁距与 PCB 预布局/收尾测试）与多厂商大模型统一评测矩阵（输出 benchmarks/RESULTS.md）
python -m unittest discover -s tests -v
python benchmarks/run_matrix.py --deterministic --verify-compile
```

---

## 目录结构

```text
pinsync-eda/
├── src/pinsync_eda/       # 核心引擎：双通道提取(.esch2 几何求解)、5-MCU/AF/电压域体检、预处理器级固件 Diff、改版语义 Diff(sch-diff)、BSP、AI ECO、可打板/插接底板双模式码生图、重排、13 项原理图几何门禁+Refine、15 项 PCB DFM/拐角审计(pcb-audit) + PCB 预布局(pcb-place) + PCB 覆铜/自动布线/打板包(pcb-finish)、14 工具 MCP Server 与 importlib.resources JS 模板引擎（js_loader.py）
│   └── js_templates/      # 13 个独立 JLCEDA Pro Source/PCB API JS 模板（含 @include 复用片段，零 Python f-string 转义，wheel 打包安全）
├── rules/                 # 声明式 5-MCU 规则库、立创/JLCPCB 基础件库（lcsc_parts.yaml）、防遮挡绘图规范（drafting_standards.yaml）与 PCB DFM 规范（pcb_dfm_standards.yaml）
├── skills/pinsync-eda/    # 通用 Agent Skill（SKILL.md，适配 Antigravity / Claude Code / Codex / Trae）
├── examples/              # 8 个可运行案例（含 555 呼吸灯、正常/错配/陷阱/跨芯片/残缺工程、ESP32 气象站与 STM32 控制器）
├── benchmarks/            # 多模型统一评测脚本与 5 大厂商实测日志/报告（benchmarks/RESULTS.md）
├── docs/images/           # JLCEDA Pro v4.1.148 真机实测导出高清成果图
├── tests/                 # 80 项单元测试与回归测试（含全量 13 模板 node --check 与双阶段严序门禁、AF/电压域 ERC、预处理器解析、sch-diff、可打板与插接底板合成、13 项原理图几何门禁/Refine、15 项 PCB DFM/拐角审计、DevKit 母座锁距与 PCB 预布局/覆铜/生产包）
├── ACCEPTANCE.md          # 立项目标验收表与验证命令
└── README.md
```

---

## 开源协议

MIT License
