# LZU_ASK 发布手册

日常发布使用 [Gitee 主仓](https://gitee.com/timming666/lzuask-agent) 的 `master`。本文以部署目录 `/opt/lzuask/agent` 和 systemd 单元 `lzuask.service` 为例。首次从 Go 版迁移的历史记录见 [服务器迁移](MIGRATION-server.md)。

## 本地准备

从主仓同步，检查改动范围和目标提交。发布提交包含源码、锁文件、教师资料和部署模板。生产静态页面由对应提交构建。

```powershell
git status --short
git log -3 --oneline
git diff --cached --stat
```

开发环境的启动见 [README](README.md#本地启动)。

## 服务器更新

1. 记录当前部署提交并备份正在使用的 `frontend/dist`。旧版曾跟踪构建产物，切到新主仓的首次更新应先保存静态目录。
2. 将部署仓库指向新主仓，拉取对应版本。若当前服务器用于运行某个分支上的自定义改动，先核对现有差异。
3. 在 `backend` 同步 Python 依赖，在 `frontend` 用锁文件安装并构建。服务器缺少前端构建环境时，可在另一台机器上对同一提交执行构建并传输 `dist`。

```bash
cd /opt/lzuask/agent
git status --short
git rev-parse HEAD
git remote -v
git pull --ff-only origin master

cd /opt/lzuask/agent/backend
uv sync --locked --python 3.14

cd /opt/lzuask/agent/frontend
npm ci
npm run build
```

部署机器首次切换到新仓库时，将 `origin` 指向 `https://gitee.com/timming666/lzuask-agent.git`，并使用部署环境自身的凭证。

## 配置和启动

- 参考 [生产配置模板](deploy/env.production.example) 补齐 `backend/.env`。管理台写操作需要将 `ADMIN_UI_ORIGIN` 配成浏览器实际访问的 origin。可选的 `OPENALEX_API_KEY` 用于公开论文查询。
- 首次准备基础设施可使用 [Docker Compose 模板](deploy/docker-compose.infra.yml) 和 [配套变量](deploy/infra.env.example)。已有教师索引时沿用实际集合和模型配置。
- 教师历史回顾直接查询 PostgreSQL。升级时会从旧表 `user_memory_episodes` 迁移有效轮次标记，建议停掉旧进程后启动新版本。配置项 `MEMORY_COLLECTION_NAME` 已停用。升级不会自动删除旧表或 Milvus 集合。确认历史回顾正常、旧进程已全部退出且不再需要回滚后，可单独清理旧表和原记忆集合（默认 `lzu_memory_episodes`）。清理前按原部署配置核对集合归属，保留教师、附件和项目指南集合。
- systemd 参考 [服务模板](deploy/lzuask-agent.service)。重启会追加会话和管理所需的数据库字段与索引。
- Nginx 提供 SPA 回落，`/api` 代理后端并关闭 SSE 缓冲。管理台与指标部署见 [管理台说明](deploy/ADMIN.md)。

```bash
sudo systemctl restart lzuask.service
sudo journalctl -u lzuask.service -n 30 --no-pager
curl -fsS http://127.0.0.1:8080/readyz
```

已有数据库首次启用管理台时，用部署用户在 `backend` 运行 `uv run --locked python -m scripts.bootstrap_admin <user_id>`。脚本要求库中当前没有启用的管理员，会撤销被提升账号的旧登录会话。

## 发布验收和回滚

按学院查询一位教师，重试一条历史失败轮，并验证组队页面与 `/admin/`。管理台写操作收到 `ADMIN_ORIGIN_REQUIRED` 时核对允许的 origin。外部入口可继续限制 `/readyz`，管理台使用经过鉴权的探针接口。

回滚时使用发布前记录的提交和对应的前端备份，还原该版本的锁定依赖后启动服务。升级新增的表和字段可以保留。
