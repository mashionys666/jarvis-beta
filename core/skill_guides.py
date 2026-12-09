"""Bilingual setup guides and optional local screenshot slots."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

from core.paths import ROOT_DIR, require_plain_path
from core.skill_nodes import SKILL_NODES

_GUIDE_DIR = Path("docs") / "guides"
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
MAX_GUIDE_IMAGE_BYTES = 8 * 1024 * 1024
_NODES = {node.id: node for node in SKILL_NODES}
Text = tuple[str, str]  # Chinese, English


@dataclass(frozen=True)
class Step:
    title: Text
    detail: Text
    locator: Text
    fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class Guide:
    minutes: int
    intro: Text
    links: tuple[tuple[Text, str], ...]
    steps: tuple[Step, ...]
    tips: tuple[Text, ...]


_GUIDES = {
    "core.brain": Guide(
        5,
        ("首次使用可先选 DeepSeek。已有 OpenAI 或 Gemini API 密钥，或已有支持的订阅，也可直接使用。",
         "Start with DeepSeek, or use an existing OpenAI or Gemini API key or supported subscription."),
        ((("DeepSeek API 密钥", "DeepSeek API keys"), "https://platform.deepseek.com/api_keys"),
         (("OpenAI API 密钥", "OpenAI API keys"), "https://platform.openai.com/api-keys"),
         (("Gemini API 密钥", "Gemini API keys"), "https://aistudio.google.com/apikey")),
        (
            Step(("方案 A · 创建 DeepSeek 密钥", "Option A · Create a DeepSeek key"),
                 ("登录平台，选择「创建 API key」，命名为 Jarvis 并立即复制密钥。粘贴到国内模型 API Key。Jarvis 预设可用 https://api.deepseek.com/v1 和 deepseek-chat，若平台已停用该模型，请填当前模型名（如 deepseek-flash）。",
                  "Sign in, create an API key named Jarvis, and copy it into the domestic API key field. Jarvis presets use https://api.deepseek.com/v1 and deepseek-chat. If the legacy model has been retired, use a current model ID such as deepseek-flash."),
                 ("DeepSeek 开放平台 ▸ API keys ▸ 创建 API key", "DeepSeek Platform ▸ API keys ▸ Create API key"),
                 ("DOMESTIC_API_KEY", "DOMESTIC_BASE_URL", "DOMESTIC_MODEL")),
            Step(("方案 B · 使用其他服务或订阅", "Option B · Use another provider or a subscription"),
                 ("在 OpenAI 平台创建项目密钥，或在 Google AI Studio 创建 Gemini 密钥，填对应字段。已有订阅可在设置中一键登录 Codex 或 Antigravity，并在浏览器完成授权。",
                  "Create a project key on OpenAI Platform or a Gemini key in Google AI Studio and fill the matching field. If you have a subscription, start Codex or Antigravity sign-in in Settings and approve access in your browser."),
                 ("OpenAI Platform ▸ API keys / Google AI Studio ▸ API Keys / Jarvis 设置 ▸ 内置大脑",
                  "OpenAI Platform ▸ API keys / Google AI Studio ▸ API Keys / Jarvis Settings ▸ Built-in brains"),
                 ("OPENAI_API_KEY", "GEMINI_API_KEY")),
            Step(("保存并检查连接", "Save and check the connection"),
                 ("选定一条路线即可。在管家激活卡片保存密钥后点击探测，看到服务可达再发第一条消息。订阅登录完成后可直接探测。",
                  "Set up one route to start. Save any API fields, run Probe on the Butler Activation card, and send your first message once it passes. Subscription users can probe after signing in."),
                 ("后台 ▸ 能力矩阵 ▸ 管家激活 ▸ 自检并点亮", "Console ▸ Skills ▸ Butler Activation ▸ Verify & Light Up")),
        ),
        (("遇到 HTTP 401，检查密钥是否来自所选平台、是否粘贴完整。", "For HTTP 401, check the key belongs to the selected provider and was copied in full."),
         ("接口欠费或模型名失效时，到服务平台查看余额和当前模型列表。", "If a request fails on billing or model availability, check the provider balance and current model list.")),
    ),
    "notify.push": Guide(
        3,
        ("推荐用 PushPlus，微信扫码后约 1 分钟可完成。想让消息进入个人微信里的独立企业应用入口，可选择企业微信。",
         "Use PushPlus for a roughly one-minute setup, or WeCom for a dedicated app entry in your personal WeChat."),
        ((("PushPlus", "PushPlus"), "https://www.pushplus.plus/"),
         (("企业微信管理后台", "WeCom admin console"), "https://work.weixin.qq.com/")),
        (
            Step(("方案 A · 在 PushPlus 获取 Token", "Option A · Get a PushPlus token"),
                 ("用微信扫一扫登录，按页面提示关注推送服务，在「一对一推送」复制个人 Token。回总览舱填写并保存。",
                  "Scan the sign-in code with WeChat, follow the push service when prompted, and copy your token from One-to-one Push. Paste it in Cockpit and save."),
                 ("PushPlus ▸ 功能 ▸ 一对一推送 ▸ Token", "PushPlus ▸ Features ▸ One-to-one Push ▸ Token"),
                 ("PUSHPLUS_TOKEN",)),
            Step(("方案 B · 创建企业微信应用", "Option B · Create a WeCom app"),
                 ("管理员进入「应用管理」，创建自建应用，把收件人加入可见范围。打开应用详情，复制 AgentId，并按提示查看 Secret。",
                  "As an admin, create a custom app under App Management and add the intended recipient to its visibility scope. Open the app details and copy AgentId and Secret."),
                 ("企业微信管理后台 ▸ 应用管理 ▸ 自建 ▸ 创建应用 ▸ 应用详情",
                  "WeCom admin console ▸ App Management ▸ Custom ▸ Create App ▸ App Details"),
                 ("WECOM_AGENT_ID", "WECOM_SECRET")),
            Step(("关联个人微信并保存", "Connect personal WeChat and save"),
                 ("从企业信息复制企业 ID。打开同一「我的企业」下的微信插件，用个人微信扫码关注，然后填齐三个企业微信字段并探测。",
                  "Copy the CorpID from Company Information. Under My Company, open the WeChat plugin and scan its code with personal WeChat. Save all three WeCom fields and run Probe."),
                 ("企业微信管理后台 ▸ 我的企业 ▸ 企业信息 ▸ 企业 ID / 微信插件",
                  "WeCom admin console ▸ My Company ▸ Company Information ▸ CorpID / WeChat Plugin"),
                 ("WECOM_CORP_ID",)),
        ),
        (("推送没到时，检查微信是否已关注服务，以及企业微信应用可见范围是否包含你。", "If a message does not arrive, confirm you followed the service and that the WeCom app is visible to you."),
         ("换 Token 或 Secret 后回总览舱重新保存。", "Save the settings again after rotating a token or secret.")),
    ),
    "mail.sentinel": Guide(
        5,
        ("选择一个需要监看的邮箱，开启或确认 IMAP 可用，并创建专用凭据。三个邮箱服务任选其一。",
         "Choose one mailbox to monitor, confirm that IMAP is enabled, and create a dedicated credential."),
        ((("网易邮箱", "NetEase Mail"), "https://mail.163.com/"),
         (("QQ 邮箱", "QQ Mail"), "https://mail.qq.com/"),
         (("Google 应用专用密码", "Google app passwords"), "https://support.google.com/mail/answer/185833")),
        (
            Step(("网易 163 · 启用 IMAP 并生成授权码", "NetEase 163 · Enable IMAP and generate a client code"),
                 ("在网页版设置打开 IMAP/SMTP 服务，按提示完成手机验证并复制客户端授权码。主机填 imap.163.com。",
                  "Enable IMAP/SMTP in webmail settings, complete phone verification, and copy the client authorization code. Use imap.163.com."),
                 ("163 邮箱 ▸ 设置 ▸ POP3/SMTP/IMAP ▸ IMAP/SMTP 服务",
                  "163 Mail ▸ Settings ▸ POP3/SMTP/IMAP ▸ IMAP/SMTP Service"),
                 ("MAIL_IMAP_HOST", "MAIL_PASS")),
            Step(("QQ 邮箱 · 启用服务并生成授权码", "QQ Mail · Enable access and generate a client code"),
                 ("在账号设置的客户端服务区启用 IMAP/SMTP，完成验证并生成客户端授权码。主机填 imap.qq.com。",
                  "Enable IMAP/SMTP in the client access section of account settings, verify your account, and generate a client code. Use imap.qq.com."),
                 ("QQ 邮箱 ▸ 设置 ▸ 账号或账户 ▸ POP3/IMAP/SMTP/Exchange/CardDAV 服务",
                  "QQ Mail ▸ Settings ▸ Accounts ▸ POP3/IMAP/SMTP/Exchange/CardDAV Service"),
                 ("MAIL_IMAP_HOST", "MAIL_PASS")),
            Step(("Gmail · 生成应用专用密码", "Gmail · Generate an app password"),
                 ("个人 Gmail 默认开启 IMAP。先在 Google 账号开启两步验证，再创建应用专用密码，主机填 imap.gmail.com。工作账号的 IMAP 和应用密码可能由管理员控制。",
                  "Personal Gmail enables IMAP by default. Turn on Two-Step Verification in your Google Account, generate an app password, and use imap.gmail.com. A Workspace admin may control IMAP and app passwords."),
                 ("Google 账号 ▸ 安全性 ▸ 两步验证 ▸ 应用专用密码",
                  "Google Account ▸ Security ▸ Two-Step Verification ▸ App passwords"),
                 ("MAIL_IMAP_HOST", "MAIL_PASS")),
            Step(("填写邮箱地址并探测", "Enter your full address and probe"),
                 ("填写对应 IMAP 主机、完整邮箱地址和刚生成的授权码或应用专用密码，保存后探测。主机栏仅填写域名，Jarvis 使用 TLS 端口 993。",
                  "Enter the IMAP hostname, full email address, and new client code or app password. Save and probe. Enter only the hostname. Jarvis uses TLS on port 993."),
                 ("总览舱 ▸ 能力矩阵 ▸ 邮件哨兵", "Cockpit ▸ Skills ▸ Mail Sentinel"),
                 ("MAIL_IMAP_HOST", "MAIL_USER", "MAIL_PASS")),
        ),
        (("认证失败时请重新生成授权码并替换已填入的登录密码。", "If login fails, generate a fresh client credential and replace any sign-in password in the field."),
         ("Gmail 修改账号密码后，应用专用密码通常也需要重新生成。", "After changing your Google Account password, generate a fresh app password.")),
    ),
    "feishu.hub": Guide(
        10,
        ("用企业自建应用接入飞书文档、云空间和机器人消息，企业管理员可审批发布。",
         "Connect Feishu Docs, Drive, and bot messages through a custom organizational app. An admin can approve the release."),
        ((("飞书开放平台", "Feishu Open Platform"), "https://open.feishu.cn/app"),),
        (
            Step(("新建企业自建应用", "Create an enterprise custom app"),
                 ("以目标组织身份登录，创建自建应用并命名。打开「凭证与基础信息」，复制 App ID 和 App Secret。",
                  "Sign in to the target organization and create a named custom app. Copy App ID and App Secret under Credentials and Basic Info."),
                 ("飞书开放平台 ▸ 创建企业自建应用 ▸ 凭证与基础信息",
                  "Feishu Open Platform ▸ Create Custom App ▸ Credentials and Basic Info"),
                 ("FEISHU_APP_ID", "FEISHU_APP_SECRET")),
            Step(("添加机器人、申请权限并发布", "Add a bot, request permissions, and publish"),
                 ("添加机器人能力，在权限管理搜索并申请 docx:document、drive:drive、im:message，使用应用身份权限。进入版本管理与发布，创建版本，提交审批并等待生效。",
                  "Add the Bot capability and request docx:document, drive:drive, and im:message under Permissions Management as app permissions. Create a version under Version Management and Release, submit it, and wait for approval."),
                 ("应用详情 ▸ 添加应用能力 ▸ 机器人 / 权限管理 / 版本管理与发布",
                  "App Details ▸ Add Features ▸ Bot / Permissions Management / Version Management and Release")),
            Step(("指定接收人和云空间文件夹", "Select a recipient and Drive folder"),
                 ("按需通过飞书开放平台接口调试工具获取同一应用下接收人的 open_id。打开目标云空间文件夹，复制链接中 /folder/ 后的 Token，并授予应用访问权限。",
                  "Use the platform API debugger to obtain the recipient’s open_id for this app. Open the Drive folder, copy the token after /folder/ in its URL, and grant the app access to the folder."),
                 ("飞书开放平台 ▸ API 调试台 ▸ 获取用户 ID / 飞书云空间 ▸ 目标文件夹",
                  "Feishu Open Platform ▸ API Explorer ▸ Get User IDs / Feishu Drive ▸ Target Folder"),
                 ("FEISHU_RECEIVE_ID", "FEISHU_FOLDER_TOKEN")),
        ),
        (("权限刚改完却提示 403，检查新版本是否已发布，以及文件夹是否已授权给应用。", "For a 403 after a permission change, check that the new version is published and the folder grants the app access."),
         ("机器人发不出单聊时，检查接收人是否在应用可用范围，并使用该应用的 open_id。", "If direct messages fail, check that the recipient can use the app and that the open_id came from the same app.")),
    ),
    "net.proxy": Guide(
        3,
        ("国际网络环境下可直连。需要转发时，为管家指定已安装的本地代理客户端及其 HTTP 端口。",
         "Use a direct connection when available. If you need a proxy, point Jarvis at an installed local proxy client and its HTTP port."),
        (),
        (
            Step(("找到本地 HTTP 监听端口", "Find the local HTTP port"),
                 ("启动本地代理客户端，在设置里查看 HTTP 或同时支持 HTTP 的混合端口。地址填完整，例如 http://127.0.0.1:7890 或 http://127.0.0.1:10808。",
                  "Start your local proxy client and find its HTTP or mixed HTTP port in Settings. Enter a full URL such as http://127.0.0.1:7890 or http://127.0.0.1:10808."),
                 ("本地代理客户端 ▸ 设置 ▸ 端口 ▸ HTTP 或混合端口",
                  "Local proxy client ▸ Settings ▸ Ports ▸ HTTP or Mixed Port"),
                 ("JARVIS_PROXY_URL",)),
            Step(("可选 · 配置客户端启动路径", "Optional · Set the client executable"),
                 ("若希望管家按需启动客户端，在资源管理器找到程序的 .exe，复制完整路径并填入。保存前先确认你能手动打开它。",
                  "To let Jarvis start the client on demand, find its .exe in File Explorer and enter the full path. Confirm the executable opens manually first."),
                 ("Windows 资源管理器 ▸ 客户端安装目录 ▸ 程序文件",
                  "Windows File Explorer ▸ Client Installation Folder ▸ Executable"),
                 ("JARVIS_PROXY_CLIENT_EXE",)),
            Step(("保存并验证连接", "Save and verify connectivity"),
                 ("先让客户端保持运行，再保存并点击探测。更改客户端端口后，同步更新总览舱的地址。",
                  "Leave the client running, save your settings, and run Probe. Update the Cockpit URL whenever the client port changes."),
                 ("总览舱 ▸ 能力矩阵 ▸ 网络通道 ▸ 自检并点亮", "Cockpit ▸ Skills ▸ Network Proxy ▸ Probe")),
        ),
        (("连接被拒绝时，检查客户端是否正在监听配置的端口。", "If the connection is refused, check that the client is listening on the configured port."),
         ("仅监听 SOCKS 的端口请改用客户端提供的 HTTP 或混合端口。", "If the port only serves SOCKS, use the client’s HTTP or mixed port.")),
    ),
    "brain.orchestra": Guide(
        5,
        ("给复杂决策准备第二种模型，从不同角度比较方案。先完成主大脑，再选备用 API 或双订阅。",
         "Add a second model family to compare approaches on complex decisions. Set up the primary brain first, then use backup API access or two subscriptions."),
        ((("OpenAI API 密钥", "OpenAI API keys"), "https://platform.openai.com/api-keys"),
         (("Gemini API 密钥", "Gemini API keys"), "https://aistudio.google.com/apikey"),
         (("DeepSeek API 密钥", "DeepSeek API keys"), "https://platform.deepseek.com/api_keys")),
        (
            Step(("为备用模型准备访问权限", "Set up access to a backup model"),
                 ("例如主大脑使用 DeepSeek 时，在 OpenAI 或 Google AI Studio 创建备用 API 密钥，填入相应字段。为各平台确认余额或配额。",
                  "If DeepSeek is your primary brain, for example, create a backup key on OpenAI Platform or Google AI Studio and fill the matching field. Check each provider’s balance or quota."),
                 ("服务商控制台 ▸ API Keys / 总览舱 ▸ 能力矩阵 ▸ 多脑协奏",
                  "Provider Console ▸ API Keys / Cockpit ▸ Skills ▸ Brain Orchestra"),
                 ("OPENAI_API_KEY", "GEMINI_API_KEY", "DOMESTIC_API_KEY")),
            Step(("可选 · 用两个 CLI 订阅", "Optional · Use two CLI subscriptions"),
                 ("在设置中分别完成 Codex 和 Antigravity 登录，确认两个账号都显示已登录，再回到能力矩阵。",
                  "Complete both Codex and Antigravity sign-ins in Settings and verify that both accounts show as signed in."),
                 ("Jarvis 设置 ▸ 内置大脑 ▸ Codex / Antigravity",
                  "Jarvis Settings ▸ Built-in Brains ▸ Codex / Antigravity")),
            Step(("验证并发起一次方案对比", "Verify and try a comparison"),
                 ("保存并探测。在对话中提出具体选项、约束和比较标准，请多模型给出各自判断，再汇总分歧。",
                  "Save and probe. In chat, specify the options, constraints, and evaluation criteria. Ask the models for independent judgments and a summary of disagreements."),
                 ("总览舱 ▸ 能力矩阵 ▸ 多脑协奏 ▸ 自检并点亮", "Cockpit ▸ Skills ▸ Brain Orchestra ▸ Probe")),
        ),
        (("同一平台的两把密钥通常只算一个模型来源。", "Two keys from the same provider generally count as one model source."),
         ("接口超额时检查各平台额度；日常问答可继续用主大脑。", "If a provider is over quota, check its limits. Continue using the primary brain for routine questions.")),
    ),
    "memory.sync": Guide(
        8,
        ("用专用私有 Git 仓库在自己的设备间同步待办与长期档案。首次同步先用一条无敏感内容的待办试跑。",
         "Use a dedicated private Git repository to sync tasks and long-term records across your devices. Start with a sample task containing no sensitive information."),
        ((("GitHub 新建仓库", "Create a GitHub repository"), "https://github.com/new"),
         (("Gitee 新建仓库", "Create a Gitee repository"), "https://gitee.com/projects/new")),
        (
            Step(("创建专用私有仓库", "Create a dedicated private repository"),
                 ("登录 GitHub 或 Gitee，新建一个仅你和授权协作者可见的仓库，确认可见性是私有，再复制 SSH 或 HTTPS 克隆地址。",
                  "Sign in to GitHub or Gitee, create a repository for yourself and authorized collaborators, confirm it is private, then copy its SSH or HTTPS clone URL."),
                 ("GitHub / Gitee ▸ 新建仓库 ▸ 私有 ▸ 代码或克隆",
                  "GitHub / Gitee ▸ New Repository ▸ Private ▸ Code or Clone"),
                 ("JARVIS_MEMORY_GIT_REMOTE",)),
            Step(("配置两台设备并开启同步", "Configure both devices and enable sync"),
                 ("每台设备安装 Git，并用 SSH 密钥或 Git 凭据管理器配置对私有库的访问。填入同一远端地址，将启用同步设为 1，保存后探测。",
                  "Install Git on each device and grant access with an SSH key or Git Credential Manager. Enter the same remote URL, set Enable sync to 1, save, and probe."),
                 ("总览舱 ▸ 能力矩阵 ▸ 记忆同步", "Cockpit ▸ Skills ▸ Memory Sync"),
                 ("JARVIS_MEMORY_GIT_REMOTE", "MEMORY_SYNC_ENABLED")),
            Step(("确认待办能到达第二台设备", "Confirm a task reaches the second device"),
                 ("在第一台设备新建测试待办，完成同步后，在第二台设备确认内容。需要让托管服务也无法读取敏感档案时，先加密文件，再纳入同步范围。",
                  "Create a test task on the first device and check it on the second after syncing. If the hosting service must be unable to read sensitive records, encrypt the files before including them in sync."),
                 ("第一台总览舱 ▸ 今日待办 / 第二台总览舱 ▸ 今日待办",
                  "First Cockpit ▸ Today’s Tasks / Second Cockpit ▸ Today’s Tasks")),
        ),
        (("权限错误时检查两台设备各自的 Git 凭据，并确认远端指向专用私有仓库。", "For permission errors, check Git credentials on each device and confirm the remote is the dedicated private repository."),
         ("私有可见性管理成员访问。需要端到端保密的内容应在上传前加密。", "Private visibility controls member access. Encrypt records before upload if you need end-to-end confidentiality.")),
    ),
    "jarvis.worker": Guide(
        8,
        ("配置一套独立的后台任务分身，把程序目录、工作目录与控制令牌准备好。",
         "Set up a separate local background worker with its own program directory, task workspace, and control token."),
        (),
        (
            Step(("找到 Worker 程序目录", "Locate the worker installation"),
                 ("在本机定位随 Jarvis 提供或独立部署的 worker 文件夹，确认里面有 daemon.py。把该文件夹的绝对路径填为 Worker 根目录。",
                  "Locate the bundled or separately deployed worker folder and confirm it contains daemon.py. Enter the absolute folder path as the Worker root."),
                 ("Windows 资源管理器 ▸ Jarvis 安装目录 ▸ worker ▸ daemon.py",
                  "Windows File Explorer ▸ Jarvis Installation ▸ worker ▸ daemon.py"),
                 ("JARVIS_WORKER_ROOT",)),
            Step(("选择专用工作目录并生成令牌", "Choose a task workspace and create a token"),
                 ("新建一个本机可写的独立文件夹作为沙盒目录，用密码管理器生成随机控制令牌并保存到配置。分身和管家若分别部署，请用同一令牌。",
                  "Create a separate writable folder for the worker’s isolated task workspace. Generate a random control token in a password manager. Use the same token in Jarvis and the worker if they have separate configurations."),
                 ("总览舱 ▸ 能力矩阵 ▸ Worker 分身 ▸ 控制令牌 / 沙盒目录",
                  "Cockpit ▸ Skills ▸ Worker ▸ Control Token / Isolated Workspace"),
                 ("WORKER_CONTROL_TOKEN", "JARVIS_SANDBOX_ROOT")),
            Step(("验证并启动分身", "Probe and start the worker"),
                 ("保存并探测，通过后用 Jarvis 的 Worker 启动入口拉起后台分身。派一条小任务确认工作目录里能产出文件。",
                  "Save and probe, then start the worker through Jarvis. Dispatch a small task and verify that its output appears in the chosen workspace."),
                 ("总览舱 ▸ 能力矩阵 ▸ Worker 分身 ▸ 自检并点亮 / jarvis_ctl.py worker",
                  "Cockpit ▸ Skills ▸ Worker ▸ Probe / jarvis_ctl.py worker")),
        ),
        (("找不到 daemon.py 时，请选择程序所在的文件夹本身。", "If daemon.py is missing, point the Worker root directly to the folder containing it."),
         ("令牌校验失败时，核对两端保存的值，并重启已运行的分身。", "If token authentication fails, check both saved values and restart the worker.")),
    ),
    "cloud.relay": Guide(
        15,
        ("为已部署的 Jarvis 云服务配置固定公网 IP、服务地址和 SSH 管理凭据。",
         "Connect an existing Jarvis cloud deployment using its fixed public IP, service address, and SSH credentials."),
        (),
        (
            Step(("记录公网 IP 与服务端口", "Find the public IP and service port"),
                 ("在云厂商实例详情复制固定公网 IP，填为云主机地址。核对 Jarvis 服务监听端口，例如 18443；安全组只放行所需服务流量和授权 SSH 来源。",
                  "Copy the instance’s fixed public IP into Cloud host. Check the Jarvis service port, such as 18443, and limit inbound rules to required service traffic and authorized SSH sources."),
                 ("云厂商控制台 ▸ 云服务器 ▸ 实例详情 ▸ 公网 IP / 安全组 ▸ 入站规则",
                  "Cloud Console ▸ Compute ▸ Instance Details ▸ Public IP / Security Group ▸ Inbound Rules"),
                 ("JARVIS_CLOUD_HOST", "JARVIS_CLOUD_PORT")),
            Step(("填写本机 SSH 私钥路径", "Enter the local SSH private key path"),
                 ("选用与服务器授权公钥配对的本机私钥，复制文件的完整路径。若新建密钥，仅把公钥添加到服务器授权列表。",
                  "Enter the full local path to the private key paired with an authorized public key on the server. When creating a key pair, add only the public key to the server."),
                 ("Windows 资源管理器 ▸ 本地 SSH 密钥目录 / 云实例 ▸ SSH 登录",
                  "Windows File Explorer ▸ Local SSH Key Folder / Cloud Instance ▸ SSH Access"),
                 ("JARVIS_SSH_KEY_PATH",)),
            Step(("填写服务 Base URL 并探测", "Enter the service base URL and probe"),
                 ("填客户端能访问的 HTTPS 服务根地址，例如 https://relay.example.com，包含实际对外端口（若不是 443）。启动云服务，保存并探测。",
                  "Enter the HTTPS service origin clients can reach, such as https://relay.example.com. Include the external port if it differs from 443. Start the cloud service, save, and probe."),
                 ("总览舱 ▸ 能力矩阵 ▸ 云端中继 ▸ 云端 Base URL / 探测",
                  "Cockpit ▸ Skills ▸ Cloud Relay ▸ Cloud Base URL / Probe"),
                 ("JARVIS_CLOUD_BASE_URL",)),
        ),
        (("连接超时先检查服务监听、安全组和系统防火墙。", "For timeouts, check the server listener, security group, and host firewall."),
         ("SSH 握手失败时检查本机私钥、服务器授权与 SSH 端口 22。", "If SSH fails, check the local private key, server authorization, and SSH port 22.")),
    ),
    "wechat.duplex": Guide(
        15,
        ("通过企业微信自建应用在个人微信里与管家双向对话。开始前请完成云端中继。",
         "Use a WeCom custom app to chat with Jarvis both ways from personal WeChat. Set up Cloud Relay first."),
        ((("企业微信管理后台", "WeCom admin console"), "https://work.weixin.qq.com/"),),
        (
            Step(("记录企业与应用凭据", "Collect company and app credentials"),
                 ("复制企业信息中的企业 ID，再从目标自建应用详情复制 AgentId 和 Secret。确认你在应用可见范围内。",
                  "Copy CorpID from Company Information and AgentId and Secret from the app details. Confirm the app is visible to your account."),
                 ("企业微信管理后台 ▸ 我的企业 ▸ 企业信息 / 应用管理 ▸ 自建 ▸ 应用详情",
                  "WeCom admin console ▸ My Company ▸ Company Information / App Management ▸ Custom ▸ Details"),
                 ("WECOM_CORP_ID", "WECOM_AGENT_ID", "WECOM_SECRET")),
            Step(("设置回调地址和加密参数", "Set the callback URL and encryption values"),
                 ("打开「接收消息」的「设置 API 接收」，填入云服务的 HTTPS 地址加 /wecom-callback。随机生成 Token 和 43 位 EncodingAESKey，复制到云端对应配置。",
                  "Open Receive Messages and select Set API Reception. Enter the HTTPS cloud origin with /wecom-callback. Generate a random Token and 43-character EncodingAESKey, then copy both into the cloud configuration."),
                 ("企业微信管理后台 ▸ 应用管理 ▸ 自建 ▸ 接收消息 ▸ 设置 API 接收",
                  "WeCom admin console ▸ App Management ▸ Custom ▸ Receive Messages ▸ Set API Reception"),
                 ("WECOM_CALLBACK_TOKEN", "WECOM_ENCODING_AES_KEY")),
            Step(("启动云服务并完成 GET 验签", "Start the cloud service and verify the GET challenge"),
                 ("先用同一组回调参数启动云服务，确认外网能到达回调地址。再点企业微信的保存并等待平台发送并通过 GET 验签请求。",
                  "Start the cloud service with matching callback values and check reachability. Then click Save in WeCom and confirm that the platform’s GET verification succeeds."),
                 ("云服务器 ▸ Jarvis 服务状态 / 企业微信管理后台 ▸ 设置 API 接收 ▸ 保存",
                  "Cloud Server ▸ Jarvis Service Status / WeCom Admin Console ▸ Set API Reception ▸ Save")),
            Step(("添加可信 IP 并测试消息", "Add the trusted IP and test a message"),
                 ("在应用详情的「企业可信 IP」加入云服务器公网出口 IP。保存后，打开个人微信的企业应用入口，发一条短消息检查回复。",
                  "Add the cloud server’s public egress IP under Trusted Enterprise IPs. Save, open the enterprise app in personal WeChat, and send a short message to verify the reply."),
                 ("企业微信管理后台 ▸ 应用管理 ▸ 自建 ▸ 企业可信 IP",
                  "WeCom admin console ▸ App Management ▸ Custom ▸ Trusted Enterprise IPs")),
        ),
        (("报 60020 时核对服务器实际公网出口 IP，使用地址转换时尤其要检查。", "For error 60020, check the actual public egress IP, especially when the host uses address translation."),
         ("验签失败时检查回调路径、证书、Token 和 EncodingAESKey 是否在两端逐字一致。", "If verification fails, check the callback path and certificate and compare the Token and EncodingAESKey on both ends.")),
    ),
    "cloud.standby": Guide(
        10,
        ("让云服务器在电脑关机时用备用模型回复，并通过已配置的云端推送和计划任务发送准点晨报。",
         "Keep replies available while the PC is off and deliver scheduled morning briefings through the cloud’s configured notification channel."),
        ((("DeepSeek API 密钥", "DeepSeek API keys"), "https://platform.deepseek.com/api_keys"),),
        (
            Step(("确认中继可达并准备备用密钥", "Check relay connectivity and create a backup key"),
                 ("先探测云端中继，再为值守模型创建 API 密钥，例如创建一把单独的 DeepSeek 密钥，便于分别管理额度。",
                  "Probe Cloud Relay first. Create a separate API key for the standby model, such as a dedicated DeepSeek key, so you can track its usage."),
                 ("总览舱 ▸ 能力矩阵 ▸ 云端中继 / DeepSeek 开放平台 ▸ API keys",
                  "Cockpit ▸ Skills ▸ Cloud Relay / DeepSeek Platform ▸ API keys"),
                 ("DOMESTIC_API_KEY",)),
            Step(("更新云端服务的模型配置", "Update model settings on the cloud host"),
                 ("在云服务器的 Jarvis 服务环境填写 API 密钥、服务商 Base URL 和模型名。重启云端 Jarvis 服务，再回能力矩阵探测。",
                  "Set the API key, provider base URL, and model ID in the Jarvis service environment on the cloud host. Restart the cloud service and run the Cockpit probe."),
                 ("云服务器 ▸ Jarvis 服务配置 / 总览舱 ▸ 能力矩阵 ▸ 云端待命脑",
                  "Cloud Server ▸ Jarvis Service Settings / Cockpit ▸ Skills ▸ Cloud Standby Brain"),
                 ("DOMESTIC_API_KEY", "DOMESTIC_BASE_URL", "DOMESTIC_MODEL")),
            Step(("模拟电脑离线并验证晨报", "Test offline replies and the briefing"),
                 ("暂停电脑端接入后，从手机或企业微信发一条问题并确认由云端回复。需要晨报时，在云端保持推送渠道和晨报计划任务启用，核对服务器时区。",
                  "Pause desktop access, then ask a question from your phone or WeCom and confirm the cloud answers. For morning briefings, enable the notification channel and briefing schedule on the cloud host and check its time zone."),
                 ("云服务器 ▸ Jarvis 服务 / 计划任务 ▸ 晨报",
                  "Cloud Server ▸ Jarvis Service / Scheduled Jobs ▸ Morning Briefing")),
        ),
        (("本机保存配置后仍无云端回复，检查实际运行的云服务是否读到了新的环境变量。", "If local settings were saved but cloud replies fail, check the running cloud service received the new environment values."),
         ("回复正常但晨报未到，检查晨报计划、时区和推送渠道。", "If replies work but briefings are missing, check the schedule, time zone, and notification channel.")),
    ),
    "mobile.gateway": Guide(
        8,
        ("通过可达的私网地址或 HTTPS 网关，用 iOS 快捷指令向管家提问。",
         "Ask Jarvis from an iOS shortcut using a reachable private-network address or an HTTPS gateway."),
        ((("Apple 快捷指令指南", "Apple Shortcuts User Guide"), "https://support.apple.com/guide/shortcuts/welcome/ios"),),
        (
            Step(("生成 32 位随机令牌", "Generate a 32-character random token"),
                 ("在密码管理器生成一串 32 位随机字符，填到手机访问令牌字段并保存。手机请求头复用这串值。",
                  "Generate a 32-character random token in your password manager and save it in the Mobile access token field. Use the same value in the phone request header."),
                 ("总览舱 ▸ 能力矩阵 ▸ 手机网关 ▸ 手机访问令牌",
                  "Cockpit ▸ Skills ▸ Mobile Gateway ▸ Mobile Access Token"),
                 ("JARVIS_MOBILE_TOKEN",)),
            Step(("确认手机可以访问网关", "Check that the phone can reach the gateway"),
                 ("让手机加入同一个私有网络，使用网关可达地址及默认端口 47292。若使用已配置的 ngrok 域名，在可选字段保存域名，并使用它的 HTTPS 地址。",
                  "Join the phone to the same private network and use the gateway’s reachable address and default port 47292. If you already use ngrok, save its domain in the optional field and use the HTTPS URL."),
                 ("手机网络设置 ▸ 私网连接 / 总览舱 ▸ 能力矩阵 ▸ 手机网关",
                  "Phone Network Settings ▸ Private Network / Cockpit ▸ Skills ▸ Mobile Gateway"),
                 ("NGROK_DOMAIN",)),
            Step(("在 iOS 快捷指令中发起提问", "Send a question from iOS Shortcuts"),
                 ("添加「获取 URL 内容」，目标地址加 /ask，选择 POST，设置 Authorization 为 Bearer 加空格和令牌。请求体选 JSON，添加 text 字段输入问题，从返回结果读取 reply。",
                  "Add Get Contents of URL and send a POST to /ask. Set Authorization to Bearer followed by a space and your token. Select JSON as the request body, put the question in text, and read reply from the response."),
                 ("iOS 快捷指令 ▸ 新建 ▸ 获取 URL 内容 ▸ 方法 / 请求头 / 请求体",
                  "iOS Shortcuts ▸ New Shortcut ▸ Get Contents of URL ▸ Method / Headers / Request Body"),
                 ("JARVIS_MOBILE_TOKEN",)),
        ),
        (("返回 401 时检查 Bearer 后的空格及令牌是否与网关当前配置一致。", "For HTTP 401, check the space after Bearer and confirm the token matches the gateway configuration."),
         ("超时时先确认手机网络能访问网关，并检查网关进程和端口。", "For timeouts, confirm the phone can reach the gateway and check the gateway process and port.")),
    ),
}


def resolve_guide_image_path(
    skill_id: str, step: int, *, root_dir: Path = ROOT_DIR,
) -> tuple[Path, str] | None:
    """Locate an eligible screenshot without following a link or reparse point."""
    if skill_id not in _NODES or type(step) is not int or not 1 <= step <= 20:
        return None
    try:
        guides_root = require_plain_path(root_dir / _GUIDE_DIR)
        if not guides_root.is_dir():
            return None
    except (OSError, ValueError):
        return None
    for suffix, mime in _IMAGE_TYPES.items():
        try:
            image_path = require_plain_path(guides_root / skill_id / f"step_{step}{suffix}")
            if image_path.is_relative_to(guides_root) and image_path.is_file():
                info = image_path.stat()
                if info.st_nlink == 1 and 1 <= info.st_size <= MAX_GUIDE_IMAGE_BYTES:
                    return image_path, mime
        except (OSError, ValueError):
            continue
    return None


def get_skill_guide(
    skill_id: str, lang: str = "zh-CN", *, root_dir: Path = ROOT_DIR, live_server: bool = True,
) -> dict | None:
    guide = _GUIDES.get(skill_id)
    if guide is None:
        return None
    language = int(lang == "en")
    try:
        has_screenshots = (root_dir / _GUIDE_DIR / skill_id).is_dir()
    except OSError:
        has_screenshots = False
    steps = []
    for number, step in enumerate(guide.steps, 1):
        slot = _GUIDE_DIR / skill_id / f"step_{number}.png"
        image = resolve_guide_image_path(skill_id, number, root_dir=root_dir) if has_screenshots else None
        image_url = ""
        if image:
            if live_server:
                image_url = "/api/skills/guide-image?" + urlencode({"skill_id": skill_id, "step": number})
            else:
                image_url = "../" + slot.with_suffix(image[0].suffix).as_posix()
        steps.append({
            "step": number, "title": step.title[language], "detail": step.detail[language],
            "locator": step.locator[language], "fields": list(step.fields),
            "slot_path": slot.as_posix(), "has_image": image is not None, "image_url": image_url,
        })
    return {
        "skill_id": skill_id, "title": _NODES[skill_id].title[language], "intro": guide.intro[language],
        "estimated_time": f"~{guide.minutes} min" if language else f"约 {guide.minutes} 分钟",
        "links": [{"label": label[language], "url": url} for label, url in guide.links],
        "steps": steps, "tips": [tip[language] for tip in guide.tips],
    }


def get_all_skill_guides(
    lang: str = "zh-CN", *, root_dir: Path = ROOT_DIR, live_server: bool = True,
) -> dict[str, dict]:
    return {
        skill_id: guide for skill_id in _GUIDES
        if (guide := get_skill_guide(skill_id, lang, root_dir=root_dir, live_server=live_server)) is not None
    }
