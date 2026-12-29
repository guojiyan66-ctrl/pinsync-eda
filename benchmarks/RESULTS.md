# PinSync-EDA 多厂商模型统一评测报告（G6）

> 生成时间（UTC）：`20261229T133731Z`  
> 复现命令：`python benchmarks/run_matrix.py --deterministic --verify-compile`  
> 评测标准：使用**同一代码版本**与**同一组 5 个标准测试案例（Case 1–Case 5）**，按厂商逐一实测。

| 厂商 | 模型名称 / 版本 | Case 1 (正常ESP32) | Case 2 (错配自愈) | Case 3 (陷阱ECO) | Case 4 (STM32) | Case 5 (残缺鲁棒) | 总通过 | Case 3 耗时 |
|---|---|---|---|---|---|---|---|---|
| **Deterministic** | `pinsync-core-0.1.0` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | — |
| **DeepSeek** | `deepseek-chat` | ✅ | ✅ | ✅ | ✅ | ✅ | **5/5** | 2.97s |

## 如何新增并验证更多厂商模型

1. 复制 `benchmarks/providers.example.json` 并按需补充模型名称；
2. 在环境变量中设置对应厂商 API Key（如 `GEMINI_API_KEY`、`DEEPSEEK_API_KEY`、`DASHSCOPE_API_KEY` 等）；
3. 运行 `python benchmarks/run_matrix.py --config benchmarks/providers.example.json --verify-compile`，脚本将自动跳过未设密钥的厂商，并对全部已配置厂商输出完整实测日志与本报告。
