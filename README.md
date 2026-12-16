# <img src="web/logo.svg" width="32" height="32" alt=""> Antidex

在 macOS 菜单栏查看 Codex 和 Antigravity 的剩余额度、重置时间和 Token 用量。

**[下载最新版](https://github.com/DNV-18/antidex/releases/latest)** · macOS 13 及以上 · Apple Silicon 和 Intel · 需要 Python 3.9+

## 主要功能

- **额度提醒**　查看 5 小时和 7 天额度，设置低额度与恢复通知。
- **消耗分析**　选中额度曲线下降的时段，查看同期在这台 Mac 上运行的会话。
- **调用明细**　按模型和会话查看 Token 用量、缓存命中率与 API 费用估算，支持导出 CSV。
- **上下文查看**　展开单次模型调用，查看本地日志中记录的消息、工具调用和返回结果。

## 安装

打开下载的 DMG，将 Antidex 拖入「应用程序」。启动后，点击菜单栏图标即可查看用量。

当前版本采用 Ad Hoc 签名，未经 Apple 公证。若 macOS 阻止首次打开，请先确认下载来源可信，再前往「系统设置 → 隐私与安全性」选择「仍要打开」。

查看 Antigravity 账户额度需要安装并登录 Antigravity CLI（`agy` 1.5.22 或更高版本）。

## 数据与隐私

Antidex 从本机日志统计用量，对话正文仅在查看详情时读取，不写入用量数据库。账户额度可能反映其他设备的消耗，会话和 Token 统计仅覆盖本机。

查询账户额度、检查更新和刷新费率或汇率时会访问相应的在线服务。
