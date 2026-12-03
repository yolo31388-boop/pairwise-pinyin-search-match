"""web.pinyinsearch 六项修复的深度行为测试（仓库自带 15 个契约用例之外）。

全部使用纯标准库与确定性数据，秒级完成：

    python -m pytest -q
"""

from __future__ import annotations

import json

import pytest

import web.pinyinsearch as m

CORE = m.CORE_ENTRY_NAMES
ALL_ENTRIES = m.ENTRY_NAMES


# ---------------------------------------------------------------------------
# 0. 统一契约：15 个入口 f(1) 均返回带 ok 的 dict；六个核心报告全部需求满足
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ALL_ENTRIES)
def test_entry_contract_f1(name):
    r = getattr(m, name)(1)
    assert isinstance(r, dict)
    assert r.get("ok") is not None
    assert getattr(r, "ok", None) is not None


@pytest.mark.parametrize("name", CORE)
def test_core_reports_all_requirements_met(name):
    r = getattr(m, name)(1)
    failed = [k for k, v in r["requirement_checks"].items() if not v]
    assert r["all_requirements_met"] is True, f"{name} 未满足: {failed}"
    assert r["fix_verified"] is True


def test_core_reports_carry_legacy_and_fixed_evidence():
    for name in CORE:
        r = getattr(m, name)(1)
        assert "legacy" in r and "fixed" in r
        assert isinstance(r["metrics"], dict) and r["metrics"]


# ---------------------------------------------------------------------------
# 1. 多音按词典展开
# ---------------------------------------------------------------------------


def test_polyphone_canonical_52_cases_all_hit():
    r = m.pys_polyphone(1)
    assert r["case_total"] == len(m.POLY_CASES) == 52
    assert r["fixed_hit_count"] == 52
    assert r["legacy_miss_count"] >= 20  # 旧固定读音模型确实复现了大批搜不到
    assert r["fixed"]["all_hit"] is True


@pytest.mark.parametrize("query,target", [
    ("zly", "查良镛"),   # 查 = Zhā（姓），固定读音 chá -> cly
    ("ZLY", "查良镛"),
    ("stf", "单田芳"),   # 单 = Shàn
    ("yj", "乐嘉"),      # 乐 = Yuè
    ("zzw", "曾志伟"),   # 曾 = Zēng
    ("dzg", "翟志刚"),   # 翟 = Dí 异读
    ("ycg", "尉迟恭"),   # 尉迟 Yùchí
    ("lhc", "令狐冲"),   # 令狐 Línghú
    ("mqy", "万俟咏"),   # 万俟 Mòqí
    ("ttmm", "澹台灭明"), # 澹台 Tántái
    ("piaoshu", "朴树"),  # 朴 = Piáo 全拼
    ("chongqing", "重庆"),
    ("xiamen", "厦门"),
    ("luan", "六安"),
    ("laoting", "乐亭"),
    ("gelili", "盖丽丽"),
    ("miaojie", "缪杰"),
    ("qh", "仇和"),
    ("skx", "折克行"),
    ("ct", "种涛"),
])
def test_polyphone_alternate_reading_queries_hit(query, target):
    idx = m.PinyinIndex(m.make_canonical_records(1))
    names = {h["name"] for h in idx.search(query)}
    assert target in names, f"{query} 未命中 {target}，实际 {sorted(names)[:8]}"


def test_legacy_single_reading_index_misses_alternate_surname():
    curated = m.make_curated_records()
    fixed = m.PinyinIndex(curated)
    legacy = m.PinyinIndex(curated, legacy=True)
    # 查良镛：旧索引只有 chá 首字母 c，zly 必空
    assert any(h["name"] == "查良镛" for h in fixed.search("zly"))
    assert not any(h["name"] == "查良镛" for h in legacy.search("zly"))
    # 单田芳 / 乐嘉 / 曾志伟 同样在旧模型下按固定读音走偏
    for q, target in [("stf", "单田芳"), ("yj", "乐嘉"), ("zzw", "曾志伟")]:
        assert not any(h["name"] == target for h in legacy.search(q))


def test_expand_name_includes_all_reading_variants():
    variants = m.expand_name("查良镛")
    initial_sets = {"".join(v.ini) for v in variants}
    assert "cly" in initial_sets   # chá 固定读音
    assert "zly" in initial_sets   # Zhā 姓氏异读
    py_strings = {"".join(t[2] for t in v.tokens if t[2]) for v in variants}
    assert "chaliangyong" in py_strings and "zhaliangyong" in py_strings


def test_word_context_reading_prefers_place_pronunciation():
    variants = m.expand_name("重庆")
    preferred = [v for v in variants if v.preferred]
    assert preferred and preferred[0].py == "chongqing"
    # 字读音展开仍保留 zhong 组合
    assert any(v.py == "zhongqing" for v in variants)


def test_polyphone_report_headline_anchor_numbers():
    r = m.pys_polyphone(1)
    row = next(c for c in r["case_rows"] if c["case_id"] == "poly-04")
    assert row["fixed_hit"] is True and row["legacy_hit"] is False
    assert row["fixed_strategy"] == "ini_exact"
    assert r["legacy"]["headline"]["query"] == "zly"


# ---------------------------------------------------------------------------
# 2. 输入按大小写归一
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw,folded", [
    ("ZLY", "zly"), ("zLy", "zly"), (" Z L Y ", "zly"), ("z-l-y", "zly"),
    ("z_l_y", "zly"), ("ZengZhiWei", "zengzhiwei"), ("zeng zhi wei", "zengzhiwei"),
    (None, ""), (0, "0"),
])
def test_fold_query_normalizes_case_and_separators(raw, folded):
    assert m.fold_query(raw) == folded


@pytest.mark.parametrize("variants", [
    ["zly", "ZLY", "ZlY", "zLy", " Z L Y ", "z-l-y", "z_l_y"],
    ["zzw", "ZZW", "ZzW", " z z w "],
    ["zengzhiwei", "ZengZhiWei", "ZENGZHIWEI", "zeng zhi wei"],
    ["z", "Z", " z "],
])
def test_case_variants_return_identical_ordered_ids(variants):
    idx = m.PinyinIndex(m.make_canonical_records(1))
    base = [h["id"] for h in idx.search(variants[0])]
    assert base
    for v in variants[1:]:
        assert [h["id"] for h in idx.search(v)] == base


def test_uppercase_does_not_return_empty():
    idx = m.PinyinIndex(m.make_canonical_records(1))
    assert len(idx.search("ZLY")) == len(idx.search("zly")) == 1
    assert len(idx.search("Z")) > 50  # 几百条候选里大量 z 首字母


def test_case_fold_report_reproduces_legacy_uppercase_empty():
    r = m.pys_case_fold(1)
    assert r["requirement_checks"]["legacy_uppercase_returned_empty_reproduced"] is True
    assert all(count == 0 for count in r["legacy"]["raw_uppercase_hits"].values())
    assert r["requirement_checks"]["mixed_case_order_identical"] is True


def test_garbage_queries_do_not_raise():
    idx = m.PinyinIndex(m.make_curated_records())
    for q in [None, 0, 123, "", "   ", [], {}, object()]:
        result = idx.search(q)
        assert isinstance(result, list)


# ---------------------------------------------------------------------------
# 3. 高亮按原文映射
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name,query,marked,ranges", [
    ("解晓东", "xiao", "解<mark>晓</mark>东", [[1, 2]]),
    ("解晓东", "xie", "<mark>解</mark>晓东", [[0, 1]]),
    ("查良镛", "zly", "<mark>查良镛</mark>", [[0, 3]]),
    ("重庆", "qing", "重<mark>庆</mark>", [[1, 2]]),
    ("尉迟恭", "ycg", "<mark>尉迟恭</mark>", [[0, 3]]),
])
def test_highlight_marks_exact_original_characters(name, query, marked, ranges):
    hl = m.highlight_query(name, query)
    assert hl["marked"] == marked
    assert hl["ranges"] == ranges
    assert hl["all_aligned"] is True
    assert "".join(s["text"] for s in hl["segments"]) == name
    for mt in hl["matches"]:
        assert name[mt["raw_start"]:mt["raw_end"]] == mt["text"]


def test_highlight_pinyin_offset_maps_through_boundary_table():
    variants = m.expand_name("解晓东")
    target = next(v for v in variants if v.py == "jiexiaodong")
    # "xiao" 在拼音串 [3,7)，边界表把它映射到原文字符下标 1（晓）
    assert target.raw_indices_for_py_span(3, 7) == [1]
    # 首字母串 "jxd" 的第 1 位对应原文下标 1
    assert target.raw_indices_for_ini_span(1, 2) == [1]


def test_legacy_naive_mapping_lands_box_on_adjacent_char():
    naive = m.legacy_naive_mapping("解晓东", "xiao")
    assert naive["found"] is True
    assert naive["span"] == [3, 7]          # 拼音偏移
    assert naive["naive_raw_slice"] == ""   # 直接当原文下标，3:7 超出 3 字名字
    assert naive["boxed_char"] == "东"      # 夹取后红框落到相邻的“东”，正确应为“晓”


def test_highlight_report_evidence_and_sweep():
    r = m.pys_highlight_map(1)
    assert all(r["requirement_checks"].values())
    assert r["alignment_sweep"]["total"] == len(m.POLY_CASES)
    assert r["alignment_sweep"]["aligned"] == len(m.POLY_CASES)
    assert r["legacy"]["misaligned_count"] >= 1
    headline = r["legacy"]["headline"]
    assert headline["boxed_char"] == "东" and headline["correct_char"] == "晓"


def test_highlight_all_poly_cases_self_consistent():
    for _cid, name, query, _note in m.POLY_CASES:
        match = m.match_name(name, query)
        assert match is not None
        hl = m.highlight_from_match(name, match)
        assert hl["all_aligned"] is True
        assert "".join(s["text"] for s in hl["segments"]) == name


def test_highlight_html_escapes_and_plain_fallback():
    hl = m.highlight_query("解晓东", "zzz无命中")
    assert hl["marked"] == "解晓东" and hl["has_match"] is False
    weird = m.highlight_from_match("a<b>c", {"strategy": "literal", "score": 1, "ranges": [[0, 5]]})
    assert weird["marked"] == "<mark>a&lt;b&gt;c</mark>"


# ---------------------------------------------------------------------------
# 4. 查询按防抖合并
# ---------------------------------------------------------------------------


def test_keystream_burst_coalesces_to_one_final_query():
    stream = m.run_keystream(m.DEBOUNCE_BURST_KEYS, 120)
    assert stream["keystrokes"] == 4
    assert stream["fired_texts"] == ["zeng"]
    assert stream["fired"][0]["text"] == "zeng"


def test_keystream_pause_emits_intermediate_then_final():
    stream = m.run_keystream(m.DEBOUNCE_PAUSE_KEYS, 120)
    assert stream["fired_texts"] == ["ze", "zeng"]
    assert stream["fired"][0]["fired_at"] == 160  # 40 + 120 静默到期


def test_debouncer_cancel_emits_nothing():
    ctrl = m.QueryDebouncer(120)
    ctrl.input("z", at=0)
    ctrl.input("ze", at=30)
    assert ctrl.cancel() is True
    ctrl.advance_to(500)
    assert ctrl.fired == []


def test_debouncer_virtual_clock_fires_after_idle():
    clock = m.VirtualClock(0)
    ctrl = m.QueryDebouncer(100, clock=clock)
    ctrl.input("abc", at=0)
    assert ctrl.advance(50) == []
    fired = ctrl.advance(50)
    assert len(fired) == 1 and fired[0]["text"] == "abc"


@pytest.mark.parametrize("bad", [-1, -0.1, "fast", None, True])
def test_invalid_debounce_interval_rejected(bad):
    # True 是 bool，按非法配置拒绝；None/字符串无法构成非负数字
    with pytest.raises(m.PinyinSearchConfigError):
        m.QueryDebouncer(bad)


def test_async_gate_drops_stale_results():
    gate = m.AsyncSearchGate()
    old = gate.issue("z")
    new = gate.issue("ze")
    assert gate.deliver(new, 10) is True
    assert gate.deliver(old, 200) is False
    assert [d["epoch"] for d in gate.dropped] == [old]
    assert [a["epoch"] for a in gate.accepted] == [new]


def test_debounce_report_work_reduction():
    r = m.pys_debounce_query(1)
    assert all(r["requirement_checks"].values())
    assert r["legacy"]["search_count"] == 4
    assert r["fixed"]["burst_search_count"] == 1
    assert r["fixed"]["work_reduction_ratio"] == 0.75
    assert r["async_gate"]["dropped"]


def test_debounced_controller_end_to_end():
    index = m.PinyinIndex(m.make_canonical_records(1))
    fired_queries = []
    ctrl = m.QueryDebouncer(80, on_fire=lambda ev: fired_queries.append(ev["text"]))
    for t, text in [(0, "z"), (20, "ze"), (40, "zen")]:
        ctrl.input(text, at=t)
        ctrl.advance_to(t)
    ctrl.advance_to(40 + 80)
    assert fired_queries == ["zen"]
    assert index.search("zen")  # 合并后的最终查询真实可搜


# ---------------------------------------------------------------------------
# 5. 排序按稳定键
# ---------------------------------------------------------------------------


def test_stable_rank_independent_of_arrival_permutation():
    rows = [{"id": f"T{i:02d}", "score": 85} for i in range(12)]
    expected = [r["id"] for r in rows]
    for seed in range(6):
        perm = m.shuffled_indices(12, seed)
        arrived = [dict(rows[i]) for i in perm]
        ranked = m.stable_rank(arrived, score_fn=lambda r: r["score"])
        assert [r["id"] for r in ranked] == expected


def test_legacy_score_only_sort_keeps_arrival_ties():
    rows = [{"id": f"T{i:02d}", "score": 85} for i in range(6)]
    perm = m.shuffled_indices(6, 7)
    arrived = [dict(rows[i]) for i in perm]
    legacy_order = [r["id"] for r in sorted(arrived, key=lambda r: -r["score"])]
    assert legacy_order == [rows[i]["id"] for i in perm]  # 同分保留到达顺序


def test_rank_hit_key_is_total_and_deterministic():
    hits = [
        {"id": "B", "score": 100, "hot_score": 5},
        {"id": "A", "score": 100, "hot_score": 5},
        {"id": "C", "score": 100, "hot_score": 9},
        {"id": "D", "score": 90, "hot_score": 99},
    ]
    order = [h["id"] for h in m.stable_rank_hits(hits)]
    assert order == ["C", "A", "B", "D"]  # 分↓ 热度↓ id↑


def test_stable_rank_report_drift_numbers():
    r = m.pys_stable_rank(1)
    assert all(r["requirement_checks"].values())
    assert r["legacy"]["total_drift_positions"] >= 10
    assert r["fixed"]["drift_positions"] == 0
    assert r["enrichment"]["stable"] is True


def test_enrichment_arrival_chaos_converges():
    r = m.pys_stable_rank(1)
    expected = r["enrichment"]["expected_order"]
    assert r["enrichment"]["arrival_orders"] == [expected, expected]


# ---------------------------------------------------------------------------
# 6. 点击按快照锁定
# ---------------------------------------------------------------------------


def test_snapshot_lock_resolves_by_id_after_reorder():
    rows = [dict(r) for r in m.SNAPSHOT_ROWS]
    lock = m.SnapshotClickLock()
    snap = lock.capture(rows, m.SNAPSHOT_PRESS_INDEX, query="ZLY", captured_at=120)
    assert snap["target_id"] == "P08" and snap["target_name"] == "单田芳"
    reordered = [rows[i] for i in m.SNAPSHOT_REORDER_PERM]
    legacy = m.legacy_index_click(reordered, m.SNAPSHOT_PRESS_INDEX)
    assert legacy["id"] == "P24"  # 旧下标点击落到重排后占该位置的厦门
    resolution = lock.click(snap, reordered)
    assert resolution["status"] == "hit"
    assert resolution["target_id"] == "P08"
    assert resolution["index_now"] == 3
    assert resolution["index_changed"] is True


def test_snapshot_is_immutable_copy():
    rows = [{"id": "A", "name": "甲"}, {"id": "B", "name": "乙"}]
    lock = m.SnapshotClickLock()
    snap = lock.capture(rows, 0)
    rows[0]["name"] = "被异步刷新"
    rows.append({"id": "C", "name": "丙"})
    assert snap["target_name"] == "甲"
    assert snap["ordered_ids"] == ["A", "B"]


def test_snapshot_missing_target_structured():
    rows = [{"id": "A", "name": "甲"}, {"id": "B", "name": "乙"}, {"id": "C", "name": "丙"}]
    lock = m.SnapshotClickLock()
    snap = lock.capture(rows, 2)
    res = lock.resolve(snap, rows[:2])
    assert res["status"] == "missing" and res["target_id"] == "C"
    assert m.legacy_index_click(rows[:2], 2) is None


def test_snapshot_capture_out_of_range_raises():
    with pytest.raises(m.PinyinSearchError):
        m.capture_click_snapshot([{"id": "A"}], 3)
    with pytest.raises(m.PinyinSearchError):
        m.SnapshotClickLock().capture([{"id": "A"}], -1)


def test_snapshot_report_evidence():
    r = m.pys_snapshot_lock(1)
    assert all(r["requirement_checks"].values())
    assert r["legacy_click"]["misclick"] is True
    assert r["fixed_click"]["correct"] is True
    assert r["missing_case"]["status"] == "missing"


# ---------------------------------------------------------------------------
# 7. 生命周期装配链
# ---------------------------------------------------------------------------


def test_load_build_render_validate_chain():
    ld = m.load_pinyinsearch(1)
    assert ld["ok"] is True and ld["record_count"] == m.CANONICAL_TOTAL == 480
    assert ld["curated_count"] == len(m.CURATED_RECORDS) == 90
    assert ld["polyphone_char_count"] == len(m.POLYPHONE_PINYIN)

    bd = m.build_pinyinsearch(ld)
    assert bd["ok"] and bd["all_components_ready"] is True
    assert set(bd["components"]) == set(m.COMPONENT_NAMES) == {
        "pinyin_dictionary", "polyphone_expander", "case_fold_normalizer", "pinyin_index",
        "highlight_mapper", "query_debouncer", "stable_ranker", "click_snapshot_lock", "audit_log",
    }

    rd = m.render_pinyinsearch(bd)
    assert rd["ok"] and rd["result_count"] == 1 and rd["top_id"] == "P03"
    assert rd["top_name"] == "查良镛"
    assert rd["highlight_aligned"] is True and rd["stable_order"] is True
    assert "<mark>查良镛</mark>" in rd["results"][0]["highlight"]["marked"]
    assert 'data-id="P03"' in rd["html"] and "data-snapshot-lock" in rd["html"]

    vd = m.validate_pinyinsearch(rd)
    assert vd["ok"] is True and vd["valid"] is True
    assert vd["bad_config_rejected"] is True and vd["bad_probe_count"] == 5
    assert all(p["rejected"] for p in vd["bad_probes"])

    chain = m.validate_pinyinsearch(m.render_pinyinsearch(m.build_pinyinsearch(m.load_pinyinsearch(1))))
    assert chain["ok"] is True and chain["valid"] is True


def test_load_json_document_roundtrip(tmp_path):
    doc = m.load_pinyinsearch(1)["pinyinsearch_document"]
    path = tmp_path / "pinyin_doc.json"
    path.write_text(m.stable_json(doc), encoding="utf-8")
    loaded = m.load_pinyinsearch(str(path))
    assert loaded["ok"] is True
    assert loaded["record_count"] == 480
    assert loaded["source"] == str(path)
    assert any(h["name"] == "查良镛" for h in loaded["world"]["index"].search("zly"))


def test_load_missing_path_structured_error():
    r = m.load_pinyinsearch("/nonexistent/pinyin_selfcheck_xyz/data.json")
    assert r["ok"] is False and isinstance(r["error"], str) and r["error"]


def test_load_inline_records_spec():
    r = m.load_pinyinsearch({"records": [{"id": "X1", "name": "解晓东"}, {"name": "朴树"}]})
    assert r["ok"] is True and r["record_count"] == 2
    names = {h["name"] for h in r["world"]["index"].search("zly")}
    # 内联小语料里没有查良镛；但解晓东的 xxd 展开可用
    assert any(h["name"] == "解晓东" for h in r["world"]["index"].search("xxd"))


def test_metrics_aggregate_all_six():
    md = m.metrics_pinyinsearch(1)
    assert md["all_requirements_met"] is True
    assert all(bool(v) for v in md["checks"].values())
    assert md["metrics"]["polyphone_polyphone_fixed_hits"] == 52
    assert md["metrics"]["case_fold_casefold_legacy_uppercase_raw_hits"] == 0
    assert md["metrics"]["highlight_highlight_legacy_misaligned"] >= 1
    assert md["metrics"]["debounce_debounce_work_reduction_ratio"] == 0.75
    assert md["metrics"]["stable_rank_stable_rank_fixed_drift"] == 0
    assert md["metrics"]["snapshot_snapshot_legacy_misclicks"] == 1


def test_audit_covers_all_stages_and_monotonic():
    au = m.audit_pinyinsearch(1)
    assert au["all_stages_ran"] is True
    assert all(au["stage_coverage"].values())
    assert au["event_count"] >= 20
    assert au["seq_monotonic"] is True
    stages = {e["stage"] for e in au["events"]}
    assert set(m.CANONICAL_STAGES) <= stages


def test_fallback_matrix_named_alias_and_unknown():
    fb = m.fallback_pinyinsearch(1)
    assert fb["scenario_count"] == 6
    assert fb["all_safe"] is True and fb["all_errors_structured"] is True
    names = {s["name"] for s in fb["scenarios"]}
    assert names == set(m.FALLBACK_SCENARIOS)

    one = m.fallback_pinyinsearch("POLYPHONE_DICT_GAP")
    assert one["scenario"] == "POLYPHONE_DICT_GAP" and one["recovered"] is True
    alias = m.fallback_pinyinsearch("RANK")
    assert alias["scenario"] == "RANK_ARRIVAL_CHAOS" and alias["recovered"] is True
    kw = m.fallback_pinyinsearch(scenario="SNAPSHOT_TARGET_REMOVED")
    assert kw["recovered"] is True

    unknown = m.fallback_pinyinsearch("NO_SUCH_SCENARIO")
    assert unknown["ok"] is False and "未知降级场景" in unknown["error"]
    with pytest.raises(m.PinyinSearchConfigError):
        m.run_fallback_scenario("NO_SUCH_SCENARIO")


@pytest.mark.parametrize("seed", [1, 2, 3, 7, 42])
def test_determinism_multi_seed(seed):
    d = m.determinism_pinyinsearch(seed)
    assert d["deterministic"] is True
    assert d["diff"] == []
    assert d["hash_a"] == d["hash_b"]


def test_replay_canonical_and_custom_and_bad_op():
    rp = m.replay_pinyinsearch(1)
    assert rp["ok"] is True
    assert rp["replayed"] == len(m.canonical_script(1)) == 12
    assert rp["replay_matches"] is True
    assert rp["validation_ok"] is True
    assert all(s.get("ok") for s in rp["steps"])

    custom = m.replay_pinyinsearch([{"op": "search", "query": "单田芳"}])
    assert custom["run_ok"] is True
    assert custom["steps"][0]["hit_count"] >= 1

    bad = m.replay_pinyinsearch([{"op": "explode"}])
    assert bad["ok"] is False
    assert "unknown op" in bad["steps"][0]["error"]

    non_dict = m.replay_pinyinsearch([1, 2, 3])
    assert isinstance(non_dict, dict) and non_dict["ok"] is False


def test_replay_enrichment_then_click_reflects_patch():
    rp = m.replay_pinyinsearch([
        {"op": "search", "query": "z"},
        {"op": "enrich", "patches": [{"name": "查良镛", "hot_score": 10000}]},
        {"op": "rank", "query": "zly"},
        {"op": "click", "query": "zly", "index": 0},
    ])
    assert rp["run_ok"] is True
    click_step = rp["steps"][-1]
    assert click_step["status"] == "hit" and click_step["locked_id"] == "P03"


# ---------------------------------------------------------------------------
# 8. 农场惯例：全部入口对无参/None/垃圾 dict/字符串/列表都返回 dict 且不抛异常
# ---------------------------------------------------------------------------


def test_all_entries_robust_to_garbage_inputs():
    garbage = {"x": [None, 1, {"cues": "bad"}], "value": object()}
    for name in ALL_ENTRIES:
        fn = getattr(m, name)
        for label, arg in [("noargs", None), ("none", None), ("garbage", garbage),
                           ("str", "weird"), ("list", [1, 2, 3])]:
            try:
                result = fn() if label == "noargs" else fn(arg)
            except Exception as exc:  # noqa: BLE001
                pytest.fail(f"{name}[{label}] 抛出 {type(exc).__name__}: {exc}")
            assert isinstance(result, dict), f"{name}[{label}] 未返回 dict"


def test_module_main_self_check_passes():
    assert m.main([]) == 0
