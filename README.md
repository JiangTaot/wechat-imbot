# imbot — 微信个人号（桌面端）机器人

基于 [wechatauto-replica](https://pypi.org/project/wechatauto-replica/)，适配
**微信 Windows 4.2.1.11**：收消息读本地数据库（增量轮询），发消息驱动桌面客户端
（ValuePattern 写入输入框 + 点『发送』按钮）。

## 前置条件

- Windows 微信 4.x 已登录并保持运行（主窗口不要关到托盘隐藏）。
- 首次发送时库会自动「热激活」微信控件树：往 `Weixin.exe` 进程里改写 1 个字节的
  运行时 gate 标志（不注入代码、不挂 DLL），RVA 扫描结果缓存在 `~/.wechatauto/`。
- 环境变量 `CLAUDE_APP_ROOT` 指向 CC-Haha 的 `app.asar`（AI 回复用带登录态的 sidecar）。

## 常用命令

```bash
uv run imbot sessions                  # 列出会话（看 username）
uv run imbot groups                    # 列出所有群
uv run imbot members "群名"            # 群成员（含群主/备注）
uv run imbot messages "昵称/群名" --limit 20
uv run imbot tail "昵称/群名"          # 实时监听打印
uv run imbot send "昵称/群名" "内容"   # 发文本，默认回读数据库确认（--no-verify 跳过）
uv run imbot send-file "昵称/群名" "路径"  # 发文件（『发送文件』按钮 + 系统选择对话框）
uv run imbot run                       # 运行 bot：监听 + 自动回复 + 入群欢迎
uv run imbot clean [--dry-run]         # 清理 AI 调用残留的 CC-Haha 会话文件
```

`python main.py <子命令>` 等价。

## config.json

首次使用把 `config.example.json` 复制为 `config.json`，按自己的会话名与路径修改。

### 监听

- `listen.chats`：要监听的会话名列表；`listen.all: true` 监听全部会话。
- `listen.interval`：数据库轮询间隔（秒，默认 1.0）。

### 回复规则 `reply.rules`

- `chat`（`*` 或会话名）、`match`（`contains`/`exact`/`regex`）、`keyword`。
- `reply`：固定文本或模板列表（随机选一条）；变量 `{name}`/`{content}`/`{chat}`/`{sender}`。
- `cooldown`：同一会话同一规则的冷却秒数。
- `require_at: true`：群里只在内容包含 `@机器人昵称` 时回复。
- 示例群规则（`测试群`）的触发方式：消息中**任意位置**出现独立的 **CC**（大小写不敏感，
  前后不能紧邻英文字母，避免 success 之类误触发）即触发，无需 @。自己账号发的 CC 也会
  触发；机器人回复不带 CC，并通过回复内容哈希识别自己的回复，防止自触发循环。
- `ai: true` + `ai_prompt`：调带登录态的 claude sidecar 生成回答（允许 WebSearch +
  Read 工具，超时 `ai_timeout` 秒，结果截断 280 字）；失败自动回退到 `reply` 模板。
- **媒体附件分析**：AI 回复前自动检索同会话 ±120 秒内的图片/文件消息，用
  `MediaDownloader` 解密下载到 `media_cache/`，再把路径交给 AI 的 Read 工具分析
  （截图、照片、文本/PDF 文件均可读）。媒体消息本身不带 @ 不触发规则，以 @ 文本为锚点。

### 频率限制（风控保险）

| 参数 | 默认 | 说明 |
|---|---|---|
| `cooldown` | 10s | 同会话同规则冷却 |
| `max_replies_per_minute` | 4 | 全局每分钟发送上限 |
| `min_send_interval` | 4s | 相邻两次自动发送最小间隔 |
| `send_jitter` | 0.3 | 间隔随机浮动（4s → 4~5.2s），避免固定节律 |
| `max_sends_per_hour` | 30 | 每小时发送上限（滚动窗口） |
| `max_sends_per_day` | 120 | 每日发送上限（滚动 24 小时） |
| `quiet_hours` | `23:30-08:00` | 夜间静默，触发也不回复；空串关闭 |

### 版本自检

- `wechat.expected_version`：预期微信版本（如 `4.2.1.11`）。
- `wechat.exe_path`：微信主程序路径；留空自动从注册表/常见路径探测。
- bot 启动时打印自检结果，版本不符时醒目告警（不阻断运行）。

### 其他

- `welcome`：`enabled: true` + `groups: ["群名"]` 开启入群欢迎，`template` 中 `{name}`
  为新成员昵称。
- `cleanup.interval`：清理 AI 残留会话的间隔（秒，默认 600）。判定依据：会话首条用户
  消息以 ai_prompt 固定前缀开头；最近 2 分钟内写入的文件跳过。

## 微信客户端版本锁定（4.2.1.11）

防止自动更新导致数据库解密/UI 自动化失效，建议做三层防护（把 `<微信安装目录>` 换成
你的实际路径，如 `D:\app\WX\WeiXin`）：

1. **禁用更新器**：把 `<微信安装目录>\4.2.1.11\WeixinUpdate.exe` 改名为
   `WeixinUpdate.exe.bak`。
2. **hosts 屏蔽更新下载域名**（`C:\Windows\System32\drivers\etc\hosts`）：

   ```
   0.0.0.0 dldir1.qq.com
   0.0.0.0 dldir1v6.qq.com
   0.0.0.0 dldir4.qq.com
   ```

3. **安装目录写保护**（管理员执行，`<用户名>` 换成你的 Windows 账号）：

   ```powershell
   icacls "<微信安装目录>" /deny "<计算机名>\<用户名>:(OI)(CI)(WD,AD,DC,DE)"
   ```

   ⚠ 不要用 `(W,D)`：`W` 权限位包含 `SYNCHRONIZE`，会把读取也一并挡掉（表现为
   目录无法列出、版本号读不出）。`(WD,AD,DC,DE)` 只拦写入/创建/删除。

4. **备份**：把整个微信安装目录复制一份到 `<微信安装目录>-backup-4.2.1.11`。
   需要手动升级或恢复时，先解除锁（管理员）：

   ```powershell
   icacls "<微信安装目录>" /remove:d "<计算机名>\<用户名>"
   ```

   然后把 `WeixinUpdate.exe.bak` 改回原名、注释掉 hosts 三行，再升级。

## 后台运行

- `uv run imbot run` / `tail` 是普通后台进程：关闭 CC-Haha 会一并结束，重启 CC-Haha
  后需要重新启动。
- 如需开机自启，可将 `uv run imbot run` 包装成启动文件夹快捷方式（与 CC-Haha 生命周期解耦）。

## 已知限制（微信 4.2.1.11）

- 按键模拟（Ctrl+V / Enter）在该版本 Qt 输入框上无效，故发送走 ValuePattern + 按钮点击；
  副作用：批量写入的 `@昵称` 是普通文本，**不是**微信的蓝色 @提及。
- 群名/群公告修改、拉人等管理操作未实现（没有稳定接口）。
- 自动化个人号有被平台风控的可能，请控制频率（见上文限速参数）；版本已锁定。
