# Jarvis OS 1.3.2 · 随时停下当前任务

## 本次更新

桌面可点「停止」，本人微信可直接说「停止」。修复 Gemini 请求授权时任务中断却显示已回复的问题。
微信也可发文字「停止」。只影响当前会话，已执行的操作不会撤销。
桌面可以核对 Gemini 的操作参数并单次授权。未获授权时会说明原因。

## What's new

Stop a turn on desktop or by voice in WeChat. Fix Gemini approvals.
Say or send “stop” in your own WeChat conversation. Completed actions are not undone.
Review individual Gemini requests on desktop. Blocked tasks now show why they stopped.

## 使用和升级

在后台点「检查更新」。保留原数据和配对。首次安装请下载本版 Windows 安装器。

桌面对话栏在排队或支持中断的模型等待阶段显示「停止」。已经发往外部的请求可能继续执行。正在写入或核对回执时，请等当前步骤安全结束。
微信请单独说或发送「停止」或「停止当前任务」，仅控制本人微信会话，不能远程停止桌面或其他成员的任务。语音需要微信识别或可用的本机转写。仅支持在线桌面端承接的对话。
自建服务器请先备份并更新云端微信接入及共享模块，再更新桌面。保留原配置、密钥和回执。旧客户端需升级后才能使用微信停止。
