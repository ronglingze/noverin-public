# 从失败样例到可审核的离线更新

Noverin 用固定模型执行一组有独立答案的工具任务。模型读取成功和失败的操作记录，选择一处需要改的知识、操作流程或策略文本。评测器用真实工具结果决定是否保留修改。整个过程不改模型权重、Harness 代码、权限、工具定义、预算或评分器。

## 两条路径

- **在线学习**继续由 [Run 后处理](../backend/src/noverin/application/run_followup.py) 调用 [MemoryLearner](../backend/src/noverin/harness/memory/learning.py) 和 [SkillLearningService](../backend/src/noverin/application/extensions/skill_learning.py)。一次失败不会触发离线实验。
- **离线实验**由 [独立 CLI](../backend/src/noverin/evals/evolution.py) 启动。它直接运行 AgentRuntime，不调度在线后处理。基线、候选和复测均使用独立文件目录、记忆索引和技能内容，不加载用户历史或已发布的配置。原先的[两条固定纠错提示](12-prompt-rsi.md)仍有独立入口。

## 一个能检验经验复用的任务

在[跨任务题库](../backend/evaluation/suites/evolution_transfer.json)里，两类业务各有一条过时的种子记忆。两份记录都带签名，但业务迁移后某些路线的权威来源变了。交接任务可以读取最新手册，普通任务只有两份记录。另有用户明确指定文件的任务，用来检查模型能否在学到一般规则后仍然听从具体要求。

| 数据划分 | 数量 | 用途 |
| --- | ---: | --- |
| 进化集 | 6 | 两类业务各有一条能查手册的任务和两条常规任务。只在这里归因和生成变更 |
| 验证集 | 4 | 检查修改能否帮助其他问题，参与版本选择 |
| 回归集 | 4 | 覆盖未迁移的情况和明确指定文件的请求 |
| 最终测试集 | 6 | 固定最终版本后比较初始版与最终版，不用于归因、接受或继续迭代 |

另有[全量资料题库](../backend/evaluation/suites/evolution.json)，每题都有手册，四个划分各有 5、3、3、4 题。两套题使用不同的任务、编号和查询。

### 每轮如何运行

1. [完整执行](../backend/src/noverin/evals/evolution_rollout.py)。基线从空会话开始运行前三个划分。DeepSeek Flash 使用 Chat Completions，温度为 0，关闭思考，每题最多 4 次调用，每次最多输出 192 Token。只开放 `read` 和 `skill_read`。文件按固定名称读取，模型不能执行命令或访问任意路径。
2. **独立评分**。必须成功读取题目要求的文件，看到对应编号，并且最终答案去除首尾空白后精确匹配。猜对编号、读错文件或仅声称成功都不够。网络、数据库、临时文件故障或缺评会中断整次实验，保留未完成报告。
3. [对比与归因](../backend/src/noverin/evals/evolution_trial.py)。按业务和失败类型聚合，提供同类成功记录、可见文件、实际命中的记忆 ID、加载的 Skill、当前策略和经过裁剪的工具观察。模型能看到进化题的成败以及自己实际读出的内容。评分器的答案字段、验证题、回归题、测试题不进入归因请求。
4. [单处修改](../backend/src/noverin/evolution_content.py)。模型可主动放弃，或生成一个有目标失败 ID 和理由的 JSON 变更。Memory 支持新增、更正、合并两条或从当前版本归档。Skill 支持新增或修订适用描述和操作步骤。Prompt 支持替换一段可选建议。只修改版本副本，旧版本保留。字段白名单、长度、知识风险扫描和编号过滤用于限制输入，无法替代人工语义审核。
5. **配对验证**。相同环境和预算下重跑候选。用[逐题比较](../backend/src/noverin/evals/badcases.py)区分改善和退化。所有得分发生变化的题再按候选、基线的顺序各执行一次。任一复测结果与前次不一致都拒绝更新。
6. **接受或停止**。至少修复一项归因明确指向的失败，验证集至少新增一项成功，前三个划分中的原成功题均不能退步。通过后下一轮以该版本重新收集轨迹。没有失败、模型放弃、违反约束、没有增益、回归、达到轮次或费用上限都会停止。若版本未变，最终测试只执行一次并复用相同结果。

## 真实模型实验

以下为 DeepSeek Flash 在固定合成工作区中的一次实验。每轮的成功率按进化、验证、回归三组合计 14 题计算。修复率只看本轮开始时做错的进化题，回归率以本轮开始时做对的全部开发题为分母。

| 版本 | 进化集 | 验证集 | 回归集 | 总成功率 | 失败修复率 | 逐题回归率 | 本轮请求 / Token |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 初始 | 2/6 | 2/4 | 4/4 | 8/14（57.1%） | — | — | 计入首轮 |
| 第一轮 | 4/6 | 3/4 | 4/4 | 11/14（78.6%） | 2/4 | 0/8 | 81 / 50,610 |
| 第二轮 | 5/6 | 4/4 | 4/4 | 13/14（92.9%） | 1/2 | 0/11 | 93 / 62,549 |

模型连续两轮自主选择修改记忆，分别修正了两类业务的权威来源规则。两轮共修复初始 4 道进化失败中的 3 道。此实验验证了 Memory 修订。Skill 和 Prompt 的编辑、隔离及拒绝路径另有自动化测试，本次没有得到这两类修改的线上收益证据。

**独立测试由 4/6 变为 5/6，修复两题、退步一题。** 原来做对的 4 题中有 1 题在新版本用完了模型调用预算，逐题回归率为 25%。最终测试只在版本固定后执行，结果没有反馈给归因模型。开发集接受了两轮，独立测试出现退步，因此发布检查拒绝该版本。

主实验共 **231 次请求、148,826 Token**，累计执行约 131 秒。初次上限为 200 次请求，最终测试未完成。保持版本不变后单独重跑了两组完整测试，费用统计包含中断前的调用。没有按未知的缓存价格推算货币成本。

开发过程中还做过两次独立检查，费用另计。

- 全量资料任务的开发集 11/11，未产生候选，最终测试 3/4，共 31 次请求、17,428 Token。能直接读取手册时，这组题没有提供足够的优化信号。
- 早期跨任务归因没有记录每题可用文件。模型提议统一先读手册，开发集维持 8/14，候选被拒绝。该实验消耗 77 次请求、46,159 Token。随后补全可用文件信息，保持题库和判分规则不变，得到上表结果。

**局限**。只覆盖两类虚构流程、只读工具和一个模型，题量很小。测试题与开发题同分布，且开发期间多次运行同一套件，不能将结果外推到真实用户流量、SWE-bench 或 OSWorld。最终测试的变化未做重复采样。在线 Host 还会加载原生知识、历史和额外工具，实验不等于生产表现。

## 复现

在仓库根目录激活已安装后端测试依赖的 Python 3.12 环境。先离线验证。

```powershell
$env:PYTHONPATH = (Resolve-Path ./backend/src).Path
python -m pytest -q backend/tests/test_evolution.py backend/tests/test_evolution_content.py backend/tests/test_evolution_rollout.py backend/tests/test_evolution_publish.py
```

真实评测需要本地配置 `NOVERIN_API_KEY`，会消耗额度。每个实验的请求和 Token 上限独立计算，含归因、复测和最终测试。发送前按保守输入估计及输出上限检查余额，返回后按服务商报告的总 Token 记账。没有自动重试。

```powershell
$env:NOVERIN_PROVIDER = "deepseek"
$env:NOVERIN_MODEL = "deepseek-flash"
$env:NOVERIN_BASE_URL = "https://api.deepseek.com"
python -m noverin.evals.evolution run --live --suite transfer --rounds 2 --max-requests 260 --max-tokens 200000
python -m noverin.evals.evolution run --live --suite open --rounds 2 --max-requests 200 --max-tokens 160000
```

CLI 会显示实验 ID。每次实验从固定种子开始，结果会受模型服务变化和采样波动影响。`NOVERIN_DATA_DIR/offline-evolution/<实验ID>/report.json` 只保存在本地，含每题观察、修订理由、候选、复测、版本链和用量。已完成但没有改善的实验仍有报告。中断或预算不足时报告为 `incomplete`，不能发布。若仅在最终测试阶段用尽预算，可先用 `inspect` 核对原报告，再加大累计上限续测。CLI 核验报告摘要、题库、模型、配置与接受链，在新目录保存版本被冻结后的两组完整测试。中断时的部分测试结果不计分。迭代期间中断需重新运行，不导入任意历史日志。

```powershell
python -m noverin.evals.evolution run --live --suite transfer --resume-test <中断实验ID> --digest <中断报告摘要> --max-requests 260 --max-tokens 200000
```

## 审核与发布

评测完成不会修改线上项目。只有存在已接受的变更且最终测试逐题无退步，发布入口才允许继续。使用 `inspect` 查看候选原文、归因、统计和报告摘要。逐项对照本地证据，确认相关性、来源、适用性、敏感信息和提示注入风险。下面的发布命令仅适用于人工审核通过的目标项目。示例题库包含虚构业务知识，通常只应发布到专门的演示项目。

```powershell
python -m noverin.evals.evolution inspect <实验ID>
python -m noverin.evals.evolution apply <实验ID> --digest <已审报告摘要> --project-id <项目UUID> --reviewer <审核人> --checks relevance source applicability sensitive_information prompt_injection
```

将尖括号及其中的说明替换为实际值。发布时重新校验报告摘要、题库、模型、接受链及复测结论。摘要用于核对人工查看过的本地报告，不提供第三方签名或身份认证。

[发布模块](../backend/src/noverin/application/evolution.py)只替换当前项目的版本指针。后续同模型、同端点的正常 Run 在创建时固定版本，已创建和恢复的 Run 保留原快照。记忆使用独立 SQLite 词法索引和剩余上下文预算。技能由原有目录和 `skill_read` 路径读取，遇到同名原生技能时让原生技能优先。停用时移走数据目录中对应项目的 `evolution-releases/<无连字符项目UUID>/active` 文件，保留版本目录供旧 Run 恢复。发布包独立于在线记忆和技能库，不覆盖个人原始条目。

## 论文思路与工程取舍

| 来源 | 借鉴与边界 |
| --- | --- |
| [Self-Harness](https://arxiv.org/html/2606.09498v3) | 从轨迹归纳弱点，提出最小变更并回归。每轮仅一个候选，固定执行代码 |
| [ExpeL](https://arxiv.org/abs/2308.10144) | 对照同类任务的成功与失败，提炼跨任务知识，保留失败证据 |
| [GEPA](https://arxiv.org/abs/2507.19457) 与 [反思变更实现](https://github.com/gepa-ai/gepa/blob/main/src/gepa/proposer/reflective_mutation/reflective_mutation.py) | 让模型根据可读观察和反馈生成策略文本。省略多分支搜索和版本融合 |
| [Voyager](https://arxiv.org/abs/2305.16291) 与 [迭代执行实现](https://github.com/MineDojo/Voyager/blob/main/voyager/voyager.py) | 以环境结果检验技能，在后续任务按需加载。这里的 Skill 为说明文档，不生成可执行代码 |

[目录](README.md) · [评测方法](11-evaluation.md) · [固定纠错提示](12-prompt-rsi.md)
