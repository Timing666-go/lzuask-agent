# 管理台与运维

管理台入口为同站点的 `/admin/`。问答、教师目录和组团队继续从主站进入。管理员可管理账号、查审计、查看附件任务时间线并重试失败任务。普通用户访问管理 API 会收到 `403 ADMIN_REQUIRED`。

## 本地启动

1. 使用现有 PostgreSQL、Milvus 和 Ollama，按 [README](../README.md#本地启动) 同步后端依赖。应用启动会补齐账号和附件字段，并创建审计与附件事件表。也可先执行 `uv run --locked python -m scripts.init_db`。
2. 空库可用配置中显式提供的 `ADMIN_PASSWORD` 建立首个管理员，密码至少 12 位。已有库中普通角色由迁移保留为 `user`。在没有启用管理员时，从 `backend` 运行 `uv run --locked python -m scripts.bootstrap_admin <user_id>`，为明确选定的已有账号设置新密码并提升角色。命令会交互读取密码、撤销旧会话并写审计。
3. 前端使用真实 API。开发服务默认访问 `http://127.0.0.1:5173/admin/`，Vite 将 `/api` 转发给后端。后端端口变动时同步调整 [Vite 代理](../frontend/vite.config.ts)。管理写请求携带 `X-Admin-Action: 1`。如出现 `ADMIN_ORIGIN_REQUIRED`，将实际浏览器 origin 写入 `ADMIN_UI_ORIGIN`，包括协议和端口，同时确保跨域直连使用的 origin 在 `ALLOWED_ORIGINS` 中。

## 发布与观测

- 使用前端生产构建的完整 `dist`。Nginx 将 `/admin/` 的页面请求回落到 `index.html`，将 `/healthz` 转发给 FastAPI。生产用 HTTPS，设置 `SESSION_COOKIE_SECURE=true`。管理台经鉴权调用 `/api/v1/admin/readiness`，原 `/readyz` 可继续供现有运维探针使用。 [Nginx 示例](admin.nginx.conf.example)
- 附件任务由后端进程领取。到期附件会由 worker 清理本地原件和索引，保留会话中的文件名快照。升级前核对部署机器的上传目录和旧附件保留要求。永久删除账号须先软删除，再通过管理台确认完整用户名。所有实库操作由部署者执行。
- `/metrics` 供回环 Prometheus 抓取。HTTP 指标按路由模板聚合，问答首段耗时从 SSE 生成器启动算起。另记录问答结束状态、数据库连接等待、模型与检索调用，以及附件阶段耗时。
- [运维 Compose](docker-compose.ops.yml) 是 Linux systemd 部署模板。复制 [运维环境模板](ops.env.example) 并补齐服务地址及 Grafana 密码，核对 Prometheus 抓取端口、Alloy 的 systemd 单元和 Nginx 的 `/ops/` 代理。Grafana 独立登录。后端通过 `GRAFANA_URL` 提供日志和性能面板链接。
