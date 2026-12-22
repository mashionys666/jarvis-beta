# Jarvis OS 1.3.0 · 让技能配合办事

## 本次更新

可以把汇总账单、保存文件和发到本人微信放在同一个请求里。
已启用的技能按需配合。发送前仍需确认，文件写入失败时会停下，避免误发同名旧文件。
账单汇总按币种分开计算，只需总额时不带出消费明细。

## What's new

Ask Jarvis to total a ledger, save a file and send it to your WeChat.
Jarvis can combine enabled skills and still asks before sending. A failed write stops delivery to avoid sending an older file with the same name.
Ledger totals stay separate by currency. Totals-only reports omit individual purchases.

## 更新说明

已有用户在 Jarvis 后台点击「检查更新」即可，无需删除个人数据或重新配对。首次安装请使用本页的 Windows 安装器。组合操作需要模型通道支持相应工具，微信投递还需要绑定本人账号。

开发组可在架构蓝图查看技能树和任务实况，定位耗时和缺少回执的步骤。实况只在本机内存中保留最近的记录，不包含对话正文。

自建服务器请先备份运行目录、配置和状态，再同步本版共享技能模块、依赖和语言资源，检查服务后再升级客户端。保留现有数据目录和密钥。
