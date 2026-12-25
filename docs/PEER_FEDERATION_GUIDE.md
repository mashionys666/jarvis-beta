# 管家身份与互联 · Identity & Peers

## 先选要用的能力

| 需要什么 | 在哪里开启 | 电脑离线时 |
|---|---|---|
| 管家之间传话、发附件 | 主管提供可信中继地址，成员通过六位码相互配对 | 未领取的信件可保留 72 小时 |
| 用微信联系自己的管家 | 主管绑定独立企业微信应用，成员在「身份与互联」开启微信桥接 | 云端可说明桌面未响应，已交接的提醒继续投递 |
| 云端代答 | 在自己的后台打开代答开关，使用自备 API 或获授权的主管额度 | 仅对话，无法操作本机或实时查新 |
| 定时推送新资料 | 告诉管家来源、时间和兴趣，例如「每天九点从 GitHub 更新日志找 Copilot 的新消息发到微信」 | 等桌面上线，只处理当天到期的一期 |

普通组和内部开发组使用同一套签名配对、收件箱与回执。每个组由自己的服务器指定主管。入组不会自动互加好友、开放各自的记忆或共享模型费用。

服务器设置 `JARVIS_GROUP_KIND=development` 时，主管可查看定时投递汇总，并允许指定成员查看相同的统计数字。该权限不包含成员名单、消息内容和配额管理。主管的管理操作仍须使用本组绑定的主身份。「创造者」标识由本机独立核验，部署服务器或改变组别无法获得该身份。

## 关机前与重连后

主管在「身份与互联 → 管家组与云端服务」单独开启计划托管，无需开启成员的微信桥接。成员使用自己已绑定的微信桥接。只有在电脑在线且服务器接收成功后，计划才完成交接。关闭代答不影响这些消息。关闭主管托管会停止新交接，要撤销已排队的内容，请在联网时暂停对应计划。

- 固定文字提醒按最近到期优先，支持的中继最多提前七天，每个身份合计最多八期排队。旧中继沿用下一期。需要模型生成的课程最多提前准备下一期。
- 查新在本机读取指定的公开订阅源，筛选词留在本地。每期最多三条，附发布时间和原文链接。仅查最近 24 小时可核实的条目。来源不可用时最多再试两次。错过多日不补发多份过期摘要。
- 支持 IT之家、arXiv AI、GitHub 更新日志、NASA、联合国新闻、36氪与 Solidot。原来的生成计划需要明确转换，例如「把早报改成查新，来源用 IT之家，筛选显卡和 GPU」。没有指定可用来源时，请先明确范围。
- 微信通道在第一条正文提交前失败可以安全重试。已部分发出或回执不明时会在桌面提示，避免自动重复发送。企业微信确认接收无法证明手机已读。

## 1. 准备云节点与企业微信

- 先按[自建服务器与个人仓](SELF_HOSTED_VAULTS.md)初始化节点。以下示例使用 HTTPS。为密文留出至少 64 MiB 请求上限，并允许约 22 秒长轮询。
- 在企业微信管理后台的「我的企业 → 微信插件」启用插件。两位成员各自用普通微信扫码关注，并在插件内开启接收应用消息。管理员按团队需要允许插件里的回复功能。
- 现有主应用继续使用原回调和主电脑的 SSH 反向通道。需要接收其他管家转交的消息时，在云端设置 `JARVIS_PRIMARY_INSTANCE_ID` 为主电脑的身份号。主应用使用原有 `WECOM_CORP_ID`、`WECOM_AGENT_ID`、`WECOM_SECRET` 和指定一位成员的 `WECOM_ALLOW_USER`。

## 2. 安装第二台电脑并命名

1. 将公开版仓库的源码压缩包交给对方。解压后双击 `启动 Jarvis.vbs`，或在 Windows 运行 `py -3 jarvis_ctl.py install`。
2. 在首次认识的「管家名字」填入想用的名字，例如「星桥」。也可在总览舱「设置 → 身份与互联」更名并设置称呼。复制身份号和公钥，供云节点登记。
3. 两台电脑都在「身份与互联」填入同一个中继地址（如 `https://relay.example.org`）。第二台在云端登记后勾选「启用独立企业微信桥接」。主电脑保留现有接入，桌面运行时会接收外交收件箱。部署也可通过 `JARVIS_PEER_RELAY_URL` 和 `JARVIS_TENANT_BRIDGE=1` 预设，驾驶舱保存值对本实例优先。

```powershell
py -3 jarvis_ctl.py identity --set-name 星桥 --set-title Boss
```

改名会更新界面与对话，自此仍使用同一个 `JV-…` 身份号。请备份所在机器的实例数据。Windows 正常模式的私钥由该系统用户保护。

也可在桌面或已绑定的本人微信中，直接指定新名字或委托管家自己取一个。需要桌面端在线处理。名字随管家保留，切换模型不会重新命名。产品名 Jarvis、主人称呼和管家名字相互独立。

- 在「身份与互联」查看名字的同步状态。离线时先在本机生效，桌面重连后同步最新名片。中继确认后，对方还需上线接收。改名后若有尚未使用的旧配对码，请重新生成。
- 本机保留自己和每个联系人的最近 8 个不同旧称。仅同步当前签名名片。其他人只能按自己接收过的名字查找你。移除联系人会清掉该联系人的本地旧称。
- 新名、旧称或备注重叠时，用短号指定收件人。若短号也有重复，请使用完整身份号。收件人改名不会改变已起草消息的收件身份。确认前若已解除配对，原草稿停止发送。

### 旧 HTTP 中继升级

优先改用具有可信证书的 HTTPS。保留 HTTP 地址时，先升级中继和桌面端，旧版的明文请求无法继续使用。若升级后「身份与互联」提示「核对中继公钥」，请按以下步骤连接。

1. 管理员在已固定该中继公钥的电脑上解锁驾驶舱，展开「中继公钥已固定」，点击「复制中继公钥」。通过双方信任的其他渠道将中继地址和公钥交给成员。无需分享账号凭据、私钥或 API Key。
2. 成员解锁驾驶舱，保存相同地址，在「核对中继公钥」粘贴完整的 64 位十六进制中继公钥，点击「核对并固定」，核实地址和公钥后确认。请勿使用前面登记的管家身份公钥或 HTTP 页面自行提供的值。
3. 固定只在本机生效。后续连接会核对中继身份。若没有可信公钥或连接提示不匹配，请联系管理员核实。此页面无法覆盖已有记录。

## 3. 给第二位成员绑定独立应用

1. 在「应用管理」新建第二个自建应用「星桥」，可见范围只选对方一人。记下该成员的 UserID、新应用的 AgentID 与 Secret。为新应用单独生成回调 Token 和 EncodingAESKey。
2. 在云节点执行以下登记命令，将 `INSTANCE_ID`、`PUBLIC_KEY_HEX`、`MEMBER_ID`、`CORP_ID` 和 `AGENT_ID` 换成自己的值。命令会在终端提示输入三项回调和发送凭据。Linux 使用 `python3` 作为解释器。

```powershell
py -3 jarvis_ctl.py tenant add --slot second-member --instance-id INSTANCE_ID --pubkey PUBLIC_KEY_HEX --name 星桥 --owner-userid MEMBER_ID --corp-id CORP_ID --agent-id AGENT_ID
```

3. 在新应用中填写 `https://relay.example.org/wecom/tenant/second-member`、该应用的 Token 与 EncodingAESKey。按企业微信提示配置可信 IP，然后验证回调。云端独立校验应用与成员，发送也使用这组应用凭据。
4. 在对方普通微信里的应用栏发一条测试消息。桌面长轮询由对方电脑主动发起，消息转交本身不调用模型。

**离线应答默认关闭。** 成员可在「身份与互联」配置自己的离线 API Key。密钥加密传输到中继服务器，服务器需要保存并使用它，请仅使用可信中继。更换接口地址时需重新填写对应的密钥。自备接口故障不会改用主节点的密钥。

主管提供服务器并配置云端模型 API 后，可在「管家组与云端服务」选定未配置离线 Key 的成员，填入每日次数并确认「授权共享」。共享使用服务器的兼容接口，实际费用取决于每次用量。次数按 UTC 零点（北京时间 08:00）重置。点击「撤销共享」可阻止新的共享请求，已提交的请求仍可能产生费用。每个人都能单独关闭自己的云端代答，保留已保存的密钥和额度设置。

旧版已有次数设置不算授权。换绑成员或应用、改用自备 Key 都会取消共享。清除自备 Key 后，若需共享应重新授权。

`tenant list` 查看登记状态，`tenant remove --slot second-member` 撤销通道。云服务与登记命令应使用相同的 `JARVIS_CLOUD_DATA_DIR`。默认使用实例目录下的 `cloud_peer/`，凭据与隔离队列位于该目录的 `memory/`。

## 4. 配对与日常使用

1. 从「设置 → 身份与互联」生成六位配对码，通过双方已有的私密渠道告诉对方。对方在五分钟内输入配对码并提交，两台电脑各自保存对方的签名身份卡。
2. 拖入要发的文件，说「把这份文件发给星桥」。也可以说「帮我做个周末攻略 PDF 发给星桥」，管家先生成交付物。预览中核对对象和附件，再说「发吧」或「取消」。
3. 说「让星桥问问今晚想吃什么」并确认，即可发起代问。对方可说「回他：吃火锅」或用身份短号指定回复对象。微信里的代问回信由所属设备签署，桌面离线时会排队等候。
4. 有绑定的微信通道时，云端尽快推送转交来源和媒体。桌面在 `inbox/from_<身份短号>/` 保存原件，单个外交附件限 25 MiB。企业微信媒体上传失败时，原件仍在桌面收件箱链路等待领取。云端未领取的信件保留 72 小时。

### English quick reference

- Pairing needs only a trusted relay. Group membership does not enable WeCom or model sharing. A development group uses the same permissions with different role labels.
- Turn off cloud replies without cancelling queued reminders. Static messages can be staged up to seven days ahead, with eight pending occurrences per identity. Local feed plans check dated public headlines only when the desktop is online.

- Offline chat is off by default. Members can save a personal key on a trusted relay. The host can explicitly share a daily allowance per member and revoke it. Limits reset at midnight UTC. Legacy limits do not grant access. Adding a personal key ends sharing, and a failed request never switches to the host's key.

- Set a display name in the first-run Icebreaker or **Settings → Identity & Peers**, then share the instance ID and public key with the relay admin for WeCom onboarding.
- Put both devices on the same HTTPS relay. Enable the tenant bridge on the device with the dedicated WeCom app. Pair in the cockpit with a six-digit code.
- For an existing HTTP relay, upgrade both ends first. On an already pinned device, unlock **Identity & Peers → Relay public key pinned** and use **Copy relay public key**. Share the address and key through a trusted channel. Members should save the same address and use **Verify relay public key** to compare and pin all 64 hexadecimal digits. Never trust a key from an HTTP page. If a connection reports a mismatch, contact the administrator. This page cannot replace an existing pin.
- Try `send the agenda to Friday` followed by `send`. Received peer mail appears in the desktop inbox. Consult replies are signed by the recipient's device. TLS protects traffic in transit and the relay processes messages to push them to WeCom.
