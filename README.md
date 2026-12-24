# Nagare

Google Flow（`flow.google.com`）与 Flow Music（`flowmusic.app`）本地 MCP 服务，支持图像 / 视频 / 音乐生成、角色管理与媒体库操作。

> **前置依赖**：[uv](https://docs.astral.sh/uv/)（会自动按 `.python-version` 拉取 Python 3.14）、本机 Chrome 或 Edge 浏览器，以及可访问 `flow.google.com` 的 Google 账号。

## 安装与快速开始

```bash
git clone https://github.com/yoi-ka/Nagare.git
cd Nagare
uv sync
uv run nagare login
uv run nagare login --music   # 可选：接入 Flow Music（Lyria）
```

1. `uv run nagare login` 会拉起系统 Chrome，请在弹出的窗口中完成 Google 登录并进入 Flow 编辑器；检测到工作区就绪后会自动保存登录态并关闭窗口。
2. 如需使用音乐生成，`uv run nagare login --music` 会完成一次 `flowmusic.app` 授权并保存 `music_session.json`，后续生歌、查积分与续期均走纯 HTTP 直连，无需再拉起 Chrome。
3. 登录后即可按下文接入 MCP 客户端；如需更新代码，拉取后若依赖有变动，先停止运行中的服务再执行 `uv sync`。

## 接入 MCP 客户端

**stdio 模式（单会话 / 按需启动）**：无需常驻守护进程，适合单客户端使用：

```json
{
  "mcpServers": {
    "nagare": {
      "command": "uv",
      "args": ["run", "--no-sync", "--directory", "/path/to/Nagare", "python", "-m", "cli", "mcp", "run"]
    }
  }
}
```

使用 `--no-sync` 与 `python -m cli` 可避免客户端每次启动都重新同步环境，也能减少更新或多开时的文件占用冲突。

**Streamable HTTP 模式（多会话 / 多客户端共用）**：先执行 `uv run nagare serve` 启动常驻服务（默认 `http://127.0.0.1:2050/mcp`）：

```json
{
  "mcpServers": {
    "nagare": {
      "url": "http://127.0.0.1:2050/mcp"
    }
  }
}
```

多个客户端共享同一个服务实例、浏览器会话与并发控制，避免重复冷启动及 profile 锁竞争。

- **常用启动参数**（`serve` 与 `mcp run` 均支持）：
  - `--profile <name>`：指定默认账号 profile
  - `--disable-tool-groups <groups>`：按组隐藏工具（逗号分隔，如 `music,character`）
  - `--no-spend`：不注册任何扣费生成工具
  - `--host` / `--port`（仅 `serve`）：绑定非 `127.0.0.1` 时必须设置 `NAGARE_DAEMON_TOKEN`，客户端请求需携带 `Authorization: Bearer <token>`
- **验证连通**：接入后先调用 `auth_status`（返回 `"status": "authenticated"` 即就绪），再调用 `list_models` 查看当前账号可用的模型、分辨率、时长与积分消耗。

## MCP 工具与资源

| 分组 | 工具 | 说明 |
| --- | --- | --- |
| `system`（常驻） | `auth_status`、`get_credits`、`list_models`、`project` | 登录态、积分/账本、模型目录、项目管理（不可排除） |
| `image` | `generate_image`、`upscale_image`、`image_svg`、`image_layers` | 生图、超分、分层 SVG、图像拆层 |
| `video` | `generate_video`、`extend_video`、`edit_video`、`upscale_video` | 生视频、续写、编辑、超分/导出 |
| `music` | `generate_music`、`edit_music`、`music_stems`、`music_clips` | 生歌、改歌、分轨、歌曲管理 |
| `character` | `character`（`list` / `voices` / `show` / `create`） | 角色与音色管理 |
| `media` | `media`（`download` / `trash` / `restore`） | 媒体补下载、回收站与恢复 |

- **积分花费与消费账本**：Flow 生成、超分、编辑等操作直接返回 `credits_spent` 与 `credits_remaining`，并按月追加写入 `NAGARE_HOME/logs/credits/YYYY-MM.jsonl`。查账可直接调用 `get_credits(history_only=true, since="YYYY-MM-DD", until="YYYY-MM-DD")`（不启动浏览器，含按天汇总 `by_day`），或读取 MCP 资源 `nagare://credits/history`。
- **默认项目复用**：未传 `project_id` / `project_name` 且未配置默认 `project` 时，自动复用 Flow 最近活动的项目，账号没有任何项目时才新建。
- **按组排除工具**：在 `config.json` 配置 `disabled_tool_groups`（或使用 `NAGARE_DISABLED_TOOL_GROUPS` / `--disable-tool-groups`）隐藏不需要的分组；可选 `image`、`video`、`music`、`character`、`media`。

## 配置（`config.json`）

默认使用**独立托管浏览器 + 系统 Chrome + 无头运行**（无须手开 Chrome 调试端口），配置文件固定位于数据目录（`NAGARE_HOME`）下的 `config.json`（参考模板 [`config.example.json`](config.example.json)）。

默认数据目录：
- Windows：`%LOCALAPPDATA%\nagare`
- macOS：`~/Library/Application Support/nagare`
- Linux：`~/.local/share/nagare`（优先读取 `$XDG_DATA_HOME`）

示例：

```json
{
  "default_profile": "default",
  "max_credits": 10,
  "disabled_tool_groups": [],
  "browser": {
    "cdp_url": null,
    "channel": "chrome",
    "visibility": "auto"
  },
  "profiles": {
    "default": {
      "project": "<your-flow-project-id>"
    }
  }
}
```

<details>
<summary>完整配置字段与环境变量</summary>

### 主要字段说明

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `default_profile` | `null` | 默认使用的账号 profile 名称（仅存在 1 个本地 profile 时可省略） |
| `output_dir` | `~/Downloads/nagare` | 图片、视频与音乐默认下载根目录 |
| `port` | `2050` | `nagare serve` 监听端口 |
| `max_credits` | `null` | 全局单次视频任务积分**硬上限**（调用参数只能收紧，不能放宽） |
| `disabled_tool_groups` | `[]` | 要隐藏的 MCP 工具分组（可选：`image`、`video`、`music`、`character`、`media`） |
| `history_prompts` | `"store"` | 消费账本记录 prompt 的方式：`"store"`（截断摘要）或 `"redacted"`（脱敏） |
| `concurrency` | `1` | 页面池并发数（1–16） |
| `browser.cdp_url` | `null` | 填写已开启 `--remote-debugging-port` 的 Chrome CDP 地址（如 `"http://127.0.0.1:9222"`）可接管该浏览器实例 |
| `browser.channel` | `"chrome"` | 浏览器通道（如 `"chrome"` / `"msedge"`）；设为 `null` 回退 Playwright 内置 Chromium |
| `browser.visibility` | `"auto"` | `auto`（无头优先，被拒自动切屏外有头重试）/ `headless` / `headed` |
| `browser.proxy` | `null` | 显式代理（`http://host:port`、`https://host:port` 或 `socks5://host:port`） |
| `browser.window_position` | `"-30000,-30000"` | 有头重试时的窗口坐标 |
| `browser.engine` | `"playwright"` | `playwright` 或 `patchright` |
| `profiles.<name>.project` | `null` | 该账号默认使用的 Flow 项目 UUID（留空则复用最近活动项目） |
| `profiles.<name>.max_credits` | `null` | 覆盖该账号的单次视频积分硬上限 |
| `profiles.<name>.proxy` | `null` | 覆盖该账号使用的浏览器代理 |

### 环境变量覆写

进程环境变量（`NAGARE_*`）优先级高于 `config.json`，适合临时覆盖或敏感配置：

- `NAGARE_HOME`：覆盖数据目录根路径
- `NAGARE_PROFILE` / `NAGARE_PROJECT` / `NAGARE_MAX_CREDITS` / `NAGARE_BROWSER_PROXY`：临时覆盖当前账号或项目配置
- `NAGARE_DISABLED_TOOL_GROUPS` / `NAGARE_NO_SPEND`：临时排除工具分组或启用只读无扣费模式
- `NAGARE_BROWSER_CDP_URL` / `NAGARE_BROWSER_CHANNEL` / `NAGARE_BROWSER_VISIBILITY`：临时覆盖浏览器连接与可见性（设为 `none` 可关闭）
- `NAGARE_DAEMON_TOKEN`：`nagare serve --host` 绑定非 `127.0.0.1` 时强制要求的服务端鉴权令牌

</details>

<details>
<summary>多账号（Profile）与浏览器通道说明</summary>

### 多账号与 Profile 对应关系

- `uv run nagare login --profile <name>` 会在数据目录下创建 `profile_<name>/`（省略 `--profile` 时默认为 `default`）。
- `config.json` 中的 `profiles.<name>` 按目录代号 `<name>` 匹配，与登录时使用的 Google 邮箱后缀无关。
- 本地仅有 1 个 `profile_*` 目录时可省略 `default_profile`；存在 2 个及以上时需在 `config.json` 指定 `default_profile`（或 `NAGARE_PROFILE`），或在每次工具调用时传入 `profile`。

### 浏览器通道选择

- 默认直接调用本机已安装的 Chrome（`browser.channel = "chrome"`），无需额外下载 Playwright 浏览器。
- 未安装 Chrome 时，可在 `config.json` 将 `browser.channel` 改为 `"msedge"` 使用 Microsoft Edge。
- 设为 `null` 可回退到 Playwright 内置 Chromium，但**不会自动下载**，需先手动执行 `uv run playwright install chromium`（内置 Chromium 在 Google 登录与风控上通常不如系统 Chrome/Edge 稳）。
- 切换 `channel` 后请勿复用旧浏览器创建的同一 profile 目录（不同浏览器的 Cookie 存储与加密可能不兼容），建议更换 `--profile` 名称或删掉旧 profile 后重新 `uv run nagare login`。

</details>

<details>
<summary>目录结构</summary>

- `core/`：配置、错误码、脱敏、路径与日志诊断
- `auth/`：Flow 与 Flow Music 登录、会话校验、浏览器与 Profile 锁管理
- `flow/`：Flow 协议层（`schemas/`、`protocol/`、`browser/`、`http/`、`client/`）
- `music/`：Flow Music（Lyria）纯异步 REST/SSE 协议与生成编排
- `services/`：业务编排、内存任务调度与参考图上传缓存
- `cli/`：登录、服务与 MCP 启动入口（`login` / `serve` / `mcp run`）
- `mcp_server/`：MCP 服务与 `tools/` 工具模块

</details>

## 致谢

基于上游开源项目 [ffroliva/gflow-cli](https://github.com/ffroliva/gflow-cli) 演进与精简；Flow Music 协议与会话实现参考 [JvanLeeuwen4/flowmusic-cli](https://github.com/JvanLeeuwen4/flowmusic-cli)。

## 许可证

本项目采用 [PolyForm Noncommercial License 1.0.0](LICENSE)（仅限非商业用途）。版权及上游 MIT 许可声明见 [NOTICE](NOTICE)。
