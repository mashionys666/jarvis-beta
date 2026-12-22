# Jarvis OS 1.2.13 · 更清楚的微信晨报

## 本次更新

微信晨报优先显示完整事项名，长备注留在本机。
保留简短的括号说明，同一天的不同待办缩短后重名时显示数量。无法提取完整短标题时，会提示在本机查看。
本机与云端共用同一套晨报规则，仍只汇报今天和未来 15 天的待办。

## What's new

WeChat morning briefs keep task headings intact.
Short qualifiers stay visible. If a long entry has no clear heading, the brief points you to the original on your computer.
Desktop and standby use the same rules for today and the next 15 days.

## 更新

在 Jarvis 后台点击「检查更新」即可。完整待办、同步授权和个人设置保持不变。

自建服务器请先备份并升级云端的共享晨报模块 core/daily_brief.py，再更新客户端。新版服务端兼容旧客户端已同步的短标题，无需重建数据库或重新配对。
