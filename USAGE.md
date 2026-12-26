# Nagare 使用说明

返回 [`README.md`](README.md) · 更新记录见 [`CHANGELOG.md`](CHANGELOG.md)。

## 启动与连通验证

- **常用启动参数**（`serve` 与 `mcp run` 均支持）：
  - `--profile <name>`：指定默认账号 profile
  - `--disable-tool-groups <groups>`：按组隐藏工具（逗号分隔，如 `music,character`）
  - `--no-spend`：只读模式，不注册扣费生成工具
  - `--host` / `--port`（仅 `serve`）：绑定非 `127.0.0.1` 时必须配置 `NAGARE_DAEMON_TOKEN`，请求携带 `Authorization: Bearer <token>`
- **验证连通**：接入后先调用 `auth_status` 确认登录态，再调用 `list_models` 查看当前账号可用的模型与额度规则。

## 工具概览

| 分组 | 工具 | 用途 |
| --- | --- | --- |
| `system`（常驻） | `auth_status`、`get_credits`、`list_models`、`project` | 登录态、积分与账本、模型目录、项目管理 |
| `image` | `generate_image`、`upscale_image`、`image_svg`、`image_layers` | 生图、超分、分层 SVG、图像拆层 |
| `video` | `generate_video`、`extend_video`、`edit_video`、`upscale_video` | 生视频、续写、编辑、超分与导出 |
| `music` | `generate_music`、`edit_music`、`music_stems`、`music_clips`、`music_ingredients`、`music_video` | 生歌、改歌/裁剪、分轨、歌曲管理、素材库、短视频 |
| `character` | `character` | 角色与音色管理 |
| `media` | `media` | 媒体补下载、回收站与恢复 |

- **积分与账本**：扣费操作会自动记录到本地消费账本，Flow 与 Flow Music 两个积分池分开统计；通过 `get_credits` 可查余额与历史消费。
- **项目复用**：Flow 工具通过 `project` 指定项目名或 ID；留空时自动复用默认项目或最近使用的项目。
- **工具详细用法**：各工具的参数、约束与返回格式均内置在 MCP 工具定义与说明中，客户端接入后可直接读取。

## 配置（`config.json`）

默认使用本机 Chrome 无头托管运行，无需手动开调试端口。配置文件固定位于数据目录（`NAGARE_HOME`）下的 `config.json`，完整示例见 [`config.example.json`](config.example.json)。

- **默认数据目录**：Windows `%LOCALAPPDATA%\nagare` · macOS `~/Library/Application Support/nagare` · Linux `~/.local/share/nagare`（优先 `$XDG_DATA_HOME`）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `default_profile` | `null` | 默认账号 profile（本地仅 1 个账号时可省略） |
| `output_dir` | `~/Downloads/nagare` | 图片、视频与音乐默认下载目录 |
| `port` | `2050` | `nagare serve` 监听端口 |
| `max_credits` | `null` | 单次视频任务积分硬上限（调用参数只能收紧，不能放宽） |
| `disabled_tool_groups` | `[]` | 要隐藏的分组（可选 `image`、`video`、`music`、`character`、`media`） |
| `history_prompts` | `"store"` | 账本保存 prompt 方式：`"store"`（摘要）或 `"redacted"`（脱敏） |
| `concurrency` | `1` | 页面池并发数（1–16） |
| `browser.cdp_url` | `null` | 接管已开启远程调试端口的本机 Chrome（如 `"http://127.0.0.1:9222"`） |
| `browser.channel` | `"chrome"` | 浏览器通道（`"chrome"` / `"msedge"`，设为 `null` 回退内置 Chromium） |
| `browser.visibility` | `"auto"` | `auto`（无头优先，受限时自动有头重试）/ `headless` / `headed` |
| `browser.proxy` | `null` | 代理地址（`http://`、`https://` 或 `socks5://`） |
| `browser.window_position` | `"-30000,-30000"` | 有头重试时的窗口坐标 |
| `browser.engine` | `"playwright"` | 浏览器驱动（`playwright` 或 `patchright`） |
| `profiles.<name>.*` | `null` | 按账号覆盖 `project`（仅填项目 UUID）、`max_credits`、`proxy` |

### 环境变量覆写

环境变量（`NAGARE_*`）优先级高于 `config.json`，适合临时覆盖或存放令牌：

- `NAGARE_HOME`：覆盖数据目录路径
- `NAGARE_PROFILE` / `NAGARE_PROJECT` / `NAGARE_MAX_CREDITS` / `NAGARE_BROWSER_PROXY`：覆盖账号、默认项目（仅填项目 UUID）、上限或代理
- `NAGARE_DISABLED_TOOL_GROUPS` / `NAGARE_NO_SPEND`：按组隐藏工具或开启只读模式
- `NAGARE_BROWSER_CDP_URL` / `NAGARE_BROWSER_CHANNEL` / `NAGARE_BROWSER_VISIBILITY`：覆盖浏览器连接与运行方式（`none` 可关闭）
- `NAGARE_DAEMON_TOKEN`：`serve --host` 非本机监听时必填的鉴权令牌

## 多账号与浏览器切换

- **多账号（Profile）**：`uv run nagare login --profile <name>` 会在数据目录下创建 `profile_<name>/`（默认 `default`）；`config.json` 中 `profiles.<name>` 按此代号匹配，与 Google 邮箱无关。存在 2 个及以上账号时，需设置 `default_profile`（或 `NAGARE_PROFILE`），或在调用工具时传入 `profile`。
- **浏览器通道**：默认使用本机 Chrome；未安装时可将 `browser.channel` 改为 `"msedge"`。设为 `null` 可改用 Playwright 内置 Chromium，但需先手动执行 `uv run playwright install chromium`（风控稳定性通常不如系统 Chrome / Edge）。
- **切换注意事项**：更换 `browser.channel` 后不要复用旧浏览器生成的 profile 目录（Cookie 存储可能不兼容），请换一个新的 `--profile` 名称或删除旧目录后重新登录。
