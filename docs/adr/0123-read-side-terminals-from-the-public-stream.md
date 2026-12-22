---
status: accepted
date: 2026-12-22
amends: 0021, 0052, 0063, 0079
---

# 从公开事件流确认 Side Turn 终态

Side 的 ephemeral Thread 没有普通会话的持久历史恢复路径。固定 SDK 0.178.0 的
`AsyncTurnHandle.run()` 已消费 `turn/completed` 后，遇到 `failed` 仍抛出普通
`RuntimeError`，调用方拿不到终态、原生错误和已收集的 items。把异常一律当作观测
丢失会让一次模型失败关闭整个实例的准入，按异常文字推断终态又可能提前释放仍在执行的 Turn。

保留原有只读观察、4096 条通知上限和唯一消费时机，直接消费同一 handle 的公开
`stream()` 并在退出时关闭。只从 exact Thread、Turn 的 `item/completed` 收集条目，
以同一流的 `turn/completed` 确认终态。流异常或结束时缺少准确终态，仍按终态未知
关闭实例准入，不重读 ephemeral 历史，不猜测或重放。

已确认的 `failed` 只结束本轮。保留原生失败说明、按既有规则提及发起人，并从已收集
条目补齐阶段性答案，即使只读观察已降级。主动停止、关闭和终态未知仍不提及。
验收须证明失败后同一 Side 和其他会话仍可接收输入，Side 可关闭，且只有一个消费者。
