# Web Retrieval Gateway 架构审计

## 依据

本次审计依据仓库当前源码（upstream LiteLLM `1.103.2` 集成）及既有 v1 协议：

- `src/bensz_search/protocol.py`：能力快照、计划校验、并发/预算/熔断和统一执行。
- `src/bensz_search/executor.py`：有界异步 provider 调用、fallback、取消和失败分类。
- `src/bensz_search/protocol_http.py`、`mcp_transport.py`：HTTP/MCP 共享鉴权与服务逻辑。
- `src/bensz_search/fusion.py`、`protocol_results.py`：weighted RRF、source family 和保守去重。
- `server.py`、`admin_store.py`：LiteLLM 生命周期、后台治理及持久化。

原架构已经是一个可靠的搜索控制平面，但 URL 获取、网页级导航和证据片段尚未独立建模；将网页正文塞进搜索摘要会混淆摘要、生成内容和原始页面，也无法让 Agent 复用已访问资源。

## 增量架构

`/bensz-search/v1/retrieval` 是 v1 下的 retrieval gateway：

```text
Agent -> HTTP/MCP -> auth/team scope -> retrieval service
                              |-> SSRF policy + bounded fetch
                              |-> HTML/PDF extraction
                              |-> resource/evidence IDs
                              |-> optional tenant context (TTL)
```

`RetrievalService` 不依赖 LLM 或搜索供应商。搜索仍由 v1 provider registry 调度；搜索结果附加稳定 `resource_id`/`evidence` 链接，Agent 可主动调用 v1 检索接口获取原始页面。`retrieval_context.py` 是进程内有界实现，可在不改变协议的情况下替换为持久化存储。

管理员可通过受保护的 `GET /admin/api/retrieval` 查看模块验证状态、抓取边界和私网策略；该接口不返回任何 provider 凭据。应用 key 通过 `protocol` scope 访问该 v1 检索接口，不会获得后台管理权限。

## 安全边界

- 仅允许 `http`/`https`，拒绝 URL 凭据；每次重定向重新解析 DNS。
- 默认拒绝非 global 地址（环回、RFC1918、link-local、metadata 等）；私有访问必须显式配置。
- 限制最大响应字节、重定向次数、连接/总超时和输出字符数；超限不会写入上下文。
- 网页、PDF、摘要均标记为不可信数据；检测到常见 prompt injection 时只增加 warning，不执行其中指令。
- 上下文按 `user_id`/key 隔离，TTL、容量和主动删除均受限；不保存聊天历史或凭据。

## 能力状态

| 模块 | 状态 | 限制 |
|---|---|---|
| `fetch.html` | 已实现，离线契约验证 | 标准库 HTML 提取；复杂 JS 可选 worker 未启用 |
| `navigate.web` | 已实现，离线契约验证 | `open/find/read/links/follow`；截图需浏览器 worker |
| `parse.pdf` | 已实现，fallback + 可选 PyMuPDF/pypdf | fallback 不保证版式、公式、OCR |
| `media.image/video` | provider-dependent | 不合成或虚构供应商字段 |
| `rerank` | optional | weighted RRF 仍为确定性基线 |

## 未宣称的能力

尚未配置真实图片/视频 provider、浏览器渲染 worker、OCR、跨进程上下文后端或真实模型闭环凭据。能力发现会分别标注 `implemented`、`optional`、`provider_dependent` 和验证范围，避免把理论支持宣传为生产验收。

