# Jarvis OS 1.4.2 · 切换模型后继续办事

## 本次更新

一句话里既换模型又交代任务，Jarvis 会把后面的任务交给选好的模型。
修复了桌面和微信只回复切换成功、遗漏任务结果的问题。重复的切换指令不会再覆盖正文或随回复返回的图片。
如果模型只返回切换指令，Jarvis 会说明没有拿到任务结果，避免重复执行。

## What's new

Switch models and give Jarvis a task in the same message.
Desktop and WeChat now keep the task reply and attached image when a model repeats a switch request.
If the model returns only a switch request, Jarvis reports the missing result without automatically repeating the task.

## 升级说明

在 Jarvis 后台点击左上角版本号，选择「检查更新」。保留现有应用和数据目录即可升级。更新不会自动重跑此前的任务。

自建云端请同步更新共享路由模块，保留原配置和数据。无需迁移数据库或重新配对。
