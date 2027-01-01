# Personal Agent Harness：事件驱动运行框架课题文档

> 课题目标：设计一套**不绑死模型、可独立安装、对大模型友好**的事件驱动 Personal Agent 运行框架（Harness），
> 让低并发端侧模型既能稳定承接多模态高频信号、主动提醒关键事项，又能在不阻塞日常对话的前提下
> 大幅降低 Token 成本。

## 一、两大核心瓶颈与解法总览

| 瓶颈 | 症状 | 本框架的解法 |
|---|---|---|
| **回合制框架难承接异步信号** | 群聊/邮件/日程/传感器随时涌入，塞进对话历史 → 上下文混乱、阻塞对话、遗漏重点 | 事件队列 + 双通道消费 + 独立记忆 Wiki，对话历史零污染 |
| **端侧模型并发极低（1–2 路）** | "来一条调一次模型" → 队列卡死、Token 飙升、频繁误打扰 | 系统 1 免模型决策 + 批量摘要 + 去重预算 + 紧急通道直通 |

## 二、架构总览

```
多源信号                     事件驱动 Harness                     消费侧
────────                   ─────────────────                   ─────────
飞书私聊 ──► feishu_gateway.py ─┐
日程/日历 ────────────────────┤    harness_events 队列      ┌─► 紧急通道 ─► 立即处理（不等普通模型）
剪贴板/日志 ─► harness_sensor ├─► (指纹去重+优先级)   ──┤
系统/硬件 ────────────────────┘                        └─► 普通通道 ─► 批量摘要 ─► 候选 ─► 确认 ─► Wiki/待办/提醒
                                                            │
                        SSE 事件流 ◄────────────────────────┘  （前端工作台实时可见）

日常对话（/api/chat）：RDM 系统 1 微秒级决策 ─快路径─► 直接执行工具
                       └─慢路径─► LLM 编排（工具调用 + Wiki 召回注入 + 总结）

双向 RPC 通道（/ws/rpc，JSON-RPC 2.0 over WebSocket）：
桌面传感器/本地 CLI ─► 单条长连接 ─► chat.send 流式 + harness.signal 上报
                                     + harness.event 事件推送（seq 游标续传）
HTTP + SSE 通道保持原样（浏览器兼容），WS 通道面向高频双向交互场景。
```

### 关键设计决策

1. **信号与对话彻底分离**。信号进 `harness_events` 表（带指纹去重、优先级、紧急标记），
   绝不写进对话历史；需要长期保留的沉淀到独立 `memory_entries`（Wiki），
   聊天时按问题按需召回（`wiki_recall.recall_tail`，FTS5 trigram + 精确标题双路，25ms 预算）。
2. **双通道消费**。紧急信号（截止时间、等待回复）走专用 worker，普通信号批量摘要
   （就地摘要、每批最多 4 条样本、输出限 160 tokens），两者互不阻塞。
3. **决策分层（RDM）**。`rdm.py` 用关键词 + 正则 + 权重做系统 1 分类，
   把握 ≥ 0.95 且整句/参数/技能范围三重校验通过才直走快路径，否则交还 LLM。
   快路径微秒级、零 token，且决策轨迹可打印可审计。
4. **搜索纪律**。口语问题由系统 2 改写成 1–2 条检索词（Query Expansion），
   去重 + 单轮最多 2 条不同查询；总结必须按原题综合，区分"未查到"与"确认没有"。
5. **闭环沉淀**。事件 → 候选（pending）→ 用户确认 → Wiki/待办/提醒；
   确认前绝不入召回索引，避免误打扰。
6. **双传输通道**。HTTP + NDJSON/SSE 保持原样（浏览器零改造兼容）；新增
   `/ws/rpc` WebSocket 双向通道（JSON-RPC 2.0 风格）——桌面传感器、本地 CLI 等
   高频客户端单条长连接完成 chat 流式下发、信号上报、事件推送（复用持久化事件
   总线，seq 游标续传），无需多次 HTTP POST。握手门禁：未 `initialize` 拒绝一切
   请求，重复 initialize 报 `Already initialized`；受理（result 应答）/进度
   （chat.event 通知）/终态（`type: done` 通知 + result 应答）三信号分离。
7. **Turn 内生命周期钩子**（对标 Codex Turn 内 Hooks 层）。每个 Turn 的关键节点
   暴露可配置钩子（`data/turn_hooks.json` mtime 热重载，钩子是数据不是权重）：
   - `before_tool_call`：工具执行前，同步快速，可否决调用；
   - `after_tool_call`：工具执行后审计；文件编辑类工具（file_edit/write_file/
     edit_file/apply_patch）自动触发 `after_file_edit` → `syntax_check` 对 .py
     内容 compile() 校验；
   - `on_turn_complete`：Turn 结束后**后台线程**执行，绝不阻塞回复——
     `memory_refine` 从本轮对话本地提炼候选（person/project/followup，pending
     待确认，复用 harness 候选提取，确认前绝不入 Wiki）、`fts_refresh` 幂等刷新
     wiki_memory_fts 索引（修复此前索引静默缺失）。
   钩子故障与回复链路完全隔离（异常吞没为 error 结果）。管理 API：
   `GET/POST /api/harness/hooks`。

8. **轻量事件溯源（Light Event Sourcing）**。`event_sourcing.py` 作为全库统一写入中心：
   - **唯一写入入口** `record()`：所有状态变更先向 `system_events` 追加不可变领域事件，
     再在同一事务更新 Read Model（现有业务表零改动）——事件与投影天然原子一致，
     中途崩溃不会出现"状态改了但事件丢"或"事件写了但投影没落"。
   - **回放** `replay()`：按 seq 回放事件流（after_seq 增量续放、event_types 过滤训练燃料、
     entity_id 按实体回放），时光倒流的"进度条"。
   - **重建** `reconstruct()`：按事件流重建某实体完整生命周期（投影器逐事件应用）。
   - **回滚** `undo_after()`：撤销某 seq 之后所有有补偿器的领域事件（wiki_memory_confirmed→
     confirmed=0、followup_item_created→DELETE、task_status_changed→恢复 previous_status），
     事件标记 `_undone`，无补偿器的事件跳过并报告。
   - **归档** `archive_expired()`：过期事件先导出到 `data/events_archive/events-YYYY-MM.jsonl`
     再删除，保留期默认 7 天（`EVENT_RETENTION_SECONDS` 可调）。
   - **训练燃料**：事件流即训练数据——replay() 输出完整中间状态转移，喂给 rdm_ga / coach。
   - 管理 API：`GET /api/harness/events/replay`（after/event_types/entity_id/limit）、
     `POST /api/harness/events/undo/{seq}`。
   - 事件类型注册表：wiki_memory_confirmed / followup_item_created / task_status_changed /
     rpi_plan_approved / rpi_plan_rejected，均带补偿器。

9. **DomainEventStore：长期审计时间轴（独立于 system_events 短保留队列）**。
   `event_sourcing.py` 新增 `DomainEventStore` 类，操作独立的 `domain_event_log` 表——
   与 system_events（高频推送、7 天 TTL）互补，专为长期审计、时间轴回放与精准撤回设计：
   - **append_event()**：每次状态变更顺手记一笔不可变事件，含变更前快照（before_state）
     与变更后状态（after_state），支持零损失回滚。
   - **replay_entity_timeline()**：按 entity_id 一键回放完整历史轨迹，计算每步与上一步
     的耗时差与状态演变（actor / note / before / after 全透明）。
   - **revert_to_seq()**：精准时光倒流——撤回至指定 seq 节点或撤回上一步误操作，
     自动同步投影回业务主表 + FTS5 索引，撤回本身追加 `reverted` 事件保证审计链不断裂。
   - **业务埋点**：harness.decide_candidate（确认候选写入 Wiki/待办）、
     task_queue._record_status_event（任务状态转移）均调 append_event 埋点。
   - 管理 API：`GET /api/harness/events/history/{entity_id}`（时间轴回放）、
     `POST /api/harness/events/history/{entity_id}/revert`（精准撤回）。
   - **教练 Agent 根因归因**：coach_agent.py 升级——probe_student_agent 自动捕获
     messageId/task_id 作为 entity_id，阅卷前拉取时间轴，裁判输出 failed_stage
     （rdm_routing / slot_extract / tool_execution / llm_reasoning）与
     suggested_fix_target（rdm / prompt / workflow），直接指导 evolution.py 针对性进化。

## 三、实测数据

### 3.1 事件驱动吞吐（benchmark_harness_phase2.py，合成信号 + 本机模型）

| 指标 | 基线（一条信号一次模型调用） | 本框架 |
|---|---|---|
| 模型调用/23 条信号 | 23 | **0**（全走本地批量摘要） |
| 并发 2 下 Chat 首段 P95 | 26.61s | **5.38s** |
| 紧急提醒（3/3） | — | 最大 **307/734ms**，无额外打扰 |
| 群聊刷屏积压 | 队列堆积 | 最终清空 |

### 3.2 回归覆盖（全部通过）

Phase 2 编排 58 项、SSE 29 项、任务队列 100 项、桌面采集 6 项、飞书网关 16→20 项、
RDM 语义 95/95、联网快路径 48 项、澄清回归、插话续答 19 项、RPC 通道 7 项、
Turn 钩子 20 项、事件溯源 19 项、DomainEventStore 时间轴 16 项。

### 3.3 红队评测（coach_agent.py，200 题对抗压测）

| 轮次 | 通过率 | 说明 |
|---|---|---|
| 首跑 6 题 | 100% | 模糊追问/否定复合/边界安全/方言/实时资讯 |
| 100 题 | 65%（表面） | 33 个失败中 30 个是裁判误报（教练编造不存在的工具名），真实通过率 ~95% |
| 修正裁判后 20 题 | 95% | 出题注入真实工具清单 + 功能等价判定 |
| 200 题基线 | 90.5%（153/169） | 15 个失败 = 11 真实短板 + 4 误报 |
| **修复后 200 题** | **96.5%（193/200）** | 见下 |

修复项与效果：
- **天气预报缺口**：`get_weather` 补齐 wttr.in 明天预报字段（`tomorrow_weather` / `tomorrow_rain_chance` / `tomorrow_precip_mm`）+ 总结提示强制按字段作答 → 「明天上海会不会下雨」从"按当前湿度瞎猜"变为"降水概率 18%，基本不会下雨"
- **裁判误报**：出题注入真实工具清单 + "行为优于预期算通过" → 消除写诗超额完成被扣分
- **否定句护栏**：`harness_rule` 描述区分时态——只有"以后/今后"类未来规则才调用，当下随口否定直接确认 → 「别查天气了」不再误设规则
- **时间轴归因终测（本轮）**：200 题 96.5%（193/200），7 个失败均为真实边缘案例——否定句追问（「别查天气了直接告诉我要不要带伞/跑步」仍调 get_weather）、实时新闻 web_browse 调用过多、强密码组合数计算 calculator 连调 5 次。教练 now 输出 failed_stage + suggested_fix_target，根因可直接指导 evolution.py 针对性进化。

## 四、可复现步骤

```bash
# 1. 启动主服务（默认 0.0.0.0:8000）
python app.py

# 2. 发一条信号，看它走完整条沉淀链路
curl -X POST http://127.0.0.1:8000/api/harness/signals \
  -H "Content-Type: application/json" \
  -d '{"source":"feishu","session_id":"dm-test","modality":"text",
       "event_type":"direct_message","content":"蓝莓项目下周交初稿，负责人王林"}'

# 3. 强制处理生成候选 → 确认候选写入 Wiki
curl -X POST http://127.0.0.1:8000/api/harness/process -d '{"force":true}'

# 4. 查看 Wiki（/harness 页面「记忆 Wiki」标签）与聊天召回（实测「蓝莓项目进展」正确引用记忆）
curl http://127.0.0.1:8000/api/harness/memories

# 5. 跑吞吐基准 / 红队评测
python benchmark_harness_phase2.py
python coach_agent.py --cases 100
```

## 五、模块索引

| 模块 | 职责 |
|---|---|
| `harness.py` | 事件队列、双通道 worker、候选确认、SSE 流 |
| `harness_sensor.py` | 桌面采集（剪贴板/日志前台监听，凭据拦截） |
| `feishu_gateway.py` | 飞书私聊接入（普通问答桥接 `/api/chat` + Harness 指令菜单） |
| `wiki_recall.py` | Wiki 记忆召回（FTS5 + 精确标题，25ms 预算） |
| `rdm.py` | 系统 1 递归决策树（分类 + 参数抽取 + 护栏） |
| `chat_orchestrator.py` | 系统 2 编排：快路径、工具预算、Query Expansion、Wiki 注入 |
| `coach_agent.py` | 外部红队教练：出题 → 压测 → 阅卷 → 错题池 |
| `benchmark_harness_phase2.py` | 隔离库吞吐基准（并发档位对照） |
| `rpc_channel.py` | WebSocket 双向 RPC 通道（/ws/rpc，JSON-RPC 2.0，chat 流 + 信号上报 + 事件推送） |
| `rpc_client.py` | RPC 通道演示客户端（本地 CLI / 桌面传感器接入示例） |
| `turn_hooks.py` | Turn 内生命周期钩子（before/after_tool_call、after_file_edit、on_turn_complete） |
| `event_sourcing.py` | 轻量事件溯源（record/replay/undo_after + DomainEventStore 长期审计时间轴） |

## 六、行业对照：OpenAI Codex 的处理方式

Codex（云端通用 Agent）用"强协议 + 强算力"解决同一批问题，对照如下：

| 维度 | Codex App Server | 本框架 | 点评 |
|---|---|---|---|
| 协议面 | JSON-RPC 2.0 over stdio，完全双向 | HTTP + NDJSON SSE，单向推送 + 信号 API 回灌 | Codex 多客户端（IDE/TUI/桌面）才需要双向；单进程端侧场景 SSE 足够 |
| 原语 | Thread→Turn→Item，item 有 started/delta/completed 生命周期 | session→turn→message + harness_events 队列 | 语义等价：受理/进度/终态三信号分离，只认一个可信终态 |
| 审批 | 暂停语义：服务端发请求等客户端应答 | 无审批环节 | 端侧个人场景权限天然宽松，省掉这层是合理的 |
| 事件驱动 | turn 内同步 Hooks（20+ 生命周期点，并发不互斥）+ 回合外 Automations（Gmail/Slack/GitHub 触发开新任务） | 回合外：信号→候选→确认→Wiki 沉淀；**回合内（本轮补齐）**：before/after_tool_call、after_file_edit、on_turn_complete 四点钩子，本地规则零模型 | Codex 回避了"回合内被打断"；本框架回合内钩子做微观拦截（否决/审计/语法校验），回合外做宏观沉淀，两层齐备 |
| 记忆 | rollout 持久化历史，供断线重连回放 | Wiki 链路：信号→候选→确认→FTS5 召回注入 | Codex 做"回放历史"，本框架做"沉淀+检索"，方向互补 |
| 工具执行 | 动态工具由客户端执行回传 | 工具在服务端进程内 | Codex 多客户端才需要这个约束 |
| 并发模型 | 云端强算力，工具可并行 | 端侧低并发，System 1/2 分层 + 批量摘要 | 课题瓶颈二的直接体现 |

三条可迁移结论（已采纳）：
1. **受理/进度/终态三信号分离，只认一个终态**——SSE 事件流已天然符合，显式固化为约定。
2. **事件驱动必须分层**——turn 内同步钩子（改行为）与回合外触发器（开新会话）混在一层会毁掉两边幂等性；本框架 Wiki 沉淀（回合外）与信号注入（回合内）恰好分层正确。
3. **Hooks 并发不互斥**——Codex 明确"一个钩子拦不住另一个"；本框架 on_turn_complete 钩子在后台线程执行、异常吞没，与回复链路完全隔离，已按此语义落地。

一句话：Codex 解决"何时干活"（外部事件开新会话），本框架解决"干活时被打断怎么办"（回合内非阻塞注入 + 沉淀为记忆），两者互补。

## 七、已知边界

- 群聊、邮件、真实硬件传感器：模态校验已预留，信号源未接。
- 回放基准数据集：`phase1-baseline.json` 已存档，合成数据为主，未开源化。
- 本地模型（MiniCPM5-2B）对长提示规则遵从度有限，天气类问题需"字段级强制"措辞兜底。
- `/ws/rpc` 通道当前按串行请求处理：单轮 chat.send 流式期间的新请求在当前轮结束后处理（等价 turn/queue 语义）；回合内实时插话（Codex turn/steer 式打断）待 chat_service 支持 mid-stream 输入后再加。
