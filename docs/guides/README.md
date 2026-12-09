# 为配置教程添加截图

把真实截图保存到本目录下的 `<skill_id>/step_<n>.png`，例如 `docs/guides/notify.push/step_1.png`。步骤从 1 开始，编号与总览舱的教程一致。支持 `.png`、`.jpg`、`.jpeg` 和 `.webp`，每张最多 8 MB。同一步保留一种格式，使用普通文件。

截取能看清菜单路径和按钮的画面。提交前遮盖密钥、二维码、邮箱地址、账号标识、私有地址和个人资料。中英文教程共用截图。

在运行中的总览舱重新打开教程即可看到新图。直接打开静态快照时，添加截图后重新运行 `scripts/build_cockpit.py` 更新快照。两种方式都无需修改代码。缺少截图时，教程仍显示界面位置和填写项。

| 文件夹 | 步骤 1 | 步骤 2 | 步骤 3 | 步骤 4 |
| --- | --- | --- | --- | --- |
| `core.brain` | DeepSeek API keys 的创建按钮 | OpenAI、Gemini 建密钥页或内置大脑登录入口 | 大脑点火自检结果 | |
| `notify.push` | PushPlus 一对一推送的 Token 位置 | 企业微信自建应用详情里的 AgentId 和 Secret 位置 | 我的企业中的企业 ID 与微信插件入口 | |
| `mail.sentinel` | 163 邮箱的 IMAP/SMTP 开关及授权码入口 | QQ 邮箱的客户端服务与授权码入口 | Google 两步验证的应用专用密码页 | 邮件哨兵的 IMAP 主机、邮箱与授权码填写项 |
| `feishu.hub` | 凭证与基础信息中的 App ID 和 App Secret 位置 | 添加机器人、权限申请或版本发布页 | API 调试台的 open_id 或云空间文件夹地址栏 | |
| `net.proxy` | 本地代理客户端的 HTTP 或混合端口设置 | 资源管理器中的客户端程序文件 | 网络通道自检结果 | |
| `brain.orchestra` | 多脑协奏卡片的备用 API 密钥字段 | Codex 与 Antigravity 登录状态 | 多模型探测结果 | |
| `memory.sync` | GitHub 或 Gitee 新建仓库的私有选项 | 记忆同步的远端地址和启用开关 | 第二台设备收到的测试待办 | |
| `jarvis.worker` | 包含 daemon.py 的 Worker 目录 | 控制令牌与沙盒目录填写项 | Worker 分身自检或启动结果 | |
| `cloud.relay` | 云实例详情中的公网 IP 与安全组入口 | 本机 SSH 私钥文件位置 | 云端 Base URL 和中继探测结果 | |
| `wechat.duplex` | 企业及自建应用凭据所在页 | 接收消息的回调 URL、Token 和 EncodingAESKey 设置 | 回调验签成功后的保存结果 | 企业可信 IP 设置 |
| `cloud.standby` | 云端中继探测和备用密钥入口 | 云端服务配置的模型、Base URL 与密钥字段 | 云端离线回复或晨报计划 | |
| `mobile.gateway` | 访问令牌填写项 | 手机私网连接或网关地址 | iOS「获取 URL 内容」的 POST、请求头与 JSON 设置 | |
