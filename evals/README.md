# LZU_ASK 评测 v2

在 Python 主仓根目录执行。复用 `backend/.venv` 和已有 dev 依赖，使用 Python 3.14。没有引入外部评测平台。未准备环境时先在 backend 目录运行 `uv sync --locked`。

## 快速运行

```powershell
$python = ".\backend\.venv\Scripts\python.exe"
& $python -X utf8 -m pytest evals -q
& $python -X utf8 -m evals.context_bench
& $python -X utf8 -m evals.run
& $python -X utf8 -m evals.run --module team channel --repeat 3
& $python -X utf8 -m evals.run --ids MEMORY-03 MEMORY-08 --strict
```

默认 offline，不调用模型或外部搜索。找教师需要仓库内的 SQLite 教师目录与 Markdown 档案。记忆、接项目、拟方案使用 Docker，复用 `test_project.isolated_database()` 启动独立的 PostgreSQL 17，临时随机端口仅绑定到本机，每轮用不同测试账号，结束后停止并移除临时容器。若当前机器没有 postgres:17 镜像，Docker 会先拉取它。只跑教师、组队或渠道无需 Docker。

默认结果写到 `.scratch/evals/<时间>/`。可用 `--out` 指定新目录，已有目录拒绝覆盖。异常退出码 2，普通检查失败保留报告，使用 `--strict` 时失败或未评分退出码 1。离线全量有 3 道无法衡量回答质量的负例，适合按模块选定严格回归集。每题默认超时 120 秒，`--timeout` 分别限制每题业务执行、每次评审，不包含初始化时间。评审异常保留流程结果，整次运行返回 2。仅在本机排错时用 `--debug`，原始异常可能包含上游请求信息。

## 场景和边界

| 模块 | 数量 | 实际运行内容 | 模拟或限制 |
|---|---:|---|---|
| ask | 30 | 读真实教师档案，在内存 SQLite FTS5 上按中文双字、英文词做 BM25，按请求限定学院和教师，返回候选并选取证据窗口 | 离线不生成回答，追问拼接历史问题。3 道负例不判分 |
| memory | 30 | 过滤、合并、PostgreSQL 持久化、按目标板块选字段及预算，覆盖异步乱序、更新、删除、隔离 | 离线直接提供抽取候选。未执行消息队列。历史教师回顾由后端 PostgreSQL 集成测试覆盖。找教师读取时给定路由字段 |
| team | 20 | LangGraph、并发工具、候选分配、证据检查、修复、缺岗重规划与失败恢复 | 复用 backend/tests 的模型、教师目录和检索桩，只检查受控流程 |
| channel | 10 | 检索规划、双路查询、主体去重、需求原文、重试和补查 | 复用 backend/tests 的模型和外部服务桩，不访问真实工商或搜索服务 |
| project | 5 | 在临时库执行正式 SQL 检索，验证类型筛选、备选幂等、其他账号隔离和补查 | 离线提供检索计划，目录来自业务 seed |
| proposal | 5 | 回查项目、准备大纲、模拟人工确认、生成、审查、修订、流式增量拼接、版本持久化及重复请求 | 离线回放模型流，测试真实业务服务，不测试浏览器和 Word 导出 |

本版通过服务或图直接执行，不走登录和页面。两项工作流复用测试桩时应保持单进程串行。每项计划有独立输入和判据。适配器只接收 input，教师问题与 gold 物理分文件，Judge 在业务执行完成后才接触参考要点。

## 真实调用

以下命令会使用项目配置的模型，产生 API 费用，评审另计。只运行选择的合成样本及公开资料。结果可能包含模型回答和工具参数，保留在本机，勿直接提交报告或密钥。

```powershell
& $python -X utf8 -m evals.run --mode live --ids MEMORY-03 --repeat 3
& $python -X utf8 -m evals.run --mode live --module memory project
& $python -X utf8 -m evals.run --mode live --judge --ids RAG-03 RAG-19 RAG-24 RAG-25 RAG-28 RAG-29 RAG-30 MEMORY-01 MEMORY-03 PROJECT-02 PROPOSAL-01 TEAM-L01 TEAM-L02 CHANNEL-L01 CHANNEL-L02 RAG-01 PROPOSAL-02
```

- live 的 ask 使用无会话的正式 Agent 图，读取已配置的 Milvus 教师集合、Ollama 和原有 PostgreSQL 教师父块。需要这些服务已就绪。对话历史由样本提供，不加载个人账号画像。只对实际调用混合检索的题目按首次请求排名计算指标，后续检索保留逐次轨迹，目录直读不计入检索收益。
- live 的 memory 调用真实抽取和审核，再通过同样的持久化和读取路径验证。project 调用真实自然语言规划。proposal 支持 PROPOSAL-01、02、04，分别模拟确认、修改和过期令牌。真实流程允许一次格式重试、一次按需修订，仍须审查。未显式传入题号时会跳过两道仅适用于 offline 的拟方案故障注入题。
- live 的 team 使用生产图、真实教师检索和原文，包含两人分工、模糊需求追问，以及省略 count 时识别新增人数的 TEAM-L03、TEAM-L04，检查结果数量、身份去重及证据原文。未人工评定每位老师的匹配质量。channel 使用真实规划与抽取模型，搜索和工商均使用固定样本，不产生外部搜索与工商请求。两者各有独立的 live.jsonl。
- `--judge` 对有回答的找教师或方案调用现有模型独立评审，核对问题、参考要点、禁止推断和所提供的证据。找教师从写作调用的实际输入取证，不使用截短的前端卡片。事实支持率按有依据的声明数除以全部事实声明数计算，无事实时缺省。相同模型可能有偏差，评审得分单列，不替代人工核对或确定性判据。
- 真实调用可传 `--price 输入单价 输出单价`，单位为人民币每百万 Token。仅按提供的单价估算，无缓存折扣、阶梯计费或外部工具费用。未提供单价或上游未返回用量时不估算。

## 判分口径

- 教师题来自既有 teacher_rag_v1，原版 1207 档案，21 题主检索、4 题知识问答、2 题多轮、3 题负例。当前基线按实际库重建，旧版 gold 中的执行说明只作历史记录。未穷尽的正确名单只作锚点。无范围限定时复用组队的姓名和有效邮箱身份规则，保留原始 ID 供审计。
- 对每题按前 K 个不同候选计算已知正例覆盖率、是否命中至少一名已知正例、首个命中的倒数排名，再跨题平均。未命中不代表其他教师必然错误。只有补齐候选池标注后，才使用 `ranking(..., complete=True)` 计算 Precision、Recall、MRR 和 nDCG，Precision 的分母固定为 K。quote_coverage 统计原文去空白后逐字命中比例，无法衡量转述。三道负例在线检查无关引用、拒答或有证据的纠正，语义需另行评审。
- 记忆的 steps 顺序代表执行顺序，at 代表消息原始时间。accepted 是交给合并层的操作，按原始时间、操作、字段和值判断。局部 update 展开为等价的删除与新增。profile 和 injected 分别核对最终存储与实际注入。forbidden 独立标注不能继续使用的过时方向。各集合分别计算宏平均 Precision、Recall 和 F1，分母为零的题不纳入对应均值，空集仍参与逐题检查。
- live 教师问答中，首次检索命中只作诊断。单独统计最终答案锚点、初次漏召回后的找回率、多分支覆盖率。比较指定对象必须覆盖每个目标，同名场景的澄清交给内容评审。用户限定教师档案时额外检查外部工具是否越界。
- process_status 表示确定性流程结果，quality_status 表示内容评审。live 教师回答和已生成的方案需要两项均通过才是 pass，语义评审未启用、故障或缺少必要声明时列 review。Judge 无权将流程失败改成通过。其他任务按各自确定性规则判分。完整率、延迟和费用分开看。预期降级、拒绝保存、合理缺岗也可以通过。重复运行按同一题全部轮次通过计算稳定性，异常计入失败，未判分单列。离线回放耗时不能代表线上延迟。
- 新增教师题同时在 questions.jsonl 与 gold.jsonl 添加同一 ID。其他模块的 cases.jsonl 每行包含 id、track、input、gold，gold 的普通键按输出字段逐个比较。扩充数据后同步更新 test_contract 的数量检查。

## 对照与报告

```powershell
& $python -X utf8 -m evals.run --module ask --lexical profile --out .scratch/evals/profile-a
& $python -X utf8 -m evals.run --module ask --lexical full --out .scratch/evals/full-b
& $python -X utf8 -m evals.compare .scratch/evals/profile-a .scratch/evals/full-b --gate
```

可选的 `--gate` 按场景和重复轮次匹配，只要任意原先通过的流程、质量评审或综合状态退化，或候选出现运行异常，就返回 1。多个场景的平均涨幅不会抵消该失败。

这个实验只替换词法建索引的文本，profile 为姓名、学院与研究方向，full 为完整教师档案，两组在排名后都回查完整原文。比较器要求模式、样本哈希、语料标识、评审开关和重复次数一致。live 教师集合标识为集合名称，实验者还需保证期间不重建索引。样本分母不同的指标不计算差值。

- config.json 记录 Git 版本、代码与样本哈希、模式及配置。
- results.jsonl 逐题写入检查、指标、错误类型、模型和工具轨迹，先写完一题再执行下一题。
- summary.json 保存分组均值、各指标有效样本数、P50 和 P95。首正文从执行业务到收到第一个正文增量计时。
- report.md 汇总分组结果和问题编号。comparison.md 输出到第二个实验目录。



## 上下文、工具和终止原因

运行 `python -m evals.context_bench` 可比较旧的 2200 字工具回执截断、按整条装入、文档前缀截取，与当前正式装配函数。4k、8k、16k 为可分配给测试片段的模拟额度，不更改服务设置。每档测试三种长度，分别统计 54 个工具结果目标文本、18 个文档条件及 9 组并行调用的保留数。测试文本包含明确词面重合，只衡量文本是否送达，不估算真实命中率、语义正确性或线上成本。

- 默认单次输入预算来自 `AGENT_INPUT_TOKEN_BUDGET`，包含系统提示、结构化输出或工具定义、正文与图片的估算开销。必需输入过长会报错。查证循环额外共享两倍单次额度，面向找教师的工具决策和组队的补查决策，按请求分别累计。最终回答、起草和审核各自重新装配，不扣查证额度。
- 运行时保留找教师 3 次查证模型、7 次工具和组队 6 次补查模型、16 次工具的硬上限。组队连续两轮没有新证据，或两轮补查后每岗均有足量候选，转入分配。候选数只影响继续补查的决策，缺岗审查仍执行。
- 报告中 `peak_estimated_input` 是单步预估峰值，`research_input` 是可选查证循环的累计预估，`peak_input` 和 `input_tokens` 是提供方回传的单次峰值与整轮总输入。Judge 单列。Token 估算受语言、图片和工具协议影响，不能直接用于计费。
- 逐题轨迹记录 `input_budget`、`research_budget`、`skill`、`tool_skip`、`loop_stop`、`profile_reject`、`profile_merge` 等事件。观察器仅在评测请求内启用，线上默认不另存完整对话。
- 六个业务技能位于 [backend/app/skills](../backend/app/skills)。只由代码按节点加载，修改后重启后端。教师比较按需核验证据，组队拆分岗位，渠道扩展短需求，项目检索区分筛选条件与偏好，拟方案用 `proposal-writing` 指导大纲、初稿和按章修订，用 `proposal-review` 独立核实承诺与引用。用户指定标题时直接进入大纲确认，写作技能从初稿起生效。技能正文与 Python 源码共同参与实验代码哈希。
