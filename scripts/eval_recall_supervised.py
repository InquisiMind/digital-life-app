#!/usr/bin/env python3
"""记忆召回 · 强标签回归评测：对着带 chunk_id 标签的题集算指标，不靠 substring、不靠裁判模型。

题集由 scripts/eval_recall_build.py 从真实记忆库的快照生成（五类：A 抽取 / B 多会话 /
C 知识更新 / D 时间 / E 弃答），也可以手写。题目含私人记忆内容，题集与报告都只落本机，
报告默认写在题集旁边。

评测跑在题集快照的**临时副本**上（每次从干净快照复制、跑完即删）：检索会更新「最近被
召回过」的簿记，直接在快照上跑会让下一次结果不可比，更不能碰线上库。

三条路径（--paths，逗号分隔）：
  on_demand      agent 主动调 recall_memory 的那条：全库、预算 topk×200 字
  passive        每轮对话自动联想的那条：先过实体闸（抽不到已知实体就不检索），只出长期认知
  legacy         本脚本早期的口径：passive 预算、不限定认知、不带实体闸（留给旧沙箱题集）

诊断路径（定位问题出在哪一环时用）：
  vector_only    只跑向量一路（参数同 on_demand）
  lexical_only   只跑词法一路（参数同 on_demand）
  oracle         不经门槛、衰减、融合，纯按题目与切片的向量相似度排名——检索的理论上限；
                生产路径与它的差距就是门槛 / 衰减 / 融合 / 预算造成的损失

指标（每条路径 × 每类）：
  hit@1 / hit@3 / hit@k   前几名里出现金标（或「同样能答」的近重复条目）的题占比
  MRR                     首个正确结果名次的倒数均值
  gold_recall@k           金标集合被找回的比例（多会话题看这个）
  unwanted@k              top-k 里出现「不该再返回」条目的题占比（知识更新题，越低越好）
  older_above             旧记录排在新记录前面的题占比（时间题，越低越好）
  fp_rate                 弃答题里返回了 ≥1 条的占比（越低越好）

题集字段（JSON 数组，每项；id 可以写数字 id 或 chunk_hash）：
  theme                 A/B/C/D/E
  query                 问题
  must_hit_id           必须召回的条目
  also_ok_id            同样能回答的近重复条目，命中也算对
  may_not_hit_id        不该再返回的条目（被取代的旧说法）
  should_rank_below_id  不该排在金标前面的条目（同一件事的旧记录）
  note                  备注

用法（仓库 .venv，cwd=仓库根）：
  python3 scripts/eval_recall_supervised.py --instance <iid> --truth <truth.json> --instance-dir <快照里的 apps/<iid>>
  python3 scripts/eval_recall_supervised.py --instance eval-sandbox-001 --truth scripts/eval_golden_truth.json --paths legacy
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

THEME_NAMES = {"A": "抽取", "B": "多会话", "C": "知识更新", "D": "时间", "E": "弃答"}
# 与 infrastructure.ai.agent 的同名常数保持一致（不 import agent：那会拉起一整串重依赖）
_PASSIVE_MIN_WEIGHTED = 0.18
_PASSIVE_TOP_N = 6


def pin_to_copy(instance_id: str, instance_dir: Path, workdir: Path) -> None:
    """把实例目录钉到快照的临时副本上；断言记忆库路径确实落在副本里。"""
    shutil.copytree(instance_dir, workdir / "apps" / instance_id)
    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = instance_id
    import infrastructure.config as cfg
    from infrastructure.config import set_current_instance_id

    set_current_instance_id(instance_id)
    pinned = workdir / "apps" / instance_id
    cfg.get_instance_dir = lambda instance_id=None: pinned  # type: ignore[assignment]
    from domain.memory.memory.recall.vector import _get_db_path

    assert str(_get_db_path()).startswith(str(workdir)), _get_db_path()


def load_oracle_index() -> tuple[list[int], object]:
    """oracle 诊断用的全库向量矩阵：所有未废止、有向量的切片。"""
    import numpy as np
    from domain.memory.memory.recall.vector import _get_db

    db = _get_db()
    rows = db.execute(
        "SELECT id, embedding FROM chunks WHERE embedding IS NOT NULL "
        "AND (cognition_state IS NULL OR cognition_state NOT IN ('replaced','challenged','archived'))"
    ).fetchall()
    db.close()
    ids = [int(r["id"]) for r in rows]
    mat = np.stack([np.frombuffer(r["embedding"], dtype=np.float64) for r in rows]).astype(np.float32)
    norm = np.linalg.norm(mat, axis=1, keepdims=True)
    norm[norm == 0] = 1.0
    mat /= norm
    return ids, mat


def run_path(query: str, path: str, topk: int, now: float, oracle: tuple[list[int], object] | None = None) -> tuple[list[dict], bool]:
    """一条路径检索一次。返回 (结果, 是否被实体闸挡下)。

  on_demand / passive / legacy   生产路径
  vector_only / lexical_only     只跑一路（参数同 on_demand），看单路各自能找到多少
  oracle                         不经门槛、衰减、融合，纯按题目与切片的向量相似度排名——检索的理论上限
    """
    from domain.memory.memory.recall.unified import facade, unified_recall
    from domain.memory.memory.recall.unified.facade import _route_lexical, _route_vector

    if path == "legacy":
        return unified_recall(query, budget_kind="passive"), False
    if path == "on_demand":
        return unified_recall(query, budget_kind="on_demand"), False
    if path == "vector_only":
        return _route_vector(query, max_chars=getattr(facade, "_ROUTE_DEPTH", 5) * 200), False
    if path == "lexical_only":
        return _route_lexical(query, limit=20, passive=False), False
    if path == "oracle":
        import numpy as np
        from domain.memory.memory.recall.vector import _embed_single

        ids, mat = oracle
        q = _embed_single(query)
        if not q:
            return [], False
        q = np.asarray(q, dtype=np.float32)
        sims = mat @ (q / (np.linalg.norm(q) or 1.0))
        return [{"chunk_id": ids[k], "score": float(sims[k]), "routes": ["oracle"]} for k in np.argsort(-sims)[:topk]], False
    from domain.memory.memory.consciousness.entity_index import extract_entities_from_context
    from domain.memory.memory.recall.unified.fts import fts_search

    entities = extract_entities_from_context(query)  # 生产同款闸（agent._passive_recall_allowed）：
    if not entities:                                 # 抽不到实体时，本地 FTS5 词法预检有证据才放行
        if not fts_search(query, limit=5):
            return [], True
    hits = unified_recall(query, attention_tokens=entities, budget_kind="passive", cognition_only=True, center_time=now)
    # agent 侧的注入门槛（infrastructure.ai.agent._PASSIVE_MIN_WEIGHTED / _PASSIVE_TOP_N）：
    # 最新一轮权重 1.0，加权分 ≥ 0.18 才注入，至多 6 条。这里的「命中」= 真被注入的那几条里有没有金标。
    return [h for h in hits if float(h.get("final_score", 0.0)) >= _PASSIVE_MIN_WEIGHTED][:_PASSIVE_TOP_N], False


def score_case(case: dict, results: list[dict], topk: int, gated: bool) -> dict:
    correct = set(case["_must"]) | set(case.get("_also", []))
    top = [r for r in results[:topk] if isinstance(r.get("chunk_id"), int) and r["chunk_id"] >= 0]
    ids = [r["chunk_id"] for r in top]
    rank = next((i + 1 for i, cid in enumerate(ids) if cid in correct), 0)
    below_pos = [i for i, cid in enumerate(ids) if cid in set(case.get("_below", []))]
    return {
        "gated": gated,
        "n_returned": len(results),
        "rank": rank,
        "hit1": rank == 1,
        "hit3": 1 <= rank <= 3,
        "hitk": rank >= 1,
        "mrr": 1.0 / rank if rank else 0.0,
        "gold_recall": (len(set(case["_must"]) & set(ids)) / len(case["_must"])) if case["_must"] else None,
        "unwanted": bool(set(case.get("_must_not", [])) & set(ids)),
        "older_above": bool(case.get("_below", [])) and bool(below_pos) and (rank == 0 or min(below_pos) < rank - 1),
        "fp": bool(results),
        "ids": ids,
        "routes": sorted({route for hit in top if hit["chunk_id"] in correct for route in hit.get("routes", [])}),
        "top_texts": [t[:60] for t in (r.get("text", "") for r in top[:3])],
        # 前八名明细（不含正文）：排查「金标被谁、靠哪一路、以多少分挤掉」
        "top_detail": [{"id": r.get("chunk_id"), "src": r.get("source", ""), "routes": r.get("routes", []),
                        "final": round(float(r.get("final_score", r.get("rrf_score", 0.0)) or 0.0), 4),
                        "route_score": round(float(r.get("max_route_score", 0.0) or 0.0), 3), "len": len(r.get("text", ""))}
                       for r in results[:8]],
    }


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {}
    mean = lambda key: sum(1 for r in rows if r[key]) / n  # noqa: E731
    out = {"n": n, "gated": sum(1 for r in rows if r["gated"]),
           "hit1": mean("hit1"), "hit3": mean("hit3"), "hitk": mean("hitk"),
           "mrr": sum(r["mrr"] for r in rows) / n,
           "mean_returned": sum(r["n_returned"] for r in rows) / n,
           "unwanted": mean("unwanted"), "older_above": mean("older_above"), "fp_rate": mean("fp"),
           "routes": {}}
    for r in rows:
        for route in r["routes"]:
            out["routes"][route] = out["routes"].get(route, 0) + 1
    recalls = [r["gold_recall"] for r in rows if r["gold_recall"] is not None]
    if recalls:
        out["gold_recall"] = sum(recalls) / len(recalls)
    return out


def print_table(path: str, by_theme: dict, overall: dict, topk: int) -> None:
    print(f"\n  路径 {path}")
    print(f"    {'类':<8}{'':<6}{'n':>4} {'闸挡':>4} {'hit@1':>6} {'hit@3':>6} {f'hit@{topk}':>6} {'MRR':>6} {'金标回收':>8} {'不该':>6}")
    for theme in sorted(by_theme):
        s = by_theme[theme]
        bad = {"E": s["fp_rate"], "C": s["unwanted"], "D": s["older_above"]}.get(theme)
        print(f"    {theme} {THEME_NAMES.get(theme, ''):<6}{'':<6}{s['n']:>4} {s['gated']:>4} {s['hit1']:>6.2f} {s['hit3']:>6.2f} {s['hitk']:>6.2f} {s['mrr']:>6.3f} "
              f"{(f'{s['gold_recall']:.2f}' if 'gold_recall' in s else '-'):>8} {(f'{bad:.2f}' if bad is not None else '-'):>6}")
    fp = overall.get("fp_rate")
    print(f"    {'有答案的题':<8}{'':<3}{overall['n']:>4} {overall['gated']:>4} {overall['hit1']:>6.2f} {overall['hit3']:>6.2f} {overall['hitk']:>6.2f} {overall['mrr']:>6.3f} "
          f"{(f'{overall['gold_recall']:.2f}' if 'gold_recall' in overall else '-'):>8} {(f'{fp:.2f}' if fp is not None else '-'):>6}")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--topk", type=int, default=5)
    p.add_argument("--instance", required=True)
    p.add_argument("--truth", required=True)
    p.add_argument("--instance-dir", help="快照里充当 apps/<iid> 的目录；给了就跑在它的临时副本上")
    p.add_argument("--paths", default="on_demand,passive", help="逗号分隔：on_demand / passive / legacy")
    p.add_argument("--out", help="报告路径，默认 <truth>.report.json")
    p.add_argument("--patch", help="标定实验用：一个 python 文件，在 {'facade': 模块, 'vector': 模块} 里执行，可改常数或替换函数")
    args = p.parse_args()

    truth_path = Path(args.truth)
    truth = json.loads(truth_path.read_text(encoding="utf-8"))
    paths = [x.strip() for x in args.paths.split(",") if x.strip()]
    workdir = Path(tempfile.mkdtemp(prefix="recall-eval-"))
    try:
        if args.instance_dir:
            pin_to_copy(args.instance, Path(args.instance_dir).resolve(), workdir)
        else:
            os.environ["DIGITAL_LIFE_INSTANCE_ID"] = args.instance
        from domain.memory.memory.recall.unified.migration import backfill_slice_fields_if_needed
        from domain.memory.memory.recall.unified.fts import ensure_fts5_schema
        from domain.memory.memory.recall.vector import _get_db

        if args.patch:  # 标定实验：在模块全局上改常数/函数（函数在调用时才查全局名，所以改了就生效）
            import domain.memory.memory.recall.vector as vector_module
            from domain.memory.memory.recall.unified import facade as facade_module

            exec(Path(args.patch).read_text(encoding="utf-8"), {"facade": facade_module, "vector": vector_module})
        backfill_slice_fields_if_needed()
        ensure_fts5_schema()
        db = _get_db()
        hash_to_id = {r["chunk_hash"]: r["id"] for r in db.execute("SELECT id, chunk_hash FROM chunks WHERE chunk_hash != ''").fetchall()}
        total_chunks = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        db.close()

        def resolve(values) -> list[int]:
            return [v if isinstance(v, int) else hash_to_id[v] for v in (values or []) if isinstance(v, int) or v in hash_to_id]

        unlabelled = 0
        for case in truth:
            case["_must"] = resolve(case.get("must_hit_id", []))
            case["_also"] = resolve(case.get("also_ok_id", []))
            case["_must_not"] = resolve(case.get("may_not_hit_id", []))
            case["_below"] = resolve(case.get("should_rank_below_id", []))
            unlabelled += case["theme"] != "E" and not case["_must"]
        if unlabelled:
            print(f"警告：{unlabelled} 题的金标在快照里找不到（条目已被清理？），这些题按必失计")

        print(f"题集 {truth_path.name}：{len(truth)} 题；快照切片 {total_chunks} 条；topk={args.topk}；路径 {paths}")
        oracle = load_oracle_index() if "oracle" in paths else None
        report: dict = {"meta": {"truth": str(truth_path), "instance": args.instance, "instance_dir": args.instance_dir,
                                 "topk": args.topk, "paths": paths, "chunks": total_chunks,
                                 "ran_at": time.strftime("%Y-%m-%d %H:%M:%S")}, "summary": {}, "per_query": []}
        for path in paths:
            by_theme: dict[str, list[dict]] = {}
            per_query = []
            t0 = time.time()
            for case in truth:
                error = ""
                if path == "oracle" and case["theme"] == "E":
                    results, gated = [], True  # oracle 是排名器不是闸门，弃答题对它没有意义
                else:
                    try:
                        results, gated = run_path(case["query"], path, args.topk, time.time(), oracle)
                    except Exception as exc:  # noqa: BLE001 — 单题失败不拖垮整轮，但要指名道姓记下来
                        results, gated, error = [], False, repr(exc)[:200]
                row = score_case(case, results, args.topk, gated)
                by_theme.setdefault(case.get("theme", "?"), []).append(row)
                per_query.append({"theme": case.get("theme"), "query": case["query"], "note": case.get("note", ""),
                                  "must_hit_id": case["_must"], "error": error, **row})
            summary = {theme: summarize(rows) for theme, rows in by_theme.items()}
            # 「全部」只统计有答案的题；弃答题没有金标，它自己的指标是误报率，混进来会把命中率拉低
            overall = summarize([r for th, rows in by_theme.items() if th != "E" for r in rows])
            e_rows = by_theme.get("E", [])
            overall["fp_rate"] = summarize(e_rows)["fp_rate"] if e_rows else None
            overall["n_abstain"] = len(e_rows)
            errors = [q for q in per_query if q["error"]]
            print_table(path, summary, overall, args.topk)
            print(f"    用时 {time.time() - t0:.0f}s；金标命中时各路贡献 {json.dumps(overall['routes'], ensure_ascii=False)}"
                  + (f"；出错 {len(errors)} 题，例: {errors[0]['error']}" if errors else ""))
            report["summary"][path] = {"overall": overall, "by_theme": summary}
            report["per_query"].extend({"path": path, **q} for q in per_query)

        out = Path(args.out) if args.out else truth_path.with_suffix(".report.json")
        out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n报告: {out}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
