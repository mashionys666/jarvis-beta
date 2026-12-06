# 管家身份与互联 · Identity & Peers

## 1. 准备云节点与企业微信

- 准备一台公网云节点，部署 Jarvis 云服务。下文用 `http://203.0.113.10:18443`（绑定域名时推荐配为 `https://...`）表示你的中继地址。入口需要允许约 22 秒的长轮询和最大 36 MiB 的请求体（所有跨端请求均附带 Ed25519 签名、时间戳与防重放随机数）。
- 在企业微信管理后台的「我的企业 → 微信插件」启用插件。两位成员各自用普通微信扫码关注，并在插件内开启接收应用消息。管理员按团队需要允许插件里的回复功能。
- 现有主应用继续使用原回调和主电脑的 SSH 反向通道。需要接收其他管家转交的消息时，在云端设置 `JARVIS_PRIMARY_INSTANCE_ID` 为主电脑的身份号。主应用使用原有 `WECOM_CORP_ID`、`WECOM_AGENT_ID`、`WECOM_SECRET` 和指定一位成员的 `WECOM_ALLOW_USER`。

## 2. 安装第二台电脑并命名

1. 将公开版仓库的源码压缩包交给对方。解压后双击 `一键安装启动_Setup.bat`，或在 Windows 运行 `py -3 jarvis_ctl.py install`。
2. 在首次认识的「管家名字」填入想用的名字，例如「星桥」。也可在总览舱「设置 → 身份与互联」更名并设置称呼。复制身份号和公钥，供云节点登记。
3. 两台电脑都在「身份与互联」填入同一个中继地址（如 `http://203.0.113.10:18443` 或 `https://...`）。第二台在云端登记后勾选「启用独立企业微信桥接」。主电脑保留现有接入，桌面运行时会接收外交收件箱。部署也可通过 `JARVIS_PEER_RELAY_URL` 和 `JARVIS_TENANT_BRIDGE=1` 预设，驾驶舱保存值对本实例优先。

```powershell
py -3 jarvis_ctl.py identity --set-name 星桥 --set-title Boss
```

改名会更新界面与对话，自此仍使用同一个 `JV-…` 身份号。请备份所在机器的实例数据。Windows 正常模式的私钥由该系统用户保护。

## 3. 给第二位成员绑定独立应用

1. 在「应用管理」新建第二个自建应用「星桥」，可见范围只选对方一人。记下该成员的 UserID、新应用的 AgentID 与 Secret。为新应用单独生成回调 Token 和 EncodingAESKey。
2. 在云节点执行以下登记命令，将 `INSTANCE_ID`、`PUBLIC_KEY_HEX`、`MEMBER_ID`、`CORP_ID` 和 `AGENT_ID` 换成自己的值。命令会在终端提示输入三项回调和发送凭据。Linux 使用 `python3` 作为解释器。

```powershell
py -3 jarvis_ctl.py tenant add --slot second-member --instance-id INSTANCE_ID --pubkey PUBLIC_KEY_HEX --name 星桥 --owner-userid MEMBER_ID --corp-id CORP_ID --agent-id AGENT_ID
```

3. 在新应用中填写 `http://203.0.113.10:18443/wecom/tenant/second-member`、该应用的 Token 与 EncodingAESKey。按企业微信提示配置可信 IP，然后验证回调。云端独立校验应用与成员，发送也使用这组应用凭据。
4. 在对方普通微信里的应用栏发一条测试消息。桌面长轮询由对方电脑主动发起。桌面离线时，云端配置的 DeepSeek 可按该应用的独立历史回复文字消息。云节点复用 `DOMESTIC_API_KEY` 和 `DOMESTIC_MODEL` 设置。

`tenant list` 查看登记状态，`tenant remove --slot second-member` 撤销通道。云服务与登记命令应使用相同的 `JARVIS_CLOUD_DATA_DIR`。默认使用实例目录下的 `cloud_peer/`，凭据与隔离队列位于该目录的 `memory/`。

## 4. 配对与日常使用

1. 从「设置 → 身份与互联」生成六位配对码，通过双方已有的私密渠道告诉对方。对方在五分钟内输入配对码并提交，两台电脑各自保存对方的签名身份卡。
2. 拖入要发的文件，说「把这份文件发给星桥」。也可以说「帮我做个周末攻略 PDF 发给星桥」，管家先生成交付物。预览中核对对象和附件，再说「发吧」或「取消」。
3. 说「让星桥问问今晚想吃什么」并确认，即可发起代问。对方可说「回他：吃火锅」或用身份短号指定回复对象。微信里的代问回信由所属设备签署，桌面离线时会排队等候。
4. 有绑定的微信通道时，云端尽快推送转交来源和媒体。桌面在 `inbox/from_<身份短号>/` 保存原件，单个外交附件限 25 MiB。企业微信媒体上传失败时，原件仍在桌面收件箱链路等待领取。云端未领取的信件保留 72 小时。

### English quick reference

- Set a display name in the first-run Icebreaker or **Settings → Identity & Peers**, then share the instance ID and public key with the relay admin for WeCom onboarding.
- Put both devices on the same HTTPS relay. Enable the tenant bridge on the device with the dedicated WeCom app. Pair in the cockpit with a six-digit code.
- Try `send the agenda to Friday` followed by `send`. Received peer mail appears in the desktop inbox. Consult replies are signed by the recipient's device. TLS protects traffic in transit and the relay processes messages to push them to WeCom.
