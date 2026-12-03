"""pairwise-pinyin-search-match 六项修复的端到端行为自检（不依赖 pytest）。

运行：

    python3 verify_behaviors.py
    python3 -I verify_behaviors.py   # 隔离模式也可（脚本自行把仓库根加入 sys.path）

覆盖：
  0. 15 个入口 f(1) 均返回 ok 的 dict，六个核心报告需求全绿；
  1. 多音按词典展开：52 个用例全命中，旧固定读音模型漏掉 40+；
  2. 输入按大小写归一：各种混输/空格/分隔符的结果 id 序列与小写一致，大写不再空；
  3. 高亮按原文映射：<mark> 精确落在目标汉字，拼音偏移经边界表映射，旧直算红框落到相邻字；
  4. 查询按防抖合并：爆发流合并为 1 次、停顿流 2 次、取消 0 次、旧结果纪元丢弃、工作量降 75%；
  5. 排序按稳定键：5 种到达排列固定键次序不变，旧分数排序漂移 47 位，补齐乱序收敛；
  6. 点击按快照锁定：重排后旧下标点到 P24 厦门，快照按 id 找回 P08 单田芳，消失项结构化 missing；
  7. 生命周期链、JSON 往返、指标/审计/降级矩阵/多种子确定性/重放脚本/垃圾输入韧性。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import web.pinyinsearch as g  # noqa: E402

failures: list[str] = []
checks_run = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global checks_run
    checks_run += 1
    status = "PASS" if cond else "FAIL"
    if not cond:
        failures.append(f"{name} {detail}")
    print(f"[{status}] {name}" + (f" -- {detail}" if detail and not cond else ""))


def _raises(fn, exc_type=Exception) -> bool:
    try:
        fn()
    except exc_type:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False


ENTRIES = g.ENTRY_NAMES
CORE = g.CORE_ENTRY_NAMES

# ---------------------------------------------------------------------------
# 0. 统一契约
# ---------------------------------------------------------------------------
reports: dict[str, dict] = {}
for name in ENTRIES:
    try:
        r = getattr(g, name)(1)
    except Exception as exc:  # noqa: BLE001
        check(f"{name}(1) 不抛异常", False, f"{type(exc).__name__}: {exc}")
        continue
    reports[name] = r
    check(f"{name}(1) 返回 dict", isinstance(r, dict))
    check(f"{name}(1) ok 键存在", r.get("ok") is not None)

for name in CORE:
    r = reports.get(name)
    if r is None:
        continue
    failed = [k for k, v in r.get("requirement_checks", {}).items() if not v]
    check(f"{name} 六项不变量全部满足", r.get("all_requirements_met") is True and not failed, str(failed))
    check(f"{name} 带 legacy/fixed 证据", isinstance(r.get("legacy"), dict) and isinstance(r.get("fixed"), dict))

# ---------------------------------------------------------------------------
# 1. 多音按词典展开
# ---------------------------------------------------------------------------
poly = reports["pys_polyphone"]
check("poly 用例总数 52", poly["case_total"] == 52 and len(g.POLY_CASES) == 52)
check("poly 固定展开 52/52 命中", poly["fixed_hit_count"] == 52)
check("poly 旧固定读音漏检 >= 20", poly["legacy_miss_count"] >= 20, str(poly["legacy_miss_count"]))
row04 = next(c for c in poly["case_rows"] if c["case_id"] == "poly-04")
check("poly 查良镛 zly 固定命中/旧漏", row04["fixed_hit"] and not row04["legacy_hit"])
check("poly 查良镛命中策略 ini_exact", row04["fixed_strategy"] == "ini_exact", str(row04))

idx = g.PinyinIndex(g.make_canonical_records(1))
for q, target in [("zly", "查良镛"), ("stf", "单田芳"), ("yj", "乐嘉"), ("zzw", "曾志伟"),
                  ("dzg", "翟志刚"), ("ycg", "尉迟恭"), ("lhc", "令狐冲"), ("mqy", "万俟咏"),
                  ("ttmm", "澹台灭明"), ("piaoshu", "朴树"), ("chongqing", "重庆"),
                  ("xiamen", "厦门"), ("luan", "六安"), ("laoting", "乐亭"),
                  ("gelili", "盖丽丽"), ("miaojie", "缪杰"), ("qh", "仇和"), ("ct", "种涛")]:
    names = {h["name"] for h in idx.search(q)}
    check(f"poly 异读查询 {q} -> {target}", target in names, str(sorted(names)[:5]))

variants = g.expand_name("查良镛")
inis = {"".join(v.ini) for v in variants}
check("poly 展开同时含 cly 与 zly", {"cly", "zly"} <= inis, str(sorted(inis)))
cv = g.expand_name("重庆")
check("poly 重庆语境首选 chongqing", any(v.preferred and v.py == "chongqing" for v in cv))
check("poly 重庆仍保留 zhongqing 展开", any(v.py == "zhongqing" for v in cv))

legacy_idx = g.PinyinIndex(g.make_curated_records(), legacy=True)
check("poly 旧索引 zly 查不到查良镛",
      not any(h["name"] == "查良镛" for h in legacy_idx.search("zly")))

# 词典覆盖率
recs = g.make_canonical_records(1)
missing = {ch for r in recs for ch in r["name"] if g.is_han(ch) and ch not in g.CHAR_READINGS}
check("poly 480 条语料无缺读音字", not missing, str(sorted(missing)[:10]))
check("poly 语料规模 480", len(recs) == g.CANONICAL_TOTAL == 480)

# ---------------------------------------------------------------------------
# 2. 大小写归一
# ---------------------------------------------------------------------------
case = reports["pys_case_fold"]
check("case 全部形态次序一致", case["requirement_checks"]["mixed_case_order_identical"] is True)
check("case 旧大写原始匹配全空", case["legacy"]["raw_uppercase_hits"] ==
      {"ZLY": 0, "ZZW": 0, "ZENGZHIWEI": 0, "Z": 0, "ZjY": 0})
for variants in [["zly", "ZLY", "ZlY", "zLy", " Z L Y ", "z-l-y", "z_l_y"],
                 ["zzw", "ZZW", "ZzW", " z z w "],
                 ["zengzhiwei", "ZengZhiWei", "ZENGZHIWEI", "zeng zhi wei"],
                 ["z", "Z", " z "]]:
    base = [h["id"] for h in idx.search(variants[0])]
    check(f"case 形态组 {variants[0]} 基准非空", bool(base))
    for v in variants[1:]:
        check(f"case {v!r} 与 {variants[0]} 同序", [h["id"] for h in idx.search(v)] == base)
check("case fold 幂等", g.fold_query(g.fold_query(" Zl-Y ")) == g.fold_query(" Zl-Y "))

# ---------------------------------------------------------------------------
# 3. 高亮原文映射
# ---------------------------------------------------------------------------
hlrep = reports["pys_highlight_map"]
check("highlight 报告全绿", all(hlrep["requirement_checks"].values()), str(hlrep["requirement_checks"]))
check("highlight 52 用例扫描全对齐",
      hlrep["alignment_sweep"]["total"] == 52 and hlrep["alignment_sweep"]["aligned"] == 52)
check("highlight 旧错位至少 1 例", hlrep["legacy"]["misaligned_count"] >= 1)
anchor = hlrep["legacy"]["headline"]
check("highlight 旧红框落到相邻字 东", anchor and anchor["boxed_char"] == "东"
      and anchor["correct_char"] == "晓", str(anchor))

for name, q, marked, ranges in [
    ("解晓东", "xiao", "解<mark>晓</mark>东", [[1, 2]]),
    ("解晓东", "xie", "<mark>解</mark>晓东", [[0, 1]]),
    ("查良镛", "zly", "<mark>查良镛</mark>", [[0, 3]]),
    ("重庆", "qing", "重<mark>庆</mark>", [[1, 2]]),
    ("尉迟恭", "ycg", "<mark>尉迟恭</mark>", [[0, 3]]),
]:
    h = g.highlight_query(name, q)
    check(f"highlight {name}/{q} 标记精确", h["marked"] == marked, f"{h['marked']} != {marked}")
    check(f"highlight {name}/{q} 区间精确", h["ranges"] == ranges, str(h["ranges"]))
    check(f"highlight {name}/{q} 分段拼回原文",
          "".join(s["text"] for s in h["segments"]) == name and h["all_aligned"])

naive = g.legacy_naive_mapping("解晓东", "xiao")
check("highlight 旧朴素映射拼音偏移 [3,7)", naive["span"] == [3, 7])
check("highlight 旧朴素映射夹取到下标 2=东", naive["boxed_char"] == "东")

# 双向映射自洽（边界表）
v = g.expand_name("解晓东")
v0 = next(x for x in v if x.py == "jiexiaodong")
check("highlight 拼音 [3,7) 映射原文下标 [1]", v0.raw_indices_for_py_span(3, 7) == [1])
check("highlight 首字母位 1 映射原文下标 1", v0.raw_indices_for_ini_span(1, 2) == [1])

# ---------------------------------------------------------------------------
# 4. 防抖合并
# ---------------------------------------------------------------------------
deb = reports["pys_debounce_query"]
check("debounce 报告全绿", all(deb["requirement_checks"].values()), str(deb["requirement_checks"]))
check("debounce 爆发流只触发 zeng", deb["burst"]["fired"] and [f["text"] for f in deb["burst"]["fired"]] == ["zeng"])
check("debounce 停顿流触发 ze,zeng", [f["text"] for f in deb["pause"]["fired"]] == ["ze", "zeng"])
check("debounce 取消流无触发", deb["cancel"]["fired"] == [])
check("debounce 工作量 1920->480 降 75%",
      deb["legacy"]["work_units"] == 1920 and deb["fixed"]["work_units"] == 480
      and deb["fixed"]["work_reduction_ratio"] == 0.75)
check("debounce 旧结果纪元丢弃 1 条", len(deb["async_gate"]["dropped"]) == 1
      and len(deb["async_gate"]["accepted"]) == 1)

burst = g.run_keystream(g.DEBOUNCE_BURST_KEYS, 120)
check("debounce run_keystream 爆发 1 次", burst["fired_texts"] == ["zeng"])
pause = g.run_keystream(g.DEBOUNCE_PAUSE_KEYS, 120)
check("debounce run_keystream 停顿时间戳 160",
      pause["fired"][0]["text"] == "ze" and pause["fired"][0]["fired_at"] == 160)
ctrl = g.QueryDebouncer(100, clock=g.VirtualClock(0))
ctrl.input("abc", at=0)
check("debounce 50ms 未到期", ctrl.advance(50) == [])
fired = ctrl.advance(50)
check("debounce 100ms 到期触发", len(fired) == 1 and fired[0]["text"] == "abc")
for bad in (-1, "x", None, True):
    try:
        g.QueryDebouncer(bad)
        check(f"debounce 非法间隔 {bad!r} 被拒", False)
    except g.PinyinSearchConfigError:
        check(f"debounce 非法间隔 {bad!r} 被拒", True)

# ---------------------------------------------------------------------------
# 5. 稳定排序
# ---------------------------------------------------------------------------
rank = reports["pys_stable_rank"]
check("rank 报告全绿", all(rank["requirement_checks"].values()), str(rank["requirement_checks"]))
check("rank 旧排列漂移 >= 10", rank["legacy"]["total_drift_positions"] >= 10,
      str(rank["legacy"]["total_drift_positions"]))
check("rank 固定键漂移为 0", rank["fixed"]["drift_positions"] == 0
      and rank["fixed"]["all_permutations_identical"])
check("rank 补齐乱序收敛", rank["enrichment"]["stable"] is True)

rows = [{"id": f"T{i:02d}", "score": 85} for i in range(12)]
expected = [r["id"] for r in rows]
for seed in range(6):
    perm = g.shuffled_indices(12, seed)
    arrived = [dict(rows[i]) for i in perm]
    check(f"rank 排列 seed={seed} 次序稳定",
          [r["id"] for r in g.stable_rank(arrived, score_fn=lambda r: r["score"])] == expected)
hits = [{"id": "B", "score": 100, "hot_score": 5}, {"id": "A", "score": 100, "hot_score": 5},
        {"id": "C", "score": 100, "hot_score": 9}, {"id": "D", "score": 90, "hot_score": 99}]
check("rank 复合键次序 C,A,B,D", [h["id"] for h in g.stable_rank_hits(hits)] == ["C", "A", "B", "D"])

# ---------------------------------------------------------------------------
# 6. 快照锁定
# ---------------------------------------------------------------------------
snap_rep = reports["pys_snapshot_lock"]
check("snapshot 报告全绿", all(snap_rep["requirement_checks"].values()), str(snap_rep["requirement_checks"]))
check("snapshot 锁定 P08 单田芳", snap_rep["locked_target"] == {"id": "P08", "name": "单田芳"})
check("snapshot 旧下标点击误到 P24 厦门",
      snap_rep["legacy_click"]["resolved_id"] == "P24" and snap_rep["legacy_click"]["misclick"] is True)
check("snapshot 快照点击找回 P08 且行移到 3",
      snap_rep["fixed_click"]["resolved_id"] == "P08" and snap_rep["fixed_click"]["correct"] is True
      and snap_rep["fixed_click"]["index_now"] == 3)
check("snapshot 目标消失结构化 missing", snap_rep["missing_case"]["status"] == "missing")

srows = [dict(r) for r in g.SNAPSHOT_ROWS]
lock = g.SnapshotClickLock()
snap = lock.capture(srows, 2, query="ZLY", captured_at=120)
reordered = [srows[i] for i in g.SNAPSHOT_REORDER_PERM]
res = lock.click(snap, reordered)
check("snapshot 引擎 resolve by id", res["status"] == "hit" and res["target_id"] == "P08")
check("snapshot 越界捕获抛错", _raises(lambda: g.capture_click_snapshot([{"id": "A"}], 9), g.PinyinSearchError))

# ---------------------------------------------------------------------------
# 7. 生命周期链 / 指标 / 审计 / 降级 / 确定性 / 重放 / 韧性
# ---------------------------------------------------------------------------
ld = g.load_pinyinsearch(1)
check("lifecycle load 480 条/90 规范名", ld["record_count"] == 480 and ld["curated_count"] == 90)
bd = g.build_pinyinsearch(ld)
check("lifecycle build 九组件就绪", bd["all_components_ready"] is True
      and set(bd["components"]) == set(g.COMPONENT_NAMES))
rd = g.render_pinyinsearch(bd)
check("lifecycle render ZLY 唯一顶部查良镛",
      rd["result_count"] == 1 and rd["top_id"] == "P03" and rd["highlight_aligned"] is True)
check("lifecycle render HTML 带 data-id 与 mark",
      'data-id="P03"' in rd["html"] and "<mark>查良镛</mark>" in rd["html"]
      and "data-snapshot-lock" in rd["html"])
vd = g.validate_pinyinsearch(rd)
check("lifecycle validate 全有效 + 5 坏探针拒绝",
      vd["valid"] is True and vd["bad_config_rejected"] is True and vd["bad_probe_count"] == 5
      and all(p["rejected"] for p in vd["bad_probes"]))
chain = g.validate_pinyinsearch(g.render_pinyinsearch(g.build_pinyinsearch(g.load_pinyinsearch(1))))
check("lifecycle 链式调用全绿", chain["ok"] is True and chain["valid"] is True)

with tempfile.TemporaryDirectory(prefix="pys-verify-") as td:
    p = Path(td) / "doc.json"
    p.write_text(g.stable_json(ld["pinyinsearch_document"]), encoding="utf-8")
    loaded = g.load_pinyinsearch(str(p))
    check("lifecycle JSON 文档往返 480 条", loaded["ok"] and loaded["record_count"] == 480)
    check("lifecycle 往返后 zly 可搜",
          any(h["name"] == "查良镛" for h in loaded["world"]["index"].search("zly")))
missing = g.load_pinyinsearch("/nonexistent/pys_selfcheck_xyz/nope.json")
check("lifecycle 缺失路径结构化错误", missing["ok"] is False and bool(missing.get("error")))

metrics = g.metrics_pinyinsearch(1)
check("metrics 全检查为真", metrics["all_requirements_met"] is True
      and all(bool(v) for v in metrics["checks"].values()), str([k for k,v in metrics["checks"].items() if not v]))
check("metrics 关键计数", metrics["metrics"]["polyphone_polyphone_fixed_hits"] == 52
      and metrics["metrics"]["debounce_debounce_work_reduction_ratio"] == 0.75
      and metrics["metrics"]["stable_rank_stable_rank_fixed_drift"] == 0
      and metrics["metrics"]["snapshot_snapshot_legacy_misclicks"] == 1)

audit = g.audit_pinyinsearch(1)
check("audit 十一阶段全覆盖", audit["all_stages_ran"] is True
      and all(audit["stage_coverage"].values()), str(audit["stage_coverage"]))
check("audit 序号单调且事件 >= 20", audit["seq_monotonic"] is True and audit["event_count"] >= 20)

fb = g.fallback_pinyinsearch(1)
check("fallback 六场景全安全", fb["scenario_count"] == 6 and fb["all_safe"] is True
      and fb["all_errors_structured"] is True,
      str([(s["name"], s.get("error")) for s in fb["scenarios"] if not s.get("safe")]))
check("fallback 别名 RANK", g.fallback_pinyinsearch("RANK")["scenario"] == "RANK_ARRIVAL_CHAOS")
unk = g.fallback_pinyinsearch("NO_SUCH_SCENARIO")
check("fallback 未知场景结构化 ok=False", unk["ok"] is False and "未知降级场景" in unk["error"])
check("fallback 严格函数未知场景抛 ConfigError",
      _raises(lambda: g.run_fallback_scenario("NO_SUCH_SCENARIO"), g.PinyinSearchConfigError))

for seed in (1, 2, 3, 7, 42):
    d = g.determinism_pinyinsearch(seed)
    check(f"determinism seed={seed} 哈希一致", d["deterministic"] is True and d["hash_a"] == d["hash_b"])

rp = g.replay_pinyinsearch(1)
check("replay 规范脚本 12 步全 ok 且与流水线对账",
      rp["ok"] is True and rp["replayed"] == 12 and rp["replay_matches"] is True
      and all(s.get("ok") for s in rp["steps"]), str([(s["op"], s.get("error")) for s in rp["steps"] if not s.get("ok")]))
custom = g.replay_pinyinsearch([{"op": "search", "query": "单田芳"}])
check("replay 自定义搜索脚本命中", custom["run_ok"] is True and custom["steps"][0]["hit_count"] >= 1)
bad = g.replay_pinyinsearch([{"op": "explode"}])
check("replay 未知 op 结构化错误", bad["ok"] is False and "unknown op" in bad["steps"][0]["error"])
robust_script = g.replay_pinyinsearch([1, 2, 3])
check("replay 非 dict 步骤不炸", isinstance(robust_script, dict) and robust_script["ok"] is False)

# 垃圾输入韧性（农场自检惯例）
garbage = {"x": [None, 1, {"cues": "bad"}], "value": object()}
robust_bad = []
for name in ENTRIES:
    fn = getattr(g, name)
    for label, arg in [("noargs", None), ("none", None), ("garbage", garbage),
                       ("str", "weird"), ("list", [1, 2, 3])]:
        try:
            result = fn() if label == "noargs" else fn(arg)
            if not isinstance(result, dict):
                robust_bad.append(f"{name}[{label}] 非 dict")
        except Exception as exc:  # noqa: BLE001
            robust_bad.append(f"{name}[{label}] {type(exc).__name__}: {exc}")
check("全部入口对垃圾输入韧性", not robust_bad, "; ".join(robust_bad[:5]))

print()
print(f"checks run: {checks_run}, failures: {len(failures)}")
if failures:
    print("FAILURES:")
    for f in failures:
        print(" -", f)
    print("SOME FAILED")
    sys.exit(1)
print("ALL PASS")
