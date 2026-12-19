# bensz-search 1.1.0

## 本次更新

- 新增 Web Retrieval Gateway（`/bensz-search/v1/retrieval`）：安全 URL 获取、HTML/PDF 文本提取、`open/find/read/links/follow` 网页导航、证据片段标识及可选租户隔离检索上下文。
- 搜索结果附加稳定 `resource_id`/`evidence` 溯源链接；Python/TypeScript 客户端及可选 MCP `web_*` 工具支持资源复用。
- 默认执行 SSRF/DNS rebinding 防护与重定向、文件大小、超时限制；私有地址需显式开启。管理员可在后台查看检索能力与安全边界。
- 账户入口移至侧栏左下角，头像升级为分组菜单（账号、个人安全、本人密钥、接入与帮助；管理员另有系统、安全、用户、审计入口）。
- 管理员新增独立安全设置页，系统设置按站点、外观与服务组织；个人资料与密码/登录会话分为账号设置与个人安全页面。
- 官方镜像仅提供 Docker Hub linux/amd64 的 1.1.0 和 latest。

## 使用说明

所有外部内容均标记为不可信数据；PDF/OCR、浏览器渲染和图片/视频搜索属于可选或 provider-dependent 能力，不会伪造供应商字段。应用 key 通过 `protocol` scope 访问检索接口，不能访问后台管理。
升级前备份 SQLite、匹配加密密钥和公共资源 bundle；回退旧镜像需恢复升级前快照。仍保持单 worker，版本以运行实例为准。
