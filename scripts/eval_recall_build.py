#!/usr/bin/env python3
"""记忆召回回归集 · 出题器：从实例记忆库的快照生成带强标签的题目（truth 文件）。

为什么要有它：排序常数（场景权重、各类 bonus）历次改动都没有评测依据（设计文档
附录 A）。已有的两个评测各有盲区——eval_memory_recall.py 拿记忆原文片段当查询
（自检索式，对真实查询没有代表性）；eval_recall_supervised.py 只有面向合成沙箱的
8 题手写金标准。本脚本按 LongMemEval 归纳的五类错误出题，题目来自真实记忆库、
由辅助大模型「换一种说法」写成：

  A 抽取      问一件事，答案在某一条记忆里        must_hit = 那一条（近重复条算 also_ok）
  B 多会话    要综合同一主题的多条记忆才能回答    must_hit = 那几条
  C 知识更新  事实被后来的记忆取代过              must_hit = 现行那条；may_not_hit = 被取代的
  D 时间      同一件事隔了几天又有一次，问「最近一次」 must_hit = 新的那条；should_rank_below = 旧的那条
  E 弃答      库里没有答案的问题                  must_hit 为空，命中即误报
              （「确实没有」由大模型对着最相似的 10 条记忆确认，不靠相似度阈值）

产物含私人记忆内容，只落本机（默认 ~/Library/Application Support/DigitalLife/evals/
memory-recall/），不进仓库。

用法（在壳 root 下、用引擎自带的 python 跑，模型与密钥才和生产一致）：
  python3 scripts/eval_recall_build.py snapshot --instance <iid>
  python3 scripts/eval_recall_build.py build --instance <iid> --instance-dir <快照里的 apps/<iid>>
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import time
from pathlib import Path

DEFAULT_DATA_DIR = Path.home() / "Library/Application Support/DigitalLife/evals/memory-recall"
LIVE_STATES = ("active", "reinforced", "nascent")
FORBIDDEN = ("记忆", "记录", "切片", "上面", "这段", "第几条", "原文", "编号", "条记忆")
BATCH = 8


# ───────────────────────── 引擎上下文 ─────────────────────────


def _cfg():
    import infrastructure.config as cfg

    return cfg


def pin_instance(instance_id: str, instance_dir: Path) -> None:
    """把实例目录钉到快照上；之后任何记忆路径都落在快照里（断言把关）。"""
    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = instance_id
    cfg = _cfg()
    cfg.get_instance_dir = lambda instance_id=None: instance_dir  # type: ignore[assignment]
    from domain.memory.memory.recall import vector as vec

    assert str(vec._get_db_path()).startswith(str(instance_dir)), vec._get_db_path()


def take_snapshot(instance_id: str, data_dir: Path) -> Path:
    """活库 → 快照（apps/<iid>/data/memories 的库与文本 + config/app.yaml，不拷任何密钥文件）。
    只读：库没有 -wal（已全部落盘）时用 immutable 打开，连 -shm 都不碰。"""
    cfg = _cfg()
    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = instance_id
    live = cfg.get_instance_dir()
    src = live / "data" / "memories"
    assert src.is_dir(), src
    root = data_dir / "snapshots" / f"{instance_id[:8]}-{time.strftime('%Y%m%d-%H%M%S')}" / "apps" / instance_id
    dest = root / "data" / "memories"
    dest.mkdir(parents=True)
    for f in sorted(src.iterdir()):
        if f.suffix == ".db":
            wal = f.with_name(f.name + "-wal")
            uri = f"file:{f}?mode=ro" + ("" if wal.exists() else "&immutable=1")
            s = sqlite3.connect(uri, uri=True, timeout=10)
            d = sqlite3.connect(str(dest / f.name))
            s.backup(d)
            d.close()
            s.close()
        elif f.suffix in (".md", ".json"):
            shutil.copy2(f, dest / f.name)
    app_yaml = live / "config" / "app.yaml"  # 出题要解析该实例的模型；密钥都在机器级 local.yaml，不在这里
    if app_yaml.is_file():
        (root / "config").mkdir(exist_ok=True)
        shutil.copy2(app_yaml, root / "config" / "app.yaml")
    return root


# ───────────────────────── 大模型 / 向量 ─────────────────────────


_CACHE_DIR: Path | None = None


def llm_json(prompt: str, system: str, retries: int = 1) -> object:
    """辅助大模型出题。带磁盘缓存（按提示词哈希）：调试出题流程时不重复花钱，结果也可复现。"""
    import hashlib

    from infrastructure.ai.llm import call_llm

    cache = _CACHE_DIR / (hashlib.sha1((system + "\n" + prompt).encode("utf-8")).hexdigest()[:20] + ".json") if _CACHE_DIR else None
    if cache and cache.is_file():
        return json.loads(cache.read_text(encoding="utf-8"))
    last = ""
    for _ in range(retries + 1):
        raw = (call_llm(prompt, system_prompt=system, timeout=90) or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S)
        m = re.search(r"[\[{].*[\]}]", raw, re.S)
        if m:
            try:
                got = json.loads(m.group(0))
                if cache:
                    cache.write_text(json.dumps(got, ensure_ascii=False), encoding="utf-8")
                return got
            except json.JSONDecodeError:
                pass
        last = raw
    raise RuntimeError(f"辅助大模型没有返回可解析的 JSON: {last[:120]!r}")


def embed(texts: list[str]) -> list[list[float]]:
    from domain.memory.memory.recall.vector import _embed_texts_raw

    out: list[list[float]] = []
    for i in range(0, len(texts), 16):
        batch = _embed_texts_raw(texts[i:i + 16])
        if batch is None or len(batch) != len(texts[i:i + 16]):
            raise RuntimeError("向量接口没有返回等长的向量")
        out.extend(batch)
    return out


def cosine_matrix(blobs: list[bytes], qs: list[list[float]]) -> list[list[float]]:
    """blobs = 切片向量（库里的 float64 原始字节）。返回 [问题][切片] 的余弦。"""
    import numpy as np

    dims = {len(b) for b in blobs}
    assert len(dims) == 1, f"切片向量长度不一致: {dims}"
    a = np.stack([np.frombuffer(b, dtype=np.float64) for b in blobs]).astype(np.float32)
    b = np.asarray(qs, dtype=np.float32)
    assert a.shape[1] == b.shape[1], (a.shape, b.shape)
    for m in (a, b):
        norm = np.linalg.norm(m, axis=1, keepdims=True)
        norm[norm == 0] = 1.0
        m /= norm
    return (b @ a.T).tolist()


# ───────────────────────── 题目体检 ─────────────────────────


def _longest_common(a: str, b: str, cap: int = 8) -> int:
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
                    if best >= cap:
                        return best
        prev = cur
    return best


def question_ok(q: object, *texts: str) -> bool:
    if not isinstance(q, str):
        return False
    q = q.strip()
    if not (6 <= len(q) <= 45) or any(w in q for w in FORBIDDEN):
        return False
    return all(_longest_common(q, t, cap=6) < 6 for t in texts)


def clip(text: str, head: int = 900, tail: int = 300) -> str:
    text = (text or "").strip()
    return text if len(text) <= head + tail else text[:head] + "\n……\n" + text[-tail:]


# ───────────────────────── 各类出题 ─────────────────────────

SYS = "你给记忆检索系统出考题。只输出 JSON，不要输出任何解释。"
STYLE = (
    "要求：\n"
    "1. 换一种说法，不要照抄原文里连续 6 个以上的字；\n"
    "2. 25 个字以内，口语化，像主人浩普或数字生命平时对话里会说的；\n"
    "3. 不要出现「记忆」「记录」「切片」「上面」「这段」「原文」「编号」这类指代文本本身的词；\n"
)


def _ask_batch(items: list[tuple[int, str]], instruction: str, system: str = SYS) -> dict[int, str]:
    """items: [(编号, 原文)] → {编号: 问题}。一次问 BATCH 条，解析不了或体检不过的单条重问一次。"""
    out: dict[int, str] = {}
    for i in range(0, len(items), BATCH):
        chunk = items[i:i + BATCH]
        body = "\n\n".join(f"<{n}>｜{t}" for n, t in chunk)
        prompt = f"{instruction}\n{STYLE}严格输出 JSON 数组：[{{\"id\": <编号>, \"q\": \"<问题>\"}}, ...]。\n\n{body}"
        try:
            got = llm_json(prompt, system)
        except RuntimeError as exc:
            print(f"    批次解析失败，逐条重问: {exc}")
            got = []
        seen = set()
        if isinstance(got, list):
            for row in got:
                if isinstance(row, dict) and row.get("id") in dict(chunk):
                    out[int(row["id"])] = str(row.get("q") or "")
                    seen.add(int(row["id"]))
        texts = dict(chunk)
        for n, t in chunk:
            if n in seen and question_ok(out[n], t):
                continue
            try:
                one = llm_json(f"{instruction}\n{STYLE}严格输出 JSON：{{\"id\": {n}, \"q\": \"<问题>\"}}。\n\n<{n}>｜{t}", system)
            except RuntimeError:
                out.pop(n, None)
                continue
            if isinstance(one, dict) and question_ok(one.get("q"), t):
                out[n] = str(one["q"]).strip()
            else:
                out.pop(n, None)
    return out


def build_single(chunks: dict[int, dict], sample: list[int]) -> dict[int, str]:
    instr = "下面每条是一段记忆。为每一条写一个「有人会问、而答案就在这一条里」的问题。只问这一条里有明确答案的一件事。"
    return _ask_batch([(i, clip(chunks[i]["text"])) for i in sample], instr)


def build_multi(groups: list[list[int]], chunks: dict[int, dict]) -> dict[int, str]:
    items = [(g[0], "\n".join(f"〈{i}〉{clip(chunks[i]['text'], 400, 100)}" for i in g)) for g in groups]
    instr = "下面每一组是同一主题的几段记忆（组编号取尖括号里第一个）。为每一组写一个「要把这几段合起来看才能回答」的问题。"
    return _ask_batch(items, instr)


def build_update(pairs: list[tuple[int, int]], chunks: dict[int, dict]) -> dict[int, str]:
    items = [(o, f"〈旧〉{clip(chunks[o]['text'], 300, 100)}\n〈新〉{clip(chunks[n]['text'], 300, 100)}") for o, n in pairs]
    instr = "下面每一组（尖括号里是组编号）「旧」是后来被修正或取代的说法，「新」是现行说法。针对这件事写一个自然人会问的问题；问题里不要暗示新旧，不要出现「修正」「取代」「更新」。"
    return _ask_batch(items, instr)


def build_latest(pairs: list[tuple[int, int]], chunks: dict[int, dict]) -> dict[int, str]:
    """时间题：问题必须瞄准【新】里有、而【旧】里没有或不一样的信息，否则新旧两条都能答。"""
    items = [(n, f"〈旧〉{clip(chunks[o]['text'], 500, 100)}\n〈新〉{clip(chunks[n]['text'], 500, 200)}") for n, o in pairs]
    instr = (
        "下面每一组是同一件事隔了几天的前后两次记录（尖括号里是组编号，取「新」的编号）。"
        "为每一组写一个问「最近一次 / 最新 / 上次……」的问题，答案必须是【新】里有、而【旧】里没有或不一样的信息。"
    )
    got = _ask_batch(items, instr)
    return {k: v for k, v in got.items() if any(w in v for w in ("最近", "最新", "上次"))}


def similar_pairs(ids: list[int], chunks: dict[int, dict], limit: int, rnd: random.Random) -> list[tuple[int, int]]:
    """内容相近（余弦 ≥ 0.70）且相隔一天以上的经历对 → [(较新, 较旧)]。"""
    import numpy as np

    vecs = [np.frombuffer(chunks[i]["embedding"], dtype=np.float64).tolist() for i in ids]
    sims = cosine_matrix([chunks[i]["embedding"] for i in ids], vecs)
    cands = []
    for a in range(len(ids)):
        for b in range(a + 1, len(ids)):
            ia, ib = ids[a], ids[b]
            if sims[a][b] >= 0.70 and abs(chunks[ia]["created_at"] - chunks[ib]["created_at"]) >= 86400:
                cands.append((sims[a][b], ia, ib))
    rnd.shuffle(cands)
    used, out = set(), []
    for _, ia, ib in sorted(cands, key=lambda x: -x[0]):
        if ia in used or ib in used:
            continue
        newer, older = (ia, ib) if chunks[ia]["created_at"] > chunks[ib]["created_at"] else (ib, ia)
        if len(chunks[newer]["text"]) >= 80:
            out.append((newer, older))
            used.update((ia, ib))
        if len(out) >= limit:
            break
    return out


def build_absent(topics: list[str], n: int, seeds: list[str]) -> list[str]:
    instr = (
        f"这是一个数字生活助理记忆库涉及的主题：{'、'.join(topics)}。\n"
        f"另外这些是它真实会被问到的问题的样子（只参考语气和长度）：{'｜'.join(seeds)}\n"
        f"请写 {n} 个它可能被问到、但上面主题里**没有**对应记忆的问题——也就是它应该回答「不知道 / 没有记录」的问题。"
        "要像真会发生的（生活琐事、别的项目、别的工具、人名日期都行），彼此不重复。\n"
        '严格输出 JSON 数组：["<问题>", ...]。'
    )
    got = llm_json(instr, SYS)
    out, seen = [], set()
    for q in got if isinstance(got, list) else []:
        q = str(q).strip()
        if question_ok(q) and q not in seen:
            seen.add(q)
            out.append(q)
    return out


def confirm_absent(questions: list[str], evidence: list[list[tuple[int, str]]]) -> list[bool]:
    """对着最相似的几条记忆逐题确认「确实答不了」。"""
    verdicts = []
    for q, ev in zip(questions, evidence):
        body = "\n".join(f"[{i}] {clip(t, 260, 0)}" for i, (_, t) in enumerate(ev, 1))
        prompt = f"问题：{q}\n\n候选记忆：\n{body}\n\n这些记忆里有没有任何一条能直接回答这个问题的？严格输出 JSON：{{\"answerable\": true或false, \"by\": <能回答的编号，没有填0>}}"
        try:
            got = llm_json(prompt, SYS)
            verdicts.append(not (isinstance(got, dict) and got.get("answerable") is True))
        except RuntimeError:
            verdicts.append(False)
    return verdicts


# ───────────────────────── 主流程 ─────────────────────────


def load_chunks(db_path: Path) -> dict[int, dict]:
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    out = {}
    for r in con.execute("SELECT * FROM chunks"):
        d = dict(r)
        try:
            toks = json.loads(d.get("entity_links") or "[]")
        except Exception:
            toks = []
        if isinstance(toks, str):
            toks = [toks]
        d["entities"] = [str(t) for t in toks if t]
        out[int(d["id"])] = d
    con.close()
    return out


def _entities(chunks: dict[int, dict], ids: list[int]) -> list[str]:
    seen: list[str] = []
    for i in ids:
        for t in chunks[i]["entities"]:
            if t not in seen:
                seen.append(t)
    return seen


def run_build(args: argparse.Namespace) -> int:
    instance_dir = Path(args.instance_dir).resolve()
    pin_instance(args.instance, instance_dir)
    db_path = instance_dir / "data" / "memories" / "memory_vectors.db"
    chunks = load_chunks(db_path)
    rnd = random.Random(args.seed)
    live = [i for i, c in chunks.items() if c["cognition_state"] in LIVE_STATES]
    cog = sorted(i for i in live if chunks[i]["phase"] == "cognition")
    strong_cog = [i for i in cog if chunks[i]["cognition_state"] in ("active", "reinforced")]
    nascent = [i for i in cog if chunks[i]["cognition_state"] == "nascent"]
    exp = [i for i in live if chunks[i]["phase"] == "experience" and len(chunks[i]["text"]) >= 80]
    print(f"切片 {len(chunks)} 条：存活认知 {len(cog)}（成型 {len(strong_cog)} / 初生 {len(nascent)}），存活经历 {len(exp)}")

    truth: list[dict] = []

    # A 抽取：成型认知全取 + 初生认知抽样 + 经历抽样
    a_ids = sorted(strong_cog + rnd.sample(nascent, min(args.a_nascent, len(nascent))) + rnd.sample(exp, min(args.a_exp, len(exp))))
    qa = build_single(chunks, a_ids)
    a_ids = [i for i in a_ids if i in qa]
    print(f"A 抽取：{len(a_ids)} 题（成型认知 {sum(1 for i in a_ids if i in strong_cog)}，初生 {sum(1 for i in a_ids if i in nascent)}，经历 {sum(1 for i in a_ids if i in exp)}）")

    # B 多会话：同一实体下 ≥2 条存活记忆，成员来自不同日期
    by_ent: dict[str, list[int]] = {}
    for i in live:
        for t in chunks[i]["entities"]:
            if len(t) >= 2:
                by_ent.setdefault(t, []).append(i)
    b_groups = []
    for t, ids in sorted(by_ent.items(), key=lambda kv: -len(kv[1])):
        ids = sorted(set(ids), key=lambda i: -chunks[i]["created_at"])
        if len(ids) >= 2 and len({time.strftime("%m%d", time.localtime(chunks[i]["created_at"])) for i in ids[:3]}) >= 2:
            b_groups.append(ids[:3])
    rnd.shuffle(b_groups)
    b_groups = b_groups[: args.b_n]
    qb = build_multi(b_groups, chunks)
    b_groups = [g for g in b_groups if g[0] in qb]
    print(f"B 多会话：{len(b_groups)} 题")

    # C 知识更新：被取代 → 现行
    c_pairs = []
    for o, c in chunks.items():
        n = c.get("supersede_by")
        if c["cognition_state"] == "replaced" and n in chunks and chunks[n]["cognition_state"] in ("active", "reinforced"):
            c_pairs.append((o, int(n)))
    rnd.shuffle(c_pairs)
    c_pairs = c_pairs[: args.c_n]
    qc = build_update(c_pairs, chunks)
    c_pairs = [p for p in c_pairs if p[0] in qc]
    print(f"C 知识更新：{len(c_pairs)} 题")

    # D 时间：内容相近、但相隔一天以上的两条经历，问「最近一次」。经历切片基本不带实体
    # 标记（活库 203 条里只有 1 条有），所以按向量相近度配对。金标 = 较新的那条；较旧的
    # 那条记为 should_rank_below_id——它不算错，但不该排在新的前面。
    d_pairs = similar_pairs(exp, chunks, args.d_n, rnd)
    qd = build_latest(d_pairs, chunks)
    d_pairs = [(n, o) for n, o in d_pairs if n in qd]
    print(f"D 时间：{len(d_pairs)} 题")

    # 向量：题目 × 全库，用来找近重复的「同样能答」条目、给弃答题取证
    labelled = [(i, q, "A") for i, q in qa.items()] + [(g[0], qb[g[0]], "B") for g in b_groups] \
        + [(o, qc[o], "C") for o, _ in c_pairs] + [(n, qd[n], "D") for n, _ in d_pairs]
    older_of = {n: o for n, o in d_pairs}
    current_of = dict(c_pairs)  # 知识更新题由新旧两条写出，金标必须是现行（新）的那条
    qtexts = [q for _, q, _ in labelled]
    all_ids = sorted(chunks)
    sims = cosine_matrix([chunks[i]["embedding"] for i in all_ids], embed(qtexts)) if qtexts else []
    col = {i: k for k, i in enumerate(all_ids)}

    def also_ok(row: list[float], gold: int, limit: int = 6) -> list[int]:
        g = row[col[gold]]
        cands = [all_ids[k] for k, s in enumerate(row) if s >= max(0.60, g - 0.02) and all_ids[k] != gold and chunks[all_ids[k]]["cognition_state"] in LIVE_STATES]
        return sorted(cands, key=lambda i: -row[col[i]])[:limit]

    for (gid, q, theme), row in zip(labelled, sims):
        gold = [gid]
        if theme == "B":
            gold = next(g for g in b_groups if g[0] == gid)
        elif theme == "C":
            gold = [current_of[gid]]
        entry = {
            "theme": theme,
            "query": q,
            "note": "",
            "must_hit_id": sorted(gold),
            "also_ok_id": also_ok(row, gid) if theme == "A" else [],  # 只在单跳里认可近重复的「同样能答」条目
            "may_not_hit_id": [],
            "should_rank_below_id": [older_of[gid]] if theme == "D" else [],
            "may_hit_neighbor_id": [],
            "may_hit_derived_id": [],
            "meta": {"gold": [{"id": i, "phase": chunks[i]["phase"], "source": chunks[i]["source"], "state": chunks[i]["cognition_state"]} for i in gold],
                     "cos_gold": round(row[col[gold[0]]], 3)},
        }
        if theme == "C":
            current = entry["must_hit_id"][0]
            entry["may_not_hit_id"] = sorted(o for o, c in chunks.items() if c.get("supersede_by") == current and c["cognition_state"] == "replaced")
            entry["note"] = "被取代过的说法不应再被召回"
        truth.append(entry)

    # E 弃答：主题清单外的问题，逐题对着最像的 10 条记忆确认「答不了」
    topics = [t for t, ids in sorted(by_ent.items(), key=lambda kv: -len(kv[1]))[:40]]
    cand = build_absent(topics, args.e_n * 2, qtexts[:6])
    if args.absent_seeds:
        for line in Path(args.absent_seeds).read_text(encoding="utf-8").splitlines():
            if line.strip():
                cand.append(line.strip())
    uniq, seen = [], set()
    for q in cand:
        if q not in seen and question_ok(q):
            seen.add(q)
            uniq.append(q)
    e_keep = []
    if uniq:
        e_sims = cosine_matrix([chunks[i]["embedding"] for i in all_ids], embed(uniq))
        evidence = [[(all_ids[k], chunks[all_ids[k]]["text"]) for k in sorted(range(len(all_ids)), key=lambda k: -row[k])[:10]] for row in e_sims]
        verdicts = confirm_absent(uniq, evidence)
        for q, row, ok in zip(uniq, e_sims, verdicts):
            if ok and len(e_keep) < args.e_n:
                e_keep.append((q, round(max(row), 3)))
    for q, mx in e_keep:
        truth.append({"theme": "E", "query": q, "note": "库里没有答案，不应返回任何记忆", "must_hit_id": [], "also_ok_id": [],
                      "may_not_hit_id": [], "may_hit_neighbor_id": [], "may_hit_derived_id": [], "meta": {"max_cos": mx}})
    print(f"E 弃答：{len(e_keep)} 题（候选 {len(uniq)}）")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(truth, ensure_ascii=False, indent=1), encoding="utf-8")
    gold_cos = [t["meta"]["cos_gold"] for t in truth if "cos_gold" in t["meta"]]
    meta = {"instance": args.instance, "snapshot": str(instance_dir), "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "chunks": len(chunks), "seed": args.seed,
            "by_theme": {th: sum(1 for t in truth if t["theme"] == th) for th in "ABCDE"},
            "cos_gold": {"min": min(gold_cos), "p10": sorted(gold_cos)[len(gold_cos) // 10], "median": sorted(gold_cos)[len(gold_cos) // 2]} if gold_cos else None,
            "cos_absent_max": {"median": sorted(m for _, m in e_keep)[len(e_keep) // 2] if e_keep else None, "max": max((m for _, m in e_keep), default=None)}}
    out.with_suffix(".meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n已写出 {len(truth)} 题 → {out}")
    print(json.dumps(meta["by_theme"], ensure_ascii=False), "| 题目与金标的相似度:", json.dumps(meta["cos_gold"]), "| 弃答题与全库的最大相似度:", json.dumps(meta["cos_absent_max"]))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot")
    s.add_argument("--instance", required=True)
    s.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    b = sub.add_parser("build")
    b.add_argument("--instance", required=True)
    b.add_argument("--instance-dir", required=True, help="快照里充当 apps/<iid> 的目录")
    b.add_argument("--out", required=True)
    b.add_argument("--a-nascent", type=int, default=13)
    b.add_argument("--a-exp", type=int, default=20)
    b.add_argument("--b-n", type=int, default=20)
    b.add_argument("--c-n", type=int, default=20)
    b.add_argument("--d-n", type=int, default=15)
    b.add_argument("--e-n", type=int, default=35)
    b.add_argument("--absent-seeds", default="", help="可选：每行一个候选弃答问题的文件")
    b.add_argument("--cache", default=".llm-cache", help="辅助大模型调用的缓存目录（相对 --out 所在目录；传空串关闭）")
    b.add_argument("--seed", type=int, default=20261130)
    args = p.parse_args()

    global _CACHE_DIR
    _CACHE_DIR = None
    if args.cmd == "build" and args.cache:
        _CACHE_DIR = Path(args.cache) if Path(args.cache).is_absolute() else Path(args.out).parent / args.cache
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)

    if args.cmd == "snapshot":
        d = take_snapshot(args.instance, Path(args.data_dir))
        print(f"快照完成 → {d}")
        return 0
    return run_build(args)


if __name__ == "__main__":
    raise SystemExit(main())
