---
name: memory-consolidation
description: >-
  Consolidate, deduplicate, and prune Jarvis_OS four-tier memory files (TODAY,
  profile, rules, vault cards, inbox) and blackbox logs to keep cold-start
  context under 245 lines. Use when the user says "整理记忆", when memory_guard
  reports budget overflow, or during weekly maintenance.
---

# Memory Consolidation — 四层记忆睡眠瘦身与自净 SOP

确保冷启动加载总记忆 **严格 ≤ 245 行**（`TODAY ≤ 100` + `profile+rules ≤ 120` + `vault/INDEX ≤ 25`），单胶囊 **≤ 60 行**。

## 1. 零 Token 自动预清理
先执行 `py -3 scripts/memory_guard.py`，自动完成：
- `[ttl:YYYY-MM-DD]` 过期条目剪切归档至 `logs/YYYY-MM.md`；
- `TODAY.md` 已完成 `[x]` 项剪切归档；
- `memory/vault/INDEX.md` 行数与日期同步；
- 黑匣子日志 14 天 / 400 行 / 5 MB 控容修剪。

## 2. 语义压缩与清仓（仅处理未达标项或 inbox）
1. **`memory/inbox.md` 清仓**：逐条过「写前四问门禁」→ 转入 `TODAY.md` 或对应 `memory/vault/*.md`（附 `[YYYY-MM-DD | ttl:...]`），无价值直接删除。
2. **去重与覆盖**：对 `memory/vault/*.md`、`profile.md`、`rules.md` 合并语义重复项、用新结论覆盖旧结论、淘汰长期无用琐事。
3. **压缩达标**：若任一文件仍超硬上限，精炼措辞直至 `py -3 scripts/memory_guard.py` 输出 `alerts=[]`。

## 3. 极简汇报
- ≤ 3 行汇报清理前/后冷启动行数与归档数，末尾附 `📝 [记忆同步：...]`。
