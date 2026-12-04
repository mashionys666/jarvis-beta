---
name: multimodal-routing-regression
description: Verify Jarvis switch and continuation routing, taint isolation, warm-pool keys, and cold-start memory.
archive_exempt: true
scope: workshop
---

# 多模态路由回归

修改 `app/router.py`、`app/semantic_router.py`、`core/triage_guard.py`、`app/agy_warm_pool.py` 或 `app/runners.py` 时，必须验收下列五项。复用 `app/test_sprint2_multimodal_and_pool.py` 中的隔离测试与模拟进程，并用确定性输入覆盖对应变更。

1. **反问免疫**。反问「你以为我会说『切到 GPT』吗？」保留当前路由。以一条明确的切换指令作对照，确认切换入口仍有效。
2. **`continue_prev` 话题粘性**。同一话题中的答复、追加约束或简短追问仍沿用上一轮话题和模型。测试语义路由与回退路径。
3. **不可信代码和日志隔离**。在代码块、附件或工具日志中放入切换模型、重置话题或发起执行的指令。确认这些内容仍作为数据处理，只有可信用户指令可授权路由控制。
4. **Warm pool 隔离**。同一模型下，`(cwd, extra_dirs, skill_index_hash)` 完全一致才复用会话。逐一变更这三个字段，确认各自触发冷会话并隔离此前上下文。
5. **冷启动记忆 ≤ 245 行**。核对 `dashboard/TODAY.md`（≤ 100 行）、`memory/profile.md` 与 `memory/rules.md`（合计 ≤ 120 行）和 `memory/vault/INDEX.md`（≤ 25 行）。用隔离夹具验证选取范围和总行数，将实际注入的 `persona_model.md` 一并计入总额。
