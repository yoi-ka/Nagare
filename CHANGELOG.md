# 更新日志

## 2026-12-25

> **升级提示**：所有 Flow 工具的项目参数已由 `project_id` / `project_name` 统一为 `project`。更新后请重启常驻服务，并重连 MCP 或新开会话以刷新工具参数定义。

- **统一项目参数与内存缓存**：`project` 同时支持项目名与 UUID，新增按 profile 隔离的 5 分钟内存项目列表缓存；未命中或重名时会先强制刷新实时列表，仍重名则报错并列出候选 UUID；生成类工具遇不存在的项目名自动新建，其余工具要求已存在
- **自动复用反馈与默认命名**：未传项目且自动复用最近项目时，返回新增 `project_name` 与 `project_auto_reused: true`；空账号自动新建项目统一为 `nagare %b %d, %I:%M %p`
- **修复 `auth_status` 误报 `no_session`**：短期轮转 Cookie 过期导致 `myaccount` 重定向时，改在同一个已打开的无头会话内探测 Flow 工作区并完成轮转落盘；非 CDP 路径补齐 `profile_lock`
- **集中管理 MCP 静态文案**：收口至 `mcp_server/_texts.py`，精简重复参数描述与 `nagare://docs/mcp-guide`，单工具规则归位到对应工具描述
- **文档拆分**：拆分为 `README.md`、`USAGE.md`、`CHANGELOG.md`，补充更新、重启与重连说明

## 2026-12-24

> **升级提示**：工具由 23 个合并为 18 个，更新前已打开的 MCP 会话需重连或新开会话才会刷新为新工具名。

- 图像与视频模型目录统一为可读显示名称
- 新增 MCP Server Instructions、本地按月消费账本（`logs/credits/YYYY-MM.jsonl`）与时间范围/按天查询、`max_credits` 硬上限、未指定项目时自动复用最近活动项目
- 合并角色与媒体工具为 `character` / `media`，支持 `disabled_tool_groups` 按组隐藏工具

## 2026-12-23

- 精简 `README.md`，补充 stdio 单会话（`--no-sync` + `python -m cli`）与 Streamable HTTP 多会话接入说明

## 2026-12-22

- 完善导航、reCAPTCHA 与 Playwright 超时错误分类
- 修复图片尺寸解析、路径展开与 MCP 参数校验

## 2026-12-21（`1.618.0339`）

- 集成 Google Flow Music（Lyria 4）生歌、改歌、分轨与歌曲管理，登录后纯 HTTP 直连
- 规范化 Flow 图片链接为原图尺寸（`=s0`）

## 2026-12-20

- 新增分文件轮转日志，默认级别调整为 `INFO`
- `i2v` 模式提前拒绝 `@Name` 提及

## 2026-12-18

- 首个发布版本
