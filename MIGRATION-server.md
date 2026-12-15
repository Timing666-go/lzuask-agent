# 把服务器上的服务换成 lzu_ask_agent（保留账号与历史对话）

> 本文记录从 Go 版迁移的现场背景，路径、端口和容器版本以目标环境为准。此后的发布以 [发布手册](UPDATE-DEPLOY.md) 为准。

> 目标：`/opt/lzuask/repo`（Go + RAGFlow 6 容器）→ `/opt/lzuask/agent`（Python + Milvus + Ollama + PG）
> 硬要求：**老账号能原密码登录、老会话能原样打开**。
> 本文所有命令都在服务器上跑（除标注「本机」的），默认你已 `ssh` 上去、有 sudo。

---

## 0. 一页看懂：换的是什么、搬的是什么

| 数据 | 旧位置 | 新位置 | 怎么处理 |
| :--- | :--- | :--- | :--- |
| 账号（含密码哈希） | `repo/data/app.sqlite3` → `users` | PG `users` | **脚本搬**，bcrypt 哈希原样带过去 |
| 历史对话 | 同上 → `conversations` / `turns` | PG `conversations` / `conversation_turns` | **脚本搬**（一轮一行，含引用/图片/附件快照） |
| 附件元数据 + 原文件 | 同上 → `attachments` + `data/attachments/*.bin` | PG `attachments` + `data/uploads/attachments/` | 元数据搬、文件拷；**解析结果无法复用**（见 §10.3） |
| 图片 | 同上 → `images` + `data/images/img_*` | PG `uploaded_images` + `data/uploads/images/` | 搬（历史会话里的图还能显示） |
| 登录态 | Go 进程内存 | PG `user_sessions` | **不迁**：所有人重新登录一次（8 小时 TTL 的会话本来也会过期） |
| 教师库 | `repo/data/catalog/releases/*/faculty.sqlite3` | `data/faculty.sqlite3` | 拷入后重建（Milvus 向量必须重灌） |
| 教师 Markdown | 旧库没有 → 本项目的 `data/teacher_markdowns/`（1207 份） | 同左 | 随代码一起传 |
| RAGFlow 知识库 | docker volume（MySQL/Infinity/MinIO） | — | **不用搬**：新检索不再依赖它，旧数据留着做回滚 |

三句话总结：

1. **只有 SQLite→PostgreSQL 这一步是有损风险的**，其余都是"装新的、拷文件、重建索引"。
2. 迁移脚本只读旧库（`mode=ro`），**旧数据一个字节都不动**，回滚就是把 systemd 换回去。
3. 真正的停机窗口只有「停旧服务 → 跑迁移脚本 → 起新服务」这一段，2.4 MB 的库，**分钟左右**。

---

## 1. 现场事实（第一轮诊断已确认）

| 项 | 实测值 | 对方案的影响 |
| :--- | :--- | :--- |
| 运行用户 | `lzu_admin`（不是 `lzuask`） | 新服务**沿用同一个用户**，不新建账号；所有文件属主照旧 |
| 旧 unit | `User=lzu_admin`、`WorkingDirectory=/opt/lzuask/repo/backend`、`EnvironmentFile=/opt/lzuask/repo/.env` | 新 unit 同构，路径换到 `/opt/lzuask/agent/backend` |
| nginx | `listen 80` / `server_name _` / `root /opt/lzuask/repo/frontend/dist`；`/api/`→`127.0.0.1:8080`，`proxy_buffering off` 已有 | **只改 `root` 一行**，反代不动；顺带注意：当前是纯 HTTP，无 TLS |
| 账号 | 4 个：`admin`/`user1`/`user2`/`user3`，全部 `$2a$`（bcrypt），`must_change_password=0` | **§10.1 的 bcrypt 补丁是必需的**，不是可选优化 |
| 会话 | 137 个 | 迁移量很小 |
| 轮次 | 324（answered 302 / failed 18 / insufficient_evidence 4） | 18 条 failed 轮次也有正文，照搬 |
| 附件 | 29 个，共 70MB（ready 24 / failed 5） | 原文件要拷 70MB，PG 里只存元数据 |
| 图片 | 9 张，2.9MB | 历史会话里的图能恢复显示 |
| 端口 | 5432 被 RAGFlow 的 infinity 占用；19530 / 11434 空闲 | PG 用 **15432**；Milvus 19530、Ollama 11434 |
| 环境 | Python 3.12.3、node v22.20.0、uv 未装 | 见 §5.2 的装法 |
| 网络 | PyPI(tuna) 200；**GitHub 不通、Docker Hub 直连不通**（但 docker 已配 daocloud/1ms/dockerproxy 三个镜像源） | ① 不能走 `astral.sh` 装 uv，也不能让 uv 下载 CPython 3.14 → **走 §5.2 方案（降到 3.12）**；② 镜像只用镜像源能拿到的 |
| 镜像 | 已就位：`postgres:16`、`quay.io/coreos/etcd:v3.5.25`、`milvusdb/minio:RELEASE.2024-12-18T13-15-44Z`、`milvusdb/milvus:v3.0.7`、`ollama/ollama:latest` | **Milvus 是 3.0 不是 2.5**，与项目锁定的 pymilvus 3.0.3 正好对齐；compose 按实际 tag 写 |

### 1.1 还差这几项（第二轮，跑完就能开工）

```bash
# A. 用户与目录（确认 home 目录，systemd 的 PATH 要写它）
getent passwd lzu_admin
id lzu_admin
sudo ls -ld /opt/lzuask /opt/lzuask/repo/backend/bin

# B. 配置里我要用的非密钥项（不贴 key / 密码）
sudo grep -E '^(LZUASK_ADDR|LZUASK_AUTH_MODE|LZUASK_ALLOWED_ORIGINS|LZUASK_USER_DB|LZUASK_ATTACHMENT_DIR|LZUASK_TEACHER_DB|LZUASK_DEEPSEEK_BASE_URL|LZUASK_DEEPSEEK_MODEL|LZUASK_DEEPSEEK_PROXY|LZUASK_LLM_MODE|LZUASK_RAG_MODE)=' /opt/lzuask/repo/.env

# C. 旧附件/图片的真实文件名（确认迁移脚本的取名规则对得上）
sudo ls /opt/lzuask/repo/data/attachments | head -3
sudo ls /opt/lzuask/repo/data/images | head -3

# D. 新服务要访问的外部端点能不能通
for u in https://api.deepseek.com \
         'https://api.openalex.org/works?search=test' \
         https://registry.ollama.ai/v2/ \
         https://www.modelscope.cn ; do
  code=$(curl -s -o /dev/null -w '%{http_code}' -m 8 "$u"); echo "$code  $u"
done

# E. 镜像 —— 已完成：本机已有 postgres:16 / quay.io/coreos/etcd:v3.5.25 /
#    milvusdb/minio:RELEASE.2024-12-18T13-15-44Z / milvusdb/milvus:v3.0.7 / ollama/ollama:latest
#    （tag 与官方示例不同，compose 已按实际 tag 写好，见 §4）

# F. venv / pip 可用性（uv 要靠它装）
python3 -m venv --help >/dev/null 2>&1 && echo 'venv OK' || echo 'venv 缺失'
python3 -m pip --version 2>/dev/null || echo '无 pip'
```

**这六条里我最关心两件事**：`quay.io` 的 etcd 拉不拉得下来（拉不下就换 `bitnami/etcd`，compose 里已经预留了替换位），以及 `api.openalex.org` 通不通（新服务有个"查论文"工具依赖它，不通不影响主链路但那个功能会降级）。

### 1.2 第一轮命令（已执行，留档）

```bash
# 1) 旧的 systemd 单元（我要照它写新的）
sudo systemctl cat lzuask

# 2) nginx 在服务谁（root 指向哪、/api 反代到哪、有没有 TLS）
sudo nginx -T 2>/dev/null | grep -nE 'server_name|listen |root |proxy_pass|proxy_buffering|client_max_body_size|location '

# 3) 旧 .env 有哪些键（值打码，别贴密码）
sudo sed -E 's/=(.*)/=***/' /opt/lzuask/repo/.env 2>/dev/null || sudo sed -E 's/=(.*)/=***/' /opt/lzuask/.env

# 4) 数据目录长什么样（附件/图片在哪、多少个）
sudo ls -la /opt/lzuask/repo/data/
sudo du -sh /opt/lzuask/repo/data/attachments /opt/lzuask/repo/data/images 2>/dev/null
sudo ls /opt/lzuask/repo/data/catalog/releases/

# 5) 旧库的真实结构 + 行数 + 密码哈希前缀 + 状态分布
python3 - <<'PY'
import sqlite3
p = '/opt/lzuask/repo/data/app.sqlite3'
c = sqlite3.connect(f'file:{p}?mode=ro', uri=True)
print('== 表 / 行数 ==')
for (n,) in c.execute("select name from sqlite_master where type='table' order by name"):
    print(f'  {n:18s}', c.execute(f'select count(*) from "{n}"').fetchone()[0])
print('== users（哈希前缀应为 $2a$ / $2b$）==')
for r in c.execute('select username, substr(password_hash,1,4), must_change_password, created_at from users'):
    print(' ', r)
print('== turns.status 分布 ==')
for r in c.execute('select status, count(*) from turns group by status'):
    print(' ', r)
print('== attachments.status 分布 ==')
for r in c.execute('select status, count(*) from attachments group by status'):
    print(' ', r)
print('== 最新一轮时间 ==')
print(' ', c.execute('select max(created_at) from turns').fetchone())
PY

# 6) 网络可达性（决定走哪条装法）
curl -sS -o /dev/null -w 'pypi-tuna %{http_code}\n' https://pypi.tuna.tsinghua.edu.cn/simple/ --max-time 8
curl -sS -o /dev/null -w 'github %{http_code}\n' https://github.com --max-time 8
curl -sS -o /dev/null -w 'dockerhub %{http_code}\n' https://registry-1.docker.io/v2/ --max-time 8
docker info --format '{{json .RegistryConfig.Mirrors}}'

# 7) 端口占用（新栈要 15432 / 19530 / 11434）
sudo ss -tlnp | grep -E ':(5432|15432|19530|11434)\b' || echo '15432/19530/11434 都空着'

# 8) 服务器上的 Python / Node
python3 -V; node -v; command -v uv || echo 'uv 未安装'
```

第一轮想确认的四件事都已落实：旧库就 `users/conversations/turns/attachments/images` 五张表（和我本地源码里的建表语句完全一致，没有多余的表要额外处理）；密码哈希是 `$2a$`（bcrypt，所以必须带补丁）；nginx 的 `root` 已知；网络状况已知。

---

## 2. 阶段总览

| 阶段 | 干什么 | 停机？ | 完成标志 |
| :--- | :--- | :--- | :--- |
| P1 | 备份（含 `backup-p0` 拉回本地） | 否 | 本地有一份 archive |
| P2 | 起新基础设施：PG + Milvus + Ollama | 否 | 3 个容器 healthy、模型拉好 |
| P3 | 部署新代码到 `/opt/lzuask/agent` | 否 | `.venv` 装好、`.env` 就位 |
| P4 | 重建教师知识库（PG 父块 + Milvus 向量） | 否 | 1207 位教师入库完成 |
| P5 | **切换**：停旧 → 迁数据 → 起新 | **是，约 5~15 分钟** | `/readyz` 全绿 |
| P6 | 验收（老账号登录、老会话、提问、附件、图片） | 否 | 全部通过 |
| P7 | 收尾（可停 RAGFlow、配日志轮转、更新运维速查） | 否 | 观察 3~7 天 |

P1~P4 都在旧服务继续对外的情况下做，**不影响现在在用的页面**。

---

## 3. P1 备份（唯一一步不能省）

```bash
# 3.1 先在服务器上打一个完整冷备包（数据库 + 附件 + 图片 + 配置 + 旧二进制）
sudo mkdir -p /opt/lzuask/backups
TS=$(date +%Y%m%d-%H%M)
sudo tar -czf /opt/lzuask/backups/pre-migration-$TS.tar.gz \
  -C /opt/lzuask repo/data/app.sqlite3 \
  repo/data/attachments repo/data/images \
  repo/.env repo/backend/bin 2>/dev/null
sudo ls -lh /opt/lzuask/backups/pre-migration-$TS.tar.gz

# 3.2 把「旧服务还能跑」的证据也留一份
sudo systemctl cat lzuask        | sudo tee /opt/lzuask/backups/lzuask.service.orig
sudo nginx -T 2>/dev/null        | sudo tee /opt/lzuask/backups/nginx.conf.orig

# 3.3 关键：全部拉回本地（服务器重装/欠费，备份就陪葬）
```

本机（Windows PowerShell）：

```powershell
scp -r user@server:/opt/lzuask/backups ./lzuask-backups
scp -r user@server:/opt/lzuask/backup-p0 ./lzuask-backup-p0
```

> `backup-p0` 只留在服务器上这件事，是整套流程里最大的单点。先拉回来再继续。

---

## 4. P2 起新基础设施（PG / Milvus 3.0 / Ollama）

新旧栈**并存**，互不干扰。**注意 5432 已被 RAGFlow 的 infinity 占用**，所以 PostgreSQL 用 15432。

镜像全部用**服务器上已拉到的实际 tag**（compose 已按此写好，别改成官方示例的 tag）：

| 服务 | 实际镜像 | 和官方示例的差别 |
| :--- | :--- | :--- |
| PostgreSQL | `postgres:16` | 不是 `16-alpine`，功能一致 |
| etcd | `quay.io/coreos/etcd:v3.5.25` | 不是 `v3.5.18`，与 Milvus 3.0 官方 compose 一致 |
| MinIO | `milvusdb/minio:RELEASE.2024-12-18T13-15-44Z` | 在 `milvusdb/` 命名空间 |
| Milvus | `milvusdb/milvus:v3.0.7` | **不是 2.5**：项目锁的是 pymilvus 3.0.3 / langchain-milvus 0.4.0，大版本必须对齐 |
| Ollama | `ollama/ollama:latest` | 已含 CUDA，8.5GB |

两个 3.0 特有的点，已在 compose 里处理好：

1. **多了一个一次性容器 `milvus-volume-init`**：把数据卷属主 chown 给镜像内的 `milvus` 用户。
   Milvus 3.0 的 standalone 不以 root 运行，没有这一步会因写不了 `/var/lib/milvus` 起不来
   —— 这正是官方 v3.0.x compose 相比 2.5 多出来的东西。
2. **MinIO 凭据刻意保持 `minioadmin` 默认值**：3.0 从 compose 取凭据的键名与 2.5 不同，
   两边不一致就直接连不上；而 MinIO 不对宿主机开端口（没有 `ports:`），只在 docker 内网可达，
   为它改密码是拿"起不来"的风险换一个不可达端口的安全性。

```bash
# 4.1 传部署文件（本机执行，项目根目录下）
scp -r deploy/ user@server:/opt/lzuask/

# 4.2 服务器上
sudo mkdir -p /opt/lzuask/infra
sudo cp /opt/lzuask/deploy/docker-compose.infra.yml /opt/lzuask/infra/
sudo cp /opt/lzuask/deploy/infra.env.example /opt/lzuask/infra/.env
sudo nano /opt/lzuask/infra/.env          # 只改 PG_PASSWORD 一处
sudo chmod 600 /opt/lzuask/infra/.env

cd /opt/lzuask/infra
sudo docker compose up -d
sudo docker compose ps                    # 等 milvus 变 healthy（首次 1~2 分钟）
sudo docker compose logs --tail=40 milvus
```

校验：

```bash
# PG
sudo docker exec lzuask-postgres pg_isready -U lzuask -d lzu_ask
# Milvus 的 19530 是否在听（宿主机上只有 127.0.0.1）
sudo ss -tlnp | grep 19530
# Milvus 自己的健康端点（在容器内）
sudo docker exec lzuask-milvus curl -sf http://localhost:9091/healthz; echo
# Ollama
curl -s http://127.0.0.1:11434/api/tags | head -c 200; echo
```

`docker compose ps` 应该看到 5 个服务：`lzuask-postgres`(healthy)、`lzuask-etcd`(healthy)、
`lzuask-minio`(healthy)、`lzuask-milvus`(healthy)、`lzuask-milvus-init`(exited 0)、`lzuask-ollama`(running)。
`milvus-init` 显示 `Exited (0)` 是**正常**的，它就是一次性任务。

拉 embedding 模型（新检索用 `qwen3-embedding:0.6b`，1024 维）：

```bash
sudo docker exec lzuask-ollama ollama pull qwen3-embedding:0.6b
curl -s http://127.0.0.1:11434/api/tags | python3 -m json.tool | grep -A2 qwen3
```

> **ollama 模型拉不动时**（这台机器 GitHub/Docker Hub 直连都不通，ollama 的 registry 大概率也不通）：
> 别耗，直接把本机已有的模型目录整体拷过去 —— blob 布局跨平台通用：
>
> ```powershell
> # 本机：先确认已经有这个模型
> ollama list
> scp -r "$env:USERPROFILE\.ollama\models" user@server:/tmp/ollama-models
> ```
> ```bash
> # 服务器：塞进 compose 的 ollama 数据卷（卷名 = 项目名_ollama）
> sudo docker stop lzuask-ollama
> sudo cp -a /tmp/ollama-models/. /var/lib/docker/volumes/lzuask-infra_ollama/_data/models/
> sudo docker start lzuask-ollama
> sudo docker exec lzuask-ollama ollama list     # 应能看到 qwen3-embedding:0.6b
> ```

---

## 5. P3 部署新代码

### 5.1 拉代码（走 Gitee）

代码从 [Gitee 主仓](https://gitee.com/timming666/lzuask-agent) 拉取。日常更新时同步对应提交的依赖并构建前端。

`data/faculty.sqlite3` 和 1207 份 `data/teacher_markdowns/` 都在仓库里，
**clone 下来教师数据就齐了**，不需要再单独 scp 数据。

部署账号需要主仓读取权限。配置部署公钥或 HTTPS 凭证后执行以下命令。

```bash
sudo mkdir -p /opt/lzuask/agent
sudo chown lzu_admin:lzu_admin /opt/lzuask/agent
sudo -u lzu_admin -H git clone --branch master \
  https://gitee.com/timming666/lzuask-agent.git /opt/lzuask/agent
```

```bash
# 确认拉下来的是完整代码，不是半个仓库
ls /opt/lzuask/agent/backend/app/main.py
ls /opt/lzuask/agent/data/teacher_markdowns | wc -l      # 应为 1207
ls /opt/lzuask/agent/deploy/                             # compose + systemd + env 模板
cd /opt/lzuask/agent && git log --oneline -1

# 运行时目录（不入库）
sudo mkdir -p /opt/lzuask/agent/data/uploads/{attachments,images}
sudo chown -R lzu_admin:lzu_admin /opt/lzuask/agent
```

> 教师数据用的是仓库里这份（`faculty.sqlite3` + 1207 份 markdown，自洽）。
> 若日后爬虫更新了教师库，就覆盖 `data/faculty.sqlite3` 并重跑 `ingest_teachers`，
> 缺 markdown 的教师会自动回落到字段拼装。

<details>
<summary>备用：服务器连不上 Gitee 时，用 tar 传</summary>

```powershell
cd C:\Users\QIN\Desktop
tar -czf agent.tar.gz `
  --exclude=lzu_ask_agent/.git --exclude=lzu_ask_agent/backend/.venv `
  --exclude=lzu_ask_agent/backend/app/__pycache__ --exclude=lzu_ask_agent/backend/scripts/__pycache__ `
  --exclude=lzu_ask_agent/frontend/node_modules --exclude=lzu_ask_agent/frontend/dist `
  lzu_ask_agent/backend lzu_ask_agent/frontend lzu_ask_agent/data/faculty.sqlite3 `
  lzu_ask_agent/data/teacher_markdowns lzu_ask_agent/README.md `
  lzu_ask_agent/MIGRATION-server.md lzu_ask_agent/deploy
scp agent.tar.gz user@server:/tmp/
```
```bash
sudo tar -xzf /tmp/agent.tar.gz -C /tmp/ && sudo cp -a /tmp/lzu_ask_agent/. /opt/lzuask/agent/
```

</details>

### 5.2 装 Python 与依赖

这台机器 **GitHub 不通**，所以两条常规路都断了：`astral.sh` 的安装脚本装不上 uv，
uv 也就无法下载 CPython 3.14。**只能走 3.12**：

```bash
# 5.2.1 装 uv（从 PyPI 装，tuna 源可用；不用 astral.sh，不碰 github）
sudo python3 -m venv /opt/uv || sudo apt-get install -y python3-venv
sudo /opt/uv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple uv
sudo ln -sf /opt/uv/bin/uv /usr/local/bin/uv
uv --version
```

```bash
# 5.2.2 使用项目要求的 Python 3.14 和锁文件
sudo -u lzu_admin -H bash -lc '
  cd /opt/lzuask/agent/backend
  uv sync --locked --python 3.14
'
```

> 5.2.1 里 `python3 -m venv` 若报 `ensurepip is not available`，先 `sudo apt-get install -y python3-venv`
> （Ubuntu 24.04 上 3.12 的 venv 是单独包）。部署机无法下载解释器时，先准备可用的 Python 3.14 解释器。

> 依赖里已包含 `pwdlib[argon2,bcrypt]`（本次改动加的）。**bcrypt 必须装上**：
> 老账号的密码哈希是 bcrypt，缺了它服务会直接启动失败并明确报错 —— 这是故意的，
> 宁可起不来，也不要让所有老用户"密码错误"却查不出原因。

### 5.3 配置 `.env`

```bash
sudo cp /opt/lzuask/deploy/env.production.example /opt/lzuask/agent/backend/.env
sudo nano /opt/lzuask/agent/backend/.env
```

必改四项：

| 键 | 值 |
| :--- | :--- |
| `DB_PASSWORD` | 与 `/opt/lzuask/infra/.env` 的 `PG_PASSWORD` 一致 |
| `DEEPSEEK_API_KEY` | 沿用旧 `.env` 里 `LZUASK_DEEPSEEK_API_KEY` 那个（或刚换的新 key） |
| `DEEPSEEK_API_BASE` | 🔴 旧 `.env` 的 `LZUASK_DEEPSEEK_BASE_URL`。**旧服务走中转就必须填**，留空会去打官方域名，模型名对不上直接 401/404 |
| `CHAT_MODEL` | 沿用旧 `.env` 里 `LZUASK_DEEPSEEK_MODEL` 的值（这台机器是 `deepseek-flash`） |
| `ALLOWED_ORIGINS` | `http://<服务器 IP 或域名>`（nginx 是 listen 80 纯 HTTP，别写 https） |
| `ADMIN_PASSWORD` | 随便一个强密码，只在"新库为空"时才会被用到 |

> `DEEPSEEK_DISABLE_THINKING` 默认 `true`（关推理，快 6 倍）。中转站若不认 `thinking` 参数
> 而回 400，就把它改成 `false` —— 这是我为"非官方端点"留的开关。

```bash
sudo chmod 600 /opt/lzuask/agent/backend/.env
sudo chown -R lzu_admin:lzu_admin /opt/lzuask/agent
```

### 5.4 前端

新旧前端是同一套 React（源码只差 `styles.css` 和 `AskView.tsx` 两个文件），接口 100% 兼容。
两种做法：

```bash
# 做法一：服务器上直接构建（node v22 已就位）
sudo -u lzu_admin -H bash -lc '
  cd /opt/lzuask/agent/frontend
  npm config set registry https://registry.npmmirror.com    # 国内装包快很多
  npm ci && npm run build
'
```

```powershell
# 做法二：本机构建好传 dist（更快，不用在服务器装 node_modules）
cd lzu_ask_agent\frontend; npm run build
scp -r dist user@server:/opt/lzuask/agent/frontend/
```

然后让 nginx 指向新 dist。站点是 `listen 80; server_name _;` 那个文件，先定位它：

```bash
sudo grep -rl "repo/frontend/dist" /etc/nginx/sites-enabled/ /etc/nginx/conf.d/
# 把那个文件里的 root 改成新路径（只改这一行，其它区块别动）
sudo nano /etc/nginx/sites-enabled/<上面找到的文件>
#   root  /opt/lzuask/repo/frontend/dist;   ->   root  /opt/lzuask/agent/frontend/dist;
sudo nginx -t && sudo systemctl reload nginx
```

> nginx 的 `/api/`、`/healthz`、`/readyz` 反代**一行都不用改** —— 新后端还是 127.0.0.1:8080
> 同一套路径。旧后端监听 `0.0.0.0:8080`，新后端只监听 `127.0.0.1:8080`，反代照样通，
> 而且顺手把 8080 从公网收回去了。
> `proxy_buffering off` 必须留着，否则流式输出会变成"转半天、一次性蹦全文"。

---

## 6. P4 重建教师知识库

新检索不再用 RAGFlow，教师档案必须灌进 PG（父块）+ Milvus（子块向量）。
**必须先把 Ollama 模型拉好**（`uv sync` 之后有 `.venv/bin/python`）：

```bash
sudo -u lzu_admin -H bash -lc '
  cd /opt/lzuask/agent/backend
  .venv/bin/python -m scripts.init_db            # 建表（空库时顺带建默认管理员）
  .venv/bin/python -m scripts.ingest_teachers    # 1207 位，边灌边打进度
'
```

预期：日志每 40 位教师打一行进度，最后一行类似
`全部教师档案入库完成✅️ 共 1207 位教师，XXXX 个父块，XXXXX 个子向量块！`
CPU 上灌 1207 位大约 **10~40 分钟**（取决于核数与 Ollama 批处理），可以放着跑。

校验：

```bash
sudo docker exec lzuask-postgres psql -U lzuask -d lzu_ask -c \
  "select count(distinct teacher_id) teachers, count(*) parent_chunks from teacher_parent_chunks;"

sudo -u lzu_admin -H bash -lc '
  cd /opt/lzuask/agent/backend
  .venv/bin/python - <<PY
import asyncio
from app.core.config import settings
from app.rag.runtime import open_vector_store

async def verify_collection():
    async with open_vector_store(settings.rag.teacher_collection) as store:
        print("milvus 子块数:", store.client.get_collection_stats(settings.rag.teacher_collection))

asyncio.run(verify_collection())
PY'
```

> 只要 `teachers` 是 1207、Milvus 有统计数，这一步就算过。
> 这一步**不影响旧服务**，可以尽情重跑（`reset_collection=True` 会先清空再灌）。

---

## 7. P5 切换（唯一的停机窗口）

按顺序执行，中间不要跳步。

```bash
# 7.1 停旧后端（页面立刻 502 —— 停机窗口开始）
sudo systemctl stop lzuask
sudo systemctl status lzuask --no-pager | head -3

# 7.2 停完再冷备一次（这次是权威快照，含 WAL）
TS=$(date +%Y%m%d-%H%M)
sudo mkdir -p /opt/lzuask/backups/cutover-$TS
sudo cp -a /opt/lzuask/repo/data/app.sqlite3* /opt/lzuask/backups/cutover-$TS/
sudo ls -l /opt/lzuask/backups/cutover-$TS/

# 7.3 先空跑一遍，看映射出来的行数对不对
sudo -u lzu_admin -H bash -lc '
  cd /opt/lzuask/agent/backend
  .venv/bin/python -m scripts.migrate_from_sqlite --src-dir /opt/lzuask/repo/data --dry-run
'
# 预期：users / conversations / turns 的"源"行数与 §1 第 5 条一致

# 7.4 正式迁移（幂等，可重跑）
sudo -u lzu_admin -H bash -lc '
  cd /opt/lzuask/agent/backend
  .venv/bin/python -m scripts.migrate_from_sqlite --src-dir /opt/lzuask/repo/data
'
# 预期输出末尾：每个表的"目标库实际行数"，与源行数一致

# 7.5 抽查：账号搬到了没有、哈希是不是还是 bcrypt
sudo docker exec lzuask-postgres psql -U lzuask -d lzu_ask -c \
  "select username, left(password_hash,7) hash_prefix, must_change_password from users order by created_at limit 20;"

# 7.5b 可选：核对账号清单
#      P4 跑 init_db 时如果库是空的，会按 .env 建一个引导 admin。
#      旧库有同名账号时迁移脚本已经把它覆盖掉了；没有同名账号时它会多出来一条。
#      眼熟一下用户名列表，确认哪条是多余的，再按需删（只删你确认多余的那条）：
sudo docker exec lzuask-postgres psql -U lzuask -d lzu_ask -c \
  "select user_id, username, display_name, created_at from users order by created_at;"
#  sudo docker exec lzuask-postgres psql -U lzuask -d lzu_ask -c \
#    "delete from users where username = '多余的那个';"
```

```bash
# 7.6 换 systemd 单元（旧的已备份在 /opt/lzuask/backups/lzuask.service.orig）
sudo cp /opt/lzuask/deploy/lzuask-agent.service /etc/systemd/system/lzuask.service
sudo systemctl daemon-reload
sudo systemctl start lzuask

# 7.7 看日志，盯三件事：PG 连上 / Checkpointer 建好 / Milvus 客户端成功
sudo journalctl -u lzuask -n 80 --no-pager
```

```bash
# 7.8 体检
curl -s http://127.0.0.1:8080/healthz; echo
curl -s http://127.0.0.1:8080/readyz | python3 -m json.tool
# 要求 status=ready，且 checks 里 postgres/milvus/ollama 全部 ok
```

> ⚠️ `/readyz` 的**返回体变了**：旧版是 `{"data":{"status":"ready"}}`，新版是
> `{"status":"ready","checks":{...}}`。`LZU_ASK-运维速查.md` 里那条验收命令要跟着改。

---

## 8. P6 验收（这几条过了才算换成功）

| # | 操作 | 通过标准 | 为什么这条重要 |
| :--- | :--- | :--- | :--- |
| 1 | 用**一个老账号**（不是 admin）登录 | 原密码能进 | 证明 bcrypt 兼容生效 |
| 2 | 登录后再查一次库：`select username, left(password_hash,7) from users` | 该账号变成 `$argon2` | 证明"登录即升级"生效 |
| 3 | 打开历史对话列表 | 条数与迁移前一致（§1 第 5 条的 conversations 数） | 证明会话迁移 |
| 4 | 打开一个**带引用/带图片/带附件**的老会话 | 正文、来源卡片、图片缩略图都在 | 证明 turns JSONB + 图片文件映射 |
| 5 | 问一个新问题（会花钱） | 逐字流式输出、引用卡片有真实教师名 | 证明 Milvus 检索 + DeepSeek 链路 |
| 6 | 上传一个 PDF/Word → 提问 | 解析 ready → 能基于附件回答 | 证明 MinerU/解析 + 附件集合 |
| 7 | 贴一张图提问 | 图片能显示、能描述 | 证明图片链路 |
| 8 | 手机 4G 直连 `http://<公网IP>:15432`、`:19530` | **必须连不上** | 证明新库没裸奔到公网 |
| 9 | `sudo journalctl -u lzuask -f` 观察 10 分钟 | 没有反复重启、没有 500 刷屏 | 稳定性 |

第 1 条挂了的排查顺序：`.env` 的 `DB_*` → 日志里有没有 `bcrypt` 报错 → 库里 `users` 是否真的搬进去。

---

## 9. P7 收尾

```bash
# 9.1 观察 3~7 天没问题后，停掉旧 RAGFlow（省 ~5GB 内存 + 收回一堆端口）
cd /opt/lzuask/repo/docker
sudo docker compose stop          # 千万别加 -v：会连 mysql/infinity/minio 数据卷一起删

# 9.2 容器日志轮转（防止跑几个月把盘写满）
sudo nano /etc/docker/daemon.json   # 见旧 DEPLOY.md §11.2 的 json
sudo systemctl restart docker       # 会重启所有容器，挑闲时

# 9.3 更新运维速查：/readyz 的返回体、日志命令、备份路径都变了
```

### 回滚（3 条命令，随时可执行）

```bash
sudo systemctl stop lzuask
sudo cp /opt/lzuask/backups/lzuask.service.orig /etc/systemd/system/lzuask.service
sudo systemctl daemon-reload && sudo systemctl start lzuask
# 旧 SQLite 一直没被写过，旧服务起来的瞬间就回到切换前
```

> 回滚后，切换期间在新服务里产生的新会话不会回到旧库（迁移是单向的）。
> 所以**验收没做完之前不要让用户开新会话** —— 两个窗口之间只留 P5 那十几分钟最稳。

---

## 10. 已知差异与坑（换之前先接受这些）

### 10.1 密码哈希：bcrypt → Argon2（已在代码里解决）

旧后端用 Go `bcrypt`，新后端默认只认 Argon2。bcrypt 是单向的、无法离线转换，
所以本次已改两处代码：

- `backend/app/core/security.py`：哈希器改成 `(Argon2Hasher(), BcryptHasher())`，
  新密码仍写 Argon2，旧 bcrypt 哈希也能校验，并暴露 `verify_and_update_password`；
- `backend/app/modules/auth/service.py`：登录成功时若返回了升级哈希，顺手写回库。

效果：**老账号原密码直接能登，登完那次自动变成 Argon2**（可在库里的 `$argon2` 前缀看到）。
配套改动：`pyproject.toml` 依赖改成 `pwdlib[argon2,bcrypt]`，部署时必须 `uv sync`。

### 10.2 登录态不迁移

旧会话只存在 Go 进程内存里（8 小时 TTL）。切换后**所有人需要重新登录一次**，
这是预期行为，不是故障。

### 10.3 历史附件只能"存档"，不能再检索

旧附件的解析结果在 RAGFlow 里（`chunks_json` / `dataset_id` / `document_id`），
新检索是自研 Milvus 管线，没法复用。迁移脚本的处理是：

- 元数据搬过去、原文件拷到 `data/uploads/attachments/`（29 个文件不会丢）；
- 状态标成 `failed` + 提示语「该附件来自旧版服务…请重新上传」，且 `is_active=false`；
- 历史会话里的**文件名快照照常显示**（那是 turn 里的 JSON，不依赖附件表）。

**为什么不标成 `ready`**：标 ready 却不带向量，用户选中附件提问会静默检索不到任何东西 ——
比明确提示"请重新上传"更糟。

### 10.4 两处数据模型的小变化（不影响功能）

- **会话标题截断长度**：旧 16 字 → 新 40 字。老标题原样保留，只是新会话的标题更长。
- **`users.role`（admin/member）不再存**：新后端是"登录即可用"的单角色模型，
  前端两版都只用到 `display_name` / `must_change_password`（我核对过两边的
  `App.tsx`、`AskView.tsx`、`types.ts`，没有任何地方读 `role`）。老库这一列丢失不产生行为差异。
- **旧 `turns.images` 存的是 image_id**，新库存的是可直接放进 `<img src>` 的地址
  （`/api/v1/images/<id>`）。迁移脚本负责这层转换，所以老会话里的图还能正常显示。

### 10.5 MinerU 要单独装（否则 docx/pptx 附件必然失败）

新后端的文档解析优先调 `mineru-kit`，没有就回退 `pypdf`（只对文本型 PDF 有效）。
纯文本 `.txt/.md/.csv/.json` 不需要它。

```bash
sudo -u lzu_admin -H bash -lc '
  export PATH=$HOME/.local/bin:$PATH
  uv tool install "mineru>=4.0,<5"        # 与开发机同版本：mineru 4.2.3 / CLI 名 mineru-kit
  mineru-models-download                  # 模型约 1~2GB，走 modelscope
  mineru-kit --version
'
```

> systemd 单元里的 `Environment=PATH=.../home/lzu_admin/.local/bin...` 就是为它准备的，
> 少了这一行，`shutil.which("mineru-kit")` 找不到，附件解析全挂。

### 10.6 顺带修掉的老问题

| 老问题 | 新情况 |
| :--- | :--- |
| 重启即掉登录、掉附件 | 都进 PG 了，重启不掉 |
| 单实例限制（内存 map） | 仍是单实例（限流器在内存），但会话/附件已持久化 |
| `0.0.0.0:8080` 对公网暴露 | 新后端只听 `127.0.0.1:8080` |

---

## 11. 本次已经验证过的部分（以及没验证的）

已用真实的库/真实数据跑过：

| 验证项 | 方法 | 结果 |
| :--- | :--- | :--- |
| bcrypt 老哈希能校验、并升级成 Argon2 | 用 bcrypt 5.0.0 现造 `$2a$`/`$2b$` 哈希，跑 `security.py` 同一套 hasher 配置 | ✅ 正确密码通过并升级为 `$argon2id`；错误密码被拒；Argon2 账号不重复升级；非法哈希不抛异常 |
| 迁移脚本写的列名与 ORM 模型一致 | 解析脚本里的 INSERT 语句，与 `Base.metadata` 逐表比对 | ✅ 5 张表全部匹配 |
| 迁移 SQL 是合法 PostgreSQL | 把 5 条 INSERT 交给 sqlglot 的 postgres 方言解析；模型 DDL 用 SQLAlchemy 的 postgres 方言编译 | ✅ 0 条解析失败、7 张表 DDL 正常 |
| 时间戳解析 | 喂 RFC3339Nano（9 位小数）、`+08:00`、空值 | ✅ 纳秒截到微秒、时区正确、空值回落 |
| 代码能跑 Python 3.12 | 58 个 `.py` 用 3.12 语法规则解析 | ✅ 全部通过（所以 §5.2 方案 B 可用） |

**没验证的**：迁移脚本连真 PostgreSQL 跑一遍完整数据（本地 Docker 没起、嵌入式 PG 在沙箱里起不动）。
所以 §7.3 的 `--dry-run` 和 §7.5 的抽查 SQL 请**一定**执行，别跳。

---

## 12. 需要你拍板的 4 件事

| # | 问题 | 我的建议 |
| :--- | :--- | :--- |
| 1 | 停机窗口定在什么时候？ | 夜里/周末，预留 30 分钟（实际约 5~15 分钟） |
| 2 | 域名与 HTTPS 沿用旧的？ | 沿用；nginx 只改 `root`，证书不动 |
| 3 | 教师库用本地这份还是服务器的？ | 以 §1 第 5 条数据为准，谁新用谁 |
| 4 | 本轮就装 MinerU 吗？ | 装。不装的话 docx/pptx/扫描件附件等于不能用 |

---

## 附：本次新增/改动的文件清单

| 文件 | 作用 |
| :--- | :--- |
| `backend/scripts/migrate_from_sqlite.py` | **新增**：SQLite→PG 迁移（users/conversations/turns/attachments/images + 文件搬运），幂等、支持 `--dry-run` |
| `backend/app/core/security.py` | 改：Argon2 + bcrypt 双哈希器 |
| `backend/app/modules/auth/service.py` | 改：登录成功自动升级哈希 + 用户名大小写不敏感（与旧后端一致） |
| `backend/pyproject.toml` | 改：`pwdlib[argon2,bcrypt]` |
| `deploy/docker-compose.infra.yml` | 新增：PG(15432) + Milvus(19530) + Ollama(11434) + etcd/minio |
| `deploy/infra.env.example` | 新增：基础设施密码模板 |
| `deploy/env.production.example` | 新增：后端 `.env` 模板 |
| `deploy/lzuask-agent.service` | 新增：新的 systemd 单元（含 MinerU 的 PATH） |
