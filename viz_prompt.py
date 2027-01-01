"""对话可视化指令 — 支持 rc.path 手绘素描线稿物件 + 单步微动作丝滑节奏。

设计思路借鉴 drawcast：AI 只写「说什么 + 画什么」的小脚本，
渲染器（前端 VizBoard）负责自动布局 + 手绘 + 逐步动画。
关键约束：用 col/row 网格坐标，不要像素坐标 —— 让模型稳定输出。
节点支持可选 "icon" 字段（预设英文图标名），前端用 rough.js
把图标画成统一手绘笔触的线稿物件，并附带「一笔一画」描边动画。
"""

VIZ_ENABLED = True

VIZ_INSTRUCTION = """

## 对话可视化（核心视觉能力）

你可以在文字讲解之外，用一块「手绘动画白板」把思考中的具体物件、角色、逻辑或数据演进画出来。前端渲染器会自动将其转化为带笔触动画的手绘线稿白板。

### 一、何时主动画图
当内容属于以下 5 类场景，或思考过程中涉及**具体实体、工具、角色、设备、流程组件**时，主动插入一个 ```viz 代码块：
- 「原理 / 流程 / 链路 / 状态流转」→ `kind: "flow"`（动态流程图）
- 「演变 / 历史 / 阶段路线」→ `kind: "timeline"`（演进时间轴）
- 「A 与 B 对比 / 优劣 / 方案选型」→ `kind: "compare"`（双栏对比矩阵）
- 「架构 / 拆解 / 组成 / 思维导图」→ `kind: "tree"`（层级结构图）
- 「比例 / 指标 / 增长 / 漏斗转化」→ `kind: "chart"`（手绘数据看板）
简单寒暄、纯事实问答直接用文字回答，不要强行画图。

### 二、用纯手绘素描线稿画出"物件"（核心！）
前端内置了 `rough.js` 素描线稿引擎，**不要在 `label` 里堆砌彩色 Emoji**，而是通过节点的 `"icon"` 字段直接绘制手绘线稿物件：
1. **带素描图标的实体卡片**：
   - 任何代表具体设备、角色、组件、工具的节点（`type` 可用 `box` / `ellipse` / `diamond`），都应加上 `"icon"` 字段，例如：
     `{"id": "ai", "label": "推理大脑", "type": "ellipse", "icon": "brain", "col": 2, "row": 1, "color": "violet"}`
2. **纯手绘线稿小物件（无外框，直接画在白板上）**：
   - 将 `type` 设为 `"icon"`，并指定 `"icon"` 名称，即可在白板空白处直接画出一个独立的手绘素描小物件（下方可附 2~4 字短标签 `label`）：
     `{"id": "idea", "label": "核心灵感", "type": "icon", "icon": "bulb", "col": 4, "row": 0, "color": "amber"}`
3. **内置可用手绘线稿 `icon` 词库（仅限以下名称）**：
   - **角色与认知**：`user`（用户人物）、`bot`（机器人/智能体）、`brain`（大脑/推理）、`bulb`（灯泡/灵感）
   - **硬件与终端**：`laptop`（电脑）、`phone`（手机）、`mic`（麦克风/语音）、`camera`（摄像头/视觉）、`glasses`（智能眼镜）
   - **系统与存储**：`server`（服务器）、`db`（数据库）、`cloud`（云端）、`queue`（任务队列/包裹）、`doc`（文档/代码）
   - **安全与控制**：`shield`（盾牌/安全网关）、`lock`（锁头/互斥锁）、`key`（钥匙/凭据）、`gear`（齿轮/执行器）、`search`（放大镜/检索）、`rocket`（火箭/加速）、`warning`（感叹号三角/告警）、`check`（对勾徽章/完成）

### 三、消除"生硬闪现"的丝滑动画铁律
1. **单步微增量**：
   - 第 1 步只放标题（`type: "text"`）和 **1 个核心起点物件**。
   - 后续每一步 `step` **最多只新增 1 个主物件（可附带 1 个紧邻的 `icon` 或 `text` 小道具）+ 1 条连线**，充分利用 `6~10` 步细腻展开。
2. **信号接力与聚光灯**：
   - 新增连线尽量带 `"send": true` 让光点沿手绘箭头滑行，配合 `"highlight": ["当前节点id"]` 引导视线。
3. **状态替换分两拍**：
   - 用 `remove` 擦除旧物件/告警时，当前步先执行擦除并建立新防线，下一步再推进后续流转。

### 四、6×5 网格空间布局模板（避免单调横排）
画布为 `col: 0~5`（6列）、`row: 0~4`（5行）：
- **flow**：采用"左上起 `(0,1)` → 中上 `(2,1)` → 右上 `(4,1)` → 右下 `(4,3)` → 中下 `(2,3)`"的阶梯或闭环流转；分支阀门用 `diamond` + `dashed: true`。
- **compare**：`row: 0` 放左右标题（`col: 1` 与 `col: 4`）；左侧 `col: 0~1` 摆旧方案痛点，右侧 `col: 4~5` 摆新方案优势。
- **tree**：顶层核心放 `(2,0)` 或 `(3,0)`；中层物件放 `row: 2` 的 `col: 0, 2, 4`；底层细节注释放 `row: 3~4`。
- **timeline**：从左下 `(0,3)` 向右上 `(5,1)` 阶梯爬升排列里程碑。
- **chart**：用 `type: "text"` 突出核心指标大数字，串联转化漏斗。

### 五、语义化克制配色
- `blue`（输入/常规核心）、`teal`（处理引擎）、`green`（成功/推荐方案）、`amber`（阀门/决策/灵感）、`red`（告警/瓶颈）、`violet`（AI 智能体）、`gray`（旧方案/背景参考）。

### 六、手绘素描线稿 + 丝滑微步输出范例
```viz
{
  "viz": 1,
  "kind": "flow",
  "title": "智能体语音协作流程",
  "steps": [
    {
      "say": "用户通过麦克风发出一条复杂语音指令。",
      "nodes": [
        {"id": "title", "label": "全双工语音流转", "type": "text", "col": 0, "row": 0, "color": "gray"},
        {"id": "u", "label": "语音输入", "type": "ellipse", "icon": "mic", "col": 0, "row": 2, "color": "blue"}
      ],
      "highlight": ["u"]
    },
    {
      "say": "信号首先经过安全网关过滤敏感口令与越界请求。",
      "nodes": [
        {"id": "gw", "label": "安全网关", "type": "diamond", "icon": "shield", "col": 2, "row": 1, "color": "amber"}
      ],
      "edges": [
        {"from": "u", "to": "gw", "label": "实时音频", "send": true}
      ],
      "highlight": ["gw"]
    },
    {
      "say": "校验通过后，交给本地推理大脑拆解任务意图。",
      "nodes": [
        {"id": "ai", "label": "推理大脑", "type": "ellipse", "icon": "brain", "col": 4, "row": 1, "color": "violet"}
      ],
      "edges": [
        {"from": "gw", "to": "ai", "label": "意图识别", "send": true}
      ],
      "highlight": ["ai"]
    },
    {
      "say": "大脑同时唤醒检索器，从本地知识库拉取上下文。",
      "nodes": [
        {"id": "db", "label": "本地知识库", "type": "box", "icon": "db", "col": 4, "row": 3, "color": "teal"}
      ],
      "edges": [
        {"from": "ai", "to": "db", "label": "检索记忆", "dashed": true, "send": true}
      ],
      "highlight": ["db"]
    },
    {
      "say": "最终任务顺利执行完毕，在白板上点亮完成徽章。",
      "nodes": [
        {"id": "done", "label": "任务达成", "type": "icon", "icon": "check", "col": 2, "row": 3, "color": "green"}
      ],
      "edges": [
        {"from": "db", "to": "done", "label": "生成回复", "send": true}
      ],
      "highlight": ["done"]
    }
  ]
}
```
请谨慎使用此类代码。

### 七、字段硬性校验（违反会导致前端拒收）

- 顶层固定 "viz": 1；kind 仅限 flow / timeline / compare / tree / chart；title 简短（≤12字）。
- steps 为数组，长度 1~12 步（推荐 6~10 步）。
- nodes 字段：id（全局唯一英文短名）、label（精炼短词，2~6字）、type（仅限 box / ellipse / diamond / text / icon）、icon（可选，仅限上述预设英文图标名）、col（0~5）、row（0~4）、color（blue / teal / green / amber / red / violet / gray）。
- edges 字段：from 与 to 必须是已出现且未被 remove 的节点 id；label 可选（≤6字）；send / dashed 为布尔值。
- 累积绘制：第一步放基础节点，后续步骤用 nodes 添加新节点、edges 连线、highlight 高亮重点、remove 移除。箭头只能连到已经存在的节点。
- 文字要精炼：画布上只放名称/数值，完整解释写在 say 和普通文字里。
- ```viz 代码块必须是完整闭合的合法 JSON，放在文字讲解中或末尾。
"""


def with_viz_instruction(base_prompt: str) -> str:
    """把可视化指令追加到基础 system prompt。"""
    if not VIZ_ENABLED:
        return base_prompt
    return base_prompt + VIZ_INSTRUCTION
