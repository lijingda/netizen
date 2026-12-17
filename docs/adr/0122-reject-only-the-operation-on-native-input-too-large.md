---
status: accepted
date: 2026-12-17
amends: 0093
related: 0088, 0090, 0112
---

# 原生超长输入拒绝只拒绝本次操作

## 背景

[ADR 0093](0093-reject-only-the-operation-on-native-provider-mismatch.md) 规定：App Server 在提交前以结构化
`ModelProviderError` 拒绝时，这个响应证明输入未投递，只拒绝本次操作；其他错误仍按各操作原有的未知规则处理。

App Server 还在提交前检查输入长度。`turn/start` 和 `turn/steer` 把输入中所有文本的字符数相加（`turn/start` 还计入
ExternalMessage 的 `toolOutput` 文本），超过 `MAX_USER_INPUT_TEXT_CHARS`（1,048,576，即 2^20）就返回 `-32602`，`data` 为
`{"input_error_code": "input_too_large", "max_chars": …, "actual_chars": …}`
（[错误构造](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server/src/request_processors/turn_processor.rs#L635-L645)、
[turn/start](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server/src/request_processors/turn_processor.rs#L655-L713)、
[turn/steer](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/app-server/src/request_processors/turn_processor.rs#L1303-L1335)）。
在这之前只有读取会话、直接输入资格、模型提供方和 `toolOutput` 形状这些只读检查；修改 MCP 策略、会话设置和提交都在它之后。
0.177.3 与 0.178.0 的实现相同。0.178.0 升级审查的独立复核用随附 App Server 和回环 mock provider 实测：SDK 抛出带上述
`data` 的 `InvalidParamsError`，模型请求数为零，会话历史不变，随后的短输入正常执行。

Netizen 目前不识别这个错误：

- 普通与定时首轮 `turn/start`、Side 首轮以及 ExternalMessage 把它当作结果未知，关闭整个实例的输入准入，直到重启。
- 普通、Side 与 Goal 的 steer 不关闭准入，但把它当作未分类错误：用户看不到原因，未投递的附件也不清理。

飞书入口都有远低于该上限的长度界限（引用和转发各 16,000 字符，补充上下文 64,000 字符），但定时计划内容和 Agent 写的
协作消息没有显式上限。触发很少，一旦触发却会停掉整个实例。

## 决定

修订 ADR 0093：在“已验证未投递”分类中增加原生超长输入拒绝。

1. **只认一种结构化形状**：公开 `InvalidParamsError`、code `-32602`、`data` 为字典，`input_error_code` 等于
   `input_too_large`，且 `max_chars`、`actual_chars` 为非负整数（不含布尔值）。不匹配文案或异常链；其他 `-32602` 和形状不符的响应仍按
   本次操作原有的规则处理。原生若改变形状，分类自然回到原有的未知规则，由下文的探针在升级时发现。
2. **只用于携带输入的请求**：普通与定时首轮 `turn/start`、Side `turn/start`、ExternalMessage 的启动或加入，以及普通、
   Side 与 Goal 物理 Turn 的 steer。resume、fork、compact、rename 不携带输入，不适用。Goal 目标最多 4,000 字符，
   Goal 的 set／`start_goal_operation` 仍按 ADR 0093 由 SDK helper 管理，不改。
3. **处理与 ADR 0093 相同**：只拒绝本次操作，不关闭其他 Binding 的准入，不重试，不截断或拆分输入，不新建 Thread。
   保留 Binding、正在运行的执行和 Goal 状态，不提交上下文游标或成功回执。未启动 Turn 的订阅排期释放，Side 保持
   open/idle，定时首轮以 `input_rejected` 释放，协作工具回执报告被拒绝，已验证未投递的附件按 ADR 0090 清理。
   steer 被拒时原 Turn 继续运行，本条输入不进入该 Turn。
4. **提示用原生数据**：告诉用户本条输入约有多少字符、原生上限是多少，建议精简或分多条发送。数字取自本次响应的
   `data`，Netizen 不保存这个上限。
5. **不在本地预检长度**：上限属于原生（ADR 0112），以后可能改变。Netizen 不复制这个数字，不预先拒绝、截断或拆分输入。
6. 两类提交前拒绝在 Runtime 中共用一个“原生提交前拒绝”契约；只涉及 resume 的处理仍只认模型提供方拒绝。

## 理由

- 原生响应本身证明了未投递：检查在提交之前，形状是结构化的，独立复核测得零模型请求。按 AGENTS.md 的原则，应在能证明
  的最小范围内失败，而不是停掉整个实例。
- 本地预检长度看似更早拦截，但要复制原生的计数规则和上限，原生调整后会悄悄失配，违反 ADR 0112 的委托原则。
- 只给定时计划加长度上限覆盖不了协作消息等其他入口，同样要复制原生数字。
- 接受现状的代价是罕见但完整的实例停机；修复复用 ADR 0093 的处理路径，成本小。

## 验证

- 行为测试覆盖分类边界：其他 `-32602`、缺少 `data` 或字段类型不符、`input_error_code` 取其他值、只有文案、相同 `data`
  但异常类型为 `InvalidRequestError`，都不能识别。另覆盖各入口的资源释放、状态保留，以及其他 Binding 仍可提交。
- 隔离探针 `provider-admission` 增加超长输入场景：通过生产 Runtime、真实随附 App Server 和 mock provider 提交超长输入，
  确认模型请求数为零、准入保持开放、同一 Binding 随后可以继续。它属于每次 SDK 升级都运行的隔离组，原生改变错误形状时
  探针失败。
