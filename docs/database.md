# 数据库

## 解决什么问题

**为什么需要持久化？** Run、审批和检查点必须在 Host 重启后仍可读取。SQLite 是本地文件数据库；SQLAlchemy 提供 ORM（对象关系映射，让 Python 对象对应数据库表）和事务（一组操作共同提交或撤销）；Alembic 负责表结构迁移（升级现有数据库结构）。默认文件为 `NOVERIN_DATA_DIR` 下的 `noverin.db`。[数据库入口](../backend/src/noverin/database/session.py)

![持久化与恢复边界](assets/storage.svg)

**图解：** 上排表示数据如何写入：业务层（Application）直接使用数据库接口，Harness 通过传入的存储接口或回调读写数据；数据库访问层（Repository）封装部分查询和事务，最终由 SQLite 保存。下排是三类实际数据：项目与会话、执行记录、长期知识与权限。例如 Host 重启后，仍可读取旧 Run 的检查点判断是否能够恢复。并非所有 SQL 都集中在 Repository。

## 业务对象

Project、Conversation、Run、Task 和 Automation 的职责与关系见 [业务对象与 Agent 启动](02-agent-setup.md#2-业务对象)。

## 保存哪些数据

| 数据 | 作用 |
| --- | --- |
| Project、Conversation、Message | 绑定工作区并保存会话历史，消息搜索使用 SQLite FTS5（全文搜索扩展） |
| Run、Event、Checkpoint、工具日志、Evidence | 回放过程、恢复安全的执行边界、追查副作用 |
| Memory、Wiki、Skill | 保存长期知识、来源和审核状态；有效 Memory / Wiki 使用 knowledge_fts 全文索引 |
| Task、审批、自动化、设置 | 保存跨 Run 的规格、权限和触发记录 |

## Repository 与事务

Repository 封装复杂查询和原子写入，例如自动化任务认领、Memory/Wiki 保存、权限规则查询和 Evidence 归档。Application 为事件写入提供格式校验，为恢复提供 Checkpoint 和工具日志查询。纯读取批次中断后，Checkpoint 可保留已确认的读取结果，未完成调用仍以工具日志中的实际状态为准。[模型](../backend/src/noverin/database/models/) · [Repository](../backend/src/noverin/database/repositories/) · [恢复流程](08-checkpoint.md)

桌面应用授权只由当前 Run 的活跃桌面会话持有。审批决策和命中结果会保存，签名密钥可用时，现有权限规则表也保存匹配应用身份和 Run ID 的审计规则。Run 结束释放会话和授权，沿用现有表结构。 [桌面授权流程](07-tools.md#42-桌面授权)

## 表结构迁移

修改表结构时，在 `backend/` 运行 `alembic revision --autogenerate -m "describe change"`，检查迁移脚本后用 `alembic upgrade head` 验证。Host 启动会应用已有迁移。0003 迁移为有效 Memory / Wiki 建立全文索引并回填已有记录，由触发器维护。原始学习结果、完成标记及可选向量缓存复用现有键值存储，不增加独立数据库。0004 迁移为工具执行日志增加幂等键、请求摘要和有界结果缓存；旧记录保留，不能作为新幂等请求复用。[迁移目录](../backend/src/noverin/database/migrations/)
