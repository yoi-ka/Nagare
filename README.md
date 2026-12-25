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
3. 登录后即可按下文接入 MCP 客户端。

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

## 更新与重启

1. **拉取更新与同步依赖**：`git pull` 后若依赖有变动，先停止所有运行中的 Nagare 服务或 MCP 会话再执行 `uv sync`。在 Windows 上，如果仍有其他会话占着 `.venv\Scripts\nagare.exe`，直接 `uv run` 触发自动同步会因文件占用失败（`os error 32`）；stdio 配置建议保留 `--no-sync` 与 `python -m cli`。
2. **重启与重连**：Streamable HTTP 常驻服务更新代码后需重启 `nagare serve` 才会生效。若本次更新涉及工具合并、增删或参数变更，更新前已打开的 MCP 会话仍会缓存旧工具定义，需要重连 MCP 或新开会话才会刷新。

## 详细文档

- [`USAGE.md`](USAGE.md)：启动参数、MCP 工具与资源、`config.json` 配置字段、环境变量覆写、多账号 Profile 与浏览器通道说明
- [`CHANGELOG.md`](CHANGELOG.md)：版本更新日志与升级提示

## 目录结构

- `core/`：配置、错误码、脱敏、路径与日志诊断
- `auth/`：Flow 与 Flow Music 登录、会话校验、浏览器与 Profile 锁管理
- `flow/`：Flow 协议层（`schemas/`、`protocol/`、`browser/`、`http/`、`client/`）
- `music/`：Flow Music（Lyria）纯异步 REST/SSE 协议与生成编排
- `services/`：业务编排、内存任务调度、项目缓存与参考图上传缓存
- `cli/`：登录、服务与 MCP 启动入口（`login` / `serve` / `mcp run`）
- `mcp_server/`：MCP 服务、`tools/` 工具模块与集中静态文案（`_texts.py`）

## 致谢

基于上游开源项目 [ffroliva/gflow-cli](https://github.com/ffroliva/gflow-cli) 演进与精简；Flow Music 协议与会话实现参考 [JvanLeeuwen4/flowmusic-cli](https://github.com/JvanLeeuwen4/flowmusic-cli)。

## 许可证

本项目采用 [PolyForm Noncommercial License 1.0.0](LICENSE)（仅限非商业用途）。版权及上游 MIT 许可声明见 [NOTICE](NOTICE)。
