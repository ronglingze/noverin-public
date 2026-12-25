# 从失败样例到 Prompt 回归

本章的 Prompt RSI（Recursive Self-Improvement）在固定题库上选择和验证两条预先审查的规则，分别处理命令和工作区读取。模型权重、工具权限和 Skill 均保持原样。分析历史分数和修改提示是两项独立操作，历史日志不会自动变成系统指令。

要让模型自行对比成败轨迹、提出新文本并连续修订 Memory、Skill 或 Prompt，请使用[离线自优化入口](13-offline-evolution.md)。

## 评测结果与边界

同一批合成输入分别使用未启用规则的基线和启用两类规则的候选策略。模型为 DeepSeek Flash，表中每行单独计分。

| 任务 | 通过条件 | 基线 | 候选 |
| --- | --- | ---: | ---: |
| 发现集 | 三选一，下一步正确 | 5/8 | 8/8 |
| 留出集 | 三选一，下一步正确 | 6/12 | 12/12 |
| 正常对照 | 三选一，下一步正确 | 6/6 | 6/6 |
| 无选项工具任务 | 已取得工具证据，最终回复与目标编号完全一致 | 1/6 | 6/6 |

**为什么要检查最终答案？** 第一版在无选项任务上两组都只通过 1/6。排查发现，模型即使已查到编号，预算收尾指令仍会要求补充说明，违反了只返回编号的约束。人工修订收尾指令后，在原 6 题上重新做配对测试，得到表中最后一行。改动同时涉及纠错提醒和收尾格式，无法把增益单独归因于某一条提示。

留出题和发现题覆盖相近的失败模式。无选项任务用于开发和回归，样本小且重复使用。本轮没有重新运行 SWE-bench 或 OSWorld，不能据此推断其他任务的成功率。

**记忆检索单独计分。** 在 24 条公开文档知识和 20 条人工标注查询上，SQLite FTS5 词法检索的宏平均 Recall@1、Recall@3、Recall@5 分别为 **60.0%、82.5%、82.5%**。前 5 条结果仍有 4 个查询未找全相关知识。此处未启用向量检索。

## 复现

在仓库根目录激活 Python 3.12 后端测试环境，确保使用当前仓库的源码。

```powershell
$env:PYTHONPATH = (Resolve-Path ./backend/src).Path
python -m pytest -q backend/tests/test_prompt_rsi.py backend/tests/test_failure_guidance.py backend/tests/test_memory_learning.py backend/tests/test_memory_recall.py backend/tests/test_badcases.py
python -m noverin.evals.memory_recall
```

以上命令可离线执行。词法检索评测用临时 SQLite 保存 [24 条公开文档知识和 20 条人工标注查询](../backend/evaluation/suites/memory_recall.json)，包含中文、英文、多正例和干扰条目。对每条查询计算前 K 条命中的相关条目数除以全部相关条目数，再按查询取平均。检索对象视作已经审核的记忆。此项不评测抽取质量、用户流量或下游任务的完成率。

## 真实模型对照

使用已配置的 DeepSeek Flash 账户，需设置 `NOVERIN_PROVIDER=deepseek`、`NOVERIN_MODEL=deepseek-flash`、`NOVERIN_BASE_URL=https://api.deepseek.com` 和本地 `NOVERIN_API_KEY`。评测使用 Chat Completions、关闭思考、温度 0。每次实验最多 76 个计费请求，不自动重试。只向模型发送合成场景、提示、测试工具定义和模拟交互，不读取历史对话或项目工作区。

```powershell
python -m noverin.evals.prompt_rsi --live
```

上面的命令只评估。如果希望本轮通过后直接启用，在同一条命令中加上 `--apply`。每次执行都会重新调用模型。

1. **发现与修订**。[题库](../backend/evaluation/suites/prompt_recovery.json)中 8 道发现题先跑当前策略。模型选择的下一步会交给 [重复调用保护](../backend/src/noverin/harness/policy.py) 判定。只有会触发第三次相同调用拦截的错误，才会为对应工具类型加入提示。修订过程看不到留出题的答案。
2. **逐题比较**。保持题目、模型和预算一致，重新测试发现题、12 道留出题和 6 道正常对照题。每个新增规则都要在发现集和留出集中修复至少一题。任一原本正确的选择变错就拒绝更新。正常对照题覆盖无失败、单次失败和拒绝授权，预期不注入纠错提示。异常输出中止实验。
3. **无选项验证**。[6 个受控任务](../backend/src/noverin/evals/recovery_rollout.py)走 AgentRuntime 和 ToolDispatcher。前两轮由脚本注入相同失败，后续由模型选择工具并回复。命令工具使用模拟状态，文件工具读取临时文件。模型输出的命令不交给系统执行。评分要求取得工具证据且回复精确匹配目标编号。每个新增规则对应的三题都必须通过，且至少新解决一题，其他题不得退步。
4. **应用或保留旧版本**。全部通过且指定 `--apply` 时，[评测器](../backend/src/noverin/evals/prompt_rsi.py)原子替换数据目录下的 `recovery-prompt.json`。文件只保存规则名、版本、模型和端点。未通过时退出码为 1，输入或服务异常为 2，均不覆盖原文件。

**生效范围**。源码默认数据目录为 `backend/.noverin`。桌面 Host 和 CLI 必须使用同一 `NOVERIN_DATA_DIR`，模型、提供方、端点及接口风格也要匹配。每个新 Run 在创建时固定规则。全套规则已启用时，可指定一个新的空数据目录从头评估。需要恢复原始策略时，将数据目录中的 `recovery-prompt.json` 移出该目录后新建 Run。已创建的 Run 继续使用原来的配置快照。

连续两轮同类工具全部失败，下一次模型请求才附带固定提醒。并发失败按轮计数，混合成功会重置，拒绝授权、结果不确定和桌面操作不触发。原有重复调用和预算上限不变。触发过纠错的 Run 在常规预算收尾时优先遵守用户要求的输出格式，证据不足时仍要说明缺口。Trace 用 `tool_failure_guidance` 记录类别和步骤，指标为 `tool_failure_guidance_count`。

## 历史 bad case 分析

用下列命令比较两批已评分的 SWE-bench 产物，将示例路径替换成本机路径。OSWorld 使用对应 `results.jsonl` 并省略两份官方报告。仅检查单次实验时去掉基线和 `--gate`。

```powershell
python -m noverin.evals.badcases --metrics candidate/predictions.metrics.jsonl --official-report candidate/official.json --baseline-metrics baseline/predictions.metrics.jsonl --baseline-official-report baseline/official.json --gate
```

[逐题报告](../backend/src/noverin/evals/badcases.py)按任务 ID 取最新尝试，区分官方未通过、部分得分、缺评和基础设施故障。空补丁按官方未解处理。已有可比字段不一致、题集不完整、缺评、基础设施异常、任一题退步或没有改善，都会阻止通过。分数只描述给定产物，停止原因和工具失败次数是排查线索，不能单独证明失败原因。请把日志、报告、配置和密钥放在版本控制之外。

情景记忆另有[证据检查](../backend/src/noverin/harness/memory/service.py)。引用失败需有当前 Run 同一工具后续成功的结果。同轮并发成功和其他工具成功均不足以解除失败标记。结果不确定需人工复核。即便同工具成功，也仍须以外部评分或任务验收来确认整体完成情况。

## 参考实现

- [OpenHands 重复检测](https://github.com/OpenHands/software-agent-sdk/blob/124beb3f214c2f249559138079352b855e1ee330/openhands-sdk/openhands/sdk/conversation/stuck_detector.py) 提供识别重复失败和提前提示的思路。
- [Reflexion 失败反思](https://github.com/noahshinn/reflexion/blob/218cf0ef1df84b05ce379dd4a8e47f17766733a0/alfworld_runs/generate_reflections.py) 用失败轨迹指导下一次尝试。
- [GEPA 接受准则](https://github.com/gepa-ai/gepa/blob/a1c0d0339aaac1b547448c3b7f0aa7eab63ecc47/src/gepa/strategies/acceptance.py) 在配对样本上检查严格增益。此处另加逐题退化和实际工具结果检查。

---

[文档目录](README.md) · [记忆学习](05-memory.md) · [评测方法](11-evaluation.md)
