# Vault Index — Topic Knowledge Capsules (cold-start read, hard cap 25 lines)

> Rule: load a capsule on demand only when the user's request hits its keywords (each capsule capped at 60 lines, tagged `[YYYY-MM-DD | ttl:...]`).

| Capsule | Trigger Keywords / Domain | Lines | Updated |
| :--- | :--- | ---: | :--- |
| [work.md](work.md) | work, project, weekly report, schedule, code style | 0 | 2026-01-01 |
| [finance.md](finance.md) | bills, subscriptions, renewal, quotes, budget | 0 | 2026-01-01 |
| [people.md](people.md) | contacts, colleagues, clients, preferences, taboos | 0 | 2026-01-01 |
| [life.md](life.md) | travel, schedule, daily life, reminders, rest | 0 | 2026-01-01 |

## 硬盘动态抽屉指针（`memory/drawers/`, keep streams out of memory, retrieve on demand）
- Status: ready (0 records)
