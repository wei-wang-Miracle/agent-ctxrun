# Web 与 Gateway 实施计划

目标为落实 [Web 与 Gateway 规格](../specs/2026-12-08-web-gateway-design.md)，在 A 阶段验收后交付可运行的会话工作台、独立网关及跨服务契约。

采用 Python 3.12、FastAPI、SQLAlchemy、httpx、React 19、TypeScript、Vite 和 Tailwind CSS。Gateway 经 HTTP 调用 Worker，独立数据库保存用户会话及执行投影。Web 只请求 `/api/*`。本次直接在当前分支推进，自动执行实现与验证。

## 实施与验收顺序

- [x] 完成 Worker A 阶段验收，冻结实际 HTTP 文件上传、执行、核验证据与下载契约。
- [x] 编写 `contracts/api/` 双向契约及执行响应 JSON Schema。核对 A1 缺省字段、202/409/404/422/501/502 与文件权限语义。
- [x] 建立 `apps/gateway` 独立配置、签名 Cookie 认证、SQLite WAL／PostgreSQL 会话仓储。通过用户隔离、并发幂等与助手消息唯一性测试。
- [x] 实现真实 HTTP Worker 适配器与内存 Mock。验证 A1 请求字段、能力探测、不可达错误、CSV 真实解析、假核验与歧义拦截、产物流式代理。
- [x] 通过 Gateway HTTP 入口覆盖会话创建、上传、执行轮询、幂等重放和下载。
- [x] 建立 `apps/web` 的暖调三栏界面，包含用户切换、会话列表、消息流、附件、调试参数、执行条与深色检查台。补充请求标识、轮询收敛和用户切换状态测试。
- [ ] 运行 Gateway pytest、Web vitest、TypeScript 检查和生产构建。浏览器实测 Mock 文件交付与真实 DeepSeek + PostgreSQL 三方链路，检查控制台、网络请求与窄屏布局。
- [x] 按实测记录验收结果、启动命令及未验证项，检查最终差异。

## 关键实现约束

- 同一用户的 `request_id` 与请求内容、会话绑定。重放复用执行记录及消息，不跨会话迁移执行。
- 签名 Cookie 是 Gateway 用户身份来源。浏览器提交的 `X-User-ID` 不参与身份判定。
- 执行终态和核验证据从 Worker 同步，Gateway 使用条件更新及稳定消息标识实现助手结果去重。
- Mock 返回真实生成的 CSV 字节与摘要，界面明确显示 Mock 模式。
- 输入上传上限沿用 Worker 的 256 KiB／文件与每任务最多 8 个文件。文件任务目标需明确按顺序追加并保留重复记录。
- 所有服务使用独立配置与依赖环境。凭据通过环境变量引用，运行日志只保留安全诊断。

## 验收记录

- Worker 启用真实 PostgreSQL、Docker 和 MinIO 后，pytest 52 项通过。真实 DeepSeek 文件链路用 3/8 步交付 5 条记录。
- Gateway `uv run --locked pytest -q` 在独立 PostgreSQL 测试库启用时 11 项通过，覆盖 SQLite WAL、并发去重、跨用户隔离、A1 兼容与流式代理。
- Web `npm run build` 通过 TypeScript 检查及生产构建，`npm test` 3 项通过。
- 应用内浏览器真实链路显示 DeepSeek 答复 `42` 与 `ended / complete`，重放徽标正确，同号异内容显示冲突，切换到 bob 后会话列表为空。真实链路未单独捕获页面的短暂运行态。
- 应用内浏览器 Mock 链路观察到 `RUNNING` 到 `COMPLETE`、三项 `PASS` 和 CSV 下载。下载内容与预期 5 条记录一致，包含重复行。下载场景的浏览器控制台无错误。Chrome DevTools 网络面板和窄屏布局未单独检查。
