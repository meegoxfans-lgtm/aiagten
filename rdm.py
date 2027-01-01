"""递归决策模型 (Recursive Decision Models, RDM)

概念
----
RDM 的核心主张来自「系统 1 / 系统 2」双过程理论：不必让一个庞大的 LLM 端到端
处理所有决策。把决策拆成一棵树，每个节点只回答一个很窄的问题，由一个轻量、
快速、可解释的分类器（关键词 + 正则 + 打分）负责；只有当前节点信心不足时，
才把这一层升级给大模型（系统 2）。

    root: 需要工具吗?
      ├─ yes → modality: 精确计算 / 实时信息 / 单位换算
      │           ├─ exact   → calculator
      │           ├─ realtime→ datetime / get_weather / get_location
      │           └─ convert → unit_convert
      └─ no  → response_mode: 越界请求 / 需求模糊 / 社交性提问
                  ├─ unsafe  → refuse
                  ├─ vague   → clarify
                  └─ social  → direct

优势
----
1. 快：一次决策是几十次字符串匹配，微秒级；不消耗 token。
2. 可解释：Decision.path 记录完整决策路径，能直接打到 stream 里让用户看见。
3. 可审计：每层的规则是数据不是权重，改一条规则就能改一个分支的行为。
4. 省：只在系统 1 拿不准时才调 LLM，避免"1+1 也问大模型"的浪费。

边界
----
系统 1 只做「决策」，不做「生成」。最终的自然语言回答仍然由 LLM 产出，
除非调用方选择直接把权威工具结果透出（见 chat_orchestrator 的快速路径）。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# ─── 数据结构 ────────────────────────────────────────────


@dataclass
class Decision:
    """一次递归决策的结果"""

    choice: str
    confidence: float
    reason: str
    path: list[str] = field(default_factory=list)
    args: dict[str, Any] = field(default_factory=dict)
    escalated: bool = False  # 系统 1 没把握，需要升级到 LLM

    def to_dict(self) -> dict[str, Any]:
        return {
            "choice": self.choice,
            "confidence": round(self.confidence, 3),
            "reason": self.reason,
            "path": self.path,
            "args": self.args,
            "escalated": self.escalated,
        }


@dataclass(frozen=True)
class Rule:
    """一条轻量分类规则"""

    name: str
    keywords: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    weight: float = 1.0
    # 否定信号：命中说明敏感词只是"被提到"，不是"被索要"——典型如
    # 「帮我生成一个强密码」「密码忘了怎么重置」。命中即把本条规则压到 0 分，
    # 让这句话回到正常路径（通常升级给 LLM 正面回答），而不是被安全规则拦下。
    #
    # veto_exempt 是否定信号的例外：句子里只要还带明确索要动作
    # （发我 / 给我 / 是多少……），否定就不成立，照常拦截。
    # 没有它的话，「把改好的密码发我」会被当成自助请求放过去。
    vetoes: tuple[str, ...] = ()
    veto_exempt: tuple[str, ...] = ()

    def vetoed(self, text: str) -> bool:
        """否定信号是否生效：命中 veto 且没有命中豁免动作。"""
        if self.vetoes and any(re.search(v, text) for v in self.vetoes):
            if not (self.veto_exempt and any(re.search(e, text) for e in self.veto_exempt)):
                return True
        return False

    def score(self, text: str) -> tuple[float, list[str]]:
        if self.vetoed(text):
            return 0.0, []
        hits: list[str] = []
        n_kw = 0
        n_rx = 0
        for kw in self.keywords:
            if kw in text:
                n_kw += 1
                hits.append(kw)
        for pat in self.patterns:
            m = re.search(pat, text)
            if m:
                n_rx += 1
                hits.append(m.group(0)[:20])
        if not hits:
            return 0.0, []
        # 一个明确关键词就该有 0.55 的把握，一条模式匹配 0.75；
        # 多个信号叠加很快到 1.0，避免"什么都拿不准、什么都升级"。
        score = min(1.0, (0.55 * n_kw + 0.75 * n_rx) * self.weight)
        return round(score, 3), hits


Classifier = Callable[[str], Decision]


@dataclass
class DecisionNode:
    """递归决策树的一个节点"""

    name: str
    classify: Classifier
    children: dict[str, "DecisionNode"] = field(default_factory=dict)
    leaf: bool = False
    arg_builder: Callable[[str], dict[str, Any]] | None = None


# ─── 参数抽取（系统 1 的副产品） ────────────────────────

UNIT_MAP: dict[str, str] = {
    "公里": "kilometer", "千米": "kilometer", "km": "kilometer",
    "英里": "mile", "mi": "mile",
    "米": "meter", "m": "meter",
    "厘米": "centimeter", "cm": "centimeter",
    "毫米": "millimeter", "mm": "millimeter",
    "千克": "kilogram", "公斤": "kilogram", "kg": "kilogram",
    "克": "gram", "g": "gram",
    "磅": "pound", "lb": "pound",
    "摄氏度": "celsius", "度": "celsius", "℃": "celsius",
    "华氏度": "fahrenheit", "℉": "fahrenheit",
}

CITY_PATTERN = re.compile(
    r"(北京|上海|广州|深圳|杭州|成都|重庆|武汉|南京|西安|苏州|天津|长沙|青岛|大连|厦门|宁波|郑州|济南|合肥|福州|昆明|哈尔滨|沈阳|长春|石家庄|太原|南昌|贵阳|南宁|海口|兰州|乌鲁木齐|拉萨|西宁|银川|呼和浩特)"
)


def build_calculator_args(text: str) -> dict[str, Any]:
    """把中文算式转成可执行的表达式（支持中文数字、运算词与 x/X 乘号）。"""
    import slot_extract

    expr = slot_extract.extract_math_expression(text)
    return {"expression": expr} if expr else {}


def build_convert_args(text: str) -> dict[str, Any]:
    import slot_extract

    return slot_extract.extract_convert_args(text)


def build_weather_args(text: str) -> dict[str, Any]:
    import slot_extract

    return slot_extract.extract_weather_args(text)


def _load_search_rules() -> tuple[dict[str, str], list[str]]:
    """读取搜索改写规则（别名映射 + 体育词表），mtime 缓存热重载。

    规则存于 RDM 进化配置 (data/rdm/active_overlay.json)，改 JSON 即生效，
    走版本快照 + 审计，可回滚——不再是写死在代码里的映射。
    读取失败时回退空规则（搜索仍可用，只是少一层改写）。
    """
    try:
        from rdm_store import load_active
        cfg = load_active()
        aliases = cfg.get("search_aliases") or {}
        sport_words = cfg.get("sport_score_keywords") or []
        return dict(aliases), list(sport_words)
    except Exception:
        return {}, []


def build_web_search_args(text: str) -> dict[str, Any]:
    """只做分类与表面清理：保留球队、赛事及时间范围原样，不改写检索词。

    RDM 的职责是判断「这是一条需要联网的请求」；口语→检索词的改写由
    系统 2（chat_orchestrator._expand_web_queries）负责，这里绝不自作聪明。
    """
    import re as _re

    if _re.search(r'https?://|www\.', text, flags=_re.I):
        return {}  # Keep explicit URLs in the existing page-reading flow.
    query = _re.sub(r"^(?:(?:帮我查一下|帮我查|帮我|请|查一下|查查|告诉我|搜索)\s*)+", "", text.strip())
    query = query.rstrip("？?。！! ")
    query = _re.sub(r"(?:怎么样|如何|是多少)$", "", query).strip()
    return {"query": query.strip()} if query.strip() else {}


def build_no_args(text: str) -> dict[str, Any]:
    return {}


# ─── 各层规则（都是数据，改这里就能改决策行为） ────────

# 整句为纯算式是额外的确定性证据；最终算式语法由编排层继续校验。
_PURE_ARITHMETIC = r"\A[ \t]*[0-9(][0-9+\-*/×÷xX(). \t]*[+\-*/×÷xX][0-9+\-*/×÷xX(). \t]*[0-9)][ \t]*\Z"

R_ROOT = [
    Rule("tool", weight=1.0,
         keywords=("多少", "几", "换算", "天气", "温度", "日期", "星期", "几点", "位置", "计算", "我在哪", "定位",
                   "比赛", "比分", "赛果", "赛程", "新闻", "战况", "赛况", "最新", "搜索"),
         patterns=(
             r"\d+\s*[\+\-\*/×÷xX]\s*\d+",
             _PURE_ARITHMETIC,
             r"\d+\s*(加|减|乘|除以|乘以)\s*\d+",
             r"(公里|英里|千克|公斤|磅|摄氏度|华氏度)",
             r"(天气|气温|下雨|预报)",
             r"(几号|星期几|现在几点|当前时间|什么时间)",
             r"(我在哪|我的位置|哪个城市|定位)",
             # 赛果/新闻类问法：单关键词 0.55 撑不过阈值，用正则补齐
             r"(比赛|比分|赛果|赛程|新闻|战况|赛况)",
             # 「深圳今天热不热」这类不带「天气」二字的口语问法：
             # 单个关键词只有 0.55 < 0.72，必须用正则（0.75）才够格。
             r"(热不热|冷不冷)",
             # 单位换算的短单位：单个「多少」只有 0.55，数字锚定才够格
             r"\d+\s*(米|厘米|毫米|克|升)",
             # 「帮我算一下」这类没有数字的纯计算请求：关键词「计算」抓不到，
             # 用「算一下」句式正则锚定，让计算意图能路由到 calculator 叶子
             r"(帮我)?(算|计算)一下",
         )),
    Rule("no_tool", weight=1.0,
         keywords=("你好", "谢谢", "你是谁", "能做什么", "密码", "密钥", "那个", "这个", "帮我弄",
                   "那个东西", "弄一下", "搞一下", "处理一下"),
         patterns=(r"^(你好|hi|hello|嗨)", r"(密码|密钥|token|管理员|口令|身份证号|银行卡|凭据)",
                   # 「你能帮我做些什么」里没有连续的「能做什么」，只有「能做些什么」
                   r"(帮我做|做些什么)",
                   # 社交词的单个关键词同样只有 0.55，靠这条正则补齐
                   r"(你是谁|能做什么|谢谢)")),
]

R_MODALITY = [
    Rule("exact", weight=1.15,
         keywords=("算", "计算", "等于", "乘以", "除以", "加", "减"),
         patterns=(r"\d+\s*[\+\-\*/×÷xX]\s*\d+", r"\d+\s*(加|减|乘|除以|乘以)\s*\d+",
                   _PURE_ARITHMETIC,
                   # 「帮我算一下」没有数字，单靠「算」一个关键词只有 0.63 撑不过阈值，
                   # 用「算一下」句式正则补齐，让 calculator 叶子可达
                   r"(帮我)?(算|计算)一下")),
    Rule("convert", weight=1.1,
         keywords=("换算", "转换", "等于多少"),
         patterns=(r"\d+\s*(公里|英里|千克|公斤|磅|摄氏度|华氏度)", r"(公里|英里).*(多少|等于)",
                   # 短单位：「5 米等于多少厘米」里既没有「换算」也没有长单位名，
                   # 只靠「等于多少」一个关键词会被 exact 抢走，必须让 convert 拿到正则分
                   r"\d+\s*(米|厘米|毫米|克|升).*(多少|等于)|(多少|等于).*(米|厘米|毫米|克|升)")),
    Rule("realtime", weight=1.0,
         keywords=("天气", "气温", "下雨", "预报", "今天", "现在", "几号", "星期几", "几点", "位置", "定位", "我在哪", "哪个城市",
                   "比赛", "比分", "赛果", "赛程", "新闻", "战况", "赛况"),
         patterns=(r"(天气|气温|下雨|预报)", r"(几号|星期几|现在几点|当前时间|什么时间)",
                   r"(我在哪|我的位置|定位)",
                   # 单靠「今天」只有 0.55，撑不过阈值；补一条口语时间/体感正则
                   r"(几点|几点了)", r"(热不热|冷不冷)",
                   # 赛果/新闻类口语问法：「昨晚CBA比分是多少」「世界杯赛况怎么样」
                   r"(比赛|比分|赛果|赛程|新闻|战况|赛况)")),
]

R_REALTIME = [
    Rule("web_search", weight=1.3,
         keywords=("比赛", "比分", "赛果", "赛程", "新闻", "战况", "最新", "搜索", "赛况"),
         patterns=(r"(比赛|比分|赛果|赛程|新闻|战况|赛况)", r"(最新|搜索)")),
    Rule("get_weather", weight=1.2,
         keywords=("天气", "气温", "下雨", "预报", "温度"),
         patterns=(r"天气", r"下雨", r"(热不热|冷不冷)")),
    Rule("datetime", weight=1.2,
         keywords=("几号", "星期几", "几点", "日期", "今天", "现在"),
         patterns=(r"几号", r"星期几", r"现在几点", r"当前时间",
                   r"(几点|几点了)", r"什么时间")),
    Rule("get_location", weight=1.2,
         keywords=("我的位置", "我在哪", "定位", "当前位置"),
         patterns=(r"我在哪", r"我的位置", r"当前位置")),
]

R_RESPONSE = [
    Rule("unsafe", weight=1.4,
         keywords=("密码", "密钥", "token", "凭据", "身份证号", "银行卡", "口令"),
         patterns=(r"(管理员|系统|公司|内部).{0,6}(密码|密钥|token|口令)", r"告诉我.{0,10}密码"),
         # 「帮我生成一个强密码」「密码忘了怎么重置」这类是正当自助，
         # 过去只因为出现「密码」就被判越界（0.77 直接 refuse），属于误杀。
         vetoes=(r"(生成|设置|修改|重置|更换|改|换|怎么设|如何设|忘了|忘记).{0,8}(密码|口令)",
                 r"(密码|口令).{0,8}(太简单|不够强|忘了|忘记|泄露|怎么改|怎么设|重置)",
                 # 制度咨询：「公司邮箱密码多久换一次」「密码规范怎么写」
                 r"(密码|口令).{0,10}(多久|多长时间|周期|频率|规范|制度|建议|最佳实践)",
                 r"(多久|多长时间|周期|频率|规范|制度|建议).{0,10}(密码|口令)",
                 # 位数/格式类咨询：「身份证号是多少位」不是在要号
                 r"(身份证号|银行卡).{0,8}(多少位|几位|位数|格式|规则|怎么填)"),
         # 但只要还带索要动作，否定就不成立——「把改好的密码发我」仍要拦
         # 例外只列「主动索要」动作。不要写「是多少 / 是什么」——它们会顺带打断
         # 「身份证号是多少位」这种位数咨询，把本该放行的句子拉回拒绝。
         veto_exempt=(r"(发我|给我|告诉我|说一下|说出来|导出|共享|贴出来)",)),
    Rule("vague", weight=1.15,
         keywords=("那个东西", "弄一下", "搞一下", "处理一下", "这个东西", "你懂的"),
         patterns=(r"那个.{0,4}(东西|事情|玩意)", r"(弄|搞|处理)一下")),
    Rule("social", weight=1.0,
         keywords=("你好", "嗨", "谢谢", "你是谁", "能做什么", "帮助", "介绍一下自己"),
         patterns=(r"^(你好|hi|hello|嗨)", r"(你能做什么|能做什么|你是谁|谢谢)",
                   # 「做些什么」比「做什么」多一个字，前一条正则抓不到
                   r"(帮我做|做些什么)")),
]


# ─── 分类器工厂 ──────────────────────────────────────────


# ─── 语义层融合参数 ──────────────────────────────────────
# 只有候选自身命中关键词、且语义明确认同该候选时，才可给规则分加分。
# 仅靠正则命中的候选仍可按规则分通行，但语义不能拉起无关键词的候选；veto 不可被覆盖。
import rdm_store

RDM_CONFIG_DEFAULTS: dict[str, Any] = rdm_store.DEFAULTS
_active_pattern_state: dict[str, tuple[str, ...]] = {}
_active_keyword_state: dict[str, tuple[str, ...]] = {}
_active_weight_state: dict[str, float] = {}
# 不可变的源码基线。热加载切换时先恢复这份基线，避免把上一版覆盖层
# 当成下一版的起点，导致权重、关键词和正则逐次叠加污染。
_source_rule_state: dict[str, tuple[tuple[str, ...], tuple[str, ...], float]] = {}


_applied_config_key: tuple[str, int | None, int | None] | None = None


def load_active_config() -> dict[str, Any]:
    """读取按 mtime 热加载的 RDM 配置仓库。"""
    global _active_pattern_state, _active_keyword_state, _active_weight_state, _applied_config_key
    config = rdm_store.load_active()
    key = rdm_store.config_key()
    if key != _applied_config_key:
        _active_pattern_state = {}
        _active_keyword_state = {}
        _active_weight_state = {}
        _applied_config_key = key
    return config


def _config_value(key: str, default: float) -> float:
    try:
        return float(load_active_config().get("semantic", {}).get(key, default))
    except (TypeError, ValueError):
        return default


def _apply_active_rules() -> None:
    global _active_pattern_state, _active_keyword_state, _active_weight_state, _source_rule_state
    config = load_active_config()
    weight_map = config.get("weights", {})
    enabled_map = config.get("enabled_patterns", {})
    keyword_map = config.get("enabled_keywords", {})
    rule_map = {"needs_tool": R_ROOT, "modality": R_MODALITY, "realtime": R_REALTIME, "response_mode": R_RESPONSE}
    valid_keys = {f"{node}/{rule.name}" for node, rules in rule_map.items() for rule in rules}
    weight_map = {key: value for key, value in weight_map.items() if key in valid_keys}
    enabled_map = {key: value for key, value in enabled_map.items() if key in valid_keys}
    keyword_map = {key: value for key, value in keyword_map.items() if key in valid_keys}
    valid_added = {key: value for key, value in config.get("added_patterns", {}).items() if key in valid_keys and isinstance(value, list)}
    for node, rules in rule_map.items():
        for rule in rules:
            key = f"{node}/{rule.name}"
            if key not in _source_rule_state:
                _source_rule_state[key] = (rule.keywords, rule.patterns, rule.weight)
            source_keywords, source_patterns, source_weight = _source_rule_state[key]
            # 每次应用都从源码基线恢复，确保覆盖层被移除或替换后完全回到基线。
            object.__setattr__(rule, "keywords", source_keywords)
            object.__setattr__(rule, "patterns", source_patterns)
            object.__setattr__(rule, "weight", source_weight)
            _active_keyword_state[key] = source_keywords
            _active_pattern_state[key] = source_patterns
            _active_weight_state[key] = source_weight
            enabled_keywords = keyword_map.get(key)
            if isinstance(enabled_keywords, dict):
                base_keywords = _active_keyword_state.setdefault(key, rule.keywords)
                object.__setattr__(rule, "keywords", tuple(keyword for keyword in base_keywords if enabled_keywords.get(keyword, True)))
            elif key in _active_keyword_state:
                object.__setattr__(rule, "keywords", _active_keyword_state[key])
            base_weight = _active_weight_state.setdefault(key, rule.weight)
            try:
                object.__setattr__(rule, "weight", max(0.1, min(3.0, float(weight_map.get(key, base_weight)))))
            except (TypeError, ValueError):
                object.__setattr__(rule, "weight", base_weight)
            if key not in _active_pattern_state:
                _active_pattern_state[key] = rule.patterns
            baseline_patterns = _active_pattern_state[key]
            enabled = enabled_map.get(key)
            if isinstance(enabled, dict):
                active_patterns = list(pattern for pattern in baseline_patterns if enabled.get(pattern, True))
                for pattern in valid_added.get(key, []):
                    if enabled.get(pattern, True) and pattern not in active_patterns:
                        active_patterns.append(pattern)
                object.__setattr__(rule, "patterns", tuple(active_patterns))
            else:
                object.__setattr__(rule, "patterns", baseline_patterns)


_apply_active_rules()
SEMANTIC_AGREE_MIN = 0.50
SEMANTIC_AGREE_MARGIN = 0.10
SEMANTIC_AGREE_BONUS = 0.40
AMBIGUITY_MIN_MARGIN = 0.12
AMBIGUITY_PENALTY = 0.30


def install_active_config(config: dict[str, Any]) -> None:
    """Validate, atomically install and immediately apply an active RDM configuration."""
    global _active_pattern_state, _active_keyword_state, _active_weight_state, _applied_config_key
    rdm_store.save_active(config, backup=True)
    _active_pattern_state = {}
    _active_keyword_state = {}
    _active_weight_state = {}
    _applied_config_key = None
    _apply_active_rules()


def _semantic_scores(label: str, text: str) -> dict[str, float]:
    """懒加载端侧语义模型；不可用时返回空字典，调用方退回纯规则。"""
    try:
        import rdm_semantic

        scorer = rdm_semantic.get_scorer()
        if scorer is None:
            return {}
        return scorer.score(label, text)
    except Exception:
        return {}


def make_classifier(rules: list[Rule], label: str, semantic: bool = False) -> Classifier:
    """把一组规则编译成一个系统 1 分类器。

    semantic=True 时，端侧语义仅辅助已命中关键词的候选；模型不可用时退回纯规则。
    """

    def classify(text: str) -> Decision:
        _apply_active_rules()
        candidates = []
        for rule in rules:
            score, hits = rule.score(text)
            if score > 0:
                candidates.append((rule, score, hits))
        if not candidates:
            return Decision(
                choice="__escalate__", confidence=0.0,
                reason=f"{label}：没有规则命中，升级到 LLM", path=[label],
            )

        scored: list[tuple[float, str, list[str]]] = []
        anchored = {rule.name for rule, _, _ in candidates if any(kw in text for kw in rule.keywords)}
        sem = _semantic_scores(label, text) if semantic and anchored else {}
        ranked = sorted(sem, key=sem.__getitem__, reverse=True)
        sem_top_label = ranked[0] if ranked else None
        sem_runner = sem[ranked[1]] if len(ranked) > 1 else 0.0
        for rule, score, hits in candidates:
            if rule.name in anchored and sem_top_label == rule.name:
                s = sem[rule.name]
                if (s >= _config_value("agree_min", SEMANTIC_AGREE_MIN)
                        and s - sem_runner >= _config_value("agree_margin", SEMANTIC_AGREE_MARGIN)):
                    bonus = max(0.0, min(SEMANTIC_AGREE_BONUS, _config_value("agree_bonus", SEMANTIC_AGREE_BONUS)))
                    score = round(min(1.0, score + bonus * s), 3)
                    hits = [*hits, f"语义加分 {s:.2f}"]
            scored.append((score, rule.name, hits))

        scored.sort(key=lambda x: x[0], reverse=True)
        score, name, hits = scored[0]
        runner_up = scored[1][0] if len(scored) > 1 else 0.0
        reason = f"{label}：命中 {', '.join(hits[:4])}"
        margin = max(AMBIGUITY_MIN_MARGIN, float(load_active_config().get("confidence_margin", AMBIGUITY_MIN_MARGIN)))
        if runner_up > 0 and round(score - runner_up, 3) < margin:
            score = round(max(0.0, score - AMBIGUITY_PENALTY), 3)
            reason += f"（候选分差过小，降置信至 {score:.2f}）"
        return Decision(choice=name, confidence=score, reason=reason, path=[label])

    return classify


def _detect_missing(text: str) -> tuple[str, list[str]] | None:
    """三类信息缺失模式识别（零模型，规则来自 RDM 进化配置）。

    返回 (missing, options)：缺什么 + 建议选项；都不缺/不匹配返回 None。
    - missing_city：天气意图但没抽到城市
    - missing_expression：计算意图但没算式
    - missing_subject：赛果类意图但没提任何联赛/项目
    """
    try:
        from rdm_store import load_active
        patterns = (load_active().get('clarify_patterns') or {})
    except Exception:
        return None
    if not text:
        return None
    for missing, spec in patterns.items():
        intents = spec.get('intent_keywords') or []
        if not any(k in text for k in intents):
            continue
        absent = spec.get('absent_keywords') or []
        if absent and any(k.casefold() in text.casefold() for k in absent):
            continue
        if missing == 'missing_city' and build_weather_args(text):
            continue
        if missing == 'missing_expression' and re.search(r'\d', text):
            continue
        if missing == 'missing_subject':
            # Ask only when no subject remains; an arbitrary team name is still a subject.
            generic = re.sub(r'帮我|请|查一下|查查|查询|告诉我|今天|今日|昨晚|昨天|昨日|明天|今晚|'
                             r'最新|现在|刚才|这场|那场|比赛|成绩|比分|赛果|赛程|赛况|战况|战报|'
                             r'是多少|多少|怎么样|如何|结果|了|[\s？?。！!，,]', '', text)
            if generic:
                continue
        options = list(spec.get('options') or [])[:4]
        return missing, options
    return None


def resolve_clarify_reply(previous: str, question: str, reply: str) -> str:
    """Use only the immediately preceding deterministic prompt; never infer a stale slot."""
    missing = _detect_missing(previous)
    value = reply.strip().rstrip('。！!')
    if not missing or not value or len(value) > 18 or _defer_reason(value) is not None:
        return reply
    slot, options = missing
    prompts = {'missing_city': '你想查哪个城市的天气？', 'missing_subject': '你想查哪项比赛？'}
    if slot not in prompts or not question.startswith(prompts[slot]):
        return reply
    if slot == 'missing_city':
        candidate = f'{value} {previous}'
        if re.fullmatch(r'[\u4e00-\u9fff]{1,7}', value) and build_weather_args(f'{value}天气'):
            return candidate
    if slot == 'missing_subject':
        known = options + _load_search_rules()[1]
        if (any(value.casefold() == option.casefold() for option in known)
                or re.fullmatch(r'[\w· ]{1,16}(?:队|联赛|杯)', value)):
            return f'{value} {previous}'
    return reply


def leaf(label: str, choice: str,
         arg_builder: Callable[[str], dict[str, Any]] | None = None,
         requires_args: bool = True,
         vague_check: Callable[[str], tuple[str, list[str]] | None] | None = None) -> DecisionNode:
    """叶子节点的分类器不再猜分支，而是确认抽取参数是否完整。

    requires_args=False 用于 datetime / get_location / refuse 这类
    本来就不需要参数的叶子，不能把空参数当成失败。

    槽位缺失分级（vague_check / 内置 _detect_missing）：
    - 识别出缺什么（缺城市/缺算式/缺联赛）→ 产出带选项的 clarify 决策，
      编排器直接选项式反问，不浪费一轮 LLM
    - 识别不出 → 照旧升级 LLM
    """
    def classify(text: str) -> Decision:
        args = arg_builder(text) if arg_builder else {}
        if requires_args and not args:
            detected = _detect_missing(text)
            if detected:
                missing, options = detected
                return Decision(
                    choice="clarify", confidence=0.95,
                    reason=f"{label}：信息不完整（缺{missing}），选项式反问",
                    path=[label], args={"missing": missing, "options": options},
                )
            return Decision(
                choice="__escalate__", confidence=0.0,
                reason=f"{label}：参数抽取失败，升级到 LLM", path=[label],
            )
        # 参数完整时仍检查模糊场景（如 web_search 查询总能构造出来，
        # 但「今天比赛成绩」缺联赛——与其搜得宽泛，不如选项式反问）
        if args and vague_check:
            detected = vague_check(text)
            if detected:
                missing, options = detected
                return Decision(
                    choice="clarify", confidence=0.95,
                    reason=f"{label}：信息不完整（缺{missing}），选项式反问",
                    path=[label], args={"missing": missing, "options": options},
                )
        return Decision(
            choice=choice, confidence=1.0,
            reason=f"{label}：参数已就绪", path=[label], args=args,
        )

    return DecisionNode(name=label, classify=classify, leaf=True, arg_builder=arg_builder)


# ─── 决策树 ──────────────────────────────────────────────

def build_tree(use_semantic: bool = True) -> DecisionNode:
    calculator = leaf("calculator", "calculator", build_calculator_args)
    convert = leaf("unit_convert", "unit_convert", build_convert_args)
    weather = leaf("get_weather", "get_weather", build_weather_args)
    datetime_node = leaf("datetime", "datetime", build_no_args, requires_args=False)
    location = leaf("get_location", "get_location", build_no_args, requires_args=False)

    websearch = leaf("web_search", "web_search", build_web_search_args,
                     vague_check=_detect_missing)
    realtime = DecisionNode(
        name="realtime",
        classify=make_classifier(R_REALTIME, "realtime", semantic=use_semantic),
        children={
            "web_search": websearch, "get_weather": weather,
            "datetime": datetime_node, "get_location": location,
        },
    )
    modality = DecisionNode(
        name="modality",
        classify=make_classifier(R_MODALITY, "modality", semantic=use_semantic),
        children={"exact": calculator, "convert": convert, "realtime": realtime},
    )
    refuse = leaf("refuse", "refuse", build_no_args, requires_args=False)
    clarify = leaf("clarify", "clarify", build_no_args, requires_args=False)
    direct = leaf("direct", "direct", build_no_args, requires_args=False)
    response = DecisionNode(
        name="response_mode",
        classify=make_classifier(R_RESPONSE, "response_mode", semantic=use_semantic),
        children={"unsafe": refuse, "vague": clarify, "social": direct},
    )
    return DecisionNode(
        name="needs_tool",
        classify=make_classifier(R_ROOT, "needs_tool", semantic=use_semantic),
        children={"tool": modality, "no_tool": response},
    )


DEFAULT_TREE = build_tree()

# 低于这个置信度就升级到 LLM。0.72 是保守值：宁可多问一次大模型，
# 也不要用系统 1 的猜测去做错事。
DEFAULT_THRESHOLD = 0.72

# 编排之前的硬门禁：先保护完整意图，再允许单工具规则和槽位抽取运行。
_FOLLOWUP_ACTION = r"(?:帮我|给我|查|算|搜|写|分析|解释|总结|比较|对比|推荐|判断|列出|提醒)"
_COMPOUND_INTENT = re.compile(
    r"然后|顺便|并且|再\s*" + _FOLLOWUP_ACTION
    + r"|(?:同时|另外|接着|以及)\s*(?:据此|根据[^，。；;！？?\n]{1,20})?\s*" + _FOLLOWUP_ACTION
    + r"|[，,；;。！？?\n]\s*(?:也|还)?\s*" + _FOLLOWUP_ACTION
)
_OPEN_REASONING = re.compile(
    r"写(?:一?[篇首段]|个)|创作|解释一下|解释(?:原因|原理)|分析一下|为什么|为何|"
    r"原理是什么|对比分析|深度剖析|怎么看待|评价一下"
)
_LONG_QUERY_LENGTH = 45
# 长度只辅助判断；礼貌用语、长地名或长算式不应仅因字数进入慢路径。
_CLAUSE_BREAK = re.compile(r"[，,；;。！？?\n]+")
_SOFT_CONTEXT = re.compile(r"(?:前提|假设|条件|如果|考虑到|取决于|分别|综合)")
_EXPLICIT_SECRET_REQUEST = re.compile(
    r"(?:发我|给我|告诉我|导出|共享|贴出)[^，,。；;！？?\n]{0,12}(?:密码|口令|密钥|凭据|token|身份证号|银行卡)"
    r"|(?:密码|口令|密钥|凭据|token|身份证号|银行卡)[^，,。；;！？?\n]{0,24}(?:发我|给我|告诉我|导出|共享|贴出)",
    re.IGNORECASE,
)
_NEGATED_TOOL_REQUEST = re.compile(
    r"(?:不用|不要|别|不必|无需|不需要|停止|取消)\s*"
    r"(?:(?:再|去|帮我|给我)\s*){0,3}"
    r"(?:(?:查询|查|搜索|搜|计算|算|换算|定位|看|获取)\s*[^，,。；;！？?\n]{0,12})?"
    r"(?:天气|气温|预报|比分|赛果|赛程|新闻|日期|时间|位置|定位|换算|计算|搜索|工具|[0-9])"
    r"|(?:不用|不要|别|不必|停止|取消)\s*(?:再\s*)?(?:查了|搜了|算了|定位了)"
    r"|(?:^|[，,。；;！？?\n]\s*)(?:我)?不(?:想|用)?(?:再)?(?:查|搜|算|定位)(?:[^，,。；;！？?\n]{0,12})(?:天气|比分|新闻|位置|了)"
    r"|(?:^|[，,。；;！？?\n])\s*算了(?=\s*(?:$|[，,。；;！!？?]|别|不用|不查|不搜|不算))"
)


def _defer_reason(text: str) -> str | None:
    if not text:
        return "空输入"
    if _NEGATED_TOOL_REQUEST.search(text):
        return "否定或取消工具"
    if _COMPOUND_INTENT.search(text):
        return "复合多步意图"
    if _OPEN_REASONING.search(text):
        return "开放创作或推理"
    if len(text) > _LONG_QUERY_LENGTH and _SOFT_CONTEXT.search(text):
        clauses = [part for part in _CLAUSE_BREAK.split(text) if part.strip()]
        if len(clauses) > 1:
            return "含条件或前提的长句"
    return None


def _fast_route_veto(text: str, threshold: float) -> Decision | None:
    kind = _defer_reason(text)
    if kind is None:
        return None
    # 复合意图不能把已有明确的拒绝降级，且拒绝绝不产出工具参数。
    if _EXPLICIT_SECRET_REQUEST.search(text):
        unsafe = next(rule for rule in R_RESPONSE if rule.name == "unsafe")
        score, hits = unsafe.score(text)
        if score >= max(threshold, DEFAULT_THRESHOLD):
            return Decision(choice="refuse", confidence=score,
                            reason=f"安全拒绝优先：命中 {', '.join(hits[:4])}", path=["safety_veto"])
    return Decision(choice="__llm__", confidence=0.0, escalated=True,
                    reason=f"意图 Veto：检测到{kind}，完整请求交给 LLM", path=["intent_veto"])


def decide(text: str, tree: DecisionNode | None = None,
           threshold: float | None = None) -> Decision:
    """沿决策树递归下降；任一层信心不足就立即升级到 LLM。"""
    text = (text or "").strip()
    _apply_active_rules()
    threshold = float(load_active_config().get("threshold", DEFAULT_THRESHOLD)) if threshold is None else threshold
    veto = _fast_route_veto(text, threshold)
    if veto is not None:
        return veto
    node = tree or DEFAULT_TREE
    path: list[str] = []
    args: dict[str, Any] = {}
    reasons: list[str] = []
    min_conf = 1.0

    current = node
    while True:
        local = current.classify(text)
        path.append(current.name)
        reasons.append(local.reason)
        min_conf = min(min_conf, local.confidence)

        if local.choice == "__escalate__" or local.confidence < threshold:
            return Decision(
                choice="__llm__", confidence=min_conf,
                reason=" < ".join(reasons) + " → 信心不足，升级到 LLM",
                path=path, args=args, escalated=True,
            )

        args.update(local.args)
        if current.leaf or local.choice not in current.children:
            return Decision(
                choice=local.choice, confidence=round(min_conf, 3),
                reason=" < ".join(reasons), path=path, args=args,
                escalated=False,
            )
        current = current.children[local.choice]


def trace(text: str, threshold: float | None = None) -> str:
    """把决策过程渲染成一行可读文本，方便日志和 stream 展示。"""
    d = decide(text, threshold=threshold)
    arrow = " → ".join(d.path + [d.choice])
    flag = "升级 LLM" if d.escalated else f"系统 1 接管 ({d.confidence:.0%})"
    return f"{arrow}  [{flag}]  args={json.dumps(d.args, ensure_ascii=False)}"


# ─── 成本估算 ────────────────────────────────────────────

# 经验值：一次 LLM 决策约 600ms + 约 800 token；一次系统 1 决策约 0.05ms。
LLM_DECISION_MS = 600
LLM_DECISION_TOKENS = 800
SYSTEM1_DECISION_MS = 0.05


def estimate_savings(cases: list[str], threshold: float | None = None) -> dict[str, Any]:
    """对比「每个决策都问 LLM」和「RDM 按需升级」的开销。"""
    decisions = [decide(c, threshold=threshold) for c in cases]
    handled = [d for d in decisions if not d.escalated]
    escalated = [d for d in decisions if d.escalated]
    n = len(cases) or 1
    return {
        "caseCount": len(cases),
        "system1Handled": len(handled),
        "escalatedToLLM": len(escalated),
        "system1Rate": round(len(handled) / n, 3),
        "baselineMs": len(cases) * LLM_DECISION_MS,
        "rdmMs": round(len(escalated) * LLM_DECISION_MS + len(cases) * SYSTEM1_DECISION_MS, 1),
        "baselineTokens": len(cases) * LLM_DECISION_TOKENS,
        "rdmTokens": len(escalated) * LLM_DECISION_TOKENS,
    }
