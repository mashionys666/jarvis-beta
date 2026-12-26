# Jarvis OS 1.5.0

## 本次更新
Windows 后台有了独立窗口，长任务中途改口或插入其他事情后更容易接着做。
可在对话中指定订阅或自备 API。支持分工的任务会在额外付费前征求同意。
在后台的技能面板中可按需接入 MCP 服务、检查工具和撤销授权。

## What's new
Open the dashboard in its own window and resume interrupted tasks.
Choose a subscription or your own API in chat. Eligible tasks ask before using paid parallel assistance.
Connect MCP services, inspect available tools and revoke access from the Skills panel.

## 升级说明

已安装 1.4.5 的用户可从后台检查更新。更新后若旧窗口仍未刷新，请关闭它，再从托盘打开总览。独立窗口使用系统的 WebView2 运行时，缺少组件时仍可通过浏览器访问本机后台。

自建云节点请先备份服务配置、密钥与状态，更新服务程序及共享模块，验证旧客户端收发和定时任务，再更新桌面。此版本不会替你启用 MCP 服务或授权新的付费渠道。
