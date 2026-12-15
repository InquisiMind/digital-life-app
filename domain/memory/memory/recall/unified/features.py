#!/usr/bin/env python3
"""特征点抽取与对撞（zhp 2026-12-11 定形：六维点 + 结构边）。

zhp 的原话（12-11）：
  "我的回忆是基于特征去回忆的……所有的事情都是特征的关联。为什么今天下雨天
   不开心，下一次下雨天不开心，是因为这几个特征给对得上的。"
  "特征的维度需要更清晰。"
  "要不要一个结构的概念，因为结构是很重要的一个东西。"

因此本模块只做两件事，且都是"抽象 → 匹配"的那一半：
  1. 把一段内容（记忆正文 / 用户当下的话）抽成 **六维特征点 + 结构边**：
     点 = 可比较的最小信息单元，有什么写什么、宁缺毋滥（zhp："特征比较零散"）；
     边 = [头, 关系, 尾] 三元组（导致/依赖/属于/替代/先于/对照/构成），
          它承载"抽象"本身——同一批点连成同样的结构，才是同一件事。
  2. 两套特征对撞出分：点交集 + 结构同形加成。

为什么不是第七个维度：结构不是"多一个桶"，是点之间的关系；离散点只能撞名词，
连成边的点才能撞"情形"。实验室实测（results/signature_axis_eval.json）：
换实体同操作 10 题，纯字面召回 0/10，把特征词混进查询 6/10——有效的是"撞特征"，
不是"撞实体名"。

分层落位（zhp 12-11"抽象前的内容是经历，整理成高层次认知"）：
  经历 = 未抽象的原文（digest/restate 正文）
  认知 = 正文 + 特征点（本模块写入侧产出，存 payload["features"]）
  概念 = 同一特征点被多条认知共享后聚出的节点（后续 dream 周期聚类，不在此）

永不抛：解析失败返回空特征（调用方降级为纯文本行为）。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger("domain.memory.recall.unified.features")

# 六维（唯一权威定义，记忆侧与查询侧共用同一份，词表不封闭但维度封闭）
DIMS: tuple[str, ...] = ("物性", "情境", "事件", "因果", "感受", "关联")

# 结构关系词 → 关系类型（zhp 12-11："更真实的是结构性要素之间的相似性，
# 可能因果、可能关联、可能包含"）。类型是封闭的 6 类，具体关系词仍自由——
# 对撞时先归类型再比对，比逐字比较稳得多。
RELATION_TYPES: dict[str, tuple[str, ...]] = {
    "因果": ("导致", "触发", "引起", "造成", "使得", "防止", "避免", "挡住",
             "解决", "修复", "缓解", "恢复"),
    "包含": ("属于", "构成", "包含", "含有", "是", "的"),
    "序列": ("先于", "之后", "然后", "接着"),
    "替代": ("替代", "代替", "换"),
    "关联": ("关联", "相关", "指向", "对照", "对比", "类似"),
    "依赖": ("依赖", "需要", "依靠"),
}


def relation_type(rel: str) -> str:
    """关系词归类型；认不出归"关联"（不丢边，只是弱匹配）。"""
    r = (rel or "").strip()
    for tname, words in RELATION_TYPES.items():
        if any(w in r for w in words):
            return tname
    return "关联"

_DIM_GUIDE = (
    "- 物性：它是什么、有什么属性（类别/形状/颜色/功能/状态/组成部件）\n"
    "- 情境：在什么场景什么条件下（时间/地点/人物/前提）\n"
    "- 事件：发生了什么、做了什么\n"
    "- 因果：为什么发生、导致什么（机制/后果/规则）\n"
    "- 感受：什么情绪、什么评价\n"
    "- 关联：跟什么人/梗/事/物扯上关系"
)

_FORMAT = (
    '{"物性":[],"情境":[],"事件":[],"因果":[],"感受":[],"关联":[],'
    '"结构":[["头特征","关系","尾特征"]],'
    '"上位":{"某特征点":"它属于的上位类别"}}'
)

_RULES = (
    "特征点是可比较的最小信息单元：有什么写什么，宁缺毋滥，不要凑满、不要编。\n"
    "每维 0~3 条，值用 2~12 字短语（不要整句、不要标点结尾）。\n"
    "六个维度：\n" + _DIM_GUIDE + "\n"
    "**关键实体不能漏**（zhp 12-11）：专名——产品/系统/文件/项目/地点/人名"
    "（如 飞书、声纹方案调研、机房A）——必须作为特征点出现（放物性或情境），"
    "并且在相关的结构边头/尾里带上它；不要把专名泛化成「token过期」这类无主语"
    "短语——「飞书token过期导致同步失败」才对。\n"
    "**非关键实体要滤掉**：代词（我/他/对方/这个/那个）、过程套话（对话/用户说/"
    "这件事）、通用容器词（东西/问题/情况）不进特征点。\n"
    "结构：特征点之间的关系，每条三元组 [头, 关系, 尾]，关系用短语"
    "（如 导致/依赖/属于/替代/先于/构成/对照/触发/防止），0~3 条；"
    "抽不出关系就留空数组。\n"
    "上位：给重要特征点标它的上位类别（2~6 字），例如 篮球→球类、"
    "判停逻辑→工作机制、机房IP段→网络地址。形状/结构类属性（圆形、方形、"
    "细长、对称）也要抽进物性并标上位（如 圆形→几何形状）——人看到圆的篮球"
    "和另一个球会觉得像，靠的就是这种结构形状特征。0~6 条。\n"
)

MEMORY_PROMPT = (
    "你是记忆管理员。给下面这条记忆抽出特征点和结构关系。\n"
    + _RULES
    + "只输出 JSON，不要解释：\n" + _FORMAT + "\n记忆："
)

QUERY_PROMPT = (
    "你是记忆管理员。给下面这句话抽出特征点和结构关系，供检索时与记忆的特征对撞。\n"
    + _RULES
    + "只输出 JSON，不要解释：\n" + _FORMAT + "\n这句话："
)

_DIM_CAP = 3
_VAL_MAX_CHARS = 12

# 非关键实体黑名单（zhp 12-11："不能漏关键实体，当然要过滤非关键实体"）：
# 代词、过程套话、通用容器词——它们在任何一段话里都出现，进特征点只会制造
# 假命中（"我"和"我"对上=所有记忆互相相似）。专名一律不在表里。
_STOP_POINTS: frozenset[str] = frozenset({
    "我", "你", "他", "她", "它", "我们", "你们", "他们", "对方", "大家",
    "这个", "那个", "这些", "那些", "这种", "那种", "这里", "那里",
    "东西", "事情", "问题", "情况", "内容", "部分", "方面", "时候",
    "对话", "聊天", "讨论", "消息", "回复", "用户说", "小满说", "这件事",
    "发生", "进行", "完成", "处理", "没有", "不是", "就是", "可以",
})


_STOP_PREFIXES: tuple[str, ...] = (
    "这个", "那个", "这种", "那种", "这些", "那些", "这里", "那里",
    "这件", "那件", "此事", "对方", "用户说", "小满说", "对话",
)


def _is_stop_point(v: str) -> bool:
    """停用点判定：整词命中或指示代词打头（"这个东西"/"那个问题"）。"""
    if not v:
        return True
    if v in _STOP_POINTS:
        return True
    return len(v) <= 8 and any(v.startswith(p) for p in _STOP_PREFIXES)


def _norm(value: Any) -> str:
    """特征值归一化：去空白/标点尾部、小写。对撞一律在归一化后比较。"""
    s = str(value or "").strip()
    s = s.strip("。，、；：,.;:!?！？ ")
    return s.lower()


def _parse_list(raw: Any, *, cap: int = _DIM_CAP) -> list[str]:
    """一维的值 → 清洗后的字符串列表（截断超长、去重保序、封顶）。

    代词/套话/容器词（_STOP_POINTS）一律丢——"我"跟"我"对上不算特征关联。
    """
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        v = _norm(item)
        if not v or len(v) > _VAL_MAX_CHARS * 3:
            continue
        if _is_stop_point(v):
            continue
        v = v[:_VAL_MAX_CHARS * 3]
        if v in seen:
            continue
        seen.add(v)
        out.append(v)
        if len(out) >= cap:
            break
    return out


def _parse_structure(raw: Any, *, cap: int = _DIM_CAP) -> list[list[str]]:
    """结构边 → [[头, 关系, 尾], ...]；只收三元组，缺项/自环/停用点丢弃。"""
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[list[str]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue
        head, rel, tail = (_norm(x) for x in item)
        if not head or not rel or not tail or head == tail:
            continue
        if _is_stop_point(head) or _is_stop_point(tail):
            continue
        out.append([head[:24], rel[:12], tail[:24]])
        if len(out) >= cap:
            break
    return out


def _parse_hypernyms(raw: Any, *, cap: int = 6) -> dict[str, str]:
    """上位映射 {特征点: 上位类别}；键值都归一化，值 2~6 字。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        kk, vv = _norm(k), _norm(v)
        if not kk or not vv or len(vv) > 12:
            continue
        out[kk] = vv[:12]
        if len(out) >= cap:
            break
    return out


def parse_features(raw: str) -> dict[str, Any] | None:
    """模型输出 → {六维: [..], 结构: [[..]], 上位: {点: 类别}}；失败 None。

    容忍 ``` 围栏与前后缀说明；越维/超长/自环一律清掉，不让脏值进库。
    """
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) >= 2:
            text = parts[1].removeprefix("json").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    feats: dict[str, Any] = {dim: _parse_list(data.get(dim)) for dim in DIMS}
    feats["结构"] = _parse_structure(data.get("结构"))
    feats["上位"] = _parse_hypernyms(data.get("上位"))
    return feats


def is_empty(features: dict[str, Any] | None) -> bool:
    """六维与结构全空 = 没抽出来（zhp："抽象不了的时候再调整"——这类要留样本）。"""
    if not features:
        return True
    if features.get("结构"):
        return False
    return not any(features.get(dim) for dim in DIMS)


def all_points(features: dict[str, Any] | None) -> list[str]:
    """拍平所有特征点（含结构里的头尾），去重保序。"""
    if not features:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for dim in DIMS:
        for v in features.get(dim) or []:
            if v not in seen:
                seen.add(v)
                out.append(v)
    for head, _rel, tail in features.get("结构") or []:
        for v in (head, tail):
            if v not in seen:
                seen.add(v)
                out.append(v)
    return out


def _known_entities(text: str) -> list[str]:
    """从实例实体索引里找文本提到了哪些已知实体（专名的权威来源）。

    实体索引是运行时资产（实体名+别名由对话长期沉淀），比正则猜专名准得多；
    未登记的新专名靠抽取提示词覆盖。失败=空表（降级不补）。
    """
    try:
        from domain.memory.memory.consciousness.entity_index import (
            extract_entities_from_context,
        )

        return extract_entities_from_context(text)
    except Exception:
        logger.debug("features: entity index unavailable (skip backstop)", exc_info=True)
        return []


def ensure_key_entities(
    features: dict[str, Any] | None,
    text: str,
    *,
    entities: list[str] | None = None,
    dim: str = "情境",
) -> dict[str, Any] | None:
    """关键实体补漏（zhp 12-11："不能漏关键实体，当然要过滤非关键实体"）。

    "飞书 token 过期导致同步失败"只抽成 [token过期, 导致, 同步失败]——把主语
    "飞书"丢了，下次说"飞书又出问题"就对不上。抽完特征后拿文本里出现的
    **已知实体**（实体索引，含别名）逐个核对：没进任何特征点的补进情境维
    （提示词口径也是"专名放物性或情境"）。已在结构边头尾里出现的不补。

    非关键实体不补：_STOP_POINTS 在解析期已滤掉；实体索引自身有污染名单。
    返回原 dict（原地修改）以便链式调用；永不抛。
    """
    if not features:
        return features
    try:
        cand = entities if entities is not None else _known_entities(text)
        if not cand:
            return features
        points = all_points(features)
        added = 0
        bucket = features.setdefault(dim, [])
        for name in cand:
            key = _norm(name)
            if not key or _is_stop_point(key):
                continue
            if any(_point_match(key, p) for p in points):
                continue
            if len(bucket) >= _DIM_CAP:
                break
            bucket.append(key[:24])
            points.append(key)
            added += 1
            logger.info("features: 补入关键实体 %r（抽取时漏了）", key)
        if added:
            logger.debug("features: ensure_key_entities added=%d dim=%s", added, dim)
        return features
    except Exception:
        logger.debug("features: ensure_key_entities failed (skip)", exc_info=True)
        return features


def _point_match(a: str, b: str) -> bool:
    """点是否算命中：完全相等，或较短者是较长者的子串（≥2 字）。

    "篮球" vs "篮球梗" 算命中；"雨" vs "下雨" 也算——中文短语天然带修饰，
    要求严格相等会把"雨/下雨/雨天"全部判不同，那就退回字面匹配了。
    """
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 2 and short in long_


def _hypernym_match(a: str, b: str,
                    q_hyper: dict[str, str], m_hyper: dict[str, str]) -> str:
    """上位比较：'篮球'与'足球'上位同为'球类' → 同族。

    返回 "same"(同一上位) / "sub"(一方的上位就是另一方) / ""（不相关）。
    zhp 12-11："看到圆的篮球和另一个球，它都是结构形状上的相似"——两个不同的
    具体物，靠上位类撞在一起，就是这一类相似的最小实现。
    """
    qa, mb = q_hyper.get(a, ""), m_hyper.get(b, "")
    if not qa or not mb:
        return ""
    if qa == mb:
        return "same"
    if _point_match(qa, b) or _point_match(mb, a):
        return "sub"
    return ""


def feature_overlap(
    query_features: dict[str, Any] | None,
    memory_features: dict[str, Any] | None,
) -> dict[str, Any]:
    """两套特征对撞：点交集 + **结构相似性**（zhp 12-11 核心主张）。

    zhp 原话："人很多视觉或对任务的理解都是结构上的相似性……这个分类和另一个
    事情相似，是因为它结构相似。结构的特征是非常明显的特征。看到圆的篮球和
    另一个球，它都是结构形状上的相似。"

    所以结构不按"完全相同"才算——四种相似都计分（zhp 12-11："更真实的是
    结构性要素之间的相似性，可能因果、可能关联、可能包含"）：
      · 同形（full）   头、尾、关系类型全对上      → +2.0  同一件事换个说法
      · 同类（sibling） 关系类型相同、尾同、头不同   → +1.5  兄弟关系（篮球↔足球）
      · 同角色（role）  关系类型相同、头同、尾不同   → +1.0  同动作不同对象
      · 上位同类（hyper）点不同但上位类相同         → +0.8  形状/类别相似
    关系先归类型再比（relation_type），不逐字比。

    计分：matched_points 每个 +1；结构按上面各档加权。
    score = 1 - exp(-weighted/3) 归一到 0~1（与余弦/BM25 同尺度可比较）。
    返回 {score, matched_points, matched_edges, structural, weighted}；永不抛。
    """
    empty = {"score": 0.0, "matched_points": [], "matched_edges": [],
             "structural": [], "weighted": 0.0}
    if not query_features or not memory_features:
        return empty
    try:
        q_points = all_points(query_features)
        m_points = all_points(memory_features)
        if not q_points or not m_points:
            return empty
        q_hyper = query_features.get("上位") or {}
        m_hyper = memory_features.get("上位") or {}

        matched: list[str] = []
        matched_hyper: list[dict[str, Any]] = []
        for qp in q_points:
            if any(_point_match(qp, mp) for mp in m_points):
                matched.append(qp)
                continue
            for mp in m_points:
                kind = _hypernym_match(qp, mp, q_hyper, m_hyper)
                if kind:
                    matched_hyper.append({"query": qp, "memory": mp,
                                          "hypernym": q_hyper.get(qp) or m_hyper.get(mp),
                                          "kind": kind})
                    break

        q_edges = query_features.get("结构") or []
        m_edges = memory_features.get("结构") or []
        matched_edges: list[list[str]] = []
        structural: list[dict[str, Any]] = []
        struct_weight = 0.0
        used_m: set[int] = set()

        def _eq_with_hyper(a: str, b: str) -> bool:
            """头尾比较：字面命中原样算；否则上位同类也算（结构同形的关键）。

            zhp 12-11："分类和另一个事情相似，是因为它结构相似"——判停逻辑与
            检测逻辑字面不同，但上位都是"工作机制"；未判停与误封上位都是
            "故障"。此时"X(机制) 导致 Y(故障)"就是同一个结构。
            """
            if _point_match(a, b):
                return True
            return bool(_hypernym_match(a, b, q_hyper, m_hyper))

        for qh, qrel, qt in q_edges:
            qtype = relation_type(qrel)
            for mi, (mh, mrel, mt) in enumerate(m_edges):
                if mi in used_m:
                    continue
                if relation_type(mrel) != qtype:
                    continue
                head_eq = _point_match(qh, mh)
                tail_eq = _point_match(qt, mt)
                head_hyp = (not head_eq) and _eq_with_hyper(qh, mh)
                tail_hyp = (not tail_eq) and _eq_with_hyper(qt, mt)
                if head_eq and tail_eq:
                    kind, w = "full", 2.0
                elif tail_eq and head_hyp:
                    kind, w = "shape", 1.8    # 结构同形：同关系+同位尾，头换了个同类物
                elif head_eq and tail_hyp:
                    kind, w = "shape", 1.8
                elif head_hyp and tail_hyp:
                    kind, w = "shape", 1.8    # 两头都同类：抽象层级上的同形
                elif tail_eq:
                    kind, w = "sibling", 1.5   # 同类：篮球属于球类 ↔ 足球属于球类
                elif head_eq:
                    kind, w = "role", 1.0      # 同角色：X 导致 Y ↔ X 导致 Z
                else:
                    continue
                used_m.add(mi)
                matched_edges.append([qh, qrel, qt])
                structural.append({"kind": kind, "edge": [qh, qrel, qt],
                                   "memory_edge": [mh, mrel, mt],
                                   "rel_type": qtype, "weight": w})
                struct_weight += w
                break

        import math

        hyper_weight = 0.8 * len(matched_hyper)
        weighted = float(len(matched)) + struct_weight + hyper_weight
        score = 0.0 if weighted <= 0 else 1.0 - math.exp(-weighted / 3.0)
        return {
            "score": round(score, 4),
            "matched_points": matched,
            "matched_edges": matched_edges,
            "structural": structural,
            "matched_hypernym": matched_hyper,
            "weighted": weighted,
        }
    except Exception:
        logger.debug("feature_overlap failed (fallback zero)", exc_info=True)
        return empty


def render_feature_terms(features: dict[str, Any] | None, *, cap: int = 12) -> str:
    """特征点拍平成检索词（空格分隔）。

    实测有效的形态（results/signature_axis_eval.json：混进查询 6/10，单独当
    信号路只有 2/10 且控制组误抓）——所以产线用法是**混进 lexical 查询词**，
    而不是新开一路 signal。
    """
    pts = all_points(features)
    return " ".join(pts[:cap])


def extract_features_for_memory(text: str, *, chat_fn=None, max_chars: int = 1200) -> dict[str, Any] | None:
    """抽一条记忆的特征点（写入侧；异步链路调用，不挡实时）。

    chat_fn 供测试注入；产线默认 infra 的 summary 便宜模型位（call_llm）。
    抽空/失败/异常一律返回 None，调用方照常写纯文本记忆（降级=当前行为），
    并留一条 INFO 样本日志供"抽象不了"的清单复盘（zhp 12-11 的要求）。
    """
    try:
        if chat_fn is None:
            from infrastructure.ai.llm import call_llm

            def chat_fn(prompt: str) -> str:  # noqa: N803
                return call_llm(prompt, system_prompt=None) or ""

        raw = chat_fn(MEMORY_PROMPT + (text or "")[:max_chars]) or ""
        feats = parse_features(raw)
        if feats is not None:
            feats = ensure_key_entities(feats, text or "")
        if is_empty(feats):
            logger.info("features: 抽不出特征（样本留档）text=%s", (text or "")[:80])
            return None
        return feats
    except Exception:
        logger.debug("extract_features_for_memory failed (degrade to plain text)", exc_info=True)
        return None


def extract_features_for_query(text: str, *, chat_fn=None, max_chars: int = 400) -> dict[str, Any] | None:
    """抽当下这句话的特征点（查询侧）。

    **不进实时链路**：每次语音对话都跑一次 LLM 抽特征会把召回从毫秒拖到秒级，
    违反 zhp 的延迟红线。设计落位=后台异步（与 refiner 同族：应答后跑，产物
    给下一轮用），故本函数只被异步任务调用。
    """
    try:
        if chat_fn is None:
            from infrastructure.ai.llm import call_llm

            def chat_fn(prompt: str) -> str:  # noqa: N803
                return call_llm(prompt, system_prompt=None) or ""

        raw = chat_fn(QUERY_PROMPT + (text or "")[:max_chars]) or ""
        return parse_features(raw) or None
    except Exception:
        logger.debug("extract_features_for_query failed (degrade)", exc_info=True)
        return None


__all__ = [
    "DIMS",
    "RELATION_TYPES",
    "relation_type",
    "MEMORY_PROMPT",
    "QUERY_PROMPT",
    "parse_features",
    "is_empty",
    "all_points",
    "ensure_key_entities",
    "feature_overlap",
    "render_feature_terms",
    "extract_features_for_memory",
    "extract_features_for_query",
]
