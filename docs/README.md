# Noverin · 面试学习指南

Noverin 是面向 Coding 与 Computer Use 场景的本地桌面 Agent Harness，重点解决长程任务中的执行可靠性、上下文膨胀、跨 Run 经验复用、工具调用开销和桌面操作安全问题。

**核心定位：这是一个推理期执行系统，不是模型训练框架。** LLM 在每一轮决定下一步做什么，Harness 负责组织上下文、调度工具、执行权限控制、保存状态和验证结果。Memory 更新的是持久化知识与 Skill，不更新模型参数。

## 面试开场介绍（约 20 秒）

Noverin 是我开发的一个本地桌面 Agent，主要面向代码修改、文件操作和 Computer Use 等多轮工具交互任务。我主要负责 Agent Harness 的设计与实现，围绕执行可靠性、上下文管理、跨任务记忆和工具调度等方面完善系统，并通过 SWE-bench Verified 和 OSWorld 进行端到端评测。

面试开场先介绍到这里，具体技术细节根据面试官的追问展开。

## 项目主线

| 长程任务中的问题 | Noverin 的核心实现 | 对应简历内容 |
| --- | --- | --- |
| Agent 重复调用、任务中断后无法安全续跑 | ReAct Runtime、预算控制、重复调用检测、Checkpoint、工具幂等 | Agent Runtime 可靠性设计 |
| 历史和工具结果不断增长，视觉输入占用大量 Token | 渐进式摘要、滚动摘要、异步混合压缩、视觉按需加载与 Image Offloading | Context Engineering |
| 新 Run 反复探索相同问题，经验难以复用 | 两阶段异步记忆学习、Skill 蒸馏、BM25 + Embedding + RRF | Memory 与经验自进化 |
| 工具声明、Server 启动和中间结果带来额外开销 | Progressive Disclosure、Lazy Loading MCP、Code Mode、并行只读调用 | Tools Engineering |
| 桌面界面变化、误操作和多任务争用 | AX Tree + Screenshot、目标校验、桌面独占租约、审批与人工接管 | Computer Use 与桌面安全 |

## 建议阅读顺序

| 顺序 | 文档 | 需要掌握的问题 |
| --- | --- | --- |
| 01 | [整体架构](01-architecture.md) | Harness 与 LLM 如何分工？一次任务经过哪些模块？ |
| 02 | [Runtime](03-runtime.md) | Agent Loop 如何运行？预算、重复调用检测和停止条件如何工作？ |
| 03 | [Context](04-context.md) | 如何控制每轮输入长度？文本摘要和视觉历史如何压缩？ |
| 04 | [Memory](05-memory.md) | 如何在 Run 结束后提取经验，并在下一次 Run 中检索复用？ |
| 05 | [Tools 与 Computer Use](07-tools.md) | 工具如何发现、启动、编排和执行？桌面操作如何保证安全？ |
| 06 | [Checkpoint 与恢复](08-checkpoint.md) | 中断后如何判断能否恢复，如何避免重复副作用？ |
| 07 | [Trace 与 Evidence](09-trace.md) | 如何记录执行过程、工具结果和 Token 用量？ |
| 08 | [评测与指标](11-evaluation.md) | 简历中的结果如何计算？哪些是官方分数，哪些是估算指标？ |
| 09 | [从失败样例到 Prompt 回归](12-prompt-rsi.md) | 如何验证修订修复了失败样例，又保住原来能做对的题？ |
| 10 | [离线自优化](13-offline-evolution.md) | 如何从成功和失败中修订经验？为什么总分提高后仍可能拒绝发布？ |

[Task 与 Automation](10-automation.md) 是跨 Run 任务管理和定时触发扩展，了解整体架构后再阅读即可。

## 简历指标速览

| 模块 | 指标 | 结果 |
| --- | --- | --- |
| 端到端任务 | SWE-bench Verified（50 题）解决率 | ReAct 76.0% → Noverin 80.0% |
| 端到端任务 | OSWorld 2.1 Offline（50 题）官方平均得分 | ReAct 58.4% → Noverin 65.2% |
| Runtime | 受控故障注入 | 58/58 可恢复故障成功恢复；42/42 不安全恢复被拦截 |
| Runtime | 工具执行 | 560 次工具请求未出现重复副作用 |
| Context | 峰值文本上下文 Token 估算量 | 降低 33.8% |
| Context | OSWorld 离线重放累计视觉 Token 估算量 | 降低 86.2% |
| Memory | 跨 Run 消融第二轮平均工具调用次数 / 任务耗时 | 分别降低 82.1% / 61.4% |
| Memory | 20 条标注查询的词法检索宏平均 Recall@3 | 82.5% |
| Prompt 回归 | 6 道受控无选项工具任务，要求证据和精确作答 | 1/6 → 6/6（开发回归集） |
| Tools | Code Mode 工具结果估算 Token 量 | 降低约 42.0% |

## 学习时抓住四个问题

每个模块都按同一条主线理解：

1. **解决什么问题**：长程 Agent 在这里遇到的具体瓶颈是什么？
2. **如何实现**：数据从哪里来，经过哪些组件，最后产生什么结果？
3. **为什么这样设计**：相比简单方案，取舍是什么？有什么边界？
4. **指标如何计算**：统计对象、分母、聚合方式和对照组分别是什么？

优先掌握简历中出现的机制和指标。环境安装命令、历史运行记录和逐项配置快照不作为本学习文档的主线。

[返回项目首页](../README.md)
