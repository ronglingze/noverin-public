# 长期记忆（Memory）

Context 管理当前 Run 的历史，Memory 让 Agent 在不同 Run 之间复用知识和经验。

例如，Agent 第一次找到项目配置文件的位置，下次遇到相关任务时，就可以直接查找这条记忆，而不必重新搜索整个项目。

Noverin 采用**两阶段异步记忆学习 + Skill 蒸馏 + 混合检索**：Run 结束后异步学习知识与经验，识别可复用的操作流程；下一次 Run 开始前查找相关记忆。

> **重要边界：Memory 学习发生在推理期，是对执行经验的持久化整理，不是模型参数训练。** Reflection / Maintenance / Skill Learning 模型负责生成或整合知识候选，系统保存的是 Memory、Wiki、Skill 记录及其索引；不会执行反向传播，也不会更新主模型权重或 LoRA Adapter。

## 1. 记忆生命周期

![四种长期记忆与两条学习路径](assets/memory-types.svg)

**图解：** 长期记忆按用途分为四种。Core、Semantic、Episodic Memory 由 LLM 提取与分类，再与旧记忆整合；Procedural Memory 先匹配多个 Run 中的相似执行轨迹，再提炼为 Skill。两条学习路径独立管理，普通记忆按规则审核，Skill 需人工审核后安装。

### 1.1 两阶段异步记忆学习

**问题：** 直接保存所有对话容易产生大量重复、无关或错误的记忆。

**解决方法：** 从执行记录中提取有用经验，再与已有记忆比较。

![记忆学习与复用闭环](assets/knowledge-lifecycle.svg)

**图解：**

- **Extraction（经验提取）：** 筛选执行轨迹，将用户目标、工具结果和回复交给 Reflection LLM。模型输出结构化 JSON，每次最多提取 5 条记忆，包含类型、标题、摘要、正文、适用范围及来源证据。代码校验格式、证据引用与风险内容。
- **Consolidation（记忆整合）：** 根据新记忆的标题和摘要查找相关旧记忆，结合精确匹配、Jaccard 相似度与混合检索去重、筛选；必要时调用 Maintenance LLM 判断新增或更新。更新已生效的记忆时，生成新的候选版本，保留旧版本。

例如，Agent 找到配置文件 `config/settings.yaml`。第一阶段提取文件位置，第二阶段检查是否已经保存过这条知识。审核通过后，下次任务就可以复用。

### 1.2 记忆分类与审核

记忆类型由系统预先定义。前三种由 Reflection LLM 在提取阶段根据 Prompt 判断类别，代码校验模型输出；第四种由独立的 Skill Learning 生成。

| 类型 | LLM 输出字段 | 示例 | 默认审核 |
| --- | --- | --- | --- |
| Core Memory（核心记忆） | `kind=semantic`，带 `core_key` | 用户要求保留原有 API | 人工 |
| Semantic Memory（语义记忆） | `kind=semantic`，无 `core_key` | 项目配置文件的位置 | 符合条件时自动 |
| Episodic Memory（情景记忆） | `kind=episodic` | 上次构建失败的原因及解决方法 | 符合条件时自动 |
| Procedural Memory（程序性记忆） | 不属于 `kind`，由 Skill Learning 生成 | 检查环境、安装依赖、运行测试的操作流程 | 人工 |

Core Memory 不是独立的 `kind`。自动提取时，只有引用用户输入的语义记忆才能设置 `core_key`，用于标记明确、长期有效的用户偏好或约束。程序性记忆由独立的 Skill 学习机制生成，见 1.3。

项目 Wiki 独立维护项目知识，需要人工审核，不属于上述 LLM 记忆分类。

**为什么要审核？** 模型提取的经验不一定正确，也不能随意修改用户偏好。

默认采用分级审核：有明确来源、证据充分且风险较低的普通记忆可以自动生效；核心记忆、来源不明或风险较高的内容，以及修改人工审核过的记忆，需要用户确认。只有生效的记忆（active）才能参与正常检索。

自动审核只检查来源和风险，不保证事实正确。

情景记忆只有失败证据时保留为候选。若引用失败步骤，当前 Run 需要提供同一工具在后续轮次成功的证据。结果不确定时需人工复核。详见 [Prompt 回归与记忆检索评测](12-prompt-rsi.md)。

[离线自优化](13-offline-evolution.md)由 CLI 单独启动，比较多次执行的成败并复测候选。已审核的离线版本使用项目独立索引，在原生记忆和 Wiki 使用完预算后按剩余额度补充。离线实验不回写在线学习库。

### 1.3 程序性记忆（Procedural Memory）：Skill 自学习

**问题：** Agent 多次执行相似任务，仍需要重复探索操作流程。

**解决方法：** 将重复出现的执行流程提炼为可复用的 Skill（程序性记忆）。Skill Learning 与前面的两阶段记忆学习独立运行，不是 Reflection LLM 输出的记忆分类。

1. **轨迹筛选：** 从已完成的非计划模式 Run 中提取有效的成功工具步骤，至少需要两个步骤。
2. **相似轨迹匹配：** 根据工具调用顺序与参数名生成签名，或按工具名称集合计算 Jaccard 相似度（阈值 0.8）。相似流程至少出现两次，才进入可审核状态。
3. **Skill 蒸馏（Skill Distillation）：** 先按规则生成基础操作流程；配置 Skill Learning LLM 后，进一步提炼操作步骤、适用范围、验证方法及失败恢复方式。
4. **审核与复用：** 用户审核并安装 Skill 后，后续 Run 可以查看 Skill 目录，按需调用 `skill_read` 读取操作流程。

例如，Agent 多次执行「检查 Python 环境 → 安装依赖 → 运行测试」，就可以将这套流程整理成 Skill。与 Episodic Memory 记录某次测试失败的原因不同，Skill 记录以后遇到同类任务应该怎么做。

## 2. 混合检索（Hybrid Retrieval）

**问题：** 用户的表达可能与记忆中的文字不同，仅靠关键词容易找不到相关知识。

**解决方法：** 同时使用 BM25（关键词检索）与 Embedding（语义向量检索），再通过 RRF 合并排名。

![混合检索与上下文预算](assets/memory-hybrid-retrieval.svg)

**图解：** 新 Run 根据当前任务查找有效记忆和项目 Wiki，选出相关知识并加入 Context。

例如，用户询问「Python 解释器冲突」：

| 检索方式 | 如何查找 |
| --- | --- |
| BM25 | 匹配 Python、解释器等关键词 |
| Embedding | 将文本转为向量，通过余弦相似度找到含义接近的记忆，例如「Conda 与 venv 同时激活」 |
| RRF（倒数排名融合） | 合并两种检索的排名，优先选择排名靠前的记忆 |

RRF 不直接相加两种检索的原始分数，而是将名次转换为分数后相加：`1 / (60 + rank)`。这样可以综合关键词和语义检索的结果。

为了控制 Context 长度，优先提供核心记忆，并为 Memory 和 Wiki 选择相关知识索引，默认最多 8 条、2048 Token。模型需要具体内容时，再通过 `memory_read` 或 `wiki_read` 读取正文，而不是一次加载全部记忆。

BM25 使用 SQLite FTS5 实现，向量也保存在 SQLite 中，无需额外向量数据库。Embedding 未配置或调用失败时，仅使用 BM25。

## 3. 设计取舍与指标口径

### 为什么采用两阶段学习？

经验提取和记忆整合分开处理：第一阶段只负责从执行轨迹中找出有证据的候选知识；第二阶段再与已有记忆比较，决定新增还是形成新版本。这样可以降低重复记忆和错误覆盖的风险。

自动审核只检查来源、证据和风险，不等于事实一定正确。因此，核心记忆、来源不明或风险较高的内容，以及需要修改人工审核过的知识，仍要求用户确认。Skill 则需要人工审核和安装后才能复用。

### 为什么 Memory 只先提供索引？

新 Run 只加载少量相关知识索引，模型判断需要时再调用 read 工具读取正文。这样既能让模型知道“可能有可用经验”，又避免把所有记忆塞进每轮 Context。

### 简历指标如何计算？

跨 Run 消融实验第二轮中，Memory 机制使平均工具调用次数降低 **82.1%**，平均任务耗时降低 **61.4%**。

- **工具调用次数：** 从每条 Run 的 Trace 中统计工具调用事件数，再对固定任务集求平均。
- **任务耗时：** 统计每个后续 Run 从任务启动到执行记录收集完成的端到端耗时，再对相同任务集求平均。
- **降低比例：** 分别计算（no-memory 对照组平均值 − 完整 Memory 组平均值）÷ no-memory 对照组平均值。

实验采用跨 Run 任务：先在一个 Run 中形成可复用经验，再在后续 Run 中处理相关任务；比较完整 Memory 与关闭 Memory 的表现。指标反映经验复用减少重复探索的效果，不代表模型训练速度或模型参数发生变化。

源码：[经验提取与整合](../backend/src/noverin/harness/memory/learning.py) · [混合检索](../backend/src/noverin/harness/memory/retrieval.py) · [记忆管理](../backend/src/noverin/harness/memory/service.py) · [Run 后处理](../backend/src/noverin/application/run_followup.py) · [Skill 学习](../backend/src/noverin/application/extensions/skill_learning.py)
---

[目录](README.md) · [上一章：Context](04-context.md) · [下一章：LLM 调用](06-llm.md)
