# LLM 调用

不同模型服务商（Provider）提供的 API（Application Programming Interface，应用程序接口）协议和响应格式存在差异。如果直接在 AgentRuntime 中处理这些差异，模型调用与 Agent Loop 的执行逻辑就会耦合。

Noverin 使用 **LiteLLM 统一模型调用**，并自行定义 **ModelReply 统一内部响应格式**，使 Runtime 无需关心底层使用的是哪家模型服务。LLM 指 Large Language Model（大语言模型）。

![模型响应的统一处理流程](assets/llm-provider.svg)

**图解：** Runtime 通过 ModelGateway（统一模型接口）调用 ModelClient，由后者准备模型配置、服务地址和 API Key。LiteLLM 负责适配不同服务商的协议并发起模型请求；收到响应后，Noverin 的 LiteLLMTransport（传输适配层）处理流式输出，并将不同协议的回复转换为 ModelReply。Runtime 最终只处理统一的 ModelReply。

## 1. 统一模型调用

LiteLLM 是复用的模型调用库，负责不同服务商的 API 适配，不参与 Agent Loop 的控制与工具执行。

| 组件 | 职责 |
| --- | --- |
| ModelGateway | 定义 Runtime 调用模型的接口 |
| ModelClient | 管理模型配置、凭据作用域与暂时性错误重试（仅未发送流式增量时） |
| LiteLLMTransport | 组装请求、调用 LiteLLM、处理流式响应并转换 ModelReply |
| LiteLLM | 通过 `acompletion` / `aresponses` 调用不同模型服务 |

## 2. 统一模型响应（ModelReply）

LiteLLM 已提供一层协议标准化，但 Chat Completions 和 Responses 等接口的返回结构仍有差异。Noverin 自行维护 ModelReply，将这些差异限制在 LLM 模块内部，而不是让 Runtime 处理不同的返回格式。

```python
@dataclass
class ModelReply:
    content: str | None
    reasoning: str | None
    tool_calls: list[dict[str, Any]]
    usage: dict[str, int]
    stop_reason: str | None = None
```

| 字段 | 含义 |
| --- | --- |
| content | 模型回复文本 |
| reasoning | 模型接口提供的推理内容 |
| tool_calls | 工具调用意图，包括名称与参数 |
| usage | Token 用量统计 |
| stop_reason | 模型停止生成的原因 |

例如，Chat Completions 从 `choices[0].message.tool_calls` 读取工具调用，Responses 从 `output` 中的 `function_call` 项读取。Noverin 在 `transport.py` 中将两者转换为统一的 `ModelReply.tool_calls`，Runtime 使用同一套逻辑执行工具。

模型返回 `read(path="auth.py")` 只是调用意图，实际读取文件由 Harness 完成。ModelReply 还通过 `truncated` 属性识别输出截断，供 Runtime 判断回复是否完整。

这样设计的价值是解耦：更换模型服务商或底层调用库时，只要内部接口和响应契约保持一致，就无需修改 Agent Loop。

## 3. 接入配置

依赖 LiteLLM 1.108.17 LTS（Long-Term Support，长期支持版）。Qwen 使用 LiteLLM 的 dashscope 前缀；OpenAI Responses 使用 openai 前缀和显式服务地址。本地回环模型使用代理环境时需配置 `NO_PROXY`，否则拒绝请求。自定义网关、推理、截图和缓存用量仍需真实接口回归验证。

参考：[OpenHands LLM 实现](https://github.com/OpenHands/software-agent-sdk/blob/main/openhands-sdk/openhands/sdk/llm/llm.py)。

源码：[ModelClient](../backend/src/noverin/llm/client.py) · [LiteLLMTransport](../backend/src/noverin/llm/transport.py) · [ModelReply / ModelGateway](../backend/src/noverin/llm/types.py) · [适配测试](../backend/tests/test_provider_adapters.py)。

---

[目录](README.md) · [上一章：Memory](05-memory.md) · [下一章：工具系统](07-tools.md)
