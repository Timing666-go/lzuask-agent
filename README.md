# 兰州大学科研能力匹配智能体

> 此仓库是兰州大学科研能力匹配智能体的代码展示版，基于团队项目提交 `34b324f`。
> 展示版包含前后端、配置模板和测试，未随附 `data/` 下的教师目录及档案。
> 实际检索需要自行配置服务并导入获授权的教师数据。


React 前端包括科研问答、教师目录、组团队和拓渠道。FastAPI 提供统一登录和业务接口。LangChain 与 LangGraph 在后端进程里运行，模型调用使用 DeepSeek。

后续开发以 `master` 为基线。部署步骤见 [发布手册](UPDATE-DEPLOY.md)。 [Gitee 主仓](https://gitee.com/timming666/lzuask-agent)

## 运行依赖

- PostgreSQL 保存账号、登录会话、问答历史、LangGraph Checkpoint 和教师资料父块。
- Milvus 保存教师档案、附件和项目指南的检索索引，使用向量与中文 BM25 混合检索。会话和历史推荐名单只保存在 PostgreSQL。
- Ollama 使用 `qwen3-embedding:0.6b` 生成索引和查询向量。切换模型或向量维度时需要重建相应集合。
- `data/faculty.sqlite3` 提供只读教师目录，`data/teacher_markdowns/` 提供教师档案。上传文件写入 `data/uploads/`。

## 自然语言请求如何处理

- 找教师时，路由模型区分新增推荐、比较已有候选和历史追问。推荐名单按实际展示的教师 ID 保存。仅有普通引用的旧回答不算推荐名单。
- “昨天推荐给我的老师”按北京时间从 PostgreSQL 查当前账号的有效记录，“上次”取最近一轮。按主题回忆时，路由模型从用户原话提取关键词，直接匹配历史问题和回答。仅使用同一账号允许回顾且未清空的有效轮次，没有匹配时请用户补充线索。教师现状仍查本轮资料。
- 组团队时，显式 `count` 指定每套新增人数，`plan_count` 指定方案套数。省略 `count` 时，岗位规划模型同时返回新增人数、依据原文和岗位。未指定人数默认 3 位，支持 1 至 6 位，超范围先追问。
- 接项目时，主动提交自然语言搜索会调用规划模型解析主题、年度、级别等条件。编号直查和翻页不调用规划模型。拓渠道时，模型判断企业隶属关系，服务端复核包含双方名称的原文。

## 包与代码命名

| 包 | 职责 |
| --- | --- |
| `backend/app/modules/ask` | 问答 HTTP 接口、会话恢复和 SSE 转发 |
| `backend/app/modules/ask/agent` | 问答图、意图路由、查证工具、作答和引用校验 |
| `backend/app/modules/team` | `router.py` 定义 HTTP 接口，`schemas.py` 定义契约，`service.py` 管理运行，`workflow.py` 编排组队，`tools.py` 查证 |
| `backend/app/modules/channel` | 在线搜索、公开成交公告取证、企业主体及核心风险核验 |
| `backend/app/modules/admin` | 管理员权限、账号管理、审计及附件任务管理 |
| `backend/app/modules/attachment/worker.py` | 领取附件任务、解析、索引、重试和过期清理 |
| `backend/app/modules/teacher` | 教师目录 HTTP 接口、学院与教师范围解析、共享教师档案读取 |
| `backend/app/rag` | 切块入库、Milvus 混合检索和 PostgreSQL 原文回查 |
| `backend/app/rag/runtime.py` | 统一初始化和关闭教师、附件、项目指南的检索资源 |
| `backend/app/infra` | 教师目录与数据库连接、Checkpoint、外部论文查询 |
| `frontend/src/views` | 登录后的功能页面，组队由 `TeamView.tsx` 和 `TeamProgressPanel.tsx` 组成 |
| `frontend/src/api` | TypeScript 接口类型、HTTP 客户端和流式事件解析 |

五个业务模块的目录和调用边界见 [项目交接](项目交接.md#五个业务模块的目录安排)。

管理台入口为 `/admin/`。已有数据库的首位管理员授权、运维指标和发布配置见 [管理台与运维](deploy/ADMIN.md)。

## API 契约

`/api/v1/ask` 与 `/api/v1/team/recommend` 都沿用登录 Cookie。普通 JSON 成功响应使用 `{ "request_id": ..., "data": ... }`。SSE 的 `done` 直接承载业务结果。流中的 `error` 返回 `code`、`message`、`status` 和 `request_id`。

### 科研问答

`POST /api/v1/ask` 返回 SSE。事件依次包含 `start`、可选 `progress` 和 `delta`，最后是 `done` 或 `error`。`progress.stage` 为 `retrieving` 或 `answering`。正文生成节点发送 `delta`，`done` 带最终的 `status`、`route`、`answer`、`teacher_ids` 和 `citations`。前端用最终答案替换流式正文。

有 `conversation_id` 的请求从 PostgreSQL 读取最近的已完成轮次，运行结束时将图状态写入 PostgreSQL 对应会话的 `ask:<conversation_id>` 线程。重试时只读取目标轮次之前的历史。同一会话每次只能执行一轮问答。无会话 ID 的请求使用内存中的图状态。

新问题由前端生成 `client_turn_id`。SSE 的 `start`、`done` 和历史详情返回服务端 `turn_id`，前端用它重试已入库的轮次。相同 `client_turn_id` 或 `turn_id` 对应的已完成结果可以直接回放。旧客户端仍可用 `turn_index` 重试。重启后端时自动补齐会话表字段和唯一索引。

查询教师公开论文时，问答工具在本轮学院和教师范围内核对目录身份，再以兰州大学机构、姓名和研究方向在 OpenAlex 匹配作者。候选同分时提示无法确认归属。可在 `backend/.env` 中设置 `OPENALEX_API_KEY`，后端通过请求头发送凭证。 [OpenAlex API 鉴权](https://help.openalex.org/api/authentication/)

### 组团队

`POST /api/v1/team/recommend` 默认返回 JSON。请求携带 `Accept: text/event-stream` 时返回 SSE。

| 请求字段 | 类型和范围 |
| --- | --- |
| `requirement` | 必填，1 至 1000 字符 |
| `college` | 可选，学院全名或唯一可识别的简称 |
| `count` | 可选，每套要新增的教师人数，1 至 6。省略时读取需求中的明确人数，默认 3 人 |
| `plan_count` | 可选，最多返回的方案数，1 至 5，默认 3 套 |
| `existing_teacher_ids` | 可选，最多 12 个已在团队中的教师 ID |
| `existing_capabilities` | 可选，已有成员覆盖的工作，最多 500 字符 |

结果包含 `status`、`state`、`roles` 和 `plans`。方案共用岗位与查证结果，每套包含 `members`、`gaps` 和 `note`。顶层的 `members`、`gaps` 和 `note` 对应第一套。程序在匹配岗位数最多的名单中择优，每个教师集合只保留一套。`status` 为 `ok`、`insufficient` 或 `clarify`。推荐教师通过 `role_id` 关联岗位，附 `evidence_quote`、`source_url` 和 `reason`。SSE 用 `progress.kind` 区分岗位规划、查证、补查、方案生成和校验。一次运行返回一个 `done` 或 `error`。

### 拓渠道

`POST /api/v1/channel/search` 使用登录 Cookie。输入 `requirement`（2 至 500 字符）即可查找与研究方向相关的国内企业。可选填 `purpose`（`joint_application`、`technology_transfer` 或 `pilot_validation`）和 `region`。新结果返回 `companies` 和 `warnings`。

- 工作流使用博查 Web Search API 查询公开企业业务和研发需求。按相关性展示企业名称、主要业务范围、公开研发需求和可用来源链接。同一家企业的多条来源合并展示。
- 搜索资料能指认相关企业即可列入候选。只有能对应公开资料原文的研发需求才填入，其余显示「暂无公开信息」。历史对话中保存的 `leads` 仍可打开。
- 在 `backend/.env` 配置 `BOCHA_API_KEY` 后重启后端。`QCC_API_KEY` 可选，单次查询最多通过企查查企业 MCP 补充一家企业的主营产品。企业列表以公开线索为基础，工商风险和招采公告正文无需查询。 [博查开放平台](https://open.bochaai.com/) · [企查查 API Key 指南](https://agent.qcc.com/guide)

### 失败后继续执行

有会话的请求可以按轮次恢复。找老师使用原来的 `turn_id` 或 `client_turn_id`，组队、拓渠道、生成方案使用相同会话和原来的 `client_turn_id`。在组队和渠道页面上，原样再次提交会沿用失败请求的 ID。更改条件或材料会发起新请求。已完成的请求直接回放，尚在执行的请求返回 409。服务意外退出后，需等上一轮执行租约过期再重试。

| 业务 | 已提交步骤 | 重试时的行为 |
|---|---|---|
| 找老师 | 学术路由、完整查证证据 | 重建本轮上下文并核对材料和权限。证据仍适用时重新作答并校验 |
| 组团队 | 岗位规划、每个成功岗位的候选 ID 与证据 | 核对当前教师目录和排除条件，补做未完成的检索，再执行选人和校验 |
| 拓渠道 | 检索计划、各查询的成功结果 | 复用已取得的来源，再整理企业信息 |
| 写方案 | 已确认大纲对应的取证、初稿和审核意见 | 先回放已完成章节，再继续审核或修订 |
| 接项目 | 无新增检查点 | 继续使用原检索流程 |

业务步骤单独写入 PostgreSQL 的 `conversation_turn_steps` 表，由后端启动时自动建表。它与 LangGraph 的会话线程分开，按轮次和步骤名索引。每次恢复重新核对输入签名，写入时核验当前 `attempt_id`。完成轮次与清理步骤在同一事务中提交。未完成的轮次会保留内部证据或草稿，删除会话时级联清理。

只有已提交的步骤可复用。执行到一半的工具调用、模型输出会重新执行。SSE 断线后需重新请求，客户端不会从断开的字符位置续播。组队首轮检索遇到暂时性故障且自动重试用尽时，有重试 ID 的请求会提示失败；正常未匹配和补查失败仍可返回缺岗方案。

### 后端执行规则

问答和组队先把学院别名解析成教师目录中的正式名称，再使用同一个值过滤 SQLite 和 Milvus。问答工具以用户指定的学院和教师 ID 为范围。Milvus 命中后通过 `parent_id` 批量回查 PostgreSQL 章节。检索失败按服务异常返回，部分成功时保留取得的证据并说明查证情况。

问答检索和作答分别执行，组队保留岗位规划、按岗位查证、补读档案和引文校验。API 保持心跳，客户端断开后取消正在执行的请求。输入预算按模型消息、工具参数和证据估算，输出设上限。配置见 `backend/.env.example`。

## 本地启动

先启动 PostgreSQL、Milvus Standalone 及其 etcd 和 MinIO，以及 Ollama。Ollama 需准备模型 `qwen3-embedding:0.6b`。按本机端口填写 `backend/.env`，其中 `DB_PASSWORD`、`DEEPSEEK_API_KEY` 和首次创建管理员用的 `ADMIN_PASSWORD` 由部署者提供。

后端 PowerShell 命令在仓库根目录运行。

```powershell
cd backend
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
uv sync --locked --python 3.14
uv run --locked python -m app.main
```

已有 `.env` 时直接使用现有配置。新建知识库时在 `backend` 运行 `uv run --locked python -m scripts.ingest_teachers`。这个脚本会重建配置指向的教师索引与父块，首次部署请使用为此环境准备的库和集合。

前端另开 PowerShell，在仓库根目录运行。

```powershell
cd frontend
if (-not (Test-Path .env.local)) { Copy-Item .env.example .env.local }
npm.cmd ci
npm.cmd run dev
```

打开 [本地应用](http://localhost:5173)，登录后从导航进入「组团队」或「拓渠道」。联调真实接口时，前端配置使用 `VITE_USE_MOCK_API=false`。生产前端用 `npm run build` 生成静态文件，代理 `/api` 到 FastAPI，并关闭 SSE 路径的代理缓冲。

## 接项目 · 增量导入指南

在仓库根目录运行下列命令。先启动 PostgreSQL、Milvus、Ollama。本机使用独立的 MinerU 4.4.5 工具环境、Ollama 上的 `lzu-guide-qwen:1.5b` 提取关键词，以及教师检索共用的 Embedding 模型。

```powershell
uv run --directory backend --locked python -m scripts.ingest_guides "D:\lzu_ask\合作指南"
```

新机器可用 `uv tool install --python 3.12 mineru==4.4.5` 安装解析器。使用其他本地 Ollama 模型时追加 `--model qwen2.5:1.5b` 等已安装的模型名。首次解析可能需要下载模型权重。

脚本读取目录中的 PDF 和 DOCX，用本地 MinerU 自动识别扫描件。按项目编号、指南建议和合作子方向拆分，遇到未知格式、重复编号或跳号时中止该文件。征求意见稿单独标识，只有征求意见通知的文件仅存档。没有确切截止日期的方向不进入可申报筛选。

按文件 SHA-256 跳过重复内容。同名修订以年度、版本类型和方向编号识别项目，请给不同指南使用不同文件名。追加 `--reindex` 可用已归档解析结果重建当前文件的向量。原件、Markdown 和解析缓存位于 Git 忽略的 `data/project_guides/`，项目条目和父块保存在 PostgreSQL，向量使用独立的 `lzu_projects` 集合。导入的整份指南可供本系统所有已登录用户查看。

## 项目测试

准备好 Python、uv、Node.js 和 Docker，首次在 `frontend` 目录执行 `npm ci`。启动 Docker 后，在仓库根目录运行下面的命令。

```powershell
python test_project.py
```

脚本启动临时 PostgreSQL 和本机 FastAPI，运行 pytest、Vitest 及前端生产构建。跨模块用例通过前端 API 客户端登录，依次查教师、收藏项目、组团队、选合作企业、确认大纲、生成并修改方案，检查重复提交、版本冲突和退出后的访问权限。教师目录使用项目自带的 SQLite 数据，模型、向量召回和企业搜索使用测试数据。

前后端覆盖率报告分别写入 `.scratch/coverage/frontend/index.html` 和 `.scratch/coverage/backend/index.html`。本机 Milvus 和 Ollama 就绪时，可运行 `python test_project.py --milvus` 加测附件入库、检索与清理。

用 TDD 开发时，先在对应模块写一条能复现需求的失败用例，完成最小实现后重跑该用例，重构后再用上述命令检查全项目。

## 旧临时 Checkpoint

在 `backend` 运行 `uv run --locked python -m scripts.prune_ephemeral_checkpoints` 可以查看超过 24 小时的旧临时线程数。确认连接到目标 PostgreSQL 且旧版问答已停止后，追加 `--apply` 执行清理。
