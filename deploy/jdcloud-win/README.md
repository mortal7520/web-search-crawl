# jdcloud-win Tailnet Worker 部署包

`jdcloud-win`（`100.112.161.6`）当前仅开放 RDP（`3389`），未开放 SSH。将本目录复制到 `jdcloud-win` 后在 PowerShell 中执行一次：

```powershell
.\install-worker.ps1 -BindIP 100.112.161.6 -Port 8795
```

然后在主力机设置环境变量（或写入 `D:\Apps\WebSearchCrawl\local\overlay.toml` + `config\.env`）：

```powershell
$env:WSC_TAILNET_WORKER_URL = "http://100.112.161.6:8795"
$env:WSC_TAILNET_TOKEN = "<安装时输出的32位随机令牌>"
```

安全边界：Worker 拒绝绑定 `0.0.0.0`，仅监听 Tailscale CGNAT 地址且强制校验 `Authorization: Bearer <token>`，全部抓取均经过 `net_guard` SSRF 校验。
