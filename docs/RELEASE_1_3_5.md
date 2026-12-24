# Jarvis OS 1.3.5 · 微信遥控电脑，接着上次的附件办事

## 本次更新

微信可以打开更多 Windows 应用、查询运行状态，发完表格后也能接着用语音改要求。
修复部分请求在模型开始回答前就失败的问题。补发的附件、停止和授权消息会核对原任务，避免影响下一件事。
改善压缩语音识别。右键点击电脑端麦克风，可以检查并补齐语音组件。

## What's new

Open more Windows apps from WeChat and follow up on files by voice.
Fixed a problem that could stop requests before the model answered. Late attachments, stops and approvals are checked against the original task.
Improved compressed audio support. Right-click the desktop microphone to check and repair voice components.

## 使用和升级

已有用户在 Jarvis 后台点击「检查更新」即可。首次安装请使用本版 Windows 安装器。

通过本人微信控制电脑时，请保持电脑在线。可先让 Jarvis 打开应用，再问它是否仍在运行。系统需要能识别唯一的应用名称并核实状态。若遇到同名应用，请先核对具体目标。

在同一会话中追问刚发过的文件时，Jarvis 会检查暂存副本是否仍有效。文件过期、发生变更或访问范围改变后，可能需要重新提供附件。

已装过语音包的用户，如遇到语音转写失败，可右键点击电脑端麦克风检查组件。确认后才会下载，单独补装解码器约 31 MB，完整的本地识别模型可复用。

自建云端请先备份并更新服务程序，再升级客户端。保留现有配置、配对和数据。无需重建数据库。
