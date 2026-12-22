# UESTC 校园网与 i4AI 实验室 Wi-Fi 自动重连

[下载 Windows 10/11 x64 安装包](https://github.com/ct1021/uestc-i4ai-autologin/releases/download/v4.1.1/UESTC-i4AI-Windows-v4.1.1.zip)

安装包内含 Python 运行环境和实验室 i4AI 共享密码。请在实验室成员之间传递。GitHub 自动生成的源码压缩包需要自行安装 Python 3.10 以上版本，首次配置时还要输入共享密码。

## 首次安装

1. 把 ZIP **全部解压**到一个固定文件夹，打开电脑的 Wi-Fi。要使用校园网，先在 Windows 里手动连接一次 `UESTC`，让系统保存这个无线网络。
2. 双击 **一键安装.cmd**。在 `Campus username` 输入自己的校园网账号，在 `Campus password` 输入自己的校园网密码，分别按回车确认。安装包会自动导入 i4AI 共享密码。
3. 等待安装窗口显示 `Background task verified`。双击 **查看状态.cmd**，看到 `online` 或 `authenticated` 即表示外网检测通过。

安装成功后可以关闭命令窗口和浏览器认证页。Windows 登录后，计划任务 `CampusNet Auto Login` 每分钟巡检一次，锁屏时也能运行。睡眠、关机或退出 Windows 账号后暂停。电脑唤醒或重新登录时继续巡检。

安装包的 `i4ai-wifi.txt` 是明文共享密码。安装完成后可以删除解压目录中的该文件，并妥善保管原始 ZIP。校园网账号和密码由使用者在本机录入。个人凭据、共享密码的运行副本和可选备用账号通过 Windows 当前用户的 DPAPI 保护。

## 日常使用

| 双击文件 | 作用 |
| --- | --- |
| 查看状态.cmd | 查看最近一次巡检、认证时间和手动比较结果 |
| 立即重连.cmd | 在 UESTC 上重新认证，在 i4AI 上执行一次巡检 |
| 立即比较网络.cmd | 逐个试连附近的候选并选出可用网络。单网卡会暂时断线，建议在工位操作 |
| 管理校园账号.cmd | 切换本机保存的账号、录入备用账号或更新 i4AI 共享密码 |
| 一键卸载.cmd | 删除计划任务、程序创建的无线配置和本机数据 |

首次安装后可以在工位运行一次 **立即比较网络.cmd**，为日后判断有哪些更好的网络积累实测记录。使用 ToDesk 等远控软件时，建议让后台自动判断。

## 选网规则

- 只管理已保存的 `UESTC` 和名称以 `i4AI` 开头的 WPA2/WPA3 个人网络。在其他 Wi-Fi 上会暂停选网。同名接入点由 Windows 漫游。
- 日常只测当前连接。若连续两次巡检相隔至少 50 秒，三个公网地址都失败，切换前复测也全部失败，才触发故障切换。网卡彻底掉线时先等 8 秒让 Windows 自行重连。找到通过复测的网络后停止尝试。
- 当前连接还能用时，在该网络停留满 60 分钟、距离上次试切也满 60 分钟，才考虑改善网络。候选需要在最近 6 小时内有至少 3 轮记录，最近最多 12 轮探测的通过率达到 8/9，且综合评分比当前网络高至少 15 分。每次只试一个。实测优势不足时返回原网络。
- 手动比较时，各网络采样三轮，每轮三个公网地址，至少两轮各通过两个地址才可入选。评分综合成功率、响应时间和波动。选定后再次验证外网。

## UESTC 认证与排查

程序在 UESTC 上登录成电深研的 `2.2.2.3/ac_portal` 门户。探测和认证都绑定当前实体无线网卡及其 IPv4 地址。网卡、地址或 SSID 变化会终止当次认证。门户使用 HTTP，程序校验登录页特征并禁止重定向。正常续期每 12 小时尝试一次，直接提交登录，保留现有会话。

连接 UESTC 时，在 PowerShell 中运行下面的命令即可单独测试认证页面。它只读页面，成功会显示 HTTP 200 和无线网卡编号。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\CampusNetAutoLogin\CampusNet-AutoLogin.ps1" -TestPortalRoute
```

| 状态 | 含义和处理 |
| --- | --- |
| `outside-lab` | 当前连着其他 Wi-Fi，连接 UESTC 或 i4AI 后会恢复巡检 |
| `no-lab-network` | 暂时没有可用的实验室 Wi-Fi，检查无线网卡及 UESTC 已保存配置 |
| `partial-connectivity` | 部分公网探测成功，程序优先保留连接 |
| `portal-rejected` | 门户拒绝认证。重新运行安装程序，提示复用账号时输入 `n`，再录入正确账号 |
| `portal-mismatch` 或 `portal-unreachable` | 核对当前校园网和门户地址，运行上面的认证页面测试 |

本机目录在 `%LOCALAPPDATA%\CampusNetAutoLogin`。巡检结果见 `last-run.json`，认证结果见 `campus-last-run.json`，切网记录见 `lab-wifi.log`。请勿分享本机运行目录。

## 来源与许可

此版本基于 [wenbinmao26-ui/campusnet-auto-login](https://github.com/wenbinmao26-ui/campusnet-auto-login) 的 `c3dc367` 版本，增加多网络巡检、保守切网、实体网卡认证和实验室安装包。源代码采用 [MIT 许可](LICENSE)。

Windows 安装包附带 [Python 3.13.17 官方 64 位嵌入版](https://www.python.org/downloads/release/python-31317/)。安装时会核对官方 SHA-256。Python 及随附组件的许可见运行包内的 `LICENSE.txt`。
