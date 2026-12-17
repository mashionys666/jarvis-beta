# 自建服务器与个人仓

每台设备有一个签名身份。服务器根据已验证的身份分仓。成员换显示名不会换仓，同一槽位换了身份也不会继承旧仓。仓内数据可以加密。服务进程与持有解密密钥的管理员仍然有访问能力，请只在自己信任的服务器上启用。

## 首次部署

1. 备份设备身份和服务器密钥。为云服务建立独立的系统账号。代码可只读，数据、凭据、密钥及备份分别保管。Linux 示例使用服务账号 `vaultsvc`，以下目录由系统管理员创建。

```sh
install -d -m 700 -o vaultsvc -g vaultsvc /var/lib/jarvis
install -d -m 700 -o vaultsvc -g vaultsvc /var/lib/jarvis/runtime /var/lib/jarvis/relay /var/lib/jarvis/vaults /var/lib/jarvis/vaults-keys
```

2. 给服务和同机管理命令设置相同的环境变量。路径必须是代码目录之外的绝对路径，四个目录互不嵌套。主设备身份号可在「身份与互联」中复制。移动令牌与应用凭据通过服务密钥管理功能注入，勿写入代码或命令历史。

```sh
export JARVIS_DATA_DIR=/var/lib/jarvis/runtime
export JARVIS_CLOUD_DATA_DIR=/var/lib/jarvis/relay
export JARVIS_VAULT_ROOT=/var/lib/jarvis/vaults
export JARVIS_VAULT_KEYS=/var/lib/jarvis/vaults-keys
export JARVIS_VAULT_ENCRYPT=1
export JARVIS_VAULT_RETENTION_DAYS=30
export JARVIS_PRIMARY_INSTANCE_ID='<主设备身份号>'
```

3. 安装项目依赖，按[互联指南](PEER_FEDERATION_GUIDE.md)配置应用并设置 `JARVIS_MOBILE_TOKEN`。主应用需将 `WECOM_ALLOW_USER` 和 `WECOM_TO_USER` 指向同一位用户，避免群发私域信息。在代码根运行 `python3 -m scripts.cloud_node`。启用 HTTPS 时，将证书和私钥安全提供到服务可读的 `.tls/cert.pem` 和 `.tls/key.pem`。为非特权服务配置低端口绑定权限。检查实际监听状态，开放所需的 TLS 端口。手机、代理与唤醒哨兵使用 HTTPS 直达 TLS 监听器。要使用 `JARVIS_CLOUD_BASE_URL`、`WECOM_PROXY_URL` 时也请填写 HTTPS 地址。
4. 在两台设备的「身份与互联」中设置同一 HTTPS 入口。首次连接会保存中继公钥。若必须通过 HTTP 连接中继，应先通过独立可信渠道核对中继公钥，在各设备运行 `python3 -m scripts.vault_admin pin <中继根地址> --verified-public <已核实的公钥>`。此选项只适用于加密中继业务。客户端与服务器必须均支持 v2。遇到 426 先升级，密钥变更时先核对来源，勿自动重置。

## 选择待机内容

默认关闭。主设备在已解锁的「身份与互联」打开「云端待机上下文」后，联机设备才会提供以下内容。

| 数据 | 发送范围 |
| --- | --- |
| 记忆胶囊 | 缺省和 `cloud: none` 均不传。`brief` 仅贡献手写摘要。`full` 发送整份胶囊。支持小写字母、数字、下划线和短横线文件名，索引不传 |
| 待办 | 仅有 `[cloud]` 标记且含 ISO 日期的未完成事项，如 `- [ ] 预约 2027-02-01 [cloud]` |
| 提醒与特殊日子 | 待触发的提醒正文、时间和重复规则。日期只含名称、月日、历法和提醒提前量。名称和正文也可能敏感 |
| 对话 | 不自动上传本机工作记忆和历史。开启时云端最多保留 40 轮待机对话，主设备可拉取 |

示例放在胶囊开头。摘要由设备在内存中生成，含界面语言，总计最多 40 行。只填写愿意分享的内容。

```markdown
---
cloud: brief
cloud-summary: 回答先列结论，使用公制单位。
---
这里的正文不会进入摘要。
```

完整胶囊默认不提供给待机模型。确需使用时，服务端还要设置 `JARVIS_VAULT_ALLOW_MEMORY=1`。待机模型可能由外部服务提供。关闭开关停止读取和同步，清除操作同时关闭开关、移除主设备快照与待机对话。默认连续 30 天没有同步也会清理。成员任务、离线会话、控制面记录与备份有单独的用途和生命周期，不受主设备清除操作影响。

## 加入、离开与恢复

- 新成员登记后自动建仓。新仓默认跟随 `JARVIS_VAULT_ENCRYPT`，也可在加入前运行 `python3 -m scripts.vault_admin init <身份号> --encrypted`。每仓随机密钥单独保管，切换环境变量不会重写已有仓。丢失密钥无法恢复。独立备份密钥、身份和运行数据，定期演练恢复。
- 在成员管理中暂停可冻结仓并撤销租约。退组前停写，用服务账号运行 `python3 -m scripts.vault_admin export <身份号> --recipient-public <该成员身份公钥> --output <仓外绝对路径>`。成员在自己的设备运行 `python3 -m scripts.vault_admin receive <密文绝对路径> --output <新文件绝对路径>`，得到可读 JSON，二进制字段为 Base64。妥善保管明文。
- 用 `python3 jarvis_ctl.py tenant remove --slot <槽位>` 解除绑定。确认成员已收到数据后，只有主设备能够发送销毁请求。运行 `python3 -m scripts.vault_admin destroy <身份号> --confirm "DESTROY <身份号>"` 会永久删除已冻结、已解绑的仓和独立密钥。备份需另行处理。
- 从旧版升级前停写并单独备份。使用 `python3 -m scripts.migrate_cloud_vaults --help` 查看参数，先预演再执行。旧明文任务迁移时先关闭新仓自动加密，避免将旧数据误判为密文。旧私域仅存入隔离备份，不自动恢复到待机上下文。

### 已有仓启用加密

停服并将仓和密钥备份到独立受限位置。按下列顺序对一个身份操作，保持与服务一致的环境。中途失败时保持停服，保留密钥并重新运行 encrypt，验证成功后才能解冻。离开的成员保持冻结。转换会替换在线文件，旧备份仍可能有明文。

~~~sh
python3 -m scripts.vault_admin freeze "$principal"
python3 -m scripts.vault_admin encrypt "$principal"
python3 -m scripts.vault_admin thaw "$principal"
~~~
