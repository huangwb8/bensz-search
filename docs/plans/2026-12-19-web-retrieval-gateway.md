# Web Retrieval Gateway 增量实施

## 已交付

- 新增 v1 检索所需的 Pydantic 资源、证据、上下文和结构化错误模型。
- 新增安全 URL fetch：SSRF/DNS rebinding 防护、重定向/大小/超时边界、HTML 元数据/正文/链接/图片提取。
- 新增 PDF 文本提取（可选 pypdf，最小镜像使用明确标注局限的 fallback）。
- 新增 `open/find/read/links/follow/screenshot` 导航语义；截图在浏览器 worker 缺失时返回可诊断的 501。
- 新增租户隔离 TTL 上下文和主动释放接口。
- 新增 `/bensz-search/v1/retrieval` HTTP API、Python 客户端方法和可选 MCP 细粒度工具。
- v1 搜索结果增加稳定资源/证据链接，同时保持现有 v1 字段和 HTTP/MCP 结果一致性。

## 验证

- `tests/test_retrieval.py`：HTML 提取、证据/导航、租户隔离、私网阻断。
- 既有协议、HTTP/MCP 回归测试保持通过；真实供应商、浏览器、OCR 和多媒体 provider 未在无凭据环境中伪造验收。

## 后续

配置真实图片/视频及学术 provider 后补充类型化 media adapter；按部署需求增加隔离 browser/OCR worker 和跨进程 context backend，并执行真实 Agentic Retrieval Benchmark。

