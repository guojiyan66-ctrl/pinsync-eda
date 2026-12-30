# PinSync-EDA 多厂商模型统一评测报告（G6）

> 生成时间（UTC）：`20261230T152746Z`  
> 代码版本（Git Commit）：`8d53af2`  
> 复现命令：`python benchmarks/run_matrix.py --config benchmarks/providers.example.json --deterministic --verify-compile`  
> 原始日志目录：`benchmarks/runs/20261230T152746Z/`  
> 评测标准：使用**同一代码版本**与**同一组 5 个标准测试案例（Case 1–Case 5）**，按厂商逐一实测（含真实 `arduino-cli` 实编译校验）。

| 厂商 | 模型名称 / 版本 | Case 1 (正常ESP32) | Case 2 (错配自愈) | Case 3 (陷阱ECO) | Case 4 (STM32) | Case 5 (残缺鲁棒) | 总通过 | 轮数 / 驳回 | Case 3 耗时 |
|---|---|---|---|---|---|---|---|---|---|
| **Deterministic** | `pinsync-core-0.1.0` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | — | — |
| **Google** | `gemini-3.5-flash-lite` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | 1 轮 / 0 驳回 | 3.48s |
| **Anthropic** | `claude-sonnet-4-6` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | 1 轮 / 0 驳回 | 6.14s |
| **OpenAI** | `gpt-6.1-sol` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | 1 轮 / 0 驳回 | 13.34s |
| **DeepSeek** | `deepseek-chat` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | 1 轮 / 0 驳回 | 2.51s |
| **Zhipu-GLM** | `glm-4-flash` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | 2 轮 / 1 驳回 | 17.26s |

## 如何新增并验证更多厂商模型

1. 参考 `benchmarks/providers.example.json`（或创建本地忽略文件 `benchmarks/providers.local.json` / `.env`）；
2. 在环境变量或 `.env` 中设置对应厂商 API Key（支持 `DEEPSEEK_API_KEY`、`GEMINI_API_KEY`、`ZHIPU_API_KEY`、`OPENAI_API_KEY` 等，且支持 `*_BASE_URL` / `*_MODEL` 覆盖）；
3. 运行 `python benchmarks/run_matrix.py --config benchmarks/providers.example.json --deterministic --verify-compile`，脚本将自动跳过未设密钥的厂商，并对全部已配置厂商输出完整实测日志与本报告。
