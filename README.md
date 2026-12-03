# pairwise-pinyin-search-match

## 领域

应用开发

## 主题

拼音首字母搜索匹配（中文名 / 多音姓氏 / 异步候选列表）

## 说明

多音按词典展开、输入按大小写归一、高亮按原文映射、查询按防抖合并、
排序按稳定键、点击按快照锁定。

## 六个故障与修复落点（`web/pinyinsearch.py`，纯标准库确定性实现）

| 故障现象 | 修复原语 | 入口 / 引擎 |
| --- | --- | --- |
| 多音字按固定读音处理，按姓氏异读首字母搜不到（如 查良镛 `zly`、单田芳 `stf`、乐嘉 `yj`、朴树 `piaoshu`、重庆 `chongqing`） | 多音按词典展开：36 个多音字全部读音做组合，35 条词语境读音置顶，每个名字生成带偏移映射的变体 | `pys_polyphone`、`PinyinDictionary`、`expand_name`、`PinyinIndex(legacy=False)`；旧固定读音对照走 `legacy=True` |
| 大写 / 混输首字母直接返回空列表 | 输入按大小写归一：查询与索引键统一 `casefold` 并去除空格、`-`、`_`、`'`、`·` 分隔符 | `pys_case_fold`、`fold_query` |
| 拼音命中后高亮仍按拼音串下标算原文，红框落在相邻字（如 `解晓东` 搜 `xiao` 应框“晓”，旧直算夹取到“东”） | 高亮按原文映射：`py_spans` / `ini_raw` 边界表把拼音或首字母偏移换算成原文字符区间，再切分分段与 `<mark>` | `pys_highlight_map`、`highlight_from_match`、`NameVariant.raw_indices_for_*`、`legacy_naive_mapping` |
| 每敲一个字全量重排几百条结果，长列表卡顿 | 查询按防抖合并：虚拟时钟事件流，静默 120ms 才触发最新文本一次；异步结果按纪元闸门丢弃旧响应；工作量按合并比例下降 75% | `pys_debounce_query`、`QueryDebouncer`、`run_keystream`、`AsyncSearchGate` |
| 候选数据异步补齐后重排，同分项次序随到达顺序跳动 | 排序按稳定键：`(-score, -hot_score, 稳定 id)` 全序复合键，Python 稳定排序 + 内在 id 兜底 | `pys_stable_rank`、`stable_rank_hits`、`stable_rank`、`StableRanker` |
| 手指点下去的那一项在补齐重排后跳到别的位置 | 点击按快照锁定：按下时捕获目标 id 与有序 id 快照，点击按 id 在最新列表解析；目标消失返回结构化 `missing`，绝不按当前行下标取项 | `pys_snapshot_lock`、`SnapshotClickLock`、`capture_click_snapshot`、`legacy_index_click` |

九个生命周期入口：`load_pinyinsearch`（规范 480 条语料 / JSON 路径 / 内联文档）、
`build_pinyinsearch`（九个组件注册表）、`render_pinyinsearch`（结果视图模型 + 高亮 HTML）、
`validate_pinyinsearch`（不变量 + 5 个坏配置探针）、`metrics_pinyinsearch`、
`audit_pinyinsearch`（十一阶段审计、序号单调）、`fallback_pinyinsearch`（六场景降级矩阵 + 别名）、
`determinism_pinyinsearch`（多种子双跑哈希一致）、`replay_pinyinsearch`（操作脚本重放与流水线对账）。

所有 15 个公开入口经 `safe_entry` 边界包装，对无参 / `None` / 垃圾 dict（含 `object()`）/
字符串 / 列表等输入都返回 dict，不向调用方抛出；引擎构造器对真正非法的配置抛出
`PinyinSearchConfigError`。

## 目录

- `web/__init__.py`
- `web/pinyinsearch.py`：15 个契约入口 + 完整引擎（拼音词典、多音展开、匹配、高亮映射、
  防抖、稳定排序、快照锁、审计、降级、重放、确定性），无第三方依赖
- `tests/test_pinyinsearch.py`：仓库自带 15 个参数化契约用例（`f(1)` 非 None）
- `tests/test_pinyinsearch_behavior.py`：111 个深度行为用例（六项不变量 + 生命周期 + 韧性）
- `verify_behaviors.py`：174 项端到端行为自检（`python3 -I verify_behaviors.py`）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q            # 126 passed（15 契约 + 111 行为）
python3 verify_behaviors.py   # checks run: 174, failures: 0 / ALL PASS
python3 -I verify_behaviors.py
python3 web/pinyinsearch.py   # 15 入口模块自检 ALL PASS
```

初始状态：15 个契约用例全部失败（函数均为 `NotImplementedError` 桩）；
实现后 `pytest` 共 126 个用例全部通过，`verify_behaviors.py` 输出
`checks run: 174, failures: 0 / ALL PASS`。

规范语料为确定性数据：90 个手工校对的多音姓氏/地名/名人名（覆盖 52 个多音查询用例）
+ 390 个 LCG 生成候选，共 480 条；36 个多音字、35 条词语境读音，字表对全语料零缺字。
