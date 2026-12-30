# PinSync-EDA 目标验收表

> 参赛话题：`#嘉立创EDA AI生态热身赛`  
> 赛道：AI Agent 赛道（官方选题 #11：嵌入式开发 AI 助手）  
> 达标线：加权完成度 ≥ 80%（目标 100%）

## 一、核心目标与权重

| 编号 | 核心目标 | 权重 | 客观验收标准 | 验证命令 | 当前状态 |
|---|---|---|---|---|---|
| **G1** | **嘉立创工程双通道提取**：支持离线 `.eprj3` 目录与在线 `lceda-pro` CLI 会话提取器件、引脚、网络拓扑输出标准化 Hardware IR JSON | 20% | 对 5 个测试案例运行提取：正常案例器件/网络/总线准确率 100%；残缺案例优雅降级不崩溃 | `pinsync extract ...` & `python -m unittest tests/test_extract.py` | ✅ 已完成（已实测 JLCEDA Pro v4.1.148） |
| **G2** | **MCU 硬件约束静态体检**：内置 ESP32 / STM32F103 / RP2040 约束规则库，自动检出仅输入脚误用、Strapping 冲突、电源错接、I²C 缺上拉、外设冲突 | 20% | Case 3 埋入的 ≥ 4 类典型隐患 100% 检出，Case 1 正常工程 0 误报 | `pinsync lint ...` & `python -m unittest tests/test_lint.py` | ✅ 已完成 |
| **G3** | **软硬双向一致性 Diff**：解析嵌入式固件引脚宏/外设配置与原理图网表比对，精准识别引脚互换、编号错配、未接线外设 | 20% | Case 2 交叉错配案例 100% 检出全部 4 处引脚不一致并标注源码行号 | `pinsync diff ...` & `python -m unittest tests/test_diff.py` | ✅ 已完成 |
| **G4** | **BSP 与硬件自检固件生成 + 编译闭环**：自动生成 `board_pins.h`、初始化骨架及 I²C/SPI/GPIO 自检固件并调用真实编译器校验 | 15% | Case 1 与 Case 4 生成固件通过编译器校验（退出码 `0`，`0 error`） | `pinsync gen-bsp --verify` & `python -m unittest tests/test_bsp.py` | ✅ 已完成（ESP32 Core 4.0.0 实测编译通过） |
| **G5** | **AI 驱动异常自愈与 ECO 写回闭环**：Agent 规划修复方案，自动生成固件修复补丁或通过 `lceda-pro` CLI Source API 写回原理图修改，并复跑 `lint`/`diff`/`sch_Drc.check`/编译 | 15% | Case 2（固件侧自愈）与 Case 3（原理图侧 ECO 写回）复检违例归零 | `pinsync agent-fix ...` & `python -m unittest tests/test_eco_agent.py` | ✅ 已完成（已于 JLCEDA Pro v4.1.148 真机完成 DeepSeek + Source API ECO 实机回写、DRC=0 复检与 ESP32 实编译收敛） |
| **G6** | **Agent Skill + 原生 MCP Server + 多厂商大模型实测验证**：提供 `SKILL.md`、9 工具 stdio MCP Server 与统一评测脚本，使用同一版本与同一组测试样例验证多家主流大模型 | 10% | 实测通过 ≥ 5 家主流厂商模型，公开模型名/版本、命令、日志与比对结果 | `python benchmarks/run_matrix.py --config benchmarks/providers.example.json --deterministic --verify-compile` | ✅ 已完成（同一版本 `8d53af2` 实测 5 大厂商 DeepSeek / Google / Anthropic / OpenAI / Zhipu-GLM + Deterministic 全部 5/5 通过并含 `arduino-cli` 真编译，见 `benchmarks/RESULTS.md`） |

---

## 二、测试案例矩阵（5 个可运行案例，覆盖正常与异常场景）

| 案例 ID | 场景类型 | 说明 | 验证维度 |
|---|---|---|---|
| **Case 1** | 正常 · 多总线复杂板 | ESP32 音乐盒（SPI SD + I²C OLED + I²S 功放 + EC11 编码器） | G1, G2(0误报), G3(0差异), G4(编译通过) |
| **Case 2** | 异常 · 软硬引脚漂移 | 有线版原理图 + 蓝牙版固件混配（OLED SDA/SCL 互换、SD MOSI/MISO 互换） | G3(精准定位4处错配), G5(自动生成固件 Patch 并编译归零) |
| **Case 3** | 异常 · MCU 硬件陷阱 | ESP32 传感板埋入：GPIO34 接输出、GPIO12 Strapping 冲突、I²C 缺上拉、Wi-Fi 下用 ADC2 | G2(100%检出), G5(规划合法引脚 + `lceda-pro` ECO 写回 + DRC 归零) |
| **Case 4** | 正常 · 跨芯片泛化 | STM32F103C8T6 / RP2040 传感控制板（UART + I²C + PWM） | G1, G2, G4(跨架构规则库与 BSP 泛化) |
| **Case 5** | 异常 · 残缺脏工程 | 含悬空引脚、未命名网络、缺失型号/属性的异常 `.eprj3` 工程 | G1(鲁棒性降级不崩溃 + 输出可操作补全清单) |
