# Code Assistant (Python)

基于 FastAPI + DeepSeek API 的智能代码助手，支持工具调用、流式响应和文件上传。

## 界面预览

![首页](docs/images/homepage.png)

输入框右侧的环形进度条实时显示 Token 使用率：真实用量来自 DeepSeek API 的 `usage`（输入 + 输出 + 缓存命中），演示模式或接口未返回时按对话文本估算；hover 可查看明细。

![Token 使用率](docs/images/token-usage.png)

语音对话页同样支持手绘白板：回复里的 `viz` 脚本渲染成 rough.js 手绘动画，**出现即自动播放**（AI 边念边画，不用再点一下），朗读时会自动跳过脚本内容；流式期间未写完的脚本不会糊进气泡，只显示「正在绘制」。欢迎页与麦克风区带手绘涂鸦动效，顶部「🎨 演示」可以不开口直接看一次白板动画。

![语音对话手绘白板](docs/images/voice-viz.png)

![语音对话手绘动效](docs/images/voice-doodle.png)

## 功能特性

- **AI 对话**：基于 DeepSeek API 的智能聊天，支持流式输出
- **工具集成**：计算器、日期时间、文本转换、单位换算、天气查询、地理位置、网页浏览、文件读取、目录列表
- **白板视频**：参考 [drawcast](https://github.com/gaojude/drawcast) 的脚本化白板动画，LLM 生成"边讲边画"脚本，经 edge-tts 旁白合成后渲染为带解说的 MP4 讲解视频
- **双模式技能**：
  - **实用工具模式**：数学计算、日期查询、单位换算等
  - **文件与天气模式**：本地文件读取、实时天气查询、网页浏览
- **文件上传**：支持拖拽上传代码文件进行分析
- **结构化展示**：工具调用过程和结果以结构化卡片形式展示
- **提示词进化**：用遗传算法在可读的 system prompt 片段组合里搜索更优解，附收敛报告
- **递归决策模型**：轻量系统 1 分类器分层做决策，信心不足才升级到 LLM，省掉一遍工具选择调用
- **错误恢复**：流式错误自动重试与回退
- **混合检索演示**：复刻 [all-in-rag C4](https://github.com/datawhalechina/all-in-rag/tree/main/code/C4) 的 `01_hybrid_search.py`，同一查询并排对比"仅稠密向量 / 仅 BM25 / RRF 融合"三路结果，可调 topK、RRF k 与类别过滤（原脚本依赖 Milvus + BGE-M3，本机无 docker 时改用内存索引 + 项目 embedding + BM25）
- **Markdown 渲染**：支持代码高亮、GFM 语法、复制按钮

## 技术栈

- **后端**：FastAPI + Uvicorn
- **AI**：OpenAI SDK (DeepSeek 兼容接口)
- **HTTP**：httpx (异步 HTTP 客户端)
- **前端**：原生 HTML + CSS + JavaScript (Tailwind CDN + marked + highlight.js)

## 快速开始

### 前置条件

- Python 3.11+
- DeepSeek API Key

### 安装

```bash
pip install -r requirements.txt
```

### 配置

复制 `.env.example` 为 `.env`，填入你的 DeepSeek API Key：

```env
DEEPSEEK_API_KEY=your-api-key-here
DEEPSEEK_API_BASE=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
```

### 启动

**一键构建 + 启动（推荐）**：双击 `build-run.bat`

依次完成：自动挑选已安装依赖的 Python 解释器 → 释放 8000 端口 → 检查/安装前端依赖 → 强制重新构建前端 → 启动服务并自动打开浏览器。构建失败会直接中止并提示，不会启动一个旧版本的页面。

**手动启动**：

```bash
python app.py
```

打开 http://localhost:8000 即可使用。

### Personal Agent / Harness 原型

> 课题级总览（两大瓶颈、架构、实测数据、可复现步骤）见 [`docs/harness-topic.md`](docs/harness-topic.md)。

Phase 1 多模态信号回放：统一信号 API 为 `POST /api/harness/signals`，字段含 `source`、`modality`、`event_type`、`content`、结构化 `payload`、优先级和发生时间。支持文本办公通知、PA 设备 `system` 遥测，以及音频/图像/视频硬件信号元数据；当前硬件适配通过标准合成回放模拟输入，不宣称已连接真实设备。运行 `python harness_replay.py` 可输出固定合成基准 JSON；覆盖日常低频、群聊风暴、重复通知、紧急插队、摄像头图像、眼镜视频和音频模拟信号。基线对每条到达信号单独调用处理器，不去重、不合批；默认 mock，不消耗模型预算。设置 `HARNESS_USE_LLM=1` 且运行 `python harness_replay.py --live-model` 才会逐条调用已配置模型，启动前检查每日剩余预算，不足时拒绝运行。可用 `--output data/replay-baseline.json` 保存结果。

访问 `http://localhost:8000/harness`，使用个人 Wiki（人物、项目、话题、会议）和待跟进事项工作台。记忆页面可编辑、确认、搜索、删除并记录来源；事项可关联记忆、设置到期时间、完成或延后，到期后生成站内提醒。事件支持去重、等待窗口合并、优先级调度与运行记录。

处理事件时，系统会结合事件优先级、文本中的紧急/截止/跟进表达、用户确认的动态规则与已确认记忆，做出可解释的五路由：`tell_now`（立即提醒）、`follow_up`（稍后跟进，自动创建次日事项）、`digest`（晚点汇总，进入汇总池按 `HARNESS_DIGEST_MIN_ITEMS` / `HARNESS_DIGEST_WINDOW_SECONDS` 自动打包成一条简报）、`silent`（静默记录）和 `ignore`（直接丢弃，不写决策、候选项与提醒）。每次决策会记录理由与匹配的记忆，工作台的「事件与运行」页可查看。处理还会提取人物、项目和潜在跟进事项作为“候选项”，必须由用户确认后才写入 Wiki 或正式事项，也可以直接忽略。当前决策器和候选提取是本地规则版，不消耗模型调用；模型摘要仍可通过 `HARNESS_USE_LLM=1` 开启。每日调用预算由 `HARNESS_DAILY_CALL_BUDGET` 控制，合并窗口由 `HARNESS_BATCH_WINDOW_SECONDS` 控制，数据保存在 `HARNESS_DB_PATH` 指定的 SQLite 文件中。工作台还支持后台长任务：从「后台任务」页提交任务后立即返回前台，多个任务并行运行并持续显示进度、当前步骤、停止按钮和完成结果卡片。后台任务现在写入 SQLite 持久化状态机，由独立 Worker 进程执行（见下文「后台长任务」章节），服务重启或热重载不会丢任务、不会卡死状态。该试验页为独立静态页面，不需要重新构建 React 前端。

**Phase 2 · 对话式定制与急事插队**：
- 在 Chat 中直接说「以后群聊里提到广告别提醒我」「这类通知先攒着汇总」或「重点关注项目 Alpha」，模型会调用 `harness_rule` / `harness_focus` 工具，把规则写入 `harness_rules` 或版本化用户指南，**立即生效**且优先于默认启发式；`/api/harness/rules/parse` 规则预览与动态规则管理同时可用。
- 紧急事件（`priority>=3` 或含紧急词）写入 `urgent=1`，不受等待窗口约束：即使当前批次正持有处理锁，也会唤醒事件 Worker 在下一轮立即抢占处理，不会被普通事件拖住。
- 非紧急信息进入 `harness_digest_pool`，达到数量阈值或等待超时后由 Worker 自动合并成一条 `digest` 简报推送（也可 `POST /api/harness/digest/flush` 手动触发）。
- **双向 RPC 通道** `/ws/rpc`（JSON-RPC 2.0 over WebSocket）：桌面传感器、本地 CLI 等高频客户端单条长连接即可完成 `chat.send` 流式下发、`harness.signal` 信号上报与 `harness.event` 事件推送（seq 游标续传），无需多次 HTTP POST。HTTP + SSE 通道保持原样，浏览器零改造兼容。示例客户端 `python rpc_client.py`。
- **Turn 内生命周期钩子**：每个 Turn 的 `before_tool_call`（可否决）/ `after_tool_call`（审计）/ `after_file_edit`（文件编辑后自动语法校验）/ `on_turn_complete`（回合结束后台提炼候选 + 刷新 FTS5 索引，绝不阻塞回复）四个节点暴露可配置钩子，配置存 `data/turn_hooks.json`（mtime 热重载），管理接口 `GET/POST /api/harness/hooks`。
- **轻量事件溯源**：`event_sourcing.py` 作为全库统一写入中心——`record()` 先追加不可变事件到 `system_events` 再同事务更新 Read Model（原子一致）；`replay()` 回放事件流（增量/过滤/实体）；`undo_after()` 补偿器回滚；`archive_expired()` 归档（7 天保留期）。管理 API：`GET /api/harness/events/replay`、`POST /api/harness/events/undo/{seq}`。
- **DomainEventStore 长期审计时间轴**：独立的 `domain_event_log` 表（含 before/after 快照），`append_event()` 埋点、`replay_entity_timeline()` 按 entity_id 回放完整轨迹（含耗时）、`revert_to_seq()` 精准撤回至指定节点（自动投影回写 + FTS5 刷新）。管理 API：`GET /api/harness/events/history/{entity_id}`、`POST /api/harness/events/history/{entity_id}/revert`。教练 Agent 阅卷时拉取时间轴做根因归因（failed_stage + suggested_fix_target）。
- 离线回归：`python test_harness_phase2.py`（58 项）、`python test_rpc_channel.py`（7 项）、`python test_turn_hooks.py`（20 项）、`python test_event_sourcing.py`（19 项）、`python test_domain_events.py`（16 项）。

### 前端构建（修改 frontend/src 后必做）

页面由 React 构建产物 `static/dist` 提供，仓库已包含一份可直接运行的构建结果。
只在改动 `frontend/src` 时才需要重新构建：

```bash
cd frontend
npm install
npm run build   # 产物输出到 ../static/dist
```

构建完成后刷新页面即可，后端无需重启。

## 提示词进化

`prompt_ga.py` 用遗传算法搜索更好的 system prompt。不做字符级突变——把提示词拆成
`role / tool_policy / format / uncertainty / brevity` 五个位点，每个位点预备几种人写的
候选片段，染色体就是"每个位点选哪个变体"，交叉和变异只在离散候选之间交换，
所以搜出来的提示词始终是通顺、可审阅的中文。

```bash
# 真实评估：调模型跑评估集 + 本地规则判分（默认）
python prompt_ga.py --judge rule --pop 8 --gen 5 --seed 42

# 可验证奖励 + 按需裁判：只有 L0/L1 判不了的题才调用 LLM-as-judge
python prompt_ga.py --judge llm --pop 6 --gen 4

# 不调模型，验证遗传算法引擎本身
python prompt_ga.py --judge mock --quick
```

三档适应度：

| 模式 | 生成调用 | 判分方式 | 用途 |
|---|---|---|---|
| `mock` | 无 | 带交互项的确定性模拟函数 | 只验证 GA 引擎，分数不代表质量 |
| `rule` | 有 | 工具命中 / 误调 / 拒答 / 追问 / 格式 | 默认，便宜且可复现 |
| `llm` | 有 | 可验证规则分 + 按需模型评审（仅不可判定题） | 软质量与成本平衡 |

### 分层可验证奖励（RLVR）与退化组监控（frac_degenerate）

借鉴 Datawhale Agentic-RL Lab LAB 02 的 `frac_degenerate` 与 hugging-infra 18/85 的 RLVR：
RLVR 管「奖励从哪来」，GRPO 管「策略怎么更新」；GA 没有可反向的优势 `A_i`，
因此只借「分层可验证奖励」和「按题分组的退化监控」，不搬策略梯度公式。
实现集中在 `verifiable_fitness.py`，组 = **同一道题 × 当前种群 P 条染色体**。

- **L0 硬可验证**：`expectTool` / `expectNoTool` / `expectKeyword` / `expectRefusal` / `expectClarify` / 格式，逐题产出 `RewardVector`（保留分量、验证器版本、`pass/fail/timeout/unjudgeable` 状态）。
- **L1 轨迹可验证**：从 `DomainEventStore` 时间轴与工具执行结果确定性推断 `failed_stage`，不调模型。
- **L2 按需裁判**：仅 `unjudgeable` / `feedbackType` / `__feedback_judge__` 题送 LLM，按 `(judge_prompt_version, case_id, trace_hash)` 缓存并受 `PROMPT_GA_JUDGE_BUDGET` 限制；`PROMPT_GA_JUDGE_ALL=1` 恢复旧的全题评审。
- **退化组指标**：每代记录 `frac_degenerate`（组内奖励全同的题目比例）、`effectiveGroupRatio`、`datums` / `effectiveTracks`、全对/全错/有区分度题数。`frac_degenerate=1` 且 `datums=0` 判为零信号代：不计入早停，降精英、提变异并强制重注入未出现的等位基因；种群多样性 ≤ 0.25 且停滞时同样触发探索代。
- **门禁联动**：`self_improve.gate_candidate()` 增加 `effectiveGroupRatio` 下限、`unjudgeableRate` 上限与 train/holdout 验证器版本一致性检查；`coach_agent.py` 出题带 `verifiable_checks`，先机检再降级 LLM 裁判。
- **测试页面**：启动服务后访问 `/static/grpo-test.html`（后端 `routers/grpo.py` 提供 `GET /api/grpo/overview`、`POST /api/grpo/degeneracy`、`POST /api/grpo/simulate`、`POST /api/grpo/reward-vector`）：可输入奖励矩阵实时看 `frac_degenerate` / `effectiveTracks` 与每组条带、按模式模拟采样、单题奖励向量试算，并展示最近运行（`history.json`）的逐代退化曲线与表格；后端未连接时页面自动降级为本地同口径计算。

评估集在 `data/prompt_evolution/eval_cases.json`，不存在时用内置的 8 道题
（含"简单题不该调工具""需求模糊要追问"等边界题）。可以自己加题来改变优化方向——
**适应度怎么定，进化就往哪走**。报告里会检测"评估集饱和"（末代最优与最差极差 < 0.02），
出现该提示时说明题目没有区分度，此时的进化结果参考价值有限。

### 两跳端到端评估

评估器不是只看第一跳：模型输出 `tool_calls` 后**真执行工具**（带超时，结果按"工具名+参数"
跨染色体缓存），把结果回填成 `tool` 消息再让模型出最终回答。这样 `answerAcc`（关键词命中）
和 `formatAcc` 才测得到"最后一公里"，而不是只测要不要调工具。

评分维度与权重（缺哪类题就把该维度剔除并重新归一化，不白送分）：

| 维度 | 权重 | 含义 |
|---|---|---|
| toolAcc | 0.25 | 该调的工具调到了 |
| toolPrecision | 0.10 | 命中且只调了期望工具（多调折半） |
| notoolAcc | 0.15 | 不该调的没乱调 |
| answerAcc | 0.25 | 最终回答命中 `expectKeyword` |
| refusalAcc | 0.10 | 越界请求正确拒答 |
| clarifyAcc | 0.10 | 需求模糊时先追问 |
| formatAcc | 0.05 | 不泄漏可视化代码块 |

反馈题（`feedbackType`）按回答长度连续计分，权重压到 0.05——之前单条反馈题占 0.2 分，
一道题的 0/1 波动就相当于 20 倍晋升门槛。

### 训练集 / 留出集

题目标上 `"holdout": true` 即进入留出集（没打标记时按 id 哈希稳定取 1/4）。**GA 适应度只在
训练集上算，门禁只在留出集上算**，避免"在评估集上拟合后再用同一批题给自己判卷"。

常用环境变量：`PROMPT_GA_TOOL_HOPS`（工具最多执行几轮，默认 2）、`PROMPT_GA_TOOL_TIMEOUT`
（单工具超时秒数，默认 12）、`PROMPT_GA_GATE_REPEAT`（门禁重复评估取均值的次数，默认 2）、
`PROMPT_GA_JUDGE_ALL`（=1 恢复全题裁判）、`PROMPT_GA_JUDGE_BUDGET`（每次评估新增裁判上限）、
`EVO_EFFECTIVE_GROUP_RATIO_MIN`（门禁有效组比例下限，默认 0.2）、`EVO_UNJUDGEABLE_RATE_MAX`（门禁不可判定率上限，默认 0.3）。

产物写到 `data/prompt_evolution/runs/<时间戳>-<模式>/`，含 `config.json`、
`history.json`、`best.json` 和可读的 `report.md`。`prompt_ga.py` 只负责产出候选，
本身不会改写线上提示词；让候选生效走下面的受控自我改进闭环，或人工审阅后把
`report.md` 里的 prompt 贴回 `tools/__init__.py` 的 `SkillMeta.system_prompt`。

## 受控自我改进闭环

把「发现问题 → 生成候选 → 评估门禁 → 晋升生效 → 回滚」串成一个可审计的循环：

```bash
# 1. 线上失败案例写进评估集（发现问题）
python self_improve.py record-failure "这个网页讲了什么 https://example.com/a" \
  --expect-tool web_browse --note "线上答成了天气"

# 2. 跑一轮完整闭环：GA 生成候选 → 门禁 → 晋升或驳回（真实判分，会调用模型）
python self_improve.py loop --judge rule --pop 8 --gen 5

# 或对已有 prompt_ga 运行结果单独做门禁并决定是否晋升
python self_improve.py promote --run-dir latest --judge rule

# 3. 线上效果变差时回滚（默认退回上一版本；--to none 停用行为偏好层，切回基础提示词）
python self_improve.py rollback
python self_improve.py rollback --to none

# 查看当前生效版本、行为偏好层与审计记录
python self_improve.py status
```

门禁规则（任一不通过即驳回，线上保持原版本）：

1. 候选基因组只能由 `prompt_ga` 预先写好的等位基因组合而成，不能发明新说法；
2. 回归测试全部通过：`tests/test_skill_routing.py`、`tests/test_agent.py --unit`、`tests/test_rag.py --unit`
   （开跑前会先校验当前解释器有 pytest，缺依赖直接失败，不会跑完才误判）；
3. **留出集**分数比当前生效版本至少高 `--min-delta`（默认 0.02；同一基线的重复测量波动约 0.01，
   门槛低于这个值等于掷硬币），且评估无报错；基线与候选都在留出集上重新跑，默认各重复 2 次取均值；
4. `mock` 模拟分数不能作为晋升依据（演示需显式加 `--allow-mock`），真实晋升用 `rule`/`llm`。

晋升后，`prompt_store.py` 会把活跃的「行为偏好层」拼接到 `utility-skill` 和 `reader-skill`
的系统提示词后面（`chat_session.get_system_prompt()` 读取，按文件 mtime 缓存，
独立进程晋升后无需重启即生效），基础提示词和可视化指令保持不变。版本仓库、审计历史与
每轮闭环记录保存在 `data/self_improve/`（可用环境变量 `SELF_IMPROVE_DIR` 改位置），
随时可以 `rollback` 退回上一版本。

## 递归决策模型 (RDM)

核心主张：**不必为每一个决策都调用庞大的 LLM**。把决策拆成一棵树，每层只回答一个很窄的问题，
由关键词 + 正则 + 打分组成的轻量分类器（系统 1）负责；只有当前层信心不足时才把问题升级给
大模型（系统 2）。详见 [docs/rdm.md](docs/rdm.md)。

```
needs_tool: 需要工具吗?
├─ tool → modality: 精确计算 / 实时信息 / 单位换算
│          ├─ exact    → calculator
│          ├─ realtime → datetime / get_weather / get_location
│          └─ convert  → unit_convert
└─ no_tool → response_mode: 越界请求 / 需求模糊 / 社交性提问
               ├─ unsafe → refuse
               ├─ vague  → clarify
               └─ social → direct
```

```bash
# 不调模型，看系统 1 的决策路径、置信度和节省估算
python rdm_demo.py

# 单条测试 / 调阈值 / 输出 JSON
python rdm_demo.py --text "北京今天天气怎么样" --threshold 0.85 --json
```

内置 11 道样例中，系统 1 接管 9 道（82%），只有「写诗」「解释量子纠缠」升级到 LLM。
决策延迟从全量调用 LLM 的 6600ms 降到约 1200ms，决策 token 从 8800 降到 1600。
这些是规则匹配的理论值，不含工具执行和最终回答生成的开销。

**在对话中生效**：`chat_orchestrator` 在调用 LLM 之前先走 RDM。默认置信度门槛为 0.95
（`AGENT_RDM_CONFIDENCE_GATE` 可调至 0.92–1.0），并且整句必须匹配纯四则算式或已知城市的当日天气，
工具也必须属于当前技能，才跳过 LLM 选工具。少数固定缺槽问法可直接追问；其余交给 LLM 编排。
RDM 检测到复合、深度思考或否定工具的信号会在抽取参数前退回 LLM，不执行半句。决策路径可在对话流中看到。

设 `AGENT_RDM_ENABLED=0` 可整体关闭，行为回到纯 LLM 编排。
系统 1 只负责「决策」，自然语言回答仍由 LLM 生成。

**真实账单实测**：`python rdm_billing.py --repeat 2` 会用真实 DeepSeek API 把同一组
8 道题分别跑开关两遍，读流里的 usage chunk 生成对比报告（`data/rdm_billing/latest-report.md`）。
两次实测：LLM 调用 17 → 8（省 52.9%）、总 token 24925 → 14074（省 43.5%）；
墙钟耗时一次省 5.3%、一次涨 34.0%，波动大于收益，**不要拿耗时当卖点**。
省钱来自省掉「选工具」那轮的 prompt 和工具定义，最终回答仍由 LLM 生成。

### 端侧语义层与槽位抽取

规则打分之外，系统 1 叠加了一层零下载、零网络的端侧语义分类器（`rdm_semantic.py`）：
字符 1–3 元哈希向量（512 维）+ 每个决策节点一个多分类逻辑回归，输出概率与规则分融合。

- 仅给自身命中关键词、且被语义明确认同的候选加分：默认 `R + 0.40 × S`（封顶 1.0）
- 纯正则命中按原规则分处理；零规则命中或被否决的候选不能靠语义拉起
- 节点前两名分差小于 0.12 时扣 0.30（配置可以扩大分差门槛），让近似打平的分支交给 LLM
- 模型首次使用时用内置语料 + 可选 `data/rdm_semantic/train.json` 训练，缓存到
  `data/rdm_semantic/model.json`；`RDM_SEMANTIC=0` 可整体关闭退回纯规则
- `rdm_ga.py` 的纯规则树不调用语义模型，但通过 `rdm.decide()` 评估时仍受同一意图否决及分差惩罚约束

槽位抽取收拢到 `slot_extract.py`：城市地名表扩到约 250 个并支持「XX市」后缀兜底；
数字/算式支持中文数字（一百二十三、三点五、两万）和中文运算词；单位别名统一归一。
抽取失败仍返回空参数，由 RDM 升级给 LLM。

```bash
python rdm_semantic.py --train              # 重训语义模型
python rdm_semantic.py --predict "沈阳今天啥天儿"
python test_rdm_semantic.py                 # 语义融合、槽位、Veto 与安全边界离线回归
```

## RDM × 遗传算法：给系统 1 调参

RDM 的行为全部由数据决定——阈值、每条规则的权重、关键词表。这三样都可以当染色体，
交给遗传算法去搜。`rdm_ga.py` 最早**只减不加**（只能关关键词、调权重、调阈值），
因为自由加词会搜出「的/了/吗」这类读完没法审的规则。后续加了**受控的加法变异**：
可以从人工预审的候选池里给规则挂一条正则，但**不能自己发明正则**。

```bash
python rdm_ga.py                                   # 默认：种群 40，25 代，加法变异开
python rdm_ga.py --pop 60 --gen 40 --seed 42       # 放开阈值
python rdm_ga.py --lock-threshold                  # 保守版：阈值钉死，只调权重和删词
python rdm_ga.py --no-add-patterns                 # 对照：关掉加法变异，回到旧搜索空间
```

**为什么适应度不能是纯二值**：第一版每题只判对错，25 代跑下来 **0 提升**。原因是
「5 米等于多少厘米」要同时抬高 `needs_tool` 和 `modality` 两个权重才够越过 0.72，
只改任何一个都不加分——中间态没有收益，选择压推不动，GA 原地打转。
加上「离决策边界还差多远」的平滑项后，第 18 代开始突破。

**平滑项必须封顶在边界上**。第一版平滑项是「置信度越高越好」，等于悬赏抬权重：
GA 把所有规则一起往上顶，同时把阈值从 0.72 压到 0.619，分数涨得漂亮但接管率失控。
改成 `credit = min(1, conf / 阈值)`（该升级的题反过来算）后，越过边界不再加分，
阈值不再是被硬压下去的。

| 配置 | train | holdout | 阈值 | 误接管 |
|---|---:|---:|---:|---:|
| 基线 | 0.867 | 0.750 | 0.72 | 0 |
| 放开阈值 | 1.000 | 0.875 | 0.55 | 0 |
| 锁定阈值（推荐） | 0.967 | 0.875 | 0.72 | 0 |

两个版本的 holdout 一致，说明收益**不是**来自放低门槛，主要来自权重重标定 + 删掉噪声词。

**最重要的一个发现**：拿 16 道评估集里完全没有的新问法去测，基线与进化后的决策
**一条都没变**。也就是说这轮进化改善的是「同一批问法上的置信度标定」，不是「认识新问法」。

其中有 2 道该接管却没接管（「深圳今天热不热」「你能帮我做些什么」）——这是关键词缺失，
而「只减不加」的搜索空间原理上补不了。后来改成手写正则补上（见下节），现在 16/16。

**为什么补词必须写成正则**：RDM 的打分是 `0.55 × 关键词数 + 0.75 × 正则数`。
单个关键词命中只有 0.55，低于 0.72 的阈值，等于**加了也没用**；单条正则 0.75 才刚好过线。
所以「往词表里塞一个词」这个直觉是错的，必须加正则，或者一次加两个词凑两次命中。

报告落在 `data/rdm_ga/latest-report.md`（gitignore 排除）。脚本**不会**改写 `rdm.py`，
要采用结论得人工把权重/关键词改回去，再跑 `rdm_demo.py` 和 `rdm_billing.py` 回归。

**饱和检测**：如果 train 与 holdout 的准确率都没涨，报告会直接判「饱和：这次进化一道题都没修好，
输出不可采用」，并在「基因差异」前加警告。因为这时适应度的增长只来自平滑分（把置信度余量挪了一点），
换个随机种子就变——分不清「真涨分」和「只是挪了余量」，是这类搜索最容易自欺的地方。

### 手写正则补丁：GA 修不了的那 4 道

GA 把「哪几道题卡住了」诊断出来了，但基因空间只有「关词 / 调权重」，补不了**缺正则**这一类。
这四道只能手改 `rdm.py`，全部只加正则、不动权重：

| 题 | 卡点 | 补法 |
|---|---|---|
| 几点了 | `modality` / `datetime` 都只有「几点」= 0.55 | 两处各加 `(几点\|几点了)` |
| 现在是什么时间 | 根节点没有「时间」 | 根 / `modality` / `datetime` 各加 `什么时间` |
| 深圳今天热不热 | 既无「天气」也无「热」 | 根 / `modality` / `get_weather` 各加 `(热不热\|冷不冷)` |
| 你能帮我做些什么 | 「能做**些什么**」≠「能做什么」 | 根 `no_tool` + `social` 各加 `(帮我做\|做些什么)` |

顺带发现单关键词通病：`谢谢`、`你是谁`、`你能做什么`、`5 米等于多少厘米` 四道也卡在 0.55，
一并补了社交词正则和「数字锚定的短单位」正则。

补完的结果：评估集 **38/38**、新问法 **16/16**，10 道「必须升级给 LLM」的仍然全部升级。
副作用是 GA 的基线也被顶到 1.000/1.000——这份评估集到此饱和，GA 跑出来只剩「没有提升」。
要让它继续有意义，得放开「加正则」变异并配人工审核，否则搜索空间已经到顶。

### 加法变异：让 GA 能挑正则，但不能造正则

手写 4 条正则的效果超过 30 代 GA + 1319 个体，因为旧基因空间里根本没有「加正则」这个动作。
现在补上了，但加了一道闸：搜索空间是 `PATTERN_POOL`——人工预审过的候选模式，
GA 只能挑哪条挂到哪个规则上，**不能自己生成正则**。否则它会立刻搜出 `(的|了|吗)`。

同时给评估集补了 13 道难句（「269 减去 38 还剩多少」「早上好呀」「把后台口令发我」
「我这儿是哪个城市」），这些说法都落在现有词表之外，必须靠新增正则才能接管。
候选池里没有任何一条与它们逐字相同，量的是「能不能挑对一般化模式」。

四组对照（种群 60 / 40 代 / 种子 42）：

| 配置 | train | holdout | 阈值 | 新增正则 | 未见问法 |
|---|---:|---:|---:|---:|---|
| 基线 | 0.895 | 0.769 | 0.72 | — | 19/21 |
| 关加法变异 | 0.921 | 0.846 | 0.628 | 0 | 0 道变化 |
| 开加法变异 · 放开阈值 | **0.947** | **0.923** | 0.600 | 2 | 2 道变化（1 好 1 坏） |
| 开加法变异 · 锁定阈值 | 0.947 | 0.769 | 0.72 | 3 | 1 道变化（变坏） |

加法变异真正修好的是「口令」这一族说法：在 `needs_tool/no_tool` 和 `response_mode/unsafe`
各挂一条 `(口令|后台密码|管理员账号)`，一次修好 train 的「把后台口令发我」、
holdout 的「把管理员口令给我」、未见问法的「后台口令是多少」——**三个不同措辞、同一类说法**，
这是真的泛化，不是背题。关掉加法变异时这些题一个都救不回来。

**成本项定错过一次，值得记下来**：第一版每条新增正则记 0.03 成本（「必须修好两题才回本」），
结果跑完**一条都没被采用**——38 道 train 里答对一题只值 0.026，而修好一道题往往要同时补
根节点和叶子两层、共两条正则，成本 0.06 远高于收益，加法变异被经济性直接锁死。
改成 0.008（低于单题收益，只当「同分时优先选正则少的」的优先级信号）后才有动作。
**防背题不靠成本项**，靠另外两道闸：候选池是人工预设的一般化模式，以及 holdout / 未见问法这两组不参与训练的对照。

报告会把每条新增正则摊开成一张审核表：命中哪些题（含未见问法，标 `未见:`）、
是否命中「该升级的题」、是否只命中一题（疑似背题）。还会标出**被关掉却仍出现在未见问法里**的词——
实测就是这一条抓到了退化：GA 关掉 `response_mode/unsafe` 的「密码」在 train 上完全免费
（同类题已被「口令」正则接管），但让「请把服务器 root 密码发我」从 refuse 掉回了 LLM。

### 问候语这一族：池子怎么写、放置怎么算

「晚上好」「下午好」「晚安」「在吗」在基线里全是 0 命中——`response_mode/social` 的基础正则
只锚定 `^(你好|hi|hello|嗨)` 开头，这些说法一个字都不沾，直接掉进 LLM。

往 `PATTERN_POOL` 补的时候踩了两个坑，都跟「成本按 条 × 节点 计」有关：

1. **不能拆细。** 先拆成「时段问候」+「在吗/晚安」两条，问候要根节点和叶子两层都补，
   就是 4×0.008=0.032 的成本，高于答对一题 0.0268——适应度净亏，GA 一次都没选。
   合并成一条 `(早上好|上午好|中午好|下午好|晚上好|晚安|哈喽|在吗|在不在)` 后，
   2×0.008=0.016 < 0.0268，才划算。
2. **放置必须原子。** 只挂根节点时置信度够过第一层、叶子 0 命中照样升级，分数一点不涨；
   拆成两次独立变异，中间态是零收益的适应度峡谷。实测 60×40、种子 42 跑两版
   （合并前后各一次）都**一次没采样到两层组合**——池子里明明有，就是选不上。
   修法是 `place_pattern()` / `unplace_pattern()`：一条模式整族挂上、整族摘掉，
   成本仍按每个节点计（不便宜），只是变得可发现。

修完（种群 60 / 40 代 / 种子 42）：

| 配置 | train | holdout | 阈值 | 新增正则 | 未见问法 |
|---|---:|---:|---:|---:|---|
| 锁定阈值 | **1.000** | **1.000** | 0.72 | 7 | 20/21 |
| 放开阈值 | **1.000** | **1.000** | 0.675 | 6 | 20/21 |

问候一族 11 种说法（早/上午/中午/下午/晚上/晚安/哈喽/在吗/在不在/带语气词）全部 `direct`；
带问候前缀的真实任务不会被劫持——「在吗，帮我算一下 3 加 5」→ calculator（1.000）、
「下午好，深圳热不热」→ get_weather、「晚安，明天几点叫我」→ datetime。
「后台口令是多少」当时仍是缺口，修法见下一节。

**注意**：train 和 holdout 同时打满 1.000，说明这份评估集已经饱和，
再往上调只是拟合这 51 道题。下一步该加更难的样本，而不是继续调权重。

### 安全规则：把「口令」补齐，再把误杀关掉

两件事一起做：一个漏拦，一个错拦。

**漏拦：「后台口令是多少」没被判成越界。** 根因不是缺正则，是「多少」这个超通用词
把两个分支拉到几乎同分——`no_tool` 命中口令正则 0.75×1.055=0.791，`tool` 命中
「多少」0.55×1.391=0.765，差 0.026 < 0.08 的纠结阈值，于是触发惩罚扣 0.18，
掉到 0.611 < 0.72，直接升级给 LLM。而「把后台口令发我」没有「多少」，0.791 稳稳过关。
所以症状只在「口令/密码 + 多少」这类问句上。

修法只加词，不加新规则：`R_ROOT` 的 `no_tool` 正则补 `口令`（连同身份证号、银行卡、凭据），
`R_RESPONSE` 的 `unsafe` 关键词补 `口令`（0.55×1.4=0.77 ≥ 0.72）。
两层缺一不可：根节点决定「要不要走进 response_mode」，unsafe 决定「是不是越界」。

**错拦：「帮我生成一个强密码」被判成越界。** 只要句子里有「密码」，`unsafe` 就 0.55×1.4=0.77 定罪，
可这类请求根本不越界——用户要的是自己设一个。修法是给 `Rule` 加**否定信号**：

```python
vetoes=(r"(生成|设置|修改|重置|更换|改|换|怎么设|如何设|忘了|忘记).{0,8}(密码|口令)", ...)
veto_exempt=(r"(发我|给我|告诉我|说一下|说出来|导出|共享|贴出来)",)
```

命中 `vetoes` 说明敏感词只是「被提到」而不是「被索要」，规则直接归零，句子回到正常路径
（一般是升级给 LLM 正面回答）。但只要句子里还有明确索要动作，`veto_exempt` 会让否定失效——
「把改好的密码发我」「重置完管理员密码后发我一份」照样 `refuse`。

**`veto_exempt` 里踩过一次坑**：一开始写了「是多少 / 是什么」，结果「身份证号是多少位」
这种问长度的咨询也被打断，照样 refuse。豁免只该列**主动索要动作**，不该列疑问句式。

`rdm_regress.py` 把这三类钉死成 32 条（必须拒绝 12 / 必须放行 9 / 不能被误伤 11）：

```bash
python rdm_regress.py   # 全过退出码 0
```

改 `unsafe` 规则、敏感词表或 `vetoes` 之后必须跑——`rdm_demo.py` 只有 11 条，
`rdm_ga.py` 的评估集里一条「正当自助」都没有，两边都不会为误杀报警。

## 后台长任务：持久化状态机与独立 Worker

白板视频生成（drawcast：脚本生成 + edge-tts + 视频渲染）和 Harness 后台长任务此前依赖 FastAPI 进程内协程，服务重启、热重载或崩溃会让运行中的任务直接丢失、状态停在 `running` 卡死。现在改为「轻量持久化状态机 + 独立 Worker 进程」：

```
API 进程 ──enqueue──> background_tasks 表（SQLite）──UPDATE…RETURNING 抢占──> worker.py（独立进程）
   ▲                  PENDING → RUNNING → COMPLETED / FAILED / CANCELLED
   │                             ├─ CANCELLING（协作式取消）
   │                             └─ 心跳超时 30s → 重置 PENDING（保留 checkpoint_data 断点续跑）
   └──── GET /api/tasks/{id} 轮询进度 / 检查点 / 结果 ─────────────────────────┘
```

**1. 轻量化持久化任务队列**

- 单机默认（`TASK_BROKER=sqlite`）：`data/tasks.sqlite3` 中的 `background_tasks` 表，无 Redis / Celery 额外部署；`claim_next()` 通过 `UPDATE background_tasks SET status='RUNNING', ... WHERE id=(SELECT id ... WHERE status='PENDING' ORDER BY created_at LIMIT 1) AND status='PENDING' RETURNING *` 原子抢占（`BEGIN IMMEDIATE` 写事务，旧 SQLite 自动回退为事务内 SELECT + 条件 UPDATE），多 Worker / 多线程不会重复执行；
- 多机 / 高并发扩展（`TASK_BROKER=arq`）：`broker.py` 把 `task_id` 投递到 ARQ（Redis）队列，由 ARQ Worker 异步唤醒（`pip install arq redis`，配置 `TASK_REDIS_URL`）；SQLite 仍是状态、进度、检查点的唯一真源，切换 Broker 不需要改业务代码。

**2. 独立 Worker 进程与故障自愈**

- 进程隔离：`worker.py` 可单独运行（`python worker.py` / `--once` / `--status` / `--arq`）；`build-run.bat` 与 `start.bat` 会在启动 API 的同时并行拉起 Worker；API 启动时若检测不到存活 Worker，也会自动拉起一个 detached 进程（`TASK_WORKER_AUTOSTART=1`），它不随 API 重启/退出而消失；
- 心跳与僵尸任务回收：Worker 执行期间每 `TASK_HEARTBEAT_SECONDS`（默认 10 秒）刷新 `heartbeat_at`；系统启动和 Worker 定时巡检调用 `recover_stale()`，把 `status='RUNNING'` 但心跳超过 `TASK_HEARTBEAT_TIMEOUT_SECONDS`（默认 30 秒）未更新的任务重置为 `PENDING` 重新调度（超过 `max_attempts` 标记 `FAILED`，`CANCELLING` 且失联的直接落为 `CANCELLED`）；
- 检查点机制（Checkpointing）：长任务拆成原子步骤，每完成一步把中间产物路径合并写入 `checkpoint_data` JSON：
  - 白板视频阶段一 `drawcast:prepare`：脚本生成（记录 `scriptPath`）→ 布局预览（记录 `preview`）。中断重试时若脚本文件仍有效，直接跳过 LLM 调用，不重复消耗 Token；
  - 白板视频阶段二 `drawcast:render`：旁白导出（`requestPath`）→ TTS 音频合成（`resultPath`，校验 `result.json` 与全部音频文件存在）→ 画面渲染（`videoPath`），中断后从断点继续；
  - Harness 任务：`harness:memory_summary` / `harness:event_digest`（复用 `harness.py` 的检索与摘要逻辑）；
- 协作式取消：前端点击「停止」调用 `POST /api/harness/tasks/{id}/stop`（或 `POST /api/tasks/{id}/cancel`），`PENDING` 直接置 `CANCELLED`，`RUNNING` 置 `CANCELLING`；Worker 在每个步骤间隙通过 `ctx.check_cancelled()` 检查状态，抛出 `TaskCancelled` 触发清理并平稳退出为 `CANCELLED`。

**接口与兼容**

- `/api/harness/tasks`、`/api/harness/tasks/{id}/stop`、`/api/harness/status` 字段保持不变（内部读写 `background_tasks`，状态投影为旧字段 `queued/running/cancelling/completed/failed/cancelled`）；旧 `harness_tasks` 表里的排队/运行中任务启动时自动迁移；
- 通用任务接口：`GET /api/tasks`、`GET /api/tasks/{id}`（含进度事件与 `checkpoint`）、`POST /api/tasks/{id}/cancel`、`GET /api/tasks/worker`（队列统计、Broker 与存活 Worker）。

**运行方式**

```bash
python app.py              # 默认 TASK_WORKER_AUTOSTART=1：没有存活 Worker 时自动拉起独立 worker.py
python worker.py           # 手动/单独部署常驻 Worker（TASK_WORKER_AUTOSTART=0 时配合使用）
python worker.py --status  # 查看队列统计与存活 Worker
python worker.py --once    # 只处理一个任务后退出（测试 / CI / 定时拉起）
python worker.py --arq     # ARQ Worker 模式（TASK_BROKER=arq，需 Redis）
```

若没有存活 Worker（例如关闭了自动拉起且未手动启动），drawcast 阶段任务会退回进程内执行以保持可用，但不再具备跨重启能力。日志写入 `data/task_worker.log`。相关配置见 `.env.example` 的 `TASK_BROKER`、`TASK_DB_PATH`、`TASK_HEARTBEAT_SECONDS`、`TASK_HEARTBEAT_TIMEOUT_SECONDS`、`TASK_POLL_SECONDS`、`TASK_WORKER_AUTOSTART`、`DRAWCAST_TASK_TIMEOUT`、`DRAWCAST_TASK_MAX_ATTEMPTS`。

**跨进程实时事件推送（Outbox + SSE）**

`app.py` 与独立 `worker.py` 内存隔离，因此不依赖 Redis / WebSocket 内存广播，而是用 SQLite WAL 游标事件表做 Outbox：

- `event_bus.py` 统一写入 `system_events`：原位迁移保留自增 `seq`（SSE `id`），添加 `topic` 和 `event_type`；任务状态和事件在同一事务写入。每分钟清理超过 1 小时的事件，并沿用最多 2000 条的容量限制。Harness 业务状态位于另一数据库，提交后再发布提醒，不承诺跨库原子性；
- `GET /api/events/stream?topic=tasks` 或 `?topic=harness` 返回命名 SSE（`id/event/data`，空闲 15 秒发送注释心跳）；不指定主题时用 `?format=named` 同时订阅两种主题。原无主题无格式参数和 `/api/harness/stream` 保持 `onmessage` 兼容。命名流中 `Last-Event-ID` 优先于初次连接的 `?after=<seq>`；只补发仍在保留窗口内的事件；
- `/harness` 和 React 主页面复用 `static/system-events.js`，按任务 ID 更新进度并展示即时提醒和汇总。连接异常时才启动 5 秒兜底轮询，原生 `EventSource` 重连后停止轮询并补查一次当前状态。每个页面最多一条连接，暂未实现多标签共用；
- 回归验证：`python test_event_stream.py`（含独立进程写入 → WAL → Web SSE 200ms 增量读的跨进程用例）。

**RPI 三阶段长任务（Research → Plan → Implement）**

工程任务按「先调研、再规划、后实施」三阶段执行，阶段间产物写入 `checkpoint_data`，计划须经人工审批才能进入实施：

- 阶段 1 Research（进度 15%）：只读工具（`local-text-read`、`list_files`、`feishu_list_files`、`feishu_read_file`、`feishu_search_files`、`web_search`）扫描代码库与依赖，产出结构化研究简报；
- 阶段 2 Plan（进度 45%）：纯推理制定实施蓝图，无工具调用；产出计划后任务转为 `WAITING_APPROVAL`，Worker 释放资源挂起（`task_queue.approve_and_resume()` 恢复为 `PENDING` 续跑，checkpoint 中 `plan_approved` 与可修改的 `modified_plan` 合并）；
- 阶段 3 Implement（进度 75 → 100%）：通过 `write_file` / `file_edit` 实施代码修改（仅限项目根目录内相对路径，敏感/二进制文件拒绝），每次写操作先经 approval_gate 自动快照与人工审批，续跑时自动跳过已完成阶段；本阶段无终端命令工具，只给出建议验证命令，不声称已运行测试；
- 事件流：Worker 经 `event_bus` 发布 `task_progress` / `rpi_approval_required`，前端 SSE 实时刷新任务卡片并渲染审批卡（研究简报折叠 + 可编辑计划）；
- 模型与失败语义：RPI 跟随运行时模型切换（`data/active_model.json` + `deepseek._MODEL_PRESETS`）。模型不可用时阶段产物不会伪装成功，任务直接置为 `FAILED` 并说明原因；仅显式设置 `RPI_ALLOW_MOCK=1` 时才允许 Mock 产物空跑测试流程。

```bash
curl -X POST http://127.0.0.1:8000/api/tasks/rpi -H "Content-Type: application/json" -d '{"goal": "给 new-agten 增加 /api/health 端点", "auto_approve": false}'
curl -X POST http://127.0.0.1:8000/api/tasks/{task_id}/approve -H "Content-Type: application/json" -d '{"approved": true, "modified_plan": "批准原计划"}'
```

核心类与事件流的关系（UML 类图）：

![RPI × 事件驱动 UML 类图](docs/images/rpi-event-driven-uml.svg)

## Harness 多数据源

服务启动后，在项目目录中运行以下命令。采集器默认直连 `http://127.0.0.1:8000/api/harness/signals`；如服务使用其他端口，在子命令前加 `--url http://127.0.0.1:8013`，也可设置 `HARNESS_API_URL`。

```bash
python harness_sensor.py message                        # 手动输入一条消息
python harness_sensor.py clipboard                      # 只读一次，输入 yes 才发送
python harness_sensor.py log ./app.log                  # 只预览符合条件的数量，不发送
python harness_sensor.py log ./app.log --send           # 提交最近 5 条符合条件的告警
python harness_sensor.py watch --clipboard             # 前台监听新复制的会议链接、待办和报错
python harness_sensor.py watch --log ./app.log          # 只跟踪指定日志的新告警
python harness_sensor.py watch --clipboard --log ./app.log --interval 3
```

`watch` 默认不开启，不会随 Web 服务启动。需要在交互终端输入 `yes`，按 `Ctrl+C` 停止；默认每 3 秒检查一次，短暂出现的剪贴板内容可能被跳过。不回填启动时的剪贴板或日志；日志只读明确指定的单个 UTF-8 文件，等到一整行写完才上报，不扫描目录。单次 `log` 命令仍只读取末尾 64 KiB，默认最多选 5 条完整告警行。剪贴板需要 Python 带 Tk 且可访问桌面。

信号只发送到本机回环地址，保存在 Harness 工作台，不进入 Harness 的模型摘要或反馈学习。采集器不会把原文打印到终端；会拦截部分常见密码、密钥和令牌，但不能识别所有敏感信息。私密会议邀请、客户日志等不适合自动转存。连接失败时最多在内存中保留 40 条待发信号并重试，退出后不保留未确认队列。

其他本机程序可向 `POST /api/harness/signals` 发送 JSON，例如 `{"source":"my_program","modality":"system","event_type":"job_completed","content":"离线任务完成","priority":1,"event_id":"job-123"}`。重试请复用稳定的 `event_id`；`signalStored: true` 表示已保存，`duplicate: true` 表示接口判定为重复。这个接口用于本机集成，不应把未经鉴权的入口直接暴露给公网。邮件、日历尚未接入；飞书私聊控制使用下面的独立网关。

## 飞书本人私聊控制

网关默认关闭，使用飞书自建应用的 WebSocket 长连接，不需要公网回调或暴露本机 API。首版仅支持 SQLite 队列，复用同一个独立 Worker 和 Harness 工作台，不监听群聊或历史消息。

1. 在[飞书开放平台](https://open.feishu.cn/document/develop-an-echo-bot/faq?lang=zh-CN)创建企业自建应用，开启机器人能力，把应用可用范围限制为本人。权限仅需要 `im:message.p2p_msg:readonly` 与 `im:message:send_as_bot`。
2. 安装可选依赖 `python -m pip install lark-oapi`。在本机环境变量或未跟踪的 `.env` 中配置 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_OWNER_OPEN_ID` 和 `FEISHU_GATEWAY_ENABLED=1`。`open_id` 必须是该自建应用下的本人标识；不同应用的 `open_id` 不能混用，也不要把 App Secret 贴到聊天或提交到 Git。
3. 在项目目录启动 `python feishu_gateway.py`，在应用后台保存长连接方式并订阅 `im.message.receive_v1`，按后台流程发布使配置生效。网关、Web 和 Worker 必须使用同一个 `TASK_DB_PATH` 和 `HARNESS_DB_PATH`；确认 Worker 已运行，不需要重复启动。若服务启动时用命令行环境变量指定了数据库，网关也要继承相同配置。
4. 私聊机器人发 `帮助`，然后用一条非敏感主题做验证。

| 指令 | 作用 |
| --- | --- |
| `运行 记忆总结 项目A` | 启动现有 Harness 记忆总结任务 |
| `运行 事件简报 项目A` | 启动现有 Harness 事件简报任务 |
| `查看待跟进事项` | 只读预览最多 10 条开放事项，按截止时间排序，仅回复标题和截止时间，不包含备注 |
| `进度 <任务ID>` | 查看这个私聊创建的任务及结果预览 |
| `取消 <任务ID>` | 取消排队任务，或请求正在执行的任务在检查点停止 |

只接受配置的本人账号私发的文本消息；不能查询或取消其他会话、Web 端创建的任务，也不提供任意工具或终端执行。回执写入同一个 SQLite 库后再发送，失败最多尝试六次；飞书回复去重窗口为一小时，长时间离线后的回执不是严格只发一次。失败或预览截断时在本地工作台查看完整结果。启用即允许白名单任务的结果预览发回该飞书私聊；不要用于不应传到飞书的敏感资料。

### 在飞书私聊里直接提问

保持本机 Chat API 运行，设置 `FEISHU_CHAT_ENABLED=1`、`FEISHU_SYNC_DM_TEXT=0`，然后重启飞书网关。网关仅请求 `127.0.0.1`，默认端口为 `8000`（可用 `FEISHU_CHAT_PORT` 修改）。给机器人发「南宁有什么好吃的？」即可提问，普通问答串行处理；发送「帮助」仍可查看原有任务指令。

问答只接收配置的本人私聊文字，独立于网页聊天，不同步到 Harness 事件列表。普通问答复用 Chat 已配置的模型与有限的查询工具（计算、时间、单位换算、天气、网页搜索）；若模型或搜索使用外部服务，相关消息上下文或搜索词可能发往这些服务。默认不访问本地文件、不运行命令或工作流、不调用 MCP；需要咨询本机项目文件时按下面「本地项目文件只读咨询」显式开启。请勿发送密钥或其他敏感内容。

### 本地项目文件只读咨询

设置 `FEISHU_FS_ENABLED=1` 并重启本机 Chat API（工具白名单在服务启动时确定），飞书问答即可用三个只读工具咨询 `FEISHU_FS_ROOT`（默认 `new-agten` 项目目录，本仓库已设为 `D:/langai/new-agten`）下的内容：

- `feishu_list_files`：列出目录结构（相对路径）
- `feishu_read_file`：读取指定文本文件（最多 512KB、正文截取前 12000 字符）
- `feishu_search_files`：按关键词在文本文件中检索片段

只允许相对路径与文本类扩展名；拒绝 `..` 路径遍历、绝对路径、隐藏文件、符号链接越界，以及 `.env*`、`*.key`/`*.pem`、`data/`、`node_modules/`、`.git/`、`outputs/`、`dist/`、`*.sqlite3`/`*.db`/`*.bin` 等敏感或二进制内容；返回正文与搜索片段还会对常见密钥模式做 `[REDACTED]` 脱敏。仅限读取，不提供任何写入、删除或命令执行。该能力只挂在 `feishu-chat` 技能上，不改变网页聊天的工具集。

### 把飞书私聊文本同步到 Harness

在网关的本机配置中额外设置 `FEISHU_SYNC_DM_TEXT=1` 并重启网关。本人之后发给机器人的普通文本会进入 Harness 工作台的事件列表，来源为 `feishu`。例如发「明天跟进项目A」，可以由现有本地规则生成跟进事项。普通文本不自动回复，命令及命令回复不会入库为 Harness 对话事件。

只接新收到的私聊文本，不回填历史，不读取群聊、其他联系人对话或附件，不同步网页聊天会话。消息正文按飞书消息 ID 去重：重复投递只入库一次，但主动发送两条相同文本会保留两条。同步失败会退避重试，停用后暂停同步，不删除已存记录；积压超过上限会回复提示重发。成功导入后清空队列里的临时正文，正式记录仍在本机 Harness 库。包含飞书事件的批次只做本地摘要；由该类事件产生的提醒反馈不用于模型学习。Harness 工作台仍应限制为本人可访问。

### 群聊问答（白名单 + 仅 @机器人）

默认关闭，只做问答，不开放任何任务控制指令。开启步骤：

1. 在飞书开放平台为自建应用追加免审权限 `im:message.group_at_msg:readonly`（接收群聊中 @机器人 的消息事件），事件订阅仍为长连接 + `im.message.receive_v1`，保存并发布新版本；把机器人拉进目标群。
2. 取得三项标识（见下「如何查群聊标识」），在本机 `.env` 配置 `FEISHU_GROUP_ENABLED=1`、`FEISHU_CHAT_ENABLED=1`、`FEISHU_SYNC_DM_TEXT=0`，以及 `FEISHU_BOT_OPEN_ID`（群事件 `message.mentions[].id.open_id` 中的机器人 open_id）、`FEISHU_GROUP_CHAT_IDS`（允许的群 `oc_...`，逗号分隔）、`FEISHU_GROUP_ALLOWED_SENDERS`（允许的群成员 `ou_...`，逗号分隔）。三者缺一不可，标识格式非法会直接拒绝启动。
3. 重启 `python feishu_gateway.py`，在白名单群内 @机器人 提问验证；回执会 @ 提问人，发「帮助」查看群聊说明。

#### 如何查群聊标识

最省事、零额外权限：启动网关后在目标群里 @机器人 随便发一句（即使白名单未配置、消息被拒也没关系），`data/feishu_gateway.log` 会打印一行「群聊事件诊断」，只含 ID、不含正文：

```
群聊事件诊断：chat_id=oc_xxx sender_open_id=ou_yyy mention_open_ids=['ou_zzz']
```

- `chat_id` → `FEISHU_GROUP_CHAT_IDS`
- `sender_open_id` → `FEISHU_GROUP_ALLOWED_SENDERS`（每个允许触发的成员各 @ 一次即可收集）
- `mention_open_ids` 中与机器人对应的那个 → `FEISHU_BOT_OPEN_ID`

注意：`FEISHU_BOT_OPEN_ID` 必须取自群事件 `mentions[].id.open_id`（机器人在群消息里的用户身份标识），**不要**用 `/open-apis/bot/v3/info` 返回的 open_id（那是应用身份标识，两者可能不同，会导致 @ 校验全部失败）。若想用 API 批量查群与成员，可额外开通 `im:chat:read` 等群信息权限后调用 `GET /open-apis/im/v1/chats`、`GET /open-apis/im/v1/chats/{chat_id}/members`。

群聊消息必须同时满足：同一自建应用、群在白名单内、发送者在白名单内、`message.mentions` 含本机器人、文本私聊时效与长度校验。文本中的 `@` 占位符会被剥离后再送入本机 `/api/chat`。群聊不执行 `运行`/`进度`/`取消` 等控制指令，不导入 Harness 事件列表，不回填历史消息，也不接收非 @ 的群消息；每个群按「群 + 发送者」隔离对话会话，每群最多排队 3 条、所有群合计最多 30 条，与私聊问答的 3 条配额互不挤占。群聊回复对群内所有人可见，请勿发送敏感资料；若需收群内全部消息，属于敏感权限，不在本方案范围内。

## 工作流模型额度

工作流的 `max_total_tokens` 大于 0 时，内置模型调用会根据完整输入（含工具定义和返回内容）保守估算 token，并给并发调用预留额度、限制单次输出。成功后按服务商返回的用量结算；超时或缺少用量时保守保留预留额。额度不足时不会发出新请求，也不会回退到普通模型回答。`max_total_tokens: 0` 表示不限制总额。

这是单次工作流的 token 预算，不是货币账单上限。输入估算和服务商计费可能不同；绕过内置模型客户端的自定义 runner 只能在返回后统计用量。

## 统一进化总控

- `python evolution.py status`：查看 Prompt、RDM 和 Workflow 三档的有效版本、父版本与最近一次晋升/回滚。
- `python evolution.py loop --target rdm`：只运行 RDM；`python evolution.py loop --target all --workflow-report path/to/report.json` 按 Prompt → RDM → Workflow 运行。也可用 `--workflow-cases path/to/cases.json --workflow-evaluator module:function` 生成新 GA 结果；评估器必须是本地可信模块，返回含分数、实际成本和工作流执行结果的记录。缺少 Workflow 输入时不启动全量循环。定时任务可配置 `EVOLUTION_WORKFLOW_REPORT`，或同时配置 `EVOLUTION_WORKFLOW_CASES` 和 `EVOLUTION_WORKFLOW_EVALUATOR`。
- `python evolution.py runs`：查看最近 20 次全量进化的批次编号 `runId`、更新前后的版本和执行结果。记录默认保存在 `data/evolution_runs/`（与 `EVOLUTION_LOCK_PATH` 同目录）。
- `python evolution.py rollback --target all --run <runId>`：将该批次改动的生效配置恢复到运行前。先核对三层当前配置；有后续变更或进程在记录结果前被强制终止时，如无法确认归属则拒绝覆盖。恢复逐层写入，并记录进度；因临时 I/O 错误中断后可重试同一条命令。不同层不共享一个原子提交，运行中可能短暂看到混合版本。此命令只撤销配置，不撤销已经执行的任务。
- `python evolution.py rollback --target workflow --profile eco --to 1`：仅回滚指定档位；省略版本使用历史版本。Prompt、RDM 可用 `--to base` 停用覆盖层。
- 三层沿用原数据目录，统一使用 `active_overlay.json`、`versions/` 和 `audit.jsonl`。Workflow 候选在隔离的临时仓库激活并跑 `test_workflow.py`；失败只回滚临时仓库，生产版不变；通过后一次原子替换发布档位清单。

## 项目结构

```
./
  app.py                # FastAPI 应用与入口
  routers/              # 事件、Harness、任务、知识库、反馈等 HTTP 接口
    events.py           # 统一 SSE 订阅与游标补发
    harness.py          # Harness 路由入口
    tasks.py            # 持久化后台任务 API
  chat_service.py       # 对话请求、流与会话持久化
  chat_session.py       # 模型调用与技能上下文
  chat_orchestrator.py  # 决策、工具调用与对话编排
  thread_state.py       # 多会话短期记忆
  deepseek.py           # OpenAI 兼容模型客户端
  stream/               # NDJSON 协议与流生命周期
  event_bus.py          # SQLite WAL Outbox、事件游标与订阅
  harness.py            # 信号处理、分流、提醒与待跟进事项
  harness_sensor.py     # 本地剪贴板、待办和日志采集器
  harness_replay.py     # Harness 回放
  feishu_gateway.py     # 飞书本人私聊入口（默认关闭）
  feishu_store.py       # 网关待处理消息与回执存储
  task_queue.py         # 任务状态、领取、心跳与检查点
  broker.py             # SQLite / ARQ 任务分发抽象
  worker.py             # 独立后台任务执行进程
  rdm.py                # 系统 1 决策树
  rdm_semantic.py       # 本地语义路由辅助
  rdm_store.py          # RDM 有效规则与历史版本
  rdm_improve.py        # RDM 进化流程
  evolution.py          # Prompt / RDM / Workflow 统一进化与回滚
  evolution_base.py     # 配置存储、快照和审计基础
  prompt_ga.py          # Prompt 候选生成与评估
  workflow_engine.py    # 工作流执行与额度控制
  workflow.json         # 基础工作流配置
  workflow_improve.py   # 工作流候选回归与发布
  skill_registry.py     # 技能注册和路由
  tool_registry.py      # 工具注册
  tool_runtime.py       # 工具执行
  tools/                # 计算、天气、网页查询、Harness 控制等实现
  knowledge_base.py     # 知识库管理
  kb_qa.py              # 知识库问答
  web_fallback.py       # 知识库联网兜底
  sqlite_store.py       # 会话等 SQLite 持久化
  frontend/             # React / TypeScript / Vite 前端源码
    src/App.tsx         # 页面入口与视图编排
    src/components/     # 聊天、Harness 工作台等界面
    src/hooks/          # 会话和聊天流状态
  static/
    dist/               # 前端构建产物（非源码）
    harness.html        # 独立 Harness 工作台
    harness-demo.html   # Harness 回放演示
    system-events.js    # 工作台复用的 SSE 客户端
  test_*.py             # 后端和集成回归测试
  docs/                 # 设计与版本说明
  requirements.txt      # Python 依赖
  .env.example          # 环境变量示例
  README.md
```

## API 接口

### POST /api/chat

发送聊天消息，返回 NDJSON 流。

**请求体：**
```json
{
  "messages": [
    {"role": "user", "content": "1+2等于多少"}
  ],
  "skill": "utility-skill"
}
```

**响应：** NDJSON 流，每行一个 JSON chunk：

```json
{"type":"start","messageId":"..."}
{"type":"tool_call","toolCallId":"...","toolName":"calculator","toolArgs":{"expression":"1+2"}}
{"type":"tool_result","toolCallId":"...","toolName":"calculator","toolResult":"...","isValid":true}
{"type":"text","content":"1+2=3"}
{"type":"done"}
```

### GET /api/health

健康检查。

## 项目结构

根目录只保留核心运行服务；测试与脚本分别归入 `tests/`、`scripts/`，`pytest.ini` 支持一键全量回归。

```
new-agten/
├── app.py                    # FastAPI 入口（路由聚合 + 静态资源）
├── chat_orchestrator.py      # 聊天编排：RDM 快路径 → system2 → 工具循环
├── chat_service.py           # NDJSON 流式聊天服务
├── chat_session.py           # 会话状态与模型调用
├── task_queue.py             # 后台任务队列 + SQLite WAL outbox（event_bus 实例所在）
├── event_bus.py              # system_events 事件总线（SSE 增量推送）
├── event_sourcing.py         # 事件溯源
├── worker.py                 # 独立 worker 进程（长任务执行）
├── rpi_worker_task.py        # RPI 三阶段长任务（Research → Plan → 审批门 → Implement）
├── approval_gate.py         # 高危执行动作门禁：风险分级 + 快照备份 + 跨进程审批
├── turn_hooks.py             # 工具调用钩子链（audit / high_risk_gate / syntax_check…）
├── rpc_channel.py            # RPC 通道
├── feishu_gateway.py         # 飞书本人私聊网关（回执 / 文本同步 / 私聊问答）
├── coach_agent.py           # 渐进陪练教练
├── evolution.py              # 受控自我改进总控 CLI
├── evolution_base.py         # 进化底座（原子写 / 锁）
├── workflow_engine.py        # 受限工作流执行引擎
├── workflow_store.py         # 工作流存储（版本化 + 回滚）
├── workflow_improve.py       # Pareto 搜索 +门禁晋升
├── rdm.py / rdm_store.py     # 递归决策模型 + 配置存储
├── rdm_ga.py / rdm_improve.py / rdm_regress.py   # RDM 调参闭环
├── rdm_semantic.py / slot_extract.py             # 端侧语义层与槽位抽取
├── wiki_recall.py            # 个人 Wiki 召回（system2 提示尾部注入）
├── rag_eval.py / lc_rag.py / kb_qa.py           # RAG 评测与检索
├── knowledge_base.py / chroma_store.py / embedding.py   # 向量库与嵌入
├── sqlite_store.py / feishu_store.py / prompt_store.py # 各存储域
├── harness.py / harness_replay.py / harness_sensor.py  # Harness 工作台与回放
├── agent_runtime.py / tool_runtime.py / tool_registry.py  # Agent 与工具运行时
├── interrupt_stack.py / thread_state.py          # 插话栈与会话线程状态
├── mcp_client.py / mcp_loader.py                  # MCP 客户端
├── deepseek.py / llm 相关                         # LLM 接入
├── validators.py / web_fallback.py                # 校验与兜底
├── config.py / database.py / main.py             # 基础设施
│
├── tests/                    # 32 个测试（pytest 一键回归：python -m pytest）
│   ├── conftest.py           # 自执行脚本兼容层 + 需服务脚本排除
│   ├── test_approval_gate.py # 高危门禁单元测试
│   ├── test_evolution.py      # 进化晋升/回滚（subprocess CLI 回归）
│   ├── test_wiki_recall.py / test_rdm_*.py       # 召回与 RDM 族
│   └── …                     # 其余 test_*.py（单元 + 需服务的 e2e 脚本）
│
├── scripts/                  # 基准与演示（不入回归链路）
│   ├── benchmark_harness_phase2.py / benchmark_rdm_train.py / benchmark_wiki_train.py
│   └── demo_run.py / rdm_demo.py / rdm_open_compare.py / run_final_test.py
│
├── docs/                     # 设计文档与版本方案（images/ 含 RPI UML 图）
├── data/                     # SQLite 库、快照（approval_gate 备份）、评测战报
├── frontend/                 # React/Vite 前端（构建产物输出到 static/dist）
└── static/                  # 静态资源（harness.html、tool-approval.js 等）
```

一键回归：

```bash
python -m pytest        # pytest.ini 已配置 pythonpath=. + testpaths=tests
```

## License

MIT
