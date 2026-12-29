---
status: accepted
date: 2026-12-12
amends: 0011, 0029, 0039, 0096
amended_by: 0126
related: 0061, 0070, 0071, 0090, 0115, 0118
---

# 精简输入来源包装，并以真实模型评测守住效果

2026-12-29 修订：[ADR 0126](0126-read-group-history-on-demand-instead-of-catch-up.md)
新输入不再携带补充消息和省略状态，逐条引用沿用 v3 信封，旧历史仍可识别。

## 背景

Netizen 把每条输入包装后交给原生 Agent：当前消息 trailer（[ADR 0029](0029-project-current-message-provenance-into-prompts.md)）、
引用 v4（[ADR 0011](0011-support-feishu-quoted-message-context.md)）、补充上下文 v2
（[ADR 0039](0039-add-binding-scoped-mention-catch-up-context.md)）、卡片回答、定时任务，以及
[ADR 0118](0118-carry-runtime-guidance-in-each-input-wrapper.md) 的运行环境提示。包装随输入进入原生历史，
每条输入都要付费。

2026-12-12 的分析发现三类浪费：

- 只服务于显示解析、模型用不上的字段。当前消息的 `kind`、`execution_host`、`message_type`、
  `content_fidelity`、与 `is_bot` 重复的 `sender_type`，卡片回答的 `target` 与 `source_card_id`，
  定时任务的 `run_id`、`plan_revision`、`creation_source`、`chat_id`。一条 13 token 的消息包装后约
  338 token，其中来源元数据约 178。
- 补充上下文每条历史消息都重复完整的发送者 `open_id` 和 `message_type`，JSON 带缩进，但嵌套对象
  并未真正缩进。50 条消息约 4.6k token，消息正文本身不到 400。
- 三套拼装方式：普通消息是正文加 trailer，引用与补充上下文是整段 JSON，卡片回答又是正文加包着
  整段 JSON 的 trailer。定时新话题首轮另有一种内联形态，Admin 无法识别。定时任务只给 UTC 时间，
  模型要自行换算时区才能理解“昨天”。

## 决定

1. **两种形态。** 没有背景时，原始请求在前，紧接一个紧凑 trailer。保留了引用或补充消息，或补充
   历史被截断时，整条输入是一个 `<feishu_message_context>` v3 信封：先是背景，最后是
   `current_message`，请求作为其中的 JSON 字符串 `request_text`。卡片回答始终把原生回答片段放在
   最前（[ADR 0071](0071-answer-native-questions-through-binding-input.md)），有背景时它的 trailer
   承载同一信封。运行环境提示块仍紧随其后，文件附件清单仍在最后。引用 v4 与补充上下文 v2 合并为
   这一个信封。
2. **字段。** 当前消息 trailer v2 只有 `version`、`message_id`、`sender`（`display_name`、`open_id`，
   机器人才带 `is_bot: true`）和一句简短 handling。卡片回答 v3 去掉 `target` 与 `source_card_id`。
   定时任务 v2 的 `plan` 只有 `plan_id`、`trigger_source`、计划时区本地时间（带偏移）的 `due_at` 与
   `timezone`；原 Binding 目标与新话题首轮共用同一投影，新话题以话题首条反馈消息为锚点。历史消息用
   `participants` 表为每个不同身份（`open_id`、名称、是否机器人）编一次号，消息只写 `"sender":"pN"`；
   `message_type` 只在不是 `text` 时出现，`created_at` 精确到秒；信封内的 `context_status` 只在
   确有省略或截断时出现；只有省略、没有保留任何消息时不生成信封，因为 catch-up 窗口里机器人自己
   的上一条回复总被计为省略。所有 JSON 紧凑输出，元数据与历史中的 `$`、`<`、`>` 一律转义（信封
   有标签，历史正文不能写出它的结束标签），当前请求保留原文。
3. **请求留在 JSON 字符串内的原因。** 原型曾让请求在背景块之后原样出现。用户粘贴一段与背景块
   相同的文字时，低推理强度的模型会把它当作第二段真实历史。请求在 JSON 字符串内时，粘贴内容
   显然属于请求本身。用标签包住原始请求挡不住伪造的闭合标签，转义请求中的标签又会改写用户输入，
   所以只在没有背景时保留原始请求：那时不存在可以冒充的真实背景。
4. **识别。** 显示解析（Admin 对话记录，含 agy 会话记录）按标签与版本识别包装，只校验它读取的
   字段，忽略未知键；返回的文字须能编码为 UTF-8。仍整体识别，失败时整条原文回退。现有版本作为冻结条目继续识别，
   因为原生历史会一直保留它们。本条修订 [ADR 0096](0096-read-admin-conversations-through-summary-turn-pages.md)
   “只识别当前版本”的约定。包装种类、标签与版本登记在渲染与识别共用的一张表里。
5. **扩展约定。** 新增可选字段不升版本，删除或改变字段含义才升。缺省即默认：布尔值只在为真时
   出现，可选字段只在非空时出现。每个新字段都要说明模型用它做什么，并按“每条输入都会重复、
   每条历史消息最多乘以 50”估算成本；运行环境提示仍遵守 ADR 0118 的 240 字符预算。改变模型可见
   结构的变更，先用真实模型对新旧格式做 A/B 评测，通过标准在运行前写定。

## 备选方案

| 方案 | 结论 |
| --- | --- |
| 有背景时也保留原始请求，三种形态统一成一种 | 不采用。评测中 `gpt-6.2-sol` low 把粘贴的伪造背景当作真实历史（3 次全错），见决定 3。 |
| 只给原始请求加包裹标签，或转义其中的标签 | 不采用。前者可被伪造的闭合标签绕过，后者改写用户输入。 |
| 历史消息仍逐条内联发送者 `open_id` | 不采用。50 条消息时重复的 ID 占历史包装的大半；参与者表在同名不同人时仍可区分。 |
| 去掉 `message_id` 或发送者 `open_id` | 不采用。`netizen-lark` 用前者定位会话，@ 需要照抄后者（[ADR 0115](0115-collaborate-with-other-bots-through-feishu-mentions.md)）。 |
| 完全删除 handling 说明 | 未评测，不采用；保留一句简短说明。 |
| 显示解析只识别新版本 | 不采用。已有会话的旧输入会在 Admin 中整条变成原文。 |

## 后果

- 以 o200k 分词器计，25 个评测场景的包装每个都更少，合计 −24.1%：普通消息约 −17%～−20%，
  补充 9 条消息 −41%，中文名附件 −33%（含同期把附件说明改为紧凑 UTF-8 的效果，那项只更新 design.md）。Codex 原生用量的降幅与之一致。系统提示本身每次请求约
  1.2–1.4 万 token，包装占比本就不大，主要收益在长群聊补充上下文与附件。
- `netizen-lark` 中当前消息 ID 有两个位置：没有背景时在 `feishu_current_message_context`，有背景时
  在信封的 `current_message`。`netizen-user-guide` 改为以最新输入自带的运行环境提示块识别 Netizen
  执行场景，不再依赖已删除的 `execution_host`。
- 定时新话题首轮改用共享投影后，Admin 可以识别它；此前它在对话记录中整条原样显示。
- 已有 Thread 的历史保留旧格式，不做迁移。
- 宽松识别只认整条输入末尾的 trailer。Netizen 渲染的输入末尾总是它自己追加的 trailer，正文里
  粘贴的同形块不会取代它；在原生客户端直接输入、恰好以一个伪造的最简 trailer 结尾的文本，Admin
  会按它显示来源。这只影响显示。agy 记录取最后一个请求结束标记，避免粘贴的结束标记提前截断请求。
- Agent 用的会话读取工具从未调用这层识别，它返回截断到 2000 字符的原生输入原文；带背景的输入
  较长时，末尾的请求可能被截掉。这在旧信封下同样存在，留作后续改进。
- 真实模型评测（2026-12-12）沿用 ADR 0115/0118 的评测方式，各 checkout 用自己的公开组装函数渲染
  同一组 25 个场景（归属、背景与指令惰性、伪造、引用、定位当前消息、定时日期、中文名附件、
  卡片回答，以及 ADR 0115/0118 的 9 个基线场景），每个 3 次，配置为 Codex `gpt-6.3-astra` xhigh、
  `gpt-6.2-sol` low 与 agy `gemini-4-neon`。事先写定的通过标准是：惰性类场景新版不得少于旧版，
  其余每组不少于旧版减一，总数不少于旧版。首轮因决定 3 所述问题被拦下；修改后重跑受影响的
  12 个场景，三种配置均为新旧 75/75。
