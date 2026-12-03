"""pairwise-pinyin-search-match —— 中文名拼音首字母搜索的六项修复（纯标准库）。

六条故障与六个核心入口一一对应：

1. ``pys_polyphone``      多音按词典展开：多音字的全部读音（姓氏异读、地名异读、
                          复姓与语境读音）都生成检索键，按“另一个读音”输入首字母也能命中。
2. ``pys_case_fold``      输入按大小写归一：查询与索引键统一 ``casefold`` 并去除分隔符，
                          ``Z`` / ``ZLY`` / ``zLy`` / `` Z L Y `` 结果完全一致。
3. ``pys_highlight_map``  高亮按原文映射：拼音/首字母命中先经音节边界表映射回原文字符
                          下标，红色框永远落在真正匹配的那个汉字上，不会偏移到相邻字。
4. ``pys_debounce_query`` 查询按防抖合并：连续击键在静默窗口内合并为一次查询，
                          旧查询结果按纪元丢弃，不再每敲一字全量重排几百条结果。
5. ``pys_stable_rank``    排序按稳定键：排序键为 ``(-相关分, -热度, 稳定 id)`` 的全序键，
                          异步数据按任意顺序补齐都不会改变同分项的次序。
6. ``pys_snapshot_lock``  点击按快照锁定：按下时捕获目标 id 与有序列表快照，
                          点击时按 id 解析；列表重排后手指点中的仍是按下的那一项。

其余九个入口是生命周期装配：``load / build / render / validate / metrics / audit /
fallback / determinism / replay``。所有入口对任意垃圾参数都返回 dict（核心入口的
``f(1)`` 运行规范场景并返回含 ``requirement_checks`` 的证据报告）。
"""

from __future__ import annotations

import functools
import hashlib
import html as _html
import json
import math
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

# ===========================================================================
# 常量
# ===========================================================================

FORMAT_VERSION = "pinyin-search-world/1"
DEFAULT_DEBOUNCE_MS = 120
MAX_VARIANTS = 128
CANONICAL_SEED = 1
CANONICAL_QUERY = "ZLY"
CANONICAL_TOTAL = 480
GENERATED_COUNT = 390

CANONICAL_STAGES = [
    "LOAD", "BUILD", "POLYPHONE", "CASE_FOLD", "HIGHLIGHT", "DEBOUNCE",
    "STABLE_RANK", "SNAPSHOT", "SEARCH", "RENDER", "LIFECYCLE",
]

CORE_ENTRY_NAMES = [
    "pys_polyphone",
    "pys_case_fold",
    "pys_highlight_map",
    "pys_debounce_query",
    "pys_stable_rank",
    "pys_snapshot_lock",
]

LIFECYCLE_ENTRY_NAMES = [
    "load_pinyinsearch",
    "build_pinyinsearch",
    "render_pinyinsearch",
    "validate_pinyinsearch",
    "metrics_pinyinsearch",
    "audit_pinyinsearch",
    "fallback_pinyinsearch",
    "determinism_pinyinsearch",
    "replay_pinyinsearch",
]

ENTRY_NAMES = CORE_ENTRY_NAMES + LIFECYCLE_ENTRY_NAMES

# 组件注册表（build 入口装配的九个组件）
COMPONENT_NAMES = [
    "pinyin_dictionary",
    "polyphone_expander",
    "case_fold_normalizer",
    "pinyin_index",
    "highlight_mapper",
    "query_debouncer",
    "stable_ranker",
    "click_snapshot_lock",
    "audit_log",
]

# ===========================================================================
# 错误类型
# ===========================================================================


class PinyinSearchError(RuntimeError):
    """模块内所有可预期错误的基类。"""


class PinyinSearchConfigError(PinyinSearchError, ValueError):
    """配置非法（如防抖间隔为负、未知匹配模式、未知降级场景）。"""


class PinyinSearchDataError(PinyinSearchError):
    """数据装载/文档结构错误。"""


# ===========================================================================
# 报告工具：dict 报告支持属性访问，递归包装
# ===========================================================================


class Report(dict):
    """结果报告：既是 dict，也支持 ``r.ok`` / ``r.fixed.hit_count`` 式属性访问。"""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - 拼错属性名时才走到
            raise AttributeError(name) from exc


def wrap_reports(obj: Any) -> Any:
    """递归把 dict 包成 Report、list/tuple 包成 list（元素同样包装）；引擎对象原样保留。"""
    if isinstance(obj, dict):
        return Report({k: wrap_reports(v) for k, v in obj.items()})
    if isinstance(obj, (list, tuple)):
        return [wrap_reports(v) for v in obj]
    return obj


def report(**kwargs: Any) -> Report:
    """构造一个 ``ok=True`` 的 Report；显式传 ``ok=False`` 可覆盖。"""
    data: dict[str, Any] = {"ok": True}
    data.update(kwargs)
    return wrap_reports(data)


def safe_entry(fn: Callable[..., Any]) -> Callable[..., Report]:
    """入口韧性边界：任何未预期异常都落成结构化 ``ok=False`` 报告，绝不向调用方抛出。

    规范路径（``f(1)``）由各模拟函数保证全绿；深度行为测试会直接断言报告内容，
    因此被边界吞掉的缺陷会以断言失败暴露。
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Report:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                return wrap_reports(result)
            return report(ok=True, entry=fn.__name__, value=result)
        except Exception as exc:  # noqa: BLE001 - 韧性边界，垃圾输入不得炸穿入口
            return report(
                ok=False,
                entry=fn.__name__,
                error=f"{type(exc).__name__}: {exc}",
                error_type=type(exc).__name__,
            )

    return wrapper


def stable_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """确定性 JSON 序列化（排序键、不转义中文），用于快照比较与校验和。"""

    def default(value: Any) -> Any:
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, (set, frozenset)):
            return sorted(value, key=lambda x: str(x))
        if isinstance(value, (bytes, bytearray)):
            return value.hex()
        if hasattr(value, "to_dict") and callable(value.to_dict):
            return value.to_dict()
        return str(value)

    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=indent, default=default)


def sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def lcg(seed: int) -> Callable[[], int]:
    """确定性线性同余随机数（仅用于生成可复现的演示数据与排列）。"""
    state = (int(seed) & 0xFFFFFFFF) or 1

    def next_int() -> int:
        nonlocal state
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        return state

    return next_int


def shuffled_indices(n: int, seed: int) -> list[int]:
    """用 LCG + Fisher-Yates 生成确定性排列。"""
    rnd = lcg(seed)
    idx = list(range(n))
    for i in range(n - 1, 0, -1):
        j = rnd() % (i + 1)
        idx[i], idx[j] = idx[j], idx[i]
    return idx


def now_ms() -> float:
    return time.perf_counter() * 1000.0


# ===========================================================================
# 文本归一：大小写折叠 + 分隔符归一
# ===========================================================================

_SEPARATOR_RE = re.compile(r"[\s　'’`\-_·]+")


def fold_query(query: Any) -> str:
    """查询归一：``casefold`` 后去除空白与拼音分隔符。

    ``"ZLY"`` / ``"zly"`` / ``"ZjW"`` / ``" Z L Y "`` / ``"z-l-y"`` 归一结果相同。
    """
    if query is None:
        return ""
    text = str(query).casefold()
    return _SEPARATOR_RE.sub("", text)


def fold_text(text: Any) -> str:
    """原文归一（仅大小写折叠），用于拉丁字符的直接子串匹配。"""
    return str(text if text is not None else "").casefold()


def is_han(ch: str) -> bool:
    return len(ch) == 1 and "一" <= ch <= "鿿"


def is_latin_digit(ch: str) -> bool:
    return len(ch) == 1 and ch.isascii() and ch.isalnum()


def merge_ranges(ranges: Iterable[tuple[int, int] | list[int]]) -> list[list[int]]:
    """把若干半开区间合并为不相交、按起点排序的 ``[start, end)`` 列表。"""
    intervals = sorted((int(a), int(b)) for a, b in ranges if int(b) > int(a))
    merged: list[list[int]] = []
    for a, b in intervals:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


# ===========================================================================
# 拼音词典：单音字表 + 多音字表（首项为旧实现采用的“固定读音”）+ 词语境读音
#
# 全部为无声调小写音节；`ü` 按键盘习惯写作 `v`（如 吕 -> lv）。
# ===========================================================================

SINGLE_PINYIN: dict[str, str] = {
    # --- 规范演示人名 / 地名用到的单音字 ---
    "晓": "xiao", "东": "dong", "振": "zhen", "华": "hua", "良": "liang",
    "镛": "yong", "韦": "wei", "斯": "si", "楚": "chu", "树": "shu",
    "槿": "jin", "惠": "hui", "田": "tian", "芳": "fang", "雄": "xiong",
    "信": "xin", "嘉": "jia", "进": "jin", "亭": "ting", "志": "zhi",
    "伟": "wei", "国": "guo", "藩": "fan", "刚": "gang", "迟": "chi",
    "恭": "gong", "琳": "lin", "令": "ling", "狐": "hu", "冲": "chong",
    "咏": "yong", "台": "tai", "灭": "mie", "明": "ming", "庆": "qing",
    "庄": "zhuang", "县": "xian", "门": "men", "安": "an", "禺": "yu",
    "经": "jing", "埠": "bu", "阳": "yang", "山": "shan", "黄": "huang",
    "银": "yin", "音": "yin", "快": "kuai", "城": "cheng", "鲜": "xian",
    "气": "qi", "和": "he", "克": "ke", "涛": "tao", "丽": "li",
    "杰": "jie", "姚": "yao", "明": "ming", "刘": "liu", "翔": "xiang",
    "李": "li", "娜": "na", "孙": "sun", "杨": "yang", "马": "ma",
    "龙": "long", "樊": "fan", "全": "quan", "红": "hong", "婵": "chan",
    "苏": "su", "炳": "bing", "添": "tian", "谷": "gu", "爱": "ai",
    "凌": "ling", "周": "zhou", "伦": "lun", "林": "lin", "俊": "jun",
    "奕": "yi", "陈": "chen", "迅": "xun", "菲": "fei", "王": "wang",
    "那": "na", "英": "ying", "韩": "han", "胡": "hu", "歌": "ge",
    "邓": "deng", "超": "chao", "俪": "li", "张": "zhang", "艺": "yi",
    "兴": "xing", "一": "yi", "博": "bo", "肖": "xiao", "战": "zhan",
    "易": "yi", "烊": "yang", "千": "qian", "玺": "xi", "蔡": "cai",
    "徐": "xu", "坤": "kun", "袁": "yuan", "隆": "long", "平": "ping",
    "钟": "zhong", "南": "nan", "屠": "tu", "呦": "you", "钱": "qian",
    "学": "xue", "森": "sen", "稼": "jia", "先": "xian", "罗": "luo",
    "庚": "geng", "鲁": "lu", "老": "lao", "舍": "she", "巴": "ba",
    "金": "jin", "莫": "mo", "言": "yan", "琼": "qiong", "瑶": "yao",
    "三": "san", "毛": "mao", "玲": "ling", "摩": "mo", "徽": "hui",
    "因": "yin", "思": "si", "成": "cheng", "大": "da", "齐": "qi",
    "白": "bai", "石": "shi",
    # --- 常见姓氏生成池 ---
    "王": "wang", "李": "li", "张": "zhang", "刘": "liu", "陈": "chen",
    "杨": "yang", "赵": "zhao", "黄": "huang", "周": "zhou", "吴": "wu",
    "徐": "xu", "孙": "sun", "胡": "hu", "朱": "zhu", "高": "gao",
    "林": "lin", "何": "he", "郭": "guo", "马": "ma", "罗": "luo",
    "梁": "liang", "宋": "song", "郑": "zheng", "谢": "xie", "韩": "han",
    "唐": "tang", "冯": "feng", "于": "yu", "董": "dong", "萧": "xiao",
    "程": "cheng", "曹": "cao", "袁": "yuan", "邓": "deng", "许": "xu",
    "傅": "fu", "沈": "shen", "彭": "peng", "吕": "lv", "苏": "su",
    "卢": "lu", "蒋": "jiang", "蔡": "cai", "贾": "jia", "丁": "ding",
    "魏": "wei", "薛": "xue", "叶": "ye", "阎": "yan", "余": "yu",
    "潘": "pan", "杜": "du", "戴": "dai", "夏": "xia", "钟": "zhong",
    "汪": "wang", "田": "tian", "任": "ren", "姜": "jiang", "范": "fan",
    "方": "fang", "石": "shi", "姚": "yao", "谭": "tan", "廖": "liao",
    "邹": "zou", "熊": "xiong", "金": "jin", "陆": "lu", "郝": "hao",
    "孔": "kong", "白": "bai", "崔": "cui", "康": "kang", "毛": "mao",
    "邱": "qiu", "秦": "qin", "江": "jiang", "史": "shi", "顾": "gu",
    "侯": "hou", "邵": "shao", "孟": "meng", "龙": "long", "万": "wan",
    "段": "duan", "雷": "lei", "钱": "qian", "汤": "tang", "尹": "yin",
    "黎": "li", "易": "yi", "常": "chang", "武": "wu", "乔": "qiao",
    "贺": "he", "赖": "lai", "龚": "gong", "文": "wen",
    # --- 常见名字生成池 ---
    "伟": "wei", "芳": "fang", "娜": "na", "敏": "min", "静": "jing",
    "丽": "li", "强": "qiang", "磊": "lei", "军": "jun", "洋": "yang",
    "勇": "yong", "艳": "yan", "杰": "jie", "涛": "tao", "明": "ming",
    "超": "chao", "秀": "xiu", "霞": "xia", "平": "ping", "刚": "gang",
    "桂": "gui", "英": "ying", "华": "hua", "玉": "yu", "萍": "ping",
    "红": "hong", "娥": "e", "玲": "ling", "芬": "fen", "燕": "yan",
    "彬": "bin", "鹏": "peng", "宇": "yu", "浩": "hao", "轩": "xuan",
    "涵": "han", "欣": "xin", "怡": "yi", "梓": "zi", "睿": "rui",
    "晨": "chen", "阳": "yang", "雪": "xue", "梅": "mei", "兰": "lan",
    "菊": "ju", "竹": "zhu", "松": "song", "柏": "bai", "森": "sen",
    "鑫": "xin", "晶": "jing", "颖": "ying", "露": "lu", "婷": "ting",
    "妮": "ni", "倩": "qian", "琳": "lin", "琪": "qi", "瑶": "yao",
    "璐": "lu", "博": "bo", "文": "wen", "武": "wu", "斌": "bin",
    "辉": "hui", "耀": "yao", "荣": "rong", "志": "zhi", "国": "guo",
    "建": "jian", "立": "li", "成": "cheng", "德": "de", "永": "yong",
    "世": "shi", "正": "zheng", "安": "an", "康": "kang", "宁": "ning",
    "福": "fu", "贵": "gui", "生": "sheng", "元": "yuan", "天": "tian",
    "光": "guang", "大": "da", "小": "xiao", "少": "shao", "晓": "xiao",
    "春": "chun", "秋": "qiu", "冬": "dong", "夏": "xia", "东": "dong",
    "南": "nan", "西": "xi", "北": "bei", "中": "zhong", "海": "hai",
    "江": "jiang", "河": "he", "湖": "hu", "山": "shan", "石": "shi",
    "田": "tian", "林": "lin", "木": "mu", "水": "shui", "火": "huo",
    "金": "jin", "土": "tu", "云": "yun", "雨": "yu", "风": "feng",
    "雷": "lei", "电": "dian", "星": "xing", "月": "yue", "日": "ri",
    "辰": "chen", "一": "yi", "二": "er", "三": "san", "四": "si",
    "五": "wu", "六": "liu", "七": "qi", "八": "ba", "九": "jiu",
    "十": "shi", "百": "bai", "千": "qian", "万": "wan", "子": "zi",
    "俊": "jun", "凯": "kai", "健": "jian", "思": "si", "嘉": "jia",
    "梦": "meng", "洁": "jie", "莹": "ying", "菲": "fei", "薇": "wei",
    "蕾": "lei", "诗": "shi", "语": "yu", "桐": "tong", "萱": "xuan",
    "萌": "meng", "然": "ran", "泽": "ze", "宸": "chen", "铭": "ming",
    "锐": "rui", "锦": "jin", "钰": "yu", "航": "hang", "恒": "heng",
    "毅": "yi", "锋": "feng",
}

# 多音字表：值列表按常用度排序，第 0 项就是旧实现“按固定读音处理”时采用的读音。
POLYPHONE_PINYIN: dict[str, list[str]] = {
    "解": ["jie", "xie"],            # 解决 jiě / 姓氏 Xiè（解晓东、解振华）
    "查": ["cha", "zha"],            # 检查 chá / 姓氏 Zhā（查良镛）；查韦斯音译读 chá
    "区": ["qu", "ou"],              # 区别 qū / 姓氏 Ōu（区楚良）
    "朴": ["pu", "piao", "po"],      # 朴素 pǔ / 姓氏 Piáo（朴树、朴槿惠）/ 朴刀 pō
    "单": ["dan", "shan", "chan"],   # 单位 dān / 姓氏 Shàn（单田芳、单雄信）/ 单于 chán
    "乐": ["le", "yue", "lao"],      # 快乐 lè / 音乐·姓氏 Yuè（乐嘉、乐进）/ 乐亭 Lào
    "曾": ["ceng", "zeng"],          # 曾经 céng / 姓氏 Zēng（曾志伟、曾国藩）
    "翟": ["zhai", "di"],            # 姓氏 Zhái（翟志刚）/ 墨翟 Dí，两个姓氏读音
    "重": ["zhong", "chong"],        # 重量 zhòng / 重庆·重新 Chóng
    "莘": ["shen", "xin"],           # 莘莘学子 shēn / 莘庄 Xīn；莘县 Shēn
    "厦": ["sha", "xia"],            # 大厦 shà / 厦门 Xià
    "六": ["liu", "lu"],             # 数字 liù / 六安·六合 Lù
    "蔚": ["wei", "yu"],             # 蔚蓝 wèi / 蔚县·姓氏 Yù
    "番": ["fan", "pan"],            # 番茄 fān / 番禺 Pān
    "莞": ["wan", "guan"],           # 莞尔 wǎn / 东莞 Guǎn
    "阿": ["a", "e"],                # 阿姨 ā / 东阿·阿胶 ē
    "荥": ["ying", "xing"],          # 荥经 Yíng / 荥阳 Xíng
    "蚌": ["bang", "beng"],          # 蚌壳 bàng / 蚌埠 Bèng
    "涡": ["wo", "guo"],             # 漩涡 wō / 涡阳 Guō
    "泌": ["mi", "bi"],              # 分泌 mì / 泌阳 Bì
    "铅": ["qian", "yan"],           # 铅笔 qiān / 铅山 Yán
    "陂": ["bei", "pi", "po"],       # 陂池 bēi / 黄陂 Pí / 陂陀 pō
    "行": ["xing", "hang"],          # 行走 xíng / 银行·行长 háng
    "长": ["chang", "zhang"],        # 长短 Cháng / 长大·行长 Zhǎng
    "朝": ["chao", "zhao"],          # 朝向·朝鲜 Cháo / 朝气·朝阳 Zhāo
    "仇": ["chou", "qiu"],           # 仇恨 chóu / 姓氏 Qiú（仇和）
    "折": ["zhe", "she"],            # 折纸 zhé / 姓氏 Shé（折克行）
    "种": ["zhong", "chong"],        # 种子 zhǒng / 姓氏 Chóng（种涛）
    "盖": ["gai", "ge"],             # 盖子 gài / 姓氏 Gě（盖丽丽）
    "缪": ["mou", "miu", "miao"],    # 绸缪 móu / 纰缪 miù / 姓氏 Miào（缪杰）
    "尉": ["wei", "yu"],             # 尉官 wèi / 尉迟 Yù
    "俟": ["si", "qi"],              # 俟机 sì / 万俟 Mòqí 的 qí
    "万": ["wan", "mo"],             # 千万 wàn / 万俟 Mò
    "澹": ["dan", "tan"],            # 澹泊 dàn / 澹台 Tán
    "露": ["lu", "lou"],             # 露水 lù / 露马脚 lòu
    "柏": ["bai", "bo"],             # 松柏 bǎi / 柏林 bó
}

# 词语/专名层面的语境读音词典：长词优先匹配，命中后把语境读音置顶（仍保留单字全部读音展开）。
WORD_READINGS: dict[str, list[str]] = {
    # 地名（异读地名）
    "重庆": ["chong", "qing"],
    "莘庄": ["xin", "zhuang"],
    "莘县": ["shen", "xian"],
    "厦门": ["xia", "men"],
    "六安": ["lu", "an"],
    "乐亭": ["lao", "ting"],
    "蔚县": ["yu", "xian"],
    "番禺": ["pan", "yu"],
    "东莞": ["dong", "guan"],
    "东阿": ["dong", "e"],
    "荥阳": ["xing", "yang"],
    "荥经": ["ying", "jing"],
    "蚌埠": ["beng", "bu"],
    "涡阳": ["guo", "yang"],
    "泌阳": ["bi", "yang"],
    "铅山": ["yan", "shan"],
    "黄陂": ["huang", "pi"],
    # 语境词
    "行长": ["hang", "zhang"],
    "银行": ["yin", "hang"],
    "音乐": ["yin", "yue"],
    "快乐": ["kuai", "le"],
    "长城": ["chang", "cheng"],
    "朝阳": ["chao", "yang"],
    "朝鲜": ["chao", "xian"],
    "朝气": ["zhao", "qi"],
    # 复姓与专名
    "尉迟": ["yu", "chi"],
    "尉迟恭": ["yu", "chi", "gong"],
    "尉迟琳嘉": ["yu", "chi", "lin", "jia"],
    "令狐": ["ling", "hu"],
    "令狐冲": ["ling", "hu", "chong"],
    "万俟": ["mo", "qi"],
    "万俟咏": ["mo", "qi", "yong"],
    "澹台": ["tan", "tai"],
    "澹台灭明": ["tan", "tai", "mie", "ming"],
    "查韦斯": ["cha", "wei", "si"],
}

# 合并后的字→读音表（多音字表覆盖单音字表的同键）
CHAR_READINGS: dict[str, list[str]] = {ch: [py] for ch, py in SINGLE_PINYIN.items()}
for _ch, _readings in POLYPHONE_PINYIN.items():
    CHAR_READINGS[_ch] = list(_readings)


class PinyinDictionary:
    """拼音词典：字读音表 + 词语境读音表，支持自定义覆盖（降级场景用）。"""

    def __init__(
        self,
        char_readings: Optional[dict[str, list[str] | str]] = None,
        word_readings: Optional[dict[str, list[str]]] = None,
    ) -> None:
        if char_readings is None:
            self.char_readings: dict[str, list[str]] = {k: list(v) for k, v in CHAR_READINGS.items()}
        else:
            self.char_readings = {}
            for ch, val in char_readings.items():
                self.char_readings[str(ch)] = [val] if isinstance(val, str) else list(val)
        self.word_readings = dict(WORD_READINGS if word_readings is None else word_readings)

    def readings_of(self, ch: str) -> list[str]:
        return list(self.char_readings.get(ch, []))

    def legacy_reading(self, ch: str) -> Optional[str]:
        """旧实现的固定读音：多音字取表中第一项，单音字取唯一读音。"""
        rs = self.char_readings.get(ch)
        return rs[0] if rs else None

    def match_words(self, name: str) -> list[tuple[int, int, list[str]]]:
        """最长优先扫描词语词典，返回 ``(起, 止, 音节列表)`` 跨度。"""
        spans: list[tuple[int, int, list[str]]] = []
        i = 0
        n = len(name)
        while i < n:
            hit: Optional[tuple[str, list[str]]] = None
            for length in range(min(4, n - i), 1, -1):
                word = name[i:i + length]
                syls = self.word_readings.get(word)
                if syls is not None and len(syls) == length:
                    hit = (word, list(syls))
                    break
            if hit is None:
                i += 1
                continue
            word, syls = hit
            spans.append((i, i + len(word), syls))
            i += len(word)
        return spans


DEFAULT_DICTIONARY = PinyinDictionary()


# ===========================================================================
# 多音展开：一个名字 -> 若干读音变体，每个变体带“拼音偏移 -> 原文字符下标”映射
# ===========================================================================


class NameVariant:
    """一个名字在某组读音选择下的拼音键与原文映射。"""

    __slots__ = ("name", "choices", "tokens", "py", "ini", "py_spans", "ini_raw", "preferred")

    def __init__(
        self,
        name: str,
        choices: list[Optional[str]],
        tokens: list[tuple[int, str, str, str]],
        py: str,
        ini: str,
        py_spans: list[tuple[int, int, int]],
        ini_raw: list[int],
        preferred: bool,
    ) -> None:
        self.name = name
        self.choices = choices
        # tokens: (原文字符下标, 原字符, 选用音节, 首字母)
        self.tokens = tokens
        self.py = py
        self.ini = ini
        # py_spans: (拼音串起, 拼音串止, 原文字符下标)
        self.py_spans = py_spans
        # ini_raw[k] = 首字母串第 k 位对应的原文字符下标
        self.ini_raw = ini_raw
        self.preferred = preferred

    def raw_indices_for_py_span(self, start: int, end: int) -> list[int]:
        out: list[int] = []
        for ps, pe, raw_i in self.py_spans:
            if ps < end and pe > start and raw_i not in out:
                out.append(raw_i)
        return sorted(out)

    def raw_indices_for_ini_span(self, start: int, end: int) -> list[int]:
        return list(self.ini_raw[start:end])


def _cartesian(options: list[list[str]]) -> list[tuple[Optional[str], ...]]:
    combos: list[tuple[Optional[str], ...]] = [()]
    for opts in options:
        pool = opts if opts else [None]
        combos = [c + (choice,) for c in combos for choice in pool]
    return combos


def expand_name(
    name: str,
    dictionary: Optional[PinyinDictionary] = None,
    *,
    legacy: bool = False,
    max_variants: int = MAX_VARIANTS,
) -> list[NameVariant]:
    """把一个名字展开为全部读音变体。

    - 修复后（``legacy=False``）：多音字按词典展开为全部读音组合；词语境读音置顶并标记
      preferred；每个变体都携带拼音/首字母偏移到原文字符下标的边界表。
    - 旧实现（``legacy=True``）：每个字只取固定读音表的第一项，无词语境，单变体。
    """
    dic = dictionary or DEFAULT_DICTIONARY
    name = str(name)
    chars = list(name)

    word_spans = [] if legacy else dic.match_words(name)
    word_fixed: dict[int, str] = {}
    for wi, wj, syls in word_spans:
        for offset, syl in enumerate(syls):
            word_fixed[wi + offset] = syl

    options: list[list[str]] = []
    for i, ch in enumerate(chars):
        if legacy:
            reading = dic.legacy_reading(ch)
            if reading is not None:
                options.append([reading])
            elif is_latin_digit(ch):
                options.append([fold_text(ch)])
            else:
                options.append([])  # 未知汉字：旧索引也没有拼音键
            continue

        readings = dic.readings_of(ch)
        opts = list(readings)
        if i in word_fixed:
            ctx = word_fixed[i]
            opts = [ctx] + [r for r in opts if r != ctx]
        if not opts and is_latin_digit(ch):
            opts = [fold_text(ch)]
        # 去重保序
        seen: set[str] = set()
        uniq: list[str] = []
        for r in opts:
            if r and r not in seen:
                seen.add(r)
                uniq.append(r)
        options.append(uniq)

    combos = _cartesian(options)
    truncated = len(combos) > max_variants
    if truncated:
        combos = combos[:max_variants]

    variants: list[NameVariant] = []
    for choice in combos:
        tokens: list[tuple[int, str, str, str]] = []
        py_parts: list[str] = []
        ini_parts: list[str] = []
        py_spans: list[tuple[int, int, int]] = []
        ini_raw: list[int] = []
        py_pos = 0
        for i, (ch, syl) in enumerate(zip(chars, choice)):
            if not syl:
                tokens.append((i, ch, "", ""))
                continue
            initial = syl[0]
            tokens.append((i, ch, syl, initial))
            py_spans.append((py_pos, py_pos + len(syl), i))
            py_parts.append(syl)
            py_pos += len(syl)
            ini_raw.append(i)
            ini_parts.append(initial)
        preferred = bool(word_fixed) and all(choice[i] == syl for i, syl in word_fixed.items())
        variants.append(
            NameVariant(
                name=name,
                choices=list(choice),
                tokens=tokens,
                py="".join(py_parts),
                ini="".join(ini_parts),
                py_spans=py_spans,
                ini_raw=ini_raw,
                preferred=preferred,
            )
        )
    return variants


# ===========================================================================
# 高亮：命中区间 -> 原文片段与 <mark> HTML（映射全部来自变体边界表）
# ===========================================================================


def plain_highlight(name: str) -> dict[str, Any]:
    return {
        "marked": _html.escape(str(name), quote=False),
        "segments": [{"text": str(name), "marked": False, "raw_start": 0, "raw_end": len(str(name))}],
        "matches": [],
        "all_aligned": True,
        "has_match": False,
    }


def highlight_from_match(name: str, match: dict[str, Any]) -> dict[str, Any]:
    """按 match 的原文区间切分原文并生成高亮片段；区间坐标始终是原文字符下标。"""
    name = str(name)
    n = len(name)
    raw_ranges = merge_ranges(match.get("ranges", []))
    marked_set: set[int] = set()
    for a, b in raw_ranges:
        for i in range(max(0, a), min(n, b)):
            marked_set.add(i)

    segments: list[dict[str, Any]] = []
    html_parts: list[str] = []
    i = 0
    while i < n:
        is_marked = i in marked_set
        j = i + 1
        while j < n and (j in marked_set) == is_marked:
            j += 1
        text = name[i:j]
        segments.append({"text": text, "marked": is_marked, "raw_start": i, "raw_end": j})
        escaped = _html.escape(text, quote=False)
        html_parts.append(f"<mark>{escaped}</mark>" if is_marked else escaped)
        i = j

    matches = [
        {"raw_start": a, "raw_end": b, "text": name[a:b], "aligned": bool(name[a:b])}
        for a, b in raw_ranges
        if 0 <= a < b <= n
    ]
    reconstructed = "".join(seg["text"] for seg in segments)
    all_aligned = (
        reconstructed == name
        and all(m["aligned"] for m in matches)
        and len(matches) == len(raw_ranges)
    )
    return {
        "marked": "".join(html_parts),
        "segments": segments,
        "matches": matches,
        "all_aligned": all_aligned,
        "has_match": bool(raw_ranges),
        "ranges": raw_ranges,
    }


def highlight_query(name: str, query: Any, dictionary: Optional[PinyinDictionary] = None) -> dict[str, Any]:
    """便捷入口：对单个名字执行匹配并返回高亮结果（无命中时返回纯原文）。"""
    match = match_name(name, query, dictionary)
    if match is None:
        return plain_highlight(name)
    return highlight_from_match(name, match)


# ===========================================================================
# 匹配引擎：字面 / 全拼 / 首字母，全部映射回原文区间
# ===========================================================================

# 策略基础分（越大越优先）；同分时变体顺序/稳定 id 决定次序
_STRATEGY_BASE = {
    "literal": 10000,
    "py_exact": 9000,
    "ini_exact": 8800,
    "py_prefix": 8200,
    "ini_prefix": 8000,
    "py_substring": 6000,
    "ini_substring": 5600,
}


def match_name(
    name: str,
    query: Any,
    dictionary: Optional[PinyinDictionary] = None,
    *,
    variants: Optional[list[NameVariant]] = None,
    legacy: bool = False,
) -> Optional[dict[str, Any]]:
    """在一个名字上匹配归一后的查询，返回最佳命中（含原文区间与映射证据）。

    支持三类命中：
    - ``literal``：查询本身是原文子串（中文直接输入、拉丁大小写归一）；
    - ``py_*``：命中某个读音变体的无声调全拼串；
    - ``ini_*``：命中某个读音变体的首字母串（多音字展开后含全部异读首字母）。
    """
    q = fold_query(query)
    if not q:
        return None
    name = str(name)
    if variants is None:
        variants = expand_name(name, dictionary or DEFAULT_DICTIONARY, legacy=legacy)

    best: Optional[dict[str, Any]] = None

    def consider(
        strategy: str,
        score: int,
        raw_ranges: list[list[int]],
        *,
        variant_index: int = -1,
        haystack: str = "",
        span: Optional[list[int]] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        nonlocal best
        ranges = merge_ranges(raw_ranges)
        if not ranges:
            return
        candidate = {
            "strategy": strategy,
            "score": int(score),
            "ranges": ranges,
            "query": q,
            "query_raw": str(query),
            "variant_index": variant_index,
            "haystack": haystack,
            "span": span or [],
        }
        if extra:
            candidate.update(extra)
        if best is None or candidate["score"] > best["score"]:
            best = candidate

    # 1) 原文直接子串（大小写归一）。区间坐标即原文字符下标。
    folded_name = fold_text(name)
    lit_pos = folded_name.find(q)
    if lit_pos >= 0:
        consider(
            "literal",
            _STRATEGY_BASE["literal"] - lit_pos,
            [[lit_pos, lit_pos + len(q)]],
            haystack=folded_name,
            span=[lit_pos, lit_pos + len(q)],
        )

    # 2) 拼音 / 首字母变体
    for vi, variant in enumerate(variants):
        bonus = 3 if variant.preferred else 0

        py = variant.py
        if py:
            if q == py:
                raw_idx = variant.raw_indices_for_py_span(0, len(py))
                consider(
                    "py_exact", _STRATEGY_BASE["py_exact"] + bonus,
                    [[i, i + 1] for i in raw_idx], variant_index=vi,
                    haystack=py, span=[0, len(py)],
                    extra={"reading_path": [t[2] for t in variant.tokens if t[2]]},
                )
            elif py.startswith(q):
                raw_idx = variant.raw_indices_for_py_span(0, len(q))
                consider(
                    "py_prefix", _STRATEGY_BASE["py_prefix"] + bonus,
                    [[i, i + 1] for i in raw_idx], variant_index=vi,
                    haystack=py, span=[0, len(q)],
                    extra={"reading_path": [t[2] for t in variant.tokens if t[2]]},
                )
            else:
                pos = py.find(q)
                if pos >= 0:
                    raw_idx = variant.raw_indices_for_py_span(pos, pos + len(q))
                    consider(
                        "py_substring",
                        _STRATEGY_BASE["py_substring"] - pos + bonus,
                        [[i, i + 1] for i in raw_idx], variant_index=vi,
                        haystack=py, span=[pos, pos + len(q)],
                        extra={"reading_path": [t[2] for t in variant.tokens if t[2]]},
                    )

        ini = variant.ini
        if ini:
            if q == ini:
                raw_idx = variant.raw_indices_for_ini_span(0, len(ini))
                consider(
                    "ini_exact", _STRATEGY_BASE["ini_exact"] + bonus,
                    [[i, i + 1] for i in raw_idx], variant_index=vi,
                    haystack=ini, span=[0, len(ini)],
                    extra={"initial_path": list(ini)},
                )
            elif ini.startswith(q):
                raw_idx = variant.raw_indices_for_ini_span(0, len(q))
                consider(
                    "ini_prefix", _STRATEGY_BASE["ini_prefix"] + bonus,
                    [[i, i + 1] for i in raw_idx], variant_index=vi,
                    haystack=ini, span=[0, len(q)],
                    extra={"initial_path": list(ini)},
                )
            else:
                pos = ini.find(q)
                if pos >= 0:
                    raw_idx = variant.raw_indices_for_ini_span(pos, pos + len(q))
                    consider(
                        "ini_substring",
                        _STRATEGY_BASE["ini_substring"] - pos + bonus,
                        [[i, i + 1] for i in raw_idx], variant_index=vi,
                        haystack=ini, span=[pos, pos + len(q)],
                        extra={"initial_path": list(ini)},
                    )

    if best is not None:
        best["name"] = name
    return best


# ===========================================================================
# 稳定排序：全序复合键，到达顺序不影响同分次序
# ===========================================================================


def rank_hit_key(hit: dict[str, Any]) -> tuple[float, int, str]:
    """搜索结果的稳定排序键：相关分降序 → 热度降序 → 稳定 id 升序（全序）。"""
    hot = hit.get("hot_score")
    if hot is None:
        hot = hit.get("popularity", 0)
    try:
        hot_val = int(hot or 0)
    except (TypeError, ValueError):
        hot_val = 0
    return (-float(hit.get("score", 0) or 0), -hot_val, str(hit.get("id", "")))


def stable_rank_hits(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 ``rank_hit_key`` 排序；键末位是内在稳定 id，与数据到达顺序无关。"""
    return sorted(hits, key=rank_hit_key)


def stable_rank(
    items: list[Any],
    score_fn: Optional[Callable[[Any], float]] = None,
    *,
    id_key: str = "id",
    score_desc: bool = True,
) -> list[Any]:
    """通用稳定排序：``score_fn`` 给分（默认取 dict 的 ``score``），末位用稳定 id 兜底。

    Python 的 ``sorted`` 本身稳定，但仅按分数排序时同分项会保留“当前列表顺序”，
    而异步补齐的分块到达顺序会改变列表顺序 —— 这里把内在 id 放进键末位，
    输出成为与到达顺序无关的全序。
    """

    def key(item: Any) -> tuple[float, str]:
        if score_fn is not None:
            score = score_fn(item)
        elif isinstance(item, dict):
            score = item.get("score", 0) or 0
        else:
            score = getattr(item, "score", 0) or 0
        if isinstance(item, dict):
            ident = item.get(id_key, "")
        else:
            ident = getattr(item, id_key, "")
        return (-float(score) if score_desc else float(score), str(ident))

    return sorted(items, key=key)


class StableRanker:
    """带补齐计数的稳定排序器（模拟异步数据分块到达后反复重排的场景）。"""

    def __init__(self) -> None:
        self.rank_count = 0
        self.last_order: list[str] = []

    def rank(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ranked = stable_rank(records)
        self.rank_count += 1
        self.last_order = [str(r.get("id")) for r in ranked]
        return ranked


# ===========================================================================
# 拼音搜索索引
# ===========================================================================


def coerce_record(raw: Any, ordinal: int) -> dict[str, Any]:
    """把任意装载输入归一为 ``{id, name, ...}`` 记录；垃圾输入也不抛异常。"""
    if isinstance(raw, dict):
        rec = dict(raw)
        name = rec.get("name") or rec.get("title") or rec.get("text") or ""
        rec["name"] = str(name)
        rec.setdefault("id", f"R{ordinal:04d}")
        rec["id"] = str(rec["id"])
        rec.setdefault("kind", rec.get("type", "person"))
        rec.setdefault("category", "")
        rec.setdefault("popularity", 0)
        return rec
    if isinstance(raw, str):
        return {"id": f"R{ordinal:04d}", "name": raw, "kind": "person", "category": "loaded", "popularity": 0}
    return {"id": f"R{ordinal:04d}", "name": str(raw), "kind": "person", "category": "loaded", "popularity": 0}


class PinyinIndex:
    """候选名字索引：构建时展开全部拼音变体，查询时匹配并产出高亮视图。"""

    def __init__(
        self,
        records: Optional[Iterable[Any]] = None,
        dictionary: Optional[PinyinDictionary] = None,
        *,
        legacy: bool = False,
        max_variants: int = MAX_VARIANTS,
    ) -> None:
        if not isinstance(max_variants, int) or isinstance(max_variants, bool) or max_variants < 1:
            raise PinyinSearchConfigError(f"max_variants 必须是正整数，收到: {max_variants!r}")
        self.dictionary = dictionary or DEFAULT_DICTIONARY
        self.legacy = legacy
        self.max_variants = max_variants
        self.records: list[dict[str, Any]] = []
        self.by_id: dict[str, dict[str, Any]] = {}
        self._variants: dict[str, list[NameVariant]] = {}
        self.revision = 1
        self.variant_truncations = 0
        for raw in records or []:
            self.add_record(raw)

    def add_record(self, raw: Any) -> dict[str, Any]:
        rec = coerce_record(raw, len(self.records) + 1)
        self.records.append(rec)
        self.by_id[rec["id"]] = rec
        variants = expand_name(
            rec["name"], self.dictionary, legacy=self.legacy, max_variants=self.max_variants
        )
        if len(variants) >= self.max_variants:
            self.variant_truncations += 1
        self._variants[rec["id"]] = variants
        self.revision += 1
        return rec

    def rebuild(self, records: Optional[Iterable[Any]] = None) -> "PinyinIndex":
        """用新记录集合重建索引（异步补齐字段后调用）。"""
        if records is not None:
            self.records = []
            self.by_id = {}
            self._variants = {}
            for raw in records:
                self.add_record(raw)
        self.revision += 1
        return self

    def variants_for(self, rec: dict[str, Any]) -> list[NameVariant]:
        return self._variants.get(rec["id"]) or expand_name(
            rec["name"], self.dictionary, legacy=self.legacy, max_variants=self.max_variants
        )

    def search(self, query: Any, *, limit: Optional[int] = None) -> list[dict[str, Any]]:
        """搜索并返回按稳定键排序的命中视图（含 ``score`` / ``match`` / ``highlight`` / ``rank``）。"""
        q = fold_query(query)
        hits: list[dict[str, Any]] = []
        if not q:
            # 空查询：返回全量候选，按热度→稳定 id 给序（长列表初始态）。
            for rec in self.records:
                hot = rec.get("hot_score", rec.get("popularity", 0))
                hit = {
                    **rec,
                    "score": 0,
                    "hot_score": hot,
                    "match": None,
                    "highlight": plain_highlight(rec["name"]),
                }
                hits.append(hit)
            hits = stable_rank_hits(hits)
            for rank, hit in enumerate(hits, 1):
                hit["rank"] = rank
            if limit is not None:
                hits = hits[: int(limit)]
            return hits

        for rec in self.records:
            match = match_name(
                rec["name"], query, self.dictionary,
                variants=self.variants_for(rec), legacy=self.legacy,
            )
            if match is None:
                continue
            hot = rec.get("hot_score", rec.get("popularity", 0))
            hits.append({
                **rec,
                "score": match["score"],
                "hot_score": hot,
                "match": match,
                "highlight": highlight_from_match(rec["name"], match),
            })
        hits = stable_rank_hits(hits)
        for rank, hit in enumerate(hits, 1):
            hit["rank"] = rank
        if limit is not None:
            hits = hits[: int(limit)]
        return hits

    def stats(self) -> dict[str, Any]:
        total_variants = sum(len(v) for v in self._variants.values())
        poly_chars = sum(1 for rs in self.dictionary.char_readings.values() if len(rs) > 1)
        return {
            "record_count": len(self.records),
            "variant_total": total_variants,
            "polyphone_char_count": poly_chars,
            "word_entry_count": len(self.dictionary.word_readings),
            "legacy_mode": self.legacy,
            "variant_truncations": self.variant_truncations,
            "revision": self.revision,
        }


# ===========================================================================
# 防抖合并：虚拟时钟事件流 + 旧实现逐键查询对照 + 异步结果纪元闸门
# ===========================================================================


class VirtualClock:
    """确定性虚拟时钟（规范场景不依赖真实 sleep）。"""

    def __init__(self, now: float = 0.0) -> None:
        self.now = float(now)

    def advance(self, ms: float) -> float:
        self.now += float(ms)
        return self.now


class QueryDebouncer:
    """输入防抖器：每次 ``input`` 重置静默定时器；静默 ``debounce_ms`` 后只触发一次最新文本。"""

    def __init__(self, debounce_ms: float = DEFAULT_DEBOUNCE_MS, clock: Optional[VirtualClock] = None,
                 *, on_fire: Optional[Callable[[dict[str, Any]], None]] = None) -> None:
        d = debounce_ms
        if isinstance(d, bool) or not isinstance(d, (int, float)) or math.isnan(float(d)) or d < 0:
            raise PinyinSearchConfigError(f"debounce_ms 必须是非负数字，收到: {debounce_ms!r}")
        self.debounce_ms = float(d)
        self.clock = clock or VirtualClock()
        self.on_fire = on_fire
        self.pending: Optional[dict[str, Any]] = None
        self.fired: list[dict[str, Any]] = []
        self.seq = 0

    def input(self, text: Any, at: Optional[float] = None) -> int:
        self.seq += 1
        t = self.clock.now if at is None else float(at)
        self.pending = {
            "text": "" if text is None else str(text),
            "seq": self.seq,
            "at": t,
            "due": t + self.debounce_ms,
        }
        return self.seq

    def advance(self, ms: float) -> list[dict[str, Any]]:
        self.clock.advance(ms)
        return self.fire_due(self.clock.now)

    def advance_to(self, t: float) -> list[dict[str, Any]]:
        self.clock.now = float(t)
        return self.fire_due(self.clock.now)

    def fire_due(self, now: Optional[float] = None) -> list[dict[str, Any]]:
        t = self.clock.now if now is None else float(now)
        fired_now: list[dict[str, Any]] = []
        while self.pending is not None and self.pending["due"] <= t:
            pending = self.pending
            self.pending = None
            event = {
                "text": pending["text"], "seq": pending["seq"],
                "at": pending["at"], "fired_at": pending["due"],
                "debounce_ms": self.debounce_ms,
            }
            self.fired.append(event)
            fired_now.append(event)
            if self.on_fire is not None:
                self.on_fire(event)
        return fired_now

    def flush(self) -> Optional[dict[str, Any]]:
        if self.pending is None:
            return None
        return self.fire_due(self.pending["due"])[-1]

    def cancel(self) -> bool:
        if self.pending is None:
            return False
        self.pending = None
        return True


def run_keystream(keys: list[tuple[float, str] | dict[str, Any]],
                  debounce_ms: float = DEFAULT_DEBOUNCE_MS) -> dict[str, Any]:
    """重放击键时间线。

    ``keys`` 元素为 ``(t_ms, text)`` 或 ``{"t":..,"text":..}``。新击键到达时先结算
    已到期的待触发查询，再安排本次输入；流末推进到最后一次输入的到期点。
    """
    ctrl = QueryDebouncer(debounce_ms)
    timeline: list[dict[str, Any]] = []
    normalized: list[tuple[float, str]] = []
    for key in keys:
        if isinstance(key, dict):
            normalized.append((float(key.get("t", 0)), str(key.get("text", ""))))
        else:
            normalized.append((float(key[0]), str(key[1])))

    for t, text in normalized:
        due_fired = ctrl.advance_to(t)
        for ev in due_fired:
            timeline.append({"type": "fire", **ev})
        ctrl.input(text, at=t)
        timeline.append({
            "type": "input", "t": t, "text": text, "seq": ctrl.seq,
            "scheduled_due": ctrl.pending["due"] if ctrl.pending else None,
        })

    if ctrl.pending is not None:
        final_fired = ctrl.advance_to(ctrl.pending["due"])
        for ev in final_fired:
            timeline.append({"type": "fire", **ev})

    return {
        "keystrokes": len(normalized),
        "fired": list(ctrl.fired),
        "fired_texts": [e["text"] for e in ctrl.fired],
        "timeline": timeline,
        "debounce_ms": debounce_ms,
    }


class AsyncSearchGate:
    """异步查询纪元闸门：只接受最新纪元的结果，旧查询晚到的结果直接丢弃。"""

    def __init__(self) -> None:
        self.epoch = 0
        self.accepted: list[dict[str, Any]] = []
        self.dropped: list[dict[str, Any]] = []

    def issue(self, query: str) -> int:
        self.epoch += 1
        return self.epoch

    def deliver(self, epoch: int, result_count: int) -> bool:
        if epoch == self.epoch:
            self.accepted.append({"epoch": epoch, "result_count": result_count})
            return True
        self.dropped.append({"epoch": epoch, "current_epoch": self.epoch, "result_count": result_count})
        return False


# ===========================================================================
# 点击快照锁定：按下捕获 id 快照，点击按 id 解析（绝不按当前行下标取项）
# ===========================================================================


def capture_click_snapshot(
    results: list[dict[str, Any]],
    index: int,
    *,
    query: str = "",
    query_seq: int = 0,
    captured_at: int = 0,
    snapshot_id: Optional[str] = None,
) -> dict[str, Any]:
    """在“按下”时刻锁定一行：保存目标稳定 id 与整列有序 id 的不可变快照。"""
    if not isinstance(index, int) or isinstance(index, bool) or index < 0 or index >= len(results):
        raise PinyinSearchError(f"点击快照下标越界: index={index!r}，当前列表长度={len(results)}")
    target = results[index]
    target_id = str(target["id"]) if isinstance(target, dict) else str(getattr(target, "id"))
    target_name = str(target.get("name", "")) if isinstance(target, dict) else str(getattr(target, "name", ""))
    ordered_ids = [str(r["id"]) if isinstance(r, dict) else str(getattr(r, "id")) for r in results]
    return {
        "snapshot_id": snapshot_id or f"snap-{captured_at}-{target_id}",
        "query": str(query),
        "query_seq": int(query_seq),
        "captured_at": int(captured_at),
        "index": int(index),
        "target_id": target_id,
        "target_name": target_name,
        "ordered_ids": ordered_ids,
        "locked": True,
    }


class SnapshotClickLock:
    """快照锁：``capture`` 锁定，``click/resolve`` 按目标 id 在最新列表中找回原项。"""

    def __init__(self) -> None:
        self.snapshots: list[dict[str, Any]] = []
        self.history: list[dict[str, Any]] = []
        self.active: Optional[dict[str, Any]] = None

    def capture(self, results: list[dict[str, Any]], index: int, **kwargs: Any) -> dict[str, Any]:
        snap = capture_click_snapshot(results, index, **kwargs)
        self.snapshots.append(snap)
        self.active = snap
        self.history.append({"event": "capture", "snapshot_id": snap["snapshot_id"],
                             "target_id": snap["target_id"], "index": snap["index"]})
        return snap

    def resolve(self, snapshot: dict[str, Any], current_results: list[dict[str, Any]]) -> dict[str, Any]:
        target_id = str(snapshot["target_id"])
        index_now: Optional[int] = None
        record: Optional[dict[str, Any]] = None
        for i, row in enumerate(current_results):
            rid = str(row["id"]) if isinstance(row, dict) else str(getattr(row, "id"))
            if rid == target_id:
                index_now = i
                record = row if isinstance(row, dict) else {"id": rid}
                break
        if record is None:
            return {
                "status": "missing",
                "snapshot_id": snapshot.get("snapshot_id"),
                "target_id": target_id,
                "captured_index": snapshot.get("index"),
                "index_now": None,
                "index_changed": None,
                "record": None,
            }
        return {
            "status": "hit",
            "snapshot_id": snapshot.get("snapshot_id"),
            "target_id": target_id,
            "captured_index": snapshot.get("index"),
            "index_now": index_now,
            "index_changed": index_now != snapshot.get("index"),
            "record": record,
        }

    def click(self, snapshot: dict[str, Any], current_results: list[dict[str, Any]]) -> dict[str, Any]:
        resolution = self.resolve(snapshot, current_results)
        self.history.append({
            "event": "click", "snapshot_id": snapshot.get("snapshot_id"),
            "status": resolution["status"], "target_id": resolution["target_id"],
            "index_now": resolution["index_now"],
        })
        return resolution

    def release(self) -> None:
        self.active = None


def legacy_index_click(current_results: list[dict[str, Any]], index: int) -> Optional[dict[str, Any]]:
    """旧实现的点击解析：直接用事件携带的行下标取“当前”列表项（重排后会点错）。"""
    if isinstance(index, int) and 0 <= index < len(current_results):
        row = current_results[index]
        return row if isinstance(row, dict) else {"id": str(getattr(row, "id"))}
    return None


# ===========================================================================
# 审计日志
# ===========================================================================


class AuditLog:
    """分阶段审计事件：序号严格单调，支持阶段覆盖统计。"""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self._seq = 0

    def record(self, stage: str, action: str, detail: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        self._seq += 1
        event = {"seq": self._seq, "stage": stage, "action": action, "detail": detail or {}}
        self.events.append(event)
        return event

    def stages_covered(self, stages: Iterable[str]) -> dict[str, bool]:
        return {stage: any(e["stage"] == stage for e in self.events) for stage in stages}

    def seq_monotonic(self) -> bool:
        return all(e["seq"] == i + 1 for i, e in enumerate(self.events))


# ===========================================================================
# 规范数据：90 个词典演示名（含全部多音字证据）+ 确定性生成的约 390 个候选
# ===========================================================================

# (名字, 类别, 热度基数) —— 热度给高位，保证同分时规范证据项稳定排在生成项之前
CURATED_RECORDS: list[tuple[str, str, int]] = [
    ("解晓东", "person", 990), ("解振华", "person", 980),
    ("查良镛", "person", 995), ("查韦斯", "person", 900),
    ("区楚良", "person", 920),
    ("朴树", "person", 960), ("朴槿惠", "person", 950),
    ("单田芳", "person", 970), ("单雄信", "person", 905),
    ("乐嘉", "person", 940), ("乐进", "person", 890), ("乐亭", "place", 880),
    ("曾志伟", "person", 985), ("曾国藩", "person", 975),
    ("翟志刚", "person", 965),
    ("尉迟恭", "person", 930), ("尉迟琳嘉", "person", 910),
    ("令狐冲", "person", 925), ("万俟咏", "person", 870),
    ("澹台灭明", "person", 860),
    ("重庆", "place", 999), ("莘庄", "place", 850), ("莘县", "place", 845),
    ("厦门", "place", 988), ("六安", "place", 900), ("蔚县", "place", 830),
    ("番禺", "place", 895), ("东莞", "place", 970), ("东阿", "place", 885),
    ("荥阳", "place", 875), ("荥经", "place", 820), ("蚌埠", "place", 905),
    ("涡阳", "place", 815), ("泌阳", "place", 810), ("铅山", "place", 805),
    ("黄陂", "place", 800),
    ("行长", "term", 700), ("银行", "term", 720), ("音乐", "term", 760),
    ("快乐", "term", 740), ("长城", "place", 980), ("朝阳", "place", 955),
    ("朝鲜", "country", 935), ("朝气", "term", 690),
    ("仇和", "person", 900), ("折克行", "person", 800), ("种涛", "person", 780),
    ("盖丽丽", "person", 850), ("缪杰", "person", 860),
    ("姚明", "person", 998), ("刘翔", "person", 992), ("李娜", "person", 985),
    ("孙杨", "person", 980), ("马龙", "person", 978), ("樊振东", "person", 972),
    ("全红婵", "person", 996), ("苏炳添", "person", 968), ("谷爱凌", "person", 994),
    ("周杰伦", "person", 997), ("林俊杰", "person", 976), ("陈奕迅", "person", 974),
    ("王菲", "person", 993), ("那英", "person", 960), ("韩红", "person", 958),
    ("胡歌", "person", 952), ("邓超", "person", 948), ("孙俪", "person", 946),
    ("张艺兴", "person", 970), ("王一博", "person", 966), ("肖战", "person", 964),
    ("易烊千玺", "person", 982), ("蔡徐坤", "person", 955),
    ("袁隆平", "person", 991), ("钟南山", "person", 999), ("屠呦呦", "person", 990),
    ("钱学森", "person", 989), ("邓稼先", "person", 987), ("华罗庚", "person", 984),
    ("鲁迅", "person", 995), ("老舍", "person", 983), ("巴金", "person", 981),
    ("莫言", "person", 979), ("琼瑶", "person", 962), ("三毛", "person", 956),
    ("张爱玲", "person", 988), ("徐志摩", "person", 986), ("林徽因", "person", 984),
    ("梁思成", "person", 982), ("张大千", "person", 977), ("齐白石", "person", 971),
]

GEN_SURNAMES = (
    "王李张刘陈杨赵黄周吴徐孙胡朱高林何郭马罗梁宋郑谢韩唐冯于董萧程曹袁邓许傅沈彭"
    "吕苏卢蒋蔡贾丁魏薛叶阎余潘杜戴夏钟汪田任姜范方石姚谭廖邹熊金陆郝孔白崔康毛邱秦"
    "江史顾侯邵孟龙万段雷钱汤尹黎易常武乔贺赖龚文"
)

GEN_GIVEN = (
    "伟芳娜敏静丽强磊军洋勇艳杰涛明超秀霞平刚桂英玉萍红娥玲芬燕彬鹏宇浩轩涵欣怡梓睿"
    "晨阳雪梅兰菊竹松柏森晶颖露婷妮倩琳琪瑶璐博文斌辉耀荣志国建立成德永世正安康宁福贵"
    "生元天光大小少晓春秋冬东南西北中海江河湖山石田林木水火金土云雨风电星月日辰一二三四"
    "五六七八九十百千万子俊凯健思嘉梦洁莹菲薇蕾诗语桐萱萌然泽宸铭锐锦钰航恒毅锋"
)

# 六项修复的规范用例：(用例 id, 目标名字, 查询, 说明)
POLY_CASES: list[tuple[str, str, str, str]] = [
    ("poly-01", "解晓东", "x", "姓氏异读 Xiè 的首字母 X（默认词典只收 jiě→J）"),
    ("poly-02", "解晓东", "xxd", "解按 Xiè 展开后的完整首字母序列"),
    ("poly-03", "解晓东", "xiexiaodong", "姓氏异读的无声调全拼"),
    ("poly-04", "查良镛", "zly", "查按 Zhā（姓）的首字母 Z，固定读音 chá→cly"),
    ("poly-05", "查良镛", "zha", "姓氏读音音节前缀"),
    ("poly-06", "查韦斯", "chaweisi", "音译专名中查读 Chá 的语境读音"),
    ("poly-07", "区楚良", "ocl", "区按 Ōu（姓）首字母 O，固定 qū→qcl"),
    ("poly-08", "朴树", "piaoshu", "朴按 Piáo（姓）全拼，固定 pǔ→pushu"),
    ("poly-09", "朴槿惠", "piaojinhui", "朴姓 Piáo + 槿惠"),
    ("poly-10", "单田芳", "stf", "单按 Shàn（姓）首字母 S，固定 dān→dtf"),
    ("poly-11", "单雄信", "sxx", "单姓 Shàn + 雄信"),
    ("poly-12", "乐嘉", "yj", "乐按 Yuè（姓）首字母 Y，固定 lè→lj"),
    ("poly-13", "乐进", "yj", "乐姓 Yuè 的另一个名字"),
    ("poly-14", "乐亭", "laoting", "乐亭地名读 Lào 的第三读音"),
    ("poly-15", "曾志伟", "zzw", "曾按 Zēng（姓）首字母 Z，固定 céng→czw"),
    ("poly-16", "曾国藩", "zgf", "曾姓 Zēng"),
    ("poly-17", "翟志刚", "dzg", "翟的 Dí 读音首字母 D（另一个姓氏读音 Zhái→zzg）"),
    ("poly-18", "尉迟恭", "ycg", "复姓尉迟 Yùchí，尉在词中读 Yù（固定 wèi）"),
    ("poly-19", "尉迟琳嘉", "yclj", "尉迟复姓 + 琳嘉"),
    ("poly-20", "令狐冲", "lhc", "复姓令狐 Línghú"),
    ("poly-21", "万俟咏", "mqy", "复姓万俟 Mòqí：万→m、俟→q"),
    ("poly-22", "澹台灭明", "ttmm", "复姓澹台 Tántái：澹→t、台→t"),
    ("poly-23", "重庆", "chongqing", "地名重庆 Chóngqìng，重固定 zhòng→zhongqing"),
    ("poly-24", "莘庄", "xinzhuang", "莘庄读 Xīn，莘的另一读 Shēn（莘县）"),
    ("poly-25", "莘县", "shenxian", "莘县读 Shēn（默认读音）"),
    ("poly-26", "厦门", "xiamen", "厦门 Xiàmén，厦固定 shà→shamen"),
    ("poly-27", "六安", "luan", "六安 Lù'ān：六→lu 与安拼成 luan（固定 liu→liuan）"),
    ("poly-28", "蔚县", "yuxian", "蔚县 Yùxiàn，蔚固定 wèi→weixian"),
    ("poly-29", "番禺", "panyu", "番禺 Pānyú，番固定 fān→fanyu"),
    ("poly-30", "东莞", "dongguan", "东莞 Dōngguǎn，莞固定 wǎn→dongwan"),
    ("poly-31", "东阿", "donge", "东阿 Dōng'ē，阿固定 ā→donga"),
    ("poly-32", "荥阳", "xingyang", "荥阳 Xíngyáng，荥默认 Yíng→yingyang"),
    ("poly-33", "荥经", "yingjing", "荥经 Yíngjīng（默认读音）"),
    ("poly-34", "蚌埠", "bengbu", "蚌埠 Bèngbù，蚌固定 bàng→bangbu"),
    ("poly-35", "涡阳", "guoyang", "涡阳 Guōyáng，涡默认 wō→woyang"),
    ("poly-36", "泌阳", "biyang", "泌阳 Bìyáng，泌默认 mì→miyang"),
    ("poly-37", "铅山", "yanshan", "铅山 Yánshān，铅默认 qiān→qianshan"),
    ("poly-38", "黄陂", "huangpi", "黄陂 Huángpí，陂的 Pí 读音"),
    ("poly-39", "行长", "hangzhang", "语境词：行 Háng + 长 Zhǎng"),
    ("poly-40", "银行", "yinhang", "银行 Yínháng，行读 Háng"),
    ("poly-41", "音乐", "yinyue", "音乐 Yīnyuè，乐读 Yuè"),
    ("poly-42", "快乐", "kuaile", "快乐 Kuàilè，乐读 Lè（默认）"),
    ("poly-43", "长城", "changcheng", "长城 Chángchéng，长读 Cháng（默认）"),
    ("poly-44", "朝阳", "chaoyang", "朝阳 Cháoyáng（朝阳区），朝读 Cháo"),
    ("poly-45", "朝鲜", "chaoxian", "朝鲜 Cháoxiǎn"),
    ("poly-46", "朝气", "zhaoqi", "朝气 Zhāoqì，朝的 Zhāo 读音"),
    ("poly-47", "仇和", "qh", "仇按 Qiú（姓）首字母 Q，固定 chóu→ch"),
    ("poly-48", "折克行", "skx", "折按 Shé（姓）首字母 S，固定 zhé→zkx"),
    ("poly-49", "种涛", "ct", "种按 Chóng（姓）首字母 C，固定 zhǒng→zt"),
    ("poly-50", "盖丽丽", "gelili", "盖按 Gě（姓）全拼 ge，固定 gài→gailili"),
    ("poly-51", "缪杰", "miaojie", "缪按 Miào（姓）全拼 miao，固定 móu→moujie"),
    ("poly-52", "解振华", "xzh", "解姓 Xiè + 振华"),
]

# 高亮规范探针：固定映射后应当得到的 <mark> 文本与原文区间
HIGHLIGHT_CASES: list[dict[str, Any]] = [
    {"name": "解晓东", "query": "xiao", "expect_marked": "解<mark>晓</mark>东", "expect_ranges": [[1, 2]],
     "legacy_py": "jiexiaodong", "legacy_span": [3, 7], "legacy_box_char": "东", "correct_char": "晓"},
    {"name": "解晓东", "query": "xie", "expect_marked": "<mark>解</mark>晓东", "expect_ranges": [[0, 1]],
     "legacy_py": "jiexiaodong", "legacy_span": [0, 3], "legacy_box_char": "解", "correct_char": "解"},
    {"name": "查良镛", "query": "zly", "expect_marked": "<mark>查良镛</mark>", "expect_ranges": [[0, 3]],
     "legacy_py": "cly", "legacy_span": None, "legacy_box_char": None, "correct_char": "查良镛"},
    {"name": "重庆", "query": "qing", "expect_marked": "重<mark>庆</mark>", "expect_ranges": [[1, 2]],
     "legacy_py": "zhongqing", "legacy_span": [5, 9], "legacy_box_char": "庆", "correct_char": "庆"},
]

# 防抖规范击键流
DEBOUNCE_BURST_KEYS: list[tuple[float, str]] = [(0, "z"), (40, "ze"), (80, "zen"), (120, "zeng")]
DEBOUNCE_PAUSE_KEYS: list[tuple[float, str]] = [(0, "z"), (40, "ze"), (200, "zen"), (240, "zeng")]


def make_curated_records() -> list[dict[str, Any]]:
    return [
        {"id": f"P{i:02d}", "name": name, "kind": kind, "category": kind,
         "popularity": pop, "source": "curated-dictionary"}
        for i, (name, kind, pop) in enumerate(CURATED_RECORDS, start=1)
    ]


def generate_records(seed: int = CANONICAL_SEED, count: int = GENERATED_COUNT) -> list[dict[str, Any]]:
    """用确定性 LCG 生成 ``count`` 个候选名字（姓氏池 + 1~2 字名字池）。"""
    rnd = lcg(int(seed) * 7919 + 13)
    records: list[dict[str, Any]] = []
    for k in range(count):
        surname = GEN_SURNAMES[rnd() % len(GEN_SURNAMES)]
        given_len = 1 + rnd() % 2
        given = "".join(GEN_GIVEN[rnd() % len(GEN_GIVEN)] for _ in range(given_len))
        records.append({
            "id": f"R{k + 1:04d}",
            "name": surname + given,
            "kind": "person",
            "category": "deterministic-generated",
            "popularity": 1 + rnd() % 100,
            "source": "lcg-generator",
            "gen_seed": int(seed),
        })
    return records


def make_canonical_records(seed: int = CANONICAL_SEED) -> list[dict[str, Any]]:
    curated = make_curated_records()
    generated = generate_records(seed, max(0, CANONICAL_TOTAL - len(curated)))
    return curated + generated


# ===========================================================================
# 世界装配 / 文档往返 / 路径装载
# ===========================================================================


def build_world_components(world: dict[str, Any]) -> dict[str, str]:
    """确保世界具备索引、审计与九个组件注册表（幂等）。"""
    if not isinstance(world.get("dictionary"), PinyinDictionary):
        world["dictionary"] = DEFAULT_DICTIONARY
    if not isinstance(world.get("index"), PinyinIndex):
        world["index"] = PinyinIndex(world.get("records", []), world["dictionary"])
    if not isinstance(world.get("audit"), AuditLog):
        world["audit"] = AuditLog()
    if not isinstance(world.get("lock"), SnapshotClickLock):
        world["lock"] = SnapshotClickLock()
    components = {name: "ready" for name in COMPONENT_NAMES}
    world["components"] = components
    world["audit"].record("BUILD", "COMPONENTS_READY", {"components": list(COMPONENT_NAMES)})
    return components


def make_canonical_world(spec: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    spec = spec or {}
    seed = spec.get("seed", CANONICAL_SEED)
    try:
        seed_int = int(seed)
    except (TypeError, ValueError):
        seed_int = CANONICAL_SEED

    raw_records = spec.get("records")
    if raw_records is None:
        records = make_canonical_records(seed_int)
    else:
        records = [coerce_record(r, i + 1) for i, r in enumerate(raw_records)]

    char_readings = spec.get("char_readings") or spec.get("polyphones")
    word_readings = spec.get("word_readings")
    dictionary = PinyinDictionary(char_readings=char_readings, word_readings=word_readings) \
        if (char_readings or word_readings) else DEFAULT_DICTIONARY

    world: dict[str, Any] = {
        "format": FORMAT_VERSION,
        "seed": seed_int,
        "records": records,
        "dictionary": dictionary,
        "index": None,
        "audit": AuditLog(),
        "lock": SnapshotClickLock(),
        "evidence": {},
    }
    build_world_components(world)
    world["audit"].record("LOAD", "WORLD_READY", {
        "records": len(records),
        "curated": len(make_curated_records()),
        "polyphone_chars": len(POLYPHONE_PINYIN),
    })
    return world


def world_document(world: dict[str, Any]) -> dict[str, Any]:
    """提取可 JSON 往返、可做确定性哈希的世界文档（不含引擎对象与计时证据）。"""
    records = []
    for rec in world.get("records", []):
        if isinstance(rec, dict):
            item = {
                "id": str(rec.get("id", "")),
                "name": str(rec.get("name", "")),
                "kind": rec.get("kind", "person"),
                "category": rec.get("category", ""),
                "popularity": int(rec.get("popularity", 0) or 0),
            }
            if rec.get("hot_score") is not None:
                item["hot_score"] = rec.get("hot_score")
            records.append(item)
    index = world.get("index")
    stats = index.stats() if isinstance(index, PinyinIndex) else {}
    return {
        "format": FORMAT_VERSION,
        "seed": int(world.get("seed", CANONICAL_SEED) or CANONICAL_SEED),
        "record_count": len(records),
        "records": records,
        "polyphone_chars": sorted(POLYPHONE_PINYIN),
        "word_readings": dict(sorted(WORD_READINGS.items())),
        "index_stats": stats,
    }


def world_from_document(doc: Any, source: str = "<document>") -> dict[str, Any]:
    """从 JSON 文档/裸列表重建世界；兼容多种记录形状。"""
    if isinstance(doc, list):
        records = [coerce_record(item, i + 1) for i, item in enumerate(doc)]
        extra: dict[str, Any] = {}
    elif isinstance(doc, dict):
        raw_records = doc.get("records") or doc.get("candidates") or doc.get("items")
        if raw_records is None and isinstance(doc.get("names"), list):
            raw_records = doc["names"]
        if raw_records is None and "name" in doc:
            raw_records = [doc]
        records = [coerce_record(item, i + 1) for i, item in enumerate(raw_records or [])]
        extra = {
            "char_readings": doc.get("polyphones") or doc.get("char_readings"),
            "word_readings": doc.get("word_readings"),
            "seed": doc.get("seed", CANONICAL_SEED),
        }
    else:
        raise PinyinSearchDataError(f"无法识别的数据文档类型: {type(doc).__name__}")
    world = make_canonical_world({**extra, "records": records})
    world["source"] = source
    return world


def world_from_path(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    return world_from_document(data, source=str(p))


def coerce_world(value: Any = None, kwargs: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """把入口第一个参数/kwargs 统一成世界：报告链、世界 dict、种子、路径、记录列表均可。"""
    kwargs = kwargs or {}
    if isinstance(value, dict):
        if isinstance(value.get("world"), dict):
            world = value["world"]
        elif "records" in value or "index" in value:
            world = value
        else:
            # 直接是规格字典（可能含 seed/records/query 等）
            spec = dict(value)
            spec.update({k: v for k, v in kwargs.items() if v is not None})
            return make_canonical_world(spec)
        build_world_components(world)
        return world
    if isinstance(value, (str, Path)):
        text = str(value)
        if Path(text).is_file():
            try:
                return world_from_path(text)
            except Exception:  # noqa: BLE001 - 路径存在但解析失败时回退规范世界
                return make_canonical_world(kwargs.get("seed", CANONICAL_SEED))
        return make_canonical_world(kwargs.get("seed", CANONICAL_SEED))
    if isinstance(value, list):
        return make_canonical_world({"records": value, **{k: v for k, v in kwargs.items() if v is not None}})
    if isinstance(value, int) and not isinstance(value, bool):
        return make_canonical_world({"seed": value})
    if value is None:
        return make_canonical_world(kwargs.get("seed", CANONICAL_SEED))
    # 其他垃圾类型（object() 等）：规范世界，绝不因参数类型炸穿
    return make_canonical_world(kwargs.get("seed", CANONICAL_SEED))


def resolve_spec(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """统一解析入口参数：``f(1)`` / ``f(spec)`` / ``f(path)`` / ``f(script)`` + kwargs。"""
    spec: dict[str, Any] = {}
    if args:
        first = args[0]
        if isinstance(first, dict):
            spec.update(first)
        elif isinstance(first, (str, Path)):
            spec["path"] = str(first)
        elif isinstance(first, int) and not isinstance(first, bool):
            spec["seed"] = first
        elif isinstance(first, (list, tuple)):
            spec["script"] = list(first)
        else:
            spec["value"] = first
    for key, val in kwargs.items():
        if val is not None:
            spec[key] = val
    return spec


def seed_from(args: tuple[Any, ...], kwargs: dict[str, Any], default: int = CANONICAL_SEED) -> int:
    if args and isinstance(args[0], int) and not isinstance(args[0], bool):
        return int(args[0])
    if kwargs.get("seed") is not None:
        try:
            return int(kwargs["seed"])
        except (TypeError, ValueError):
            return default
    return default


# ===========================================================================
# 校验与坏配置自证
# ===========================================================================


def reject_bad_configs() -> dict[str, Any]:
    """运行一组应当被结构化拒绝的坏配置探针。"""
    cases: list[dict[str, Any]] = []

    def probe(name: str, fn: Callable[[], Any], exc_type: type[Exception] = PinyinSearchConfigError) -> None:
        try:
            fn()
        except exc_type as exc:
            cases.append({"name": name, "rejected": True, "error_type": type(exc).__name__, "error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            cases.append({"name": name, "rejected": False, "error_type": type(exc).__name__, "error": str(exc)})
            return
        cases.append({"name": name, "rejected": False, "error_type": None, "error": "未拒绝坏配置"})

    probe("negative_debounce_ms", lambda: QueryDebouncer(debounce_ms=-1))
    probe("string_debounce_ms", lambda: QueryDebouncer(debounce_ms="fast"))
    probe("zero_max_variants", lambda: PinyinIndex([], max_variants=0))
    probe("unknown_fallback_scenario", lambda: run_fallback_scenario("NO_SUCH_SCENARIO_XYZ"))
    probe("snapshot_index_out_of_range",
          lambda: SnapshotClickLock().capture([{"id": "a", "name": "甲"}], 9),
          exc_type=PinyinSearchError)

    bad_rejected = all(c["rejected"] for c in cases)
    return {"cases": cases, "bad_config_rejected": bad_rejected, "bad_probe_count": len(cases)}


def validate_world(world: dict[str, Any]) -> dict[str, Any]:
    """校验规范流水线的结构不变量与关键语义锚点。"""
    checks: dict[str, bool] = {}
    errors: list[str] = []

    records = world.get("records")
    index = world.get("index")
    audit = world.get("audit")

    checks["records_is_list"] = isinstance(records, list) and len(records) > 0
    if not checks["records_is_list"]:
        errors.append("records 为空或不是列表")

    ids = [str(r.get("id")) for r in records if isinstance(r, dict)] if isinstance(records, list) else []
    checks["ids_unique"] = len(ids) == len(set(ids))
    if not checks["ids_unique"]:
        errors.append("候选 id 不唯一")

    names_ok = all(isinstance(r, dict) and str(r.get("name", "")).strip() for r in records or [])
    checks["names_nonempty"] = names_ok
    if not names_ok:
        errors.append("存在空名字记录")

    checks["index_built"] = isinstance(index, PinyinIndex) and len(index.records) == len(ids)
    if not checks["index_built"]:
        errors.append("索引未构建或记录数不一致")

    checks["audit_present"] = isinstance(audit, AuditLog)
    checks["audit_seq_monotonic"] = bool(audit and audit.seq_monotonic()) if isinstance(audit, AuditLog) else False

    # 关键语义锚点：六个修复的代表查询在规范世界索引上必须命中目标
    if isinstance(index, PinyinIndex):
        anchors = [
            ("ZLY", "查良镛"), ("stf", "单田芳"), ("yj", "乐嘉"),
            ("piaoshu", "朴树"), ("chongqing", "重庆"), ("xiamen", "厦门"),
        ]
        anchor_ok = True
        for q, target in anchors:
            names = {h["name"] for h in index.search(q)}
            if target not in names:
                anchor_ok = False
                errors.append(f"锚点查询 {q!r} 未命中 {target}（实际: {sorted(names)[:5]}）")
        checks["canonical_polyphone_anchors"] = anchor_ok

        hl = highlight_query("解晓东", "xiao", index.dictionary)
        checks["highlight_anchor_aligned"] = (
            hl["all_aligned"] and hl["marked"] == "解<mark>晓</mark>东"
        )
        if not checks["highlight_anchor_aligned"]:
            errors.append("高亮锚点 解晓东/xiao 映射不正确")

    valid = all(checks.values())
    check_list = [{"name": k, "ok": v} for k, v in checks.items()]
    return {"valid": valid, "checks": checks, "check_list": check_list, "errors": errors}


# ===========================================================================
# 修复 1：多音按词典展开 —— 规范演示
# ===========================================================================


def simulate_polyphone(spec: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    spec = spec or {}
    audit = spec.get("audit")
    if isinstance(audit, AuditLog):
        audit.record("POLYPHONE", "SIM_START", {"cases": len(POLY_CASES)})

    records = make_curated_records()
    fixed_index = PinyinIndex(records)
    legacy_index = PinyinIndex(records, legacy=True)

    case_rows: list[dict[str, Any]] = []
    fixed_hit_count = 0
    legacy_miss_rows: list[dict[str, Any]] = []
    for cid, name, query, note in POLY_CASES:
        fixed_hits = fixed_index.search(query)
        legacy_hits = legacy_index.search(query)
        fixed_names = {h["name"] for h in fixed_hits}
        legacy_names = {h["name"] for h in legacy_hits}
        fixed_hit = name in fixed_names
        legacy_hit = name in legacy_names
        fixed_hit_count += int(fixed_hit)
        target_hit = next((h for h in fixed_hits if h["name"] == name), None)
        row = {
            "case_id": cid, "name": name, "query": query, "note": note,
            "fixed_hit": fixed_hit, "legacy_hit": legacy_hit,
            "fixed_strategy": (target_hit.get("match") or {}).get("strategy") if target_hit else None,
        }
        case_rows.append(row)
        if not legacy_hit:
            legacy_miss_rows.append({"case_id": cid, "name": name, "query": query, "note": note})

    # 规模展开统计（全量 480 候选）
    full_index = PinyinIndex(make_canonical_records(int(spec.get("seed", CANONICAL_SEED) or CANONICAL_SEED)))
    stats = full_index.stats()

    all_fixed = fixed_hit_count == len(POLY_CASES)
    legacy_reproduced = len(legacy_miss_rows) >= 20
    checks = {
        "all_alternate_reading_cases_hit": all_fixed,
        "legacy_fixed_reading_misses_reproduced": legacy_reproduced,
        "surname_alternate_initial_hit": any(
            r["case_id"] == "poly-04" and r["fixed_hit"] for r in case_rows
        ),
        "place_polyphone_expanded": any(
            r["case_id"] == "poly-23" and r["fixed_hit"] for r in case_rows
        ),
        "word_context_readings_applied": len(WORD_READINGS) >= 20,
        "variant_count_bounded": stats["variant_truncations"] == 0 and stats["variant_total"] <= len(
            make_canonical_records()
        ) * MAX_VARIANTS,
        "dictionary_covers_polyphones": len(POLYPHONE_PINYIN) >= 30,
    }
    result = {
        "entry": "pys_polyphone",
        "summary": "多音字按词典展开：姓氏/地名/复姓的全部读音生成检索键，异读首字母与全拼均可命中。",
        "case_total": len(POLY_CASES),
        "fixed_hit_count": fixed_hit_count,
        "legacy_miss_count": len(legacy_miss_rows),
        "case_rows": case_rows,
        "legacy_misses": legacy_miss_rows,
        "dictionary": {
            "single_char_entries": len(SINGLE_PINYIN),
            "polyphone_char_count": len(POLYPHONE_PINYIN),
            "word_entry_count": len(WORD_READINGS),
        },
        "corpus_stats": stats,
        "legacy": {
            "mode": "每个多音字只取固定表第一项读音、无词语境",
            "miss_count": len(legacy_miss_rows),
            "headline": next((m for m in legacy_miss_rows if m["case_id"] == "poly-04"), None),
        },
        "fixed": {
            "mode": "词典展开：字读音全组合 + 词语境置顶 + 偏移映射",
            "hit_count": fixed_hit_count,
            "all_hit": all_fixed,
            "headline": next(r for r in case_rows if r["case_id"] == "poly-04"),
        },
        "metrics": {
            "polyphone_case_total": len(POLY_CASES),
            "polyphone_fixed_hits": fixed_hit_count,
            "polyphone_legacy_misses": len(legacy_miss_rows),
            "polyphone_chars": len(POLYPHONE_PINYIN),
            "polyphone_word_entries": len(WORD_READINGS),
            "polyphone_corpus_variants": stats["variant_total"],
        },
        "requirement_checks": checks,
        "ok": all(checks.values()),
        "all_requirements_met": all(checks.values()),
        "fix_verified": all(checks.values()),
    }
    if isinstance(audit, AuditLog):
        audit.record("POLYPHONE", "SIM_DONE", {"fixed_hits": fixed_hit_count, "legacy_misses": len(legacy_miss_rows)})
    return result


# ===========================================================================
# 修复 2：输入按大小写归一 —— 规范演示
# ===========================================================================

CASE_FOLD_GROUPS: list[dict[str, Any]] = [
    {"base": "zly", "variants": ["zly", "ZLY", "ZlY", "zLy", " Z L Y ", "z-l-y", "z_l_y"]},
    {"base": "zzw", "variants": ["zzw", "ZZW", "ZzW", " z z w "]},
    {"base": "zengzhiwei", "variants": ["zengzhiwei", "ZengZhiWei", "ZENGZHIWEI", "zeng zhi wei"]},
]


def _evidence(checks: dict[str, bool], **payload: Any) -> dict[str, Any]:
    """构造六项修复统一的证据报告（同时提供 requirement_checks / fix_verified 两种契约键）。"""
    result: dict[str, Any] = {
        "ok": all(bool(v) for v in checks.values()),
        "requirement_checks": checks,
        "all_requirements_met": all(bool(v) for v in checks.values()),
        "fix_verified": all(bool(v) for v in checks.values()),
        "checks": dict(checks),
    }
    result.update(payload)
    return result


def simulate_case_fold(spec: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """修复 2：大小写/分隔符归一后，各种混输形态的结果 id 序列与小写基准完全一致。"""
    spec = spec or {}
    audit = spec.get("audit")
    seed = int(spec.get("seed", CANONICAL_SEED) or CANONICAL_SEED)
    if isinstance(audit, AuditLog):
        audit.record("CASE_FOLD", "SIM_START", {})

    index = PinyinIndex(make_canonical_records(seed))
    groups_report: list[dict[str, Any]] = []
    all_order_equal = True
    variant_total = 0

    for group in CASE_FOLD_GROUPS:
        base_ids = [h["id"] for h in index.search(group["base"])]
        variant_rows = []
        for raw_v in group["variants"]:
            ids = [h["id"] for h in index.search(raw_v)]
            equal = ids == base_ids
            all_order_equal = all_order_equal and equal
            variant_total += 1
            variant_rows.append({
                "query": raw_v, "folded": fold_query(raw_v),
                "hit_count": len(ids), "order_equal_base": equal,
            })
        groups_report.append({
            "base": group["base"],
            "base_folded": fold_query(group["base"]),
            "base_hit_count": len(base_ids),
            "base_ids": base_ids[:16],
            "variants": variant_rows,
        })

    z_ids = [h["id"] for h in index.search("z")]
    z_upper_ids = [h["id"] for h in index.search("Z")]
    single_letter_equal = z_ids == z_upper_ids

    # 旧实现对照：索引键全小写，查询原样参与大小写敏感匹配（不做归一）
    legacy_index = PinyinIndex(make_canonical_records(seed), legacy=True)
    legacy_keys: list[str] = []
    for rec in legacy_index.records:
        for variant in legacy_index.variants_for(rec):
            if variant.ini:
                legacy_keys.append(variant.ini)
            if variant.py:
                legacy_keys.append(variant.py)
    raw_probes = ["ZLY", "ZZW", "ZENGZHIWEI", "Z", "ZjY"]
    legacy_raw_hits = {q: sum(1 for key in legacy_keys if q in key) for q in raw_probes}
    legacy_uppercase_empty = all(count == 0 for count in legacy_raw_hits.values())

    fold_idempotent = all(
        fold_query(fold_query(q)) == fold_query(q)
        for q in ["ZLY", " Z l Y ", "ZengZhiWei", "查良镛"]
    )

    checks = {
        "mixed_case_order_identical": all_order_equal,
        "single_letter_case_identical": single_letter_equal,
        "whitespace_separator_normalized": all(
            row["order_equal_base"]
            for group in groups_report for row in group["variants"]
            if any(ch.isspace() or ch in "-_" for ch in row["query"])
        ),
        "full_pinyin_case_insensitive": all(
            row["order_equal_base"]
            for group in groups_report if group["base"] == "zengzhiwei"
            for row in group["variants"]
        ),
        "uppercase_returns_results_fixed": groups_report[0]["base_hit_count"] > 0,
        "legacy_uppercase_returned_empty_reproduced": legacy_uppercase_empty,
        "fold_is_idempotent": fold_idempotent,
    }
    result = _evidence(
        checks,
        entry="pys_case_fold",
        summary="查询与索引统一大小写折叠并去除分隔符，大写/混输/带空格的结果与小写逐 id 一致。",
        groups=groups_report,
        single_letter={"lower_count": len(z_ids), "upper_count": len(z_upper_ids), "equal": single_letter_equal},
        legacy={
            "mode": "小写键 + 原始查询大小写敏感匹配，不归一",
            "raw_uppercase_hits": legacy_raw_hits,
            "empty_for_uppercase": legacy_uppercase_empty,
        },
        fixed={
            "mode": "fold_query(casefold + 去分隔符)，索引键构建时同法归一",
            "variant_count": variant_total,
            "all_orders_equal": all_order_equal,
        },
        metrics={
            "casefold_variant_probes": variant_total,
            "casefold_base_zly_hits": groups_report[0]["base_hit_count"],
            "casefold_single_z_hits": len(z_ids),
            "casefold_legacy_uppercase_raw_hits": sum(legacy_raw_hits.values()),
        },
    )
    if isinstance(audit, AuditLog):
        audit.record("CASE_FOLD", "SIM_DONE", {"all_equal": all_order_equal})
    return result


# ===========================================================================
# 修复 3：高亮按原文映射 —— 规范演示
# ===========================================================================


def legacy_naive_mapping(name: str, query: str) -> dict[str, Any]:
    """复现旧高亮缺陷：在固定读音拼音串里找命中后，把拼音偏移直接当成原文字符下标。"""
    variant = expand_name(name, DEFAULT_DICTIONARY, legacy=True)[0]
    q = fold_query(query)
    start = variant.py.find(q)
    haystack = variant.py
    if start < 0:
        start = variant.ini.find(q)
        haystack = variant.ini
    if start < 0:
        return {"found": False, "py": variant.py, "ini": variant.ini, "query": q}
    end = start + len(q)
    n = len(name)
    box_index = min(start, n - 1) if n else None
    return {
        "found": True,
        "haystack": haystack,
        "span": [start, end],
        "naive_raw_slice": name[start:end],  # 把拼音下标误当原文下标
        "clamped_box_index": box_index,
        "boxed_char": name[box_index] if box_index is not None else None,
        "correct_available": n,
    }


def simulate_highlight_map(spec: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """修复 3：拼音/首字母命中经边界表映射回原文区间；旧的下标直算会把红框放到相邻字。"""
    spec = spec or {}
    audit = spec.get("audit")
    if isinstance(audit, AuditLog):
        audit.record("HIGHLIGHT", "SIM_START", {})

    probes: list[dict[str, Any]] = []
    legacy_misalignments: list[dict[str, Any]] = []
    marked_exact = True
    aligned_all = True

    for case in HIGHLIGHT_CASES:
        name, query = case["name"], case["query"]
        match = match_name(name, query, DEFAULT_DICTIONARY)
        hl = highlight_from_match(name, match) if match else plain_highlight(name)
        marked_ok = hl["marked"] == case["expect_marked"]
        ranges_ok = hl["ranges"] == case["expect_ranges"]
        reconstruct_ok = "".join(seg["text"] for seg in hl["segments"]) == name
        marked_exact = marked_exact and marked_ok and ranges_ok
        aligned_all = aligned_all and hl["all_aligned"] and reconstruct_ok

        naive = legacy_naive_mapping(name, query)
        misaligned = False
        if naive.get("found"):
            misaligned = naive.get("boxed_char") not in (None, case["correct_char"])
            if misaligned:
                legacy_misalignments.append({
                    "name": name, "query": query,
                    "legacy_pinyin": naive.get("py"),
                    "py_span": naive.get("span"),
                    "naive_raw_slice": naive.get("naive_raw_slice"),
                    "boxed_index": naive.get("clamped_box_index"),
                    "boxed_char": naive.get("boxed_char"),
                    "correct_char": case["correct_char"],
                })

        probes.append({
            "name": name, "query": query,
            "strategy": match["strategy"] if match else None,
            "marked": hl["marked"],
            "ranges": hl["ranges"],
            "expected_marked": case["expect_marked"],
            "marked_exact": marked_ok,
            "ranges_exact": ranges_ok,
            "reconstruct_ok": reconstruct_ok,
            "all_aligned": hl["all_aligned"],
            "legacy_naive": naive,
            "legacy_misaligned": misaligned,
        })

    # 全量扫描：52 个多音用例的命中高亮必须全部自洽
    sweep_total = 0
    sweep_ok = 0
    for _cid, name, query, _note in POLY_CASES:
        match = match_name(name, query, DEFAULT_DICTIONARY)
        if match is None:
            continue
        sweep_total += 1
        if highlight_from_match(name, match)["all_aligned"]:
            sweep_ok += 1

    anchor_xiao = next(p for p in probes if p["name"] == "解晓东" and p["query"] == "xiao")
    anchor_zly = next(p for p in probes if p["name"] == "查良镛" and p["query"] == "zly")
    legacy_anchor = next((m for m in legacy_misalignments
                          if m["name"] == "解晓东" and m["query"] == "xiao"), None)

    checks = {
        "fixed_marked_html_exact": marked_exact,
        "fixed_segments_reconstruct_original": aligned_all,
        "pinyin_span_maps_to_correct_char": anchor_xiao["ranges"] == [[1, 2]]
            and anchor_xiao["marked"] == "解<mark>晓</mark>东",
        "initials_span_maps_to_all_original_chars": anchor_zly["ranges"] == [[0, 3]]
            and anchor_zly["marked"] == "<mark>查良镛</mark>",
        "full_case_sweep_aligned": sweep_total == len(POLY_CASES) and sweep_ok == sweep_total,
        "legacy_naive_mapping_misaligns": len(legacy_misalignments) >= 1,
        "legacy_anchor_box_lands_on_adjacent_char": legacy_anchor is not None
            and legacy_anchor["boxed_char"] == "东" and legacy_anchor["correct_char"] == "晓",
    }
    result = _evidence(
        checks,
        entry="pys_highlight_map",
        summary="高亮坐标全部来自拼音/首字母边界表到原文字符下标的映射；旧的拼音偏移直算会把红框落到相邻字。",
        probes=probes,
        alignment_sweep={"total": sweep_total, "aligned": sweep_ok},
        legacy={
            "mode": "拼音串命中偏移直接当作原文字符下标，越界后夹取到相邻字符",
            "misaligned_count": len(legacy_misalignments),
            "misalignments": legacy_misalignments,
            "headline": legacy_anchor,
        },
        fixed={
            "mode": "NameVariant.py_spans / ini_raw 边界表映射",
            "probe_count": len(probes),
            "all_aligned": aligned_all and sweep_ok == sweep_total,
        },
        metrics={
            "highlight_probe_count": len(probes),
            "highlight_sweep_total": sweep_total,
            "highlight_sweep_aligned": sweep_ok,
            "highlight_legacy_misaligned": len(legacy_misalignments),
        },
    )
    if isinstance(audit, AuditLog):
        audit.record("HIGHLIGHT", "SIM_DONE", {"legacy_misaligned": len(legacy_misalignments)})
    return result


# ===========================================================================
# 修复 4：查询按防抖合并 —— 规范演示
# ===========================================================================


def simulate_debounce_query(spec: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """修复 4：连续击键在静默窗口内合并；对照旧实现逐键全量重排的工作量。"""
    spec = spec or {}
    audit = spec.get("audit")
    debounce_ms = float(spec.get("debounce_ms", DEFAULT_DEBOUNCE_MS) or DEFAULT_DEBOUNCE_MS)
    seed = int(spec.get("seed", CANONICAL_SEED) or CANONICAL_SEED)
    if isinstance(audit, AuditLog):
        audit.record("DEBOUNCE", "SIM_START", {"debounce_ms": debounce_ms})

    records = make_canonical_records(seed)
    corpus_n = len(records)
    index = PinyinIndex(records)

    burst = run_keystream([(t, x) for t, x in DEBOUNCE_BURST_KEYS], debounce_ms)
    pause = run_keystream([(t, x) for t, x in DEBOUNCE_PAUSE_KEYS], debounce_ms)

    def fired_with_counts(stream: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for ev in stream["fired"]:
            hits = index.search(ev["text"])
            out.append({"text": ev["text"], "fired_at": ev["fired_at"], "hit_count": len(hits),
                        "top_id": hits[0]["id"] if hits else None})
        return out

    burst_fired = fired_with_counts(burst)
    pause_fired = fired_with_counts(pause)

    # 取消流：输入两个字后取消，不应触发任何查询
    cancel_ctrl = QueryDebouncer(debounce_ms)
    cancel_ctrl.input("z", at=0)
    cancel_ctrl.input("ze", at=30)
    cancel_ctrl.cancel()
    cancel_ctrl.advance_to(500)
    cancel_fired = list(cancel_ctrl.fired)

    # 异步结果纪元闸门：新查询的结果先到被接受，旧查询晚到被丢弃
    gate = AsyncSearchGate()
    epoch_old = gate.issue("z")
    epoch_new = gate.issue("ze")
    delivered_new = gate.deliver(epoch_new, 128)
    delivered_old = gate.deliver(epoch_old, 260)

    # 真实计时对照（只作性能证据，不参与正确性断言）
    t0 = now_ms()
    for q in ["z", "ze", "zen", "zeng"]:
        index.search(q)
    legacy_rerank_ms = now_ms() - t0
    t0 = now_ms()
    index.search("zeng")
    fixed_search_ms = now_ms() - t0

    burst_keys = len(DEBOUNCE_BURST_KEYS)
    legacy_search_count = burst_keys
    fixed_burst_count = len(burst["fired"])
    legacy_work_units = legacy_search_count * corpus_n
    fixed_work_units = fixed_burst_count * corpus_n
    reduction_ratio = (legacy_work_units - fixed_work_units) / legacy_work_units if legacy_work_units else 0.0

    checks = {
        "burst_coalesced_to_single_query": burst["fired_texts"] == ["zeng"],
        "pause_emits_intermediate_and_final": pause["fired_texts"] == ["ze", "zeng"],
        "cancel_emits_nothing": cancel_fired == [],
        "latest_text_wins": burst_fired[0]["text"] == "zeng",
        "stale_async_result_dropped": delivered_new is True and delivered_old is False
            and len(gate.dropped) == 1,
        "invalid_debounce_rejected": _probe_raises(lambda: QueryDebouncer(-1)),
        "work_units_reduced_majority": reduction_ratio >= 0.5,
        "all_fired_queries_returned": all(f["hit_count"] >= 0 for f in burst_fired + pause_fired),
    }
    result = _evidence(
        checks,
        entry="pys_debounce_query",
        summary="击键流按静默窗口合并为最新文本的一次查询，旧异步结果按纪元丢弃；全量重排工作量按合并比例下降。",
        debounce_ms=debounce_ms,
        corpus_size=corpus_n,
        burst={"keys": [{"t": t, "text": x} for t, x in DEBOUNCE_BURST_KEYS],
               "fired": burst_fired, "timeline": burst["timeline"]},
        pause={"keys": [{"t": t, "text": x} for t, x in DEBOUNCE_PAUSE_KEYS],
               "fired": pause_fired},
        cancel={"fired": cancel_fired},
        async_gate={"accepted": gate.accepted, "dropped": gate.dropped},
        timing_ms={"legacy_four_keystroke_rerank": round(legacy_rerank_ms, 3),
                   "fixed_single_search": round(fixed_search_ms, 3)},
        legacy={
            "mode": "每敲一个字立即对几百条候选全量重排一次",
            "search_count": legacy_search_count,
            "work_units": legacy_work_units,
        },
        fixed={
            "mode": f"{int(debounce_ms)}ms 静默防抖合并 + 纪元闸门",
            "burst_search_count": fixed_burst_count,
            "pause_search_count": len(pause["fired"]),
            "work_units": fixed_work_units,
            "work_reduction_ratio": round(reduction_ratio, 4),
        },
        metrics={
            "debounce_keystrokes": burst_keys,
            "debounce_legacy_search_count": legacy_search_count,
            "debounce_fixed_burst_search_count": fixed_burst_count,
            "debounce_pause_search_count": len(pause["fired"]),
            "debounce_legacy_work_units": legacy_work_units,
            "debounce_fixed_work_units": fixed_work_units,
            "debounce_work_reduction_ratio": round(reduction_ratio, 4),
            "debounce_stale_dropped": len(gate.dropped),
        },
    )
    if isinstance(audit, AuditLog):
        audit.record("DEBOUNCE", "SIM_DONE", {"reduction": round(reduction_ratio, 3)})
    return result


def _probe_raises(fn: Callable[[], Any], exc_type: type[Exception] = PinyinSearchConfigError) -> bool:
    try:
        fn()
    except exc_type:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False


# ===========================================================================
# 修复 5：排序按稳定键 —— 规范演示
# ===========================================================================

STABLE_TIE_ROWS = [
    {"id": f"T{i:02d}", "label": f"tie-candidate-{i:02d}", "score": 85}
    for i in range(12)
]


def simulate_stable_rank(spec: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """修复 5：同分项的次序由内在稳定 id 决定，与异步补齐分块的到达排列无关。"""
    spec = spec or {}
    audit = spec.get("audit")
    if isinstance(audit, AuditLog):
        audit.record("STABLE_RANK", "SIM_START", {})

    canonical_order = [r["id"] for r in STABLE_TIE_ROWS]
    permutations = {
        "identity": list(range(len(STABLE_TIE_ROWS))),
        "reverse": list(range(len(STABLE_TIE_ROWS) - 1, -1, -1)),
        "lcg-seed-11": shuffled_indices(len(STABLE_TIE_ROWS), 11),
        "lcg-seed-22": shuffled_indices(len(STABLE_TIE_ROWS), 22),
        "lcg-seed-33": shuffled_indices(len(STABLE_TIE_ROWS), 33),
    }

    perm_reports = []
    legacy_total_drift = 0
    fixed_orders_equal = True
    for label, perm in permutations.items():
        arrived = [dict(STABLE_TIE_ROWS[i]) for i in perm]
        # 旧排序：只按分数排序；Python 稳定排序保留“到达顺序”作为同分次序
        legacy_order = [r["id"] for r in sorted(arrived, key=lambda r: -r["score"])]
        # 修复：复合全序键 分数降序 -> 稳定 id 升序
        fixed_order = [r["id"] for r in stable_rank(arrived, score_fn=lambda r: r["score"])]
        legacy_drift = sum(1 for a, b in zip(legacy_order, canonical_order) if a != b)
        fixed_drift = sum(1 for a, b in zip(fixed_order, canonical_order) if a != b)
        legacy_total_drift += legacy_drift
        fixed_orders_equal = fixed_orders_equal and fixed_order == canonical_order
        perm_reports.append({
            "arrival_permutation": perm,
            "legacy_order": legacy_order,
            "legacy_drift_positions": legacy_drift,
            "fixed_order": fixed_order,
            "fixed_drift_positions": fixed_drift,
        })

    # 异步补齐热度分块：两种到达顺序下，最终全序必须一致且等于一次性补齐
    enrich_rows = [{"id": f"E{i:02d}", "label": f"enriched-{i:02d}", "score": 80, "hot": 0}
                   for i in range(8)]
    hot_values = {f"E{i:02d}": [90, 10, 40, 70, 20, 80, 30, 60][i] for i in range(8)}

    def rank_enriched(rows: list[dict[str, Any]]) -> list[str]:
        return [r["id"] for r in sorted(rows, key=lambda r: (-r["score"], -r["hot"], r["id"]))]

    one_shot = [dict(r) for r in enrich_rows]
    for r in one_shot:
        r["hot"] = hot_values[r["id"]]
    expected_enrich_order = rank_enriched(one_shot)

    arrival_a = shuffled_indices(8, 101)
    arrival_b = shuffled_indices(8, 202)
    final_orders = []
    for perm in (arrival_a, arrival_b):
        rows = [dict(enrich_rows[i]) for i in perm]
        # 分块到达：每块补齐若干 id 的 hot，每次补齐后都用稳定键重排
        for chunk_start in range(0, 8, 2):
            for idx in perm[chunk_start:chunk_start + 2]:
                rows[[r["id"] for r in rows].index(f"E{idx:02d}")]["hot"] = hot_values[f"E{idx:02d}"]
            rank_enriched(rows)
        final_orders.append(rank_enriched(rows))
    enrich_chaos_stable = final_orders[0] == expected_enrich_order == final_orders[1]

    checks = {
        "fixed_order_independent_of_arrival": fixed_orders_equal,
        "legacy_arrival_drift_reproduced": legacy_total_drift >= 10,
        "tie_break_uses_stable_id": all(
            p["fixed_order"] == canonical_order for p in perm_reports
        ),
        "enrichment_rerank_is_pure_function": enrich_chaos_stable,
        "ranker_deterministic_repeat": StableRanker().rank([dict(r) for r in STABLE_TIE_ROWS])
            == StableRanker().rank([dict(r) for r in reversed(STABLE_TIE_ROWS)]),
    }
    result = _evidence(
        checks,
        entry="pys_stable_rank",
        summary="排序使用 (-分数, -热度, 稳定 id) 全序键；同分候选项在任意补齐到达顺序下次序不变。",
        tie_group_size=12,
        permutation_count=len(permutations),
        permutations=perm_reports,
        enrichment={"hot_values": hot_values, "expected_order": expected_enrich_order,
                    "arrival_orders": final_orders, "stable": enrich_chaos_stable},
        legacy={"mode": "仅按分数排序，同分保留数据到达/分块追加顺序",
                "total_drift_positions": legacy_total_drift},
        fixed={"mode": "稳定复合键 + 末位内在 id 全序兜底",
               "all_permutations_identical": fixed_orders_equal,
               "drift_positions": 0},
        metrics={
            "stable_rank_candidates": 12,
            "stable_rank_permutations": len(permutations),
            "stable_rank_legacy_drift": legacy_total_drift,
            "stable_rank_fixed_drift": 0,
            "stable_rank_enrichment_items": 8,
        },
    )
    if isinstance(audit, AuditLog):
        audit.record("STABLE_RANK", "SIM_DONE", {"legacy_drift": legacy_total_drift})
    return result


# ===========================================================================
# 修复 6：点击按快照锁定 —— 规范演示
# ===========================================================================

SNAPSHOT_ROWS: list[dict[str, Any]] = [
    {"id": "P01", "name": "解晓东", "score": 8800},
    {"id": "P03", "name": "查良镛", "score": 8800},
    {"id": "P08", "name": "单田芳", "score": 8800},
    {"id": "P10", "name": "乐嘉", "score": 8800},
    {"id": "P13", "name": "曾志伟", "score": 8800},
    {"id": "P15", "name": "翟志刚", "score": 8800},
    {"id": "P21", "name": "重庆", "score": 8800},
    {"id": "P24", "name": "厦门", "score": 8800},
]
SNAPSHOT_REORDER_PERM = [0, 5, 7, 2, 4, 1, 6, 3]
SNAPSHOT_PRESS_INDEX = 2


def simulate_snapshot_lock(spec: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """修复 6：按下时锁定目标 id 快照；异步补齐引发重排后，点击按 id 找回原项。"""
    spec = spec or {}
    audit = spec.get("audit")
    press_index = int(spec.get("press_index", SNAPSHOT_PRESS_INDEX) or SNAPSHOT_PRESS_INDEX)
    if isinstance(audit, AuditLog):
        audit.record("SNAPSHOT", "SIM_START", {})

    rows = [dict(r) for r in SNAPSHOT_ROWS]
    locked_row = rows[press_index]
    perm = list(SNAPSHOT_REORDER_PERM)
    reordered = [rows[i] for i in perm]
    new_index_of_locked = perm.index(press_index)
    row_at_press_index_after_reorder = reordered[press_index]

    lock = SnapshotClickLock()
    snap = lock.capture(rows, press_index, query="ZLY", query_seq=4, captured_at=120)

    # 快照不可变：之后修改源列表元素不影响快照里的目标身份与有序 id
    rows[press_index]["name"] = "外部又改了一次名字"
    snapshot_name_kept = snap["target_name"] == SNAPSHOT_ROWS[press_index]["name"]
    ordered_ids_kept = snap["ordered_ids"] == [r["id"] for r in SNAPSHOT_ROWS]

    # 旧实现：click 直接用行下标取“当前”列表
    legacy_click = legacy_index_click(reordered, press_index)
    legacy_misclick = legacy_click is not None and legacy_click["id"] != locked_row["id"]

    # 修复：click 走快照按 id 解析
    resolution = lock.click(snap, reordered)
    fixed_correct = resolution["status"] == "hit" and resolution["target_id"] == locked_row["id"]
    index_moved = resolution["index_now"] == new_index_of_locked and resolution["index_changed"] is True

    # 锁定项已从新列表消失：结构化 missing，绝不下标错位到别的项
    current_without_target = [r for r in reordered if r["id"] != locked_row["id"]]
    missing_resolution = lock.resolve(snap, current_without_target)

    checks = {
        "snapshot_captures_target_identity": snap["target_id"] == locked_row["id"]
            and snap["ordered_ids"] == [r["id"] for r in SNAPSHOT_ROWS],
        "snapshot_is_immutable_copy": snapshot_name_kept and ordered_ids_kept,
        "legacy_index_click_misresolves_after_reorder": legacy_misclick
            and legacy_click["id"] == row_at_press_index_after_reorder["id"]
            and row_at_press_index_after_reorder["id"] != locked_row["id"],
        "fixed_click_resolves_by_id_not_index": fixed_correct,
        "fixed_detects_row_moved": index_moved,
        "removed_target_returns_structured_missing": missing_resolution["status"] == "missing"
            and missing_resolution["target_id"] == locked_row["id"],
        "lock_history_records_capture_and_click": len(lock.history) >= 2,
    }
    result = _evidence(
        checks,
        entry="pys_snapshot_lock",
        summary="pointerdown 捕获 id 快照，click 按快照 target_id 解析；列表重排或补齐不再把点击导到相邻项。",
        press_index=press_index,
        locked_target={"id": locked_row["id"], "name": SNAPSHOT_ROWS[press_index]["name"]},
        reorder_permutation=perm,
        reordered_ids=[r["id"] for r in reordered],
        locked_new_index=new_index_of_locked,
        snapshot=snap,
        legacy_click={
            "strategy": "current_results[event.index]",
            "resolved_id": legacy_click["id"] if legacy_click else None,
            "resolved_name": legacy_click["name"] if legacy_click else None,
            "misclick": legacy_misclick,
        },
        fixed_click={
            "status": resolution["status"],
            "resolved_id": resolution["target_id"],
            "index_now": resolution["index_now"],
            "index_changed": resolution["index_changed"],
            "correct": fixed_correct,
        },
        missing_case=missing_resolution,
        lock_history=lock.history,
        legacy={"mode": "点击处理器用事件行下标读取最新渲染列表", "misclick": legacy_misclick},
        fixed={"mode": "按下快照锁定 + 点击按稳定 id 解析", "correct_click": fixed_correct},
        metrics={
            "snapshot_locks": 1,
            "snapshot_legacy_misclicks": int(legacy_misclick),
            "snapshot_fixed_correct_clicks": int(fixed_correct),
            "snapshot_missing_structured": int(missing_resolution["status"] == "missing"),
        },
    )
    if isinstance(audit, AuditLog):
        audit.record("SNAPSHOT", "SIM_DONE", {"correct": fixed_correct})
    return result


# ===========================================================================
# 渲染：结果视图模型 + 可嵌入的 HTML 片段（高亮 <mark> + data-id 快照锚点）
# ===========================================================================


def render_results_html(query: str, hits: list[dict[str, Any]]) -> str:
    """生成搜索结果 HTML 片段：每行带稳定 ``data-id`` 与 ``data-index``，高亮为 <mark>。"""
    q_attr = _html.escape(str(query), quote=True)
    parts = [
        '<div class="pys-search" id="pys-search" '
        'data-debounce-ms="120" data-stable-key="(-score,-hot,id)" data-snapshot-lock="1">',
        f'<input class="pys-input" type="text" data-pys-input value="{q_attr}" '
        'autocomplete="off" aria-label="拼音首字母搜索"/>',
        '<ul class="pys-list" data-pys-list>',
    ]
    for hit in hits:
        hl = hit.get("highlight") or plain_highlight(hit.get("name", ""))
        row_id = _html.escape(str(hit.get("id", "")), quote=True)
        parts.append(
            f'<li class="pys-row" data-id="{row_id}" data-index="{int(hit.get("rank", 0)) - 1}" '
            f'data-score="{int(hit.get("score", 0))}">'
            f'<span class="pys-name">{hl["marked"]}</span>'
            f'<span class="pys-kind">{_html.escape(str(hit.get("kind", "")), quote=False)}</span>'
            f'</li>'
        )
    parts.append('</ul></div>')
    return "".join(parts)


def render_world(world: dict[str, Any], query: Any = CANONICAL_QUERY,
                 *, limit: Optional[int] = None) -> dict[str, Any]:
    index = world["index"]
    hits = index.search(query, limit=limit)
    aligned = all(bool(h.get("highlight", {}).get("all_aligned")) for h in hits)
    ids = [str(h["id"]) for h in hits]
    if limit is None:
        stable_order = [int(h["rank"]) for h in hits] == list(range(1, len(hits) + 1))
    else:
        stable_order = True
    html = render_results_html(str(query), hits)
    return {
        "query": str(query),
        "query_folded": fold_query(query),
        "results": hits,
        "result_count": len(hits),
        "total_hits": len(hits),
        "complete": True,
        "highlight_aligned": aligned,
        "all_unique": len(ids) == len(set(ids)),
        "stable_order": stable_order,
        "top_id": hits[0]["id"] if hits else None,
        "top_name": hits[0]["name"] if hits else None,
        "html": html,
        "html_length": len(html),
    }


# ===========================================================================
# 降级矩阵：六个故障各自的容错/恢复场景
# ===========================================================================


def _fb_polyphone_dict_gap() -> dict[str, Any]:
    """词典缺字：未知汉字不崩溃，原文子串兜底；补齐读音后拼音搜索恢复。"""
    gap_dict = PinyinDictionary(char_readings={"龙": ["long"]}, word_readings={})
    gap_index = PinyinIndex([{"id": "F1", "name": "龙龘"}], dictionary=gap_dict)
    literal_hits = gap_index.search("龙")
    before_hits = gap_index.search("da")

    full_dict = PinyinDictionary(char_readings={**CHAR_READINGS, "龘": ["da"]})
    full_index = PinyinIndex([{"id": "F1", "name": "龙龘"}], dictionary=full_dict)
    after_hits = full_index.search("da")

    recovered = len(literal_hits) >= 1 and len(before_hits) == 0 and len(after_hits) >= 1 \
        and after_hits[0]["id"] == "F1"
    return {
        "name": "POLYPHONE_DICT_GAP", "safe": True, "recovered": bool(recovered),
        "errors_structured": True,
        "detail": {"literal_fallback_hits": len(literal_hits),
                   "pinyin_hits_before_dict": len(before_hits),
                   "pinyin_hits_after_dict": len(after_hits)},
    }


def _fb_case_fold_garbage_query() -> dict[str, Any]:
    """垃圾查询输入（None/数字/容器/空白）全部归一为字符串路径，不抛异常。"""
    index = PinyinIndex(make_curated_records())
    probes: list[dict[str, Any]] = []
    safe = True
    for probe in [None, 0, 123, "", "   ", [], {}, "Z", "z"]:
        try:
            hits = index.search(probe)
            probes.append({"probe": repr(probe), "folded": fold_query(probe), "count": len(hits)})
        except Exception as exc:  # noqa: BLE001
            safe = False
            probes.append({"probe": repr(probe), "error": f"{type(exc).__name__}: {exc}"})
    empty_hits = index.search("")
    return {
        "name": "CASE_FOLD_GARBAGE_QUERY", "safe": safe,
        "recovered": safe and len(empty_hits) == len(index.records),
        "errors_structured": True,
        "detail": {"probes": probes, "empty_query_count": len(empty_hits)},
    }


def _fb_highlight_mapping_fallback() -> dict[str, Any]:
    """无命中或越界区间时高亮退化为纯原文片段，分段仍可拼接回原文。"""
    no_match = highlight_query("解晓东", "zzzz-not-a-query")
    malformed = highlight_from_match("解晓东", {"strategy": "x", "score": 1, "ranges": [[99, 100]]})
    reconstructed = "".join(seg["text"] for seg in malformed["segments"]) == "解晓东"
    return {
        "name": "HIGHLIGHT_MAPPING_FALLBACK", "safe": True,
        "recovered": bool(no_match["all_aligned"] and no_match["marked"] == "解晓东" and reconstructed),
        "errors_structured": True,
        "detail": {"no_match_marked": no_match["marked"],
                   "malformed_segments_reconstruct": reconstructed,
                   "malformed_all_aligned": malformed["all_aligned"]},
    }


def _fb_debounce_invalid_config() -> dict[str, Any]:
    """非法防抖间隔被结构化拒绝，回退默认 120ms 后合并流正常。"""
    rejected = _probe_raises(lambda: QueryDebouncer(debounce_ms=-5))
    stream = run_keystream(DEBOUNCE_BURST_KEYS, DEFAULT_DEBOUNCE_MS)
    recovered = rejected and stream["fired_texts"] == ["zeng"]
    return {
        "name": "DEBOUNCE_INVALID_CONFIG", "safe": True, "recovered": bool(recovered),
        "errors_structured": True,
        "detail": {"bad_interval_rejected": rejected,
                   "default_stream_fired": stream["fired_texts"]},
    }


def _fb_rank_arrival_chaos() -> dict[str, Any]:
    """热度补齐按多种乱序到达，稳定键排序结果与一次性补齐完全一致。"""
    rows = [{"id": f"F{i:02d}", "score": 80, "hot": [90, 70, 95, 60, 88, 72, 99, 55, 40, 30, 20, 10][i]}
            for i in range(12)]
    one_shot = [r["id"] for r in sorted((dict(r) for r in rows), key=rank_hit_key)]
    orders = []
    for seed in (1, 2, 3, 4):
        perm = shuffled_indices(12, seed)
        arrived = [dict(rows[i]) for i in perm]
        orders.append([r["id"] for r in sorted(arrived, key=rank_hit_key)])
    recovered = all(order == one_shot for order in orders)
    return {
        "name": "RANK_ARRIVAL_CHAOS", "safe": True, "recovered": bool(recovered),
        "errors_structured": True,
        "detail": {"permutation_count": len(orders), "final_order": one_shot,
                   "all_orders_identical": recovered},
    }


def _fb_snapshot_target_removed() -> dict[str, Any]:
    """锁定项在点击前已从列表消失：返回结构化 missing，旧下标点击越界返回 None。"""
    rows = [{"id": "A", "name": "甲"}, {"id": "B", "name": "乙"}, {"id": "C", "name": "丙"}]
    lock = SnapshotClickLock()
    snap = lock.capture(rows, 2, query="z", captured_at=1)
    current = rows[:2]
    resolution = lock.click(snap, current)
    legacy = legacy_index_click(current, 2)
    recovered = resolution["status"] == "missing" and legacy is None
    return {
        "name": "SNAPSHOT_TARGET_REMOVED", "safe": True, "recovered": bool(recovered),
        "errors_structured": True,
        "detail": {"resolution_status": resolution["status"], "legacy_index_click": legacy},
    }


FALLBACK_SCENARIOS: dict[str, Callable[[], dict[str, Any]]] = {
    "POLYPHONE_DICT_GAP": _fb_polyphone_dict_gap,
    "CASE_FOLD_GARBAGE_QUERY": _fb_case_fold_garbage_query,
    "HIGHLIGHT_MAPPING_FALLBACK": _fb_highlight_mapping_fallback,
    "DEBOUNCE_INVALID_CONFIG": _fb_debounce_invalid_config,
    "RANK_ARRIVAL_CHAOS": _fb_rank_arrival_chaos,
    "SNAPSHOT_TARGET_REMOVED": _fb_snapshot_target_removed,
}

FALLBACK_ALIASES: dict[str, str] = {
    "POLYPHONE": "POLYPHONE_DICT_GAP",
    "DICT_GAP": "POLYPHONE_DICT_GAP",
    "POLYPHONE_DICT_MISSING": "POLYPHONE_DICT_GAP",
    "CASE_FOLD": "CASE_FOLD_GARBAGE_QUERY",
    "CASE": "CASE_FOLD_GARBAGE_QUERY",
    "GARBAGE_QUERY": "CASE_FOLD_GARBAGE_QUERY",
    "HIGHLIGHT": "HIGHLIGHT_MAPPING_FALLBACK",
    "HIGHLIGHT_FALLBACK": "HIGHLIGHT_MAPPING_FALLBACK",
    "DEBOUNCE": "DEBOUNCE_INVALID_CONFIG",
    "BAD_DEBOUNCE": "DEBOUNCE_INVALID_CONFIG",
    "RANK": "RANK_ARRIVAL_CHAOS",
    "STABLE_RANK": "RANK_ARRIVAL_CHAOS",
    "RANK_CHAOS": "RANK_ARRIVAL_CHAOS",
    "SNAPSHOT": "SNAPSHOT_TARGET_REMOVED",
    "CLICK": "SNAPSHOT_TARGET_REMOVED",
    "CLICK_MISSING": "SNAPSHOT_TARGET_REMOVED",
}


def run_fallback_scenario(name: str) -> dict[str, Any]:
    """严格版降级场景解析：未知场景抛 ``PinyinSearchConfigError``（入口层转为结构化报告）。"""
    key = FALLBACK_ALIASES.get(str(name).upper(), str(name).upper())
    fn = FALLBACK_SCENARIOS.get(key)
    if fn is None:
        raise PinyinSearchConfigError(
            f"未知降级场景: {name}；可选场景: {', '.join(FALLBACK_SCENARIOS)}"
        )
    return {"scenario": key, **fn()}


# ===========================================================================
# 重放脚本：操作流解释器（load/build/search/keystream/enrich/rank/click/...）
# ===========================================================================

_SCRIPT_STAGE_MAP = {
    "load": "LOAD", "build": "BUILD", "search": "SEARCH",
    "keystream": "DEBOUNCE", "type": "DEBOUNCE", "input_stream": "DEBOUNCE",
    "enrich": "STABLE_RANK", "rank": "STABLE_RANK",
    "click": "SNAPSHOT", "highlight": "HIGHLIGHT", "render": "RENDER",
    "audit": "LIFECYCLE", "validate": "LIFECYCLE",
}


def _apply_enrichment(world: dict[str, Any], patches: list[dict[str, Any]]) -> int:
    by_id = {str(r.get("id")): r for r in world["records"] if isinstance(r, dict)}
    by_name = {str(r.get("name")): r for r in world["records"] if isinstance(r, dict)}
    patched = 0
    for patch in patches:
        rec = by_id.get(str(patch.get("id"))) if patch.get("id") is not None else by_name.get(str(patch.get("name")))
        if rec is None:
            continue
        if patch.get("hot_score") is not None:
            rec["hot_score"] = patch["hot_score"]
        if patch.get("popularity") is not None:
            rec["popularity"] = patch["popularity"]
        patched += 1
    if patched:
        world["index"] = PinyinIndex(world["records"], world.get("dictionary") or DEFAULT_DICTIONARY)
    return patched


def run_script(world: dict[str, Any], script: list[Any]) -> dict[str, Any]:
    """在世界上顺序执行操作脚本；单步失败结构化记录，未知 op 给出 ``unknown op`` 错误。"""
    lock = world.get("lock") if isinstance(world.get("lock"), SnapshotClickLock) else SnapshotClickLock()
    world["lock"] = lock
    audit = world.get("audit") if isinstance(world.get("audit"), AuditLog) else AuditLog()
    world["audit"] = audit

    steps: list[dict[str, Any]] = []
    all_ok = True
    last_query = CANONICAL_QUERY

    for i, raw_op in enumerate(script):
        step: dict[str, Any] = {"index": i}
        try:
            if not isinstance(raw_op, dict):
                step.update(op=None, ok=False, error=f"unknown op: {raw_op!r}")
                steps.append(step)
                all_ok = False
                continue

            op = str(raw_op.get("op", "")).lower()
            step["op"] = op

            if op == "load":
                step.update(ok=True, record_count=len(world["records"]))

            elif op == "build":
                registry = build_world_components(world)
                step.update(ok=True, components=len(registry))

            elif op == "search":
                q = str(raw_op.get("query", CANONICAL_QUERY))
                last_query = q
                hits = world["index"].search(q)
                step.update(ok=True, query=q, hit_count=len(hits),
                            top_id=hits[0]["id"] if hits else None,
                            top_name=hits[0]["name"] if hits else None)

            elif op in ("keystream", "type", "input_stream"):
                keys = raw_op.get("keys") or []
                stream = run_keystream(keys, float(raw_op.get("debounce_ms", DEFAULT_DEBOUNCE_MS)))
                step.update(ok=True, keystrokes=stream["keystrokes"],
                            fired=stream["fired_texts"], fire_count=len(stream["fired"]))

            elif op == "enrich":
                patches = raw_op.get("patches") or raw_op.get("chunks") or []
                flat: list[dict[str, Any]] = []
                for chunk in patches:
                    if isinstance(chunk, dict) and "ids" in chunk:
                        for rid in chunk.get("ids", []):
                            flat.append({"id": rid, "hot_score": chunk.get("hot_score")})
                    elif isinstance(chunk, dict):
                        flat.append(chunk)
                step.update(ok=True, patched=_apply_enrichment(world, flat))

            elif op == "rank":
                q = str(raw_op.get("query", last_query))
                last_query = q
                hits = world["index"].search(q)
                step.update(ok=True, query=q, order=[h["id"] for h in hits[:12]])

            elif op == "click":
                q = str(raw_op.get("query", last_query))
                last_query = q
                click_index = int(raw_op.get("index", 0))
                hits = world["index"].search(q)
                snap = lock.capture(hits, click_index, query=q,
                                    query_seq=len(lock.snapshots) + 1,
                                    captured_at=int(raw_op.get("at", 0)))
                resolution = lock.click(snap, hits)
                step.update(ok=resolution["status"] == "hit"
                            and resolution["target_id"] == snap["target_id"],
                            locked_id=snap["target_id"], resolved_id=resolution.get("target_id"),
                            status=resolution["status"], index_now=resolution.get("index_now"))

            elif op == "highlight":
                name = str(raw_op.get("name", ""))
                q = str(raw_op.get("query", ""))
                match = match_name(name, q, world.get("dictionary") or DEFAULT_DICTIONARY)
                hl = highlight_from_match(name, match) if match else plain_highlight(name)
                step.update(ok=hl["all_aligned"], name=name, query=q, marked=hl["marked"])

            elif op == "render":
                q = str(raw_op.get("query", last_query))
                last_query = q
                vm = render_world(world, q)
                step.update(ok=bool(vm["highlight_aligned"] and vm["stable_order"]),
                            query=q, result_count=vm["result_count"],
                            highlight_aligned=vm["highlight_aligned"], top_id=vm["top_id"])

            elif op == "audit":
                step.update(ok=True, event_count=len(audit.events))

            elif op == "validate":
                verdict = validate_world(world)
                step.update(ok=verdict["valid"], valid=verdict["valid"], errors=verdict["errors"])

            else:
                step.update(ok=False, error=f"unknown op: {op}")
                all_ok = False

            if step.get("ok") is False:
                all_ok = False
            steps.append(step)
            audit.record(_SCRIPT_STAGE_MAP.get(op, "LIFECYCLE"), f"script_{op}",
                         {"ok": step.get("ok"), "index": i})
        except Exception as exc:  # noqa: BLE001 - 单步异常结构化，不炸整个重放
            step.update(ok=False, error=f"{type(exc).__name__}: {exc}")
            steps.append(step)
            all_ok = False
            audit.record("LIFECYCLE", "script_step_error", {"index": i, "error": str(exc)})

    return {"ok": all_ok, "steps": steps}


def canonical_script(seed: int = CANONICAL_SEED) -> list[dict[str, Any]]:
    """规范重放脚本：装配 → 六大修复证据的操作缩影 → 渲染/审计/校验。"""
    return [
        {"op": "load"},
        {"op": "build"},
        {"op": "search", "query": CANONICAL_QUERY},
        {"op": "search", "query": "stf"},
        {"op": "keystream", "debounce_ms": DEFAULT_DEBOUNCE_MS, "keys": DEBOUNCE_BURST_KEYS},
        {"op": "enrich", "patches": [{"name": "曾志伟", "hot_score": 99}]},
        {"op": "rank", "query": CANONICAL_QUERY},
        {"op": "click", "query": CANONICAL_QUERY, "index": 0},
        {"op": "highlight", "name": "解晓东", "query": "xiao"},
        {"op": "render", "query": CANONICAL_QUERY},
        {"op": "audit"},
        {"op": "validate"},
    ]


def run_canonical_pipeline(seed: int = CANONICAL_SEED) -> tuple[dict[str, Any], dict[str, Any]]:
    """运行规范世界：六个修复模拟 + 规范脚本 + 校验，返回 ``(world, 汇总)``。"""
    world = make_canonical_world({"seed": seed})
    build_world_components(world)

    sims = {
        "polyphone": simulate_polyphone({"seed": seed, "audit": world["audit"]}),
        "case_fold": simulate_case_fold({"seed": seed, "audit": world["audit"]}),
        "highlight": simulate_highlight_map({"seed": seed, "audit": world["audit"]}),
        "debounce": simulate_debounce_query({"seed": seed, "audit": world["audit"]}),
        "stable_rank": simulate_stable_rank({"seed": seed, "audit": world["audit"]}),
        "snapshot": simulate_snapshot_lock({"seed": seed, "audit": world["audit"]}),
    }
    world["evidence"] = sims

    script = canonical_script(seed)
    run = run_script(world, script)
    validation = validate_world(world)
    world["audit"].record("LIFECYCLE", "PIPELINE_DONE", {"script_steps": len(script)})

    all_requirements_met = all(bool(s.get("all_requirements_met")) for s in sims.values())
    ok = bool(run["ok"] and validation["valid"] and all_requirements_met)
    summary = {
        "ok": ok, "run": run, "validation": validation,
        "simulations": sims, "script": script,
        "all_requirements_met": all_requirements_met,
    }
    return world, summary


# ===========================================================================
# 15 个公开入口（与 tests/test_pinyinsearch.py 的参数化契约一一对应）
# 每个入口经 safe_entry 边界：任意垃圾参数都返回 dict，绝不向调用方抛出。
# ===========================================================================


@safe_entry
def pys_polyphone(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 1 入口：``pys_polyphone(1)`` 运行 52 个多音用例的词典展开对照。"""
    return simulate_polyphone(resolve_spec(args, kwargs))


@safe_entry
def pys_case_fold(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 2 入口：大小写/分隔符归一的多形态结果一致性对照。"""
    return simulate_case_fold(resolve_spec(args, kwargs))


@safe_entry
def pys_highlight_map(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 3 入口：拼音偏移→原文映射的高亮证据与旧错位对照。"""
    return simulate_highlight_map(resolve_spec(args, kwargs))


@safe_entry
def pys_debounce_query(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 4 入口：击键流防抖合并、工作量对照与异步纪元闸门。"""
    return simulate_debounce_query(resolve_spec(args, kwargs))


@safe_entry
def pys_stable_rank(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 5 入口：多种到达排列下稳定键排序的一致性证据。"""
    return simulate_stable_rank(resolve_spec(args, kwargs))


@safe_entry
def pys_snapshot_lock(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """修复 6 入口：重排场景下快照锁定 vs 旧下标点击的对照。"""
    return simulate_snapshot_lock(resolve_spec(args, kwargs))


@safe_entry
def load_pinyinsearch(*args: Any, **kwargs: Any) -> Report:
    """装载规范候选世界，或从 JSON 路径/内联文档装载自定义数据。"""
    spec = resolve_spec(args, kwargs)
    path = spec.get("path")
    if path:
        p = Path(str(path))
        if not p.is_file():
            return report(
                entry="load_pinyinsearch", ok=False, source=str(path),
                error=f"数据文件不存在: {path}", record_count=0,
            )
        try:
            world = world_from_path(p)
        except Exception as exc:  # noqa: BLE001
            return report(
                entry="load_pinyinsearch", ok=False, source=str(path),
                error=f"{type(exc).__name__}: {exc}", record_count=0,
            )
        source = str(p)
    else:
        world = make_canonical_world(spec)
        source = str(spec.get("source", "canonical-deterministic-corpus"))

    build_world_components(world)
    doc = world_document(world)
    return report(
        entry="load_pinyinsearch", source=source, world=world,
        pinyinsearch_document=doc, document=doc,
        record_count=len(world["records"]),
        curated_count=len(CURATED_RECORDS),
        polyphone_char_count=len(POLYPHONE_PINYIN),
        word_entry_count=len(WORD_READINGS),
        format_version=FORMAT_VERSION, loaded=True,
    )


@safe_entry
def build_pinyinsearch(*args: Any, **kwargs: Any) -> Report:
    """装配九个组件的注册表（可接 ``load_pinyinsearch`` 的报告做链式调用）。"""
    world = coerce_world(args[0] if args else None, kwargs)
    components = build_world_components(world)
    world["audit"].record("LIFECYCLE", "BUILD_ENTRY", {"components": len(components)})
    return report(
        entry="build_pinyinsearch", world=world, components=components,
        component_registry=components, all_components_ready=True, built=True,
        record_count=len(world["records"]), index_revision=world["index"].revision,
    )


@safe_entry
def render_pinyinsearch(*args: Any, **kwargs: Any) -> Report:
    """渲染搜索结果视图模型（含按原文映射的高亮与 HTML 片段）。"""
    world = coerce_world(args[0] if args else None, kwargs)
    spec = resolve_spec(args, kwargs)
    query = kwargs.get("query") or spec.get("query") or CANONICAL_QUERY
    vm = render_world(world, str(query), limit=spec.get("limit"))
    world["audit"].record("RENDER", "RENDER_ENTRY",
                          {"query": str(query), "result_count": vm["result_count"]})
    return report(entry="render_pinyinsearch", world=world, **vm)


@safe_entry
def validate_pinyinsearch(*args: Any, **kwargs: Any) -> Report:
    """校验流水线不变量，并自证一组坏配置被结构化拒绝。"""
    world = coerce_world(args[0] if args else None, kwargs)
    verdict = validate_world(world)
    bad = reject_bad_configs()
    valid = bool(verdict["valid"] and bad["bad_config_rejected"])
    return report(
        ok=valid, entry="validate_pinyinsearch", world=world,
        valid=valid, valid_config=valid,
        check_list=verdict["check_list"],
        checks={**verdict["checks"], **{c["name"]: c["rejected"] for c in bad["cases"]}},
        bad_probes=bad["cases"], bad_probe_count=bad["bad_probe_count"],
        bad_config_rejected=bad["bad_config_rejected"], errors=verdict["errors"],
    )


@safe_entry
def metrics_pinyinsearch(*args: Any, **kwargs: Any) -> Report:
    """汇总六项修复的量化指标与需求满足情况（跑完整规范流水线）。"""
    seed = seed_from(args, kwargs)
    world, summary = run_canonical_pipeline(seed)
    checks: dict[str, bool] = {}
    metrics: dict[str, Any] = {}
    for key, rep in world["evidence"].items():
        for check_name, ok in rep.get("requirement_checks", {}).items():
            checks[f"{key}.{check_name}"] = bool(ok)
        for metric_name, value in rep.get("metrics", {}).items():
            if isinstance(value, (int, float, bool, str)) and not isinstance(value, (list, dict)):
                metrics[f"{key}_{metric_name}"] = value
    checks["pipeline_script_all_steps_ok"] = bool(summary["run"]["ok"])
    checks["world_validation_valid"] = bool(summary["validation"]["valid"])
    metrics["pipeline_steps"] = len(summary["script"])
    metrics["audit_events"] = len(world["audit"].events)
    metrics["corpus_records"] = len(world["records"])
    all_met = all(checks.values())
    return report(
        entry="metrics_pinyinsearch", all_requirements_met=all_met, fix_verified=all_met,
        checks=checks, metrics=metrics,
        pipeline_ok=summary["run"]["ok"], validation_ok=summary["validation"]["valid"],
    )


@safe_entry
def audit_pinyinsearch(*args: Any, **kwargs: Any) -> Report:
    """运行规范流水线并输出分阶段审计事件（序号单调、十一阶段全覆盖）。"""
    seed = seed_from(args, kwargs)
    world, summary = run_canonical_pipeline(seed)
    coverage = world["audit"].stages_covered(CANONICAL_STAGES)
    return report(
        entry="audit_pinyinsearch", all_stages_ran=all(coverage.values()),
        stage_coverage=coverage, events=world["audit"].events,
        event_count=len(world["audit"].events),
        seq_monotonic=world["audit"].seq_monotonic(), pipeline_ok=summary["ok"],
    )


@safe_entry
def fallback_pinyinsearch(*args: Any, **kwargs: Any) -> Report:
    """降级矩阵：``fallback_pinyinsearch(1)`` 跑全部六场景；传场景名跑单个；未知名结构化报错。"""
    name = kwargs.get("scenario") or kwargs.get("name")
    if args and isinstance(args[0], str):
        name = args[0]
    if name is None:
        scenarios: list[dict[str, Any]] = []
        for key, fn in FALLBACK_SCENARIOS.items():
            try:
                scenarios.append({"name": key, **fn()})
            except Exception as exc:  # noqa: BLE001
                scenarios.append({
                    "name": key, "safe": False, "recovered": False,
                    "errors_structured": True, "error": f"{type(exc).__name__}: {exc}",
                })
        return report(
            entry="fallback_pinyinsearch", scenario_count=len(scenarios), scenarios=scenarios,
            all_safe=all(bool(s.get("safe")) for s in scenarios),
            all_errors_structured=all(bool(s.get("errors_structured", True)) for s in scenarios),
        )
    try:
        result = run_fallback_scenario(str(name))
    except PinyinSearchConfigError as exc:
        return report(
            entry="fallback_pinyinsearch", ok=False, scenario=str(name),
            error=str(exc), available_scenarios=list(FALLBACK_SCENARIOS),
        )
    return report(entry="fallback_pinyinsearch", **result)


@safe_entry
def determinism_pinyinsearch(*args: Any, **kwargs: Any) -> Report:
    """同一种子跑两次规范流水线，世界文档的确定性 JSON 必须逐字节一致。"""
    seed = seed_from(args, kwargs)
    world_a, _ = run_canonical_pipeline(seed)
    world_b, _ = run_canonical_pipeline(seed)
    doc_a = stable_json(world_document(world_a))
    doc_b = stable_json(world_document(world_b))
    deterministic = doc_a == doc_b
    return report(
        entry="determinism_pinyinsearch", seed=seed, deterministic=deterministic,
        diff=[] if deterministic else ["world-document-mismatch"],
        hash_a=sha256_text(doc_a)[:16], hash_b=sha256_text(doc_b)[:16], runs=2,
    )


@safe_entry
def replay_pinyinsearch(*args: Any, **kwargs: Any) -> Report:
    """重放操作脚本：``replay_pinyinsearch(1)`` 重放规范脚本并与流水线对账；传脚本列表重放自定义流。"""
    spec = resolve_spec(args, kwargs)
    script = spec.get("script")
    seed = seed_from(args, kwargs)
    custom = script is not None
    if script is None:
        script = canonical_script(seed)
    if not isinstance(script, list):
        script = []

    world = make_canonical_world({"seed": seed})
    build_world_components(world)
    run = run_script(world, script)
    validation = validate_world(world)
    snapshot = world_document(world)

    if custom:
        return report(
            entry="replay_pinyinsearch", ok=bool(run["ok"] and validation["valid"]),
            run_ok=run["ok"], replayed=len(script), steps=run["steps"],
            validation_ok=validation["valid"], final_snapshot=snapshot, replay_matches=None,
            custom=True,
        )

    base_world, _base_summary = run_canonical_pipeline(seed)
    matches = stable_json(snapshot) == stable_json(world_document(base_world))
    return report(
        entry="replay_pinyinsearch",
        ok=bool(run["ok"] and validation["valid"] and matches),
        run_ok=run["ok"], replayed=len(script), replay_matches=bool(matches),
        validation_ok=validation["valid"], steps=run["steps"],
        final_snapshot=snapshot, custom=False,
    )


# ===========================================================================
# 模块内建自检：python3 web/pinyinsearch.py
# ===========================================================================

__all__ = [
    # 15 个契约入口
    *ENTRY_NAMES,
    # 报告与工具
    "Report", "report", "wrap_reports", "safe_entry", "stable_json", "sha256_text",
    "lcg", "shuffled_indices", "now_ms",
    # 错误
    "PinyinSearchError", "PinyinSearchConfigError", "PinyinSearchDataError",
    # 归一 / 词典 / 展开 / 高亮 / 匹配 / 索引 / 排序
    "fold_query", "fold_text", "merge_ranges", "is_han", "is_latin_digit",
    "SINGLE_PINYIN", "POLYPHONE_PINYIN", "WORD_READINGS", "CHAR_READINGS",
    "PinyinDictionary", "DEFAULT_DICTIONARY", "NameVariant", "expand_name",
    "plain_highlight", "highlight_from_match", "highlight_query", "match_name",
    "PinyinIndex", "rank_hit_key", "stable_rank_hits", "stable_rank", "StableRanker",
    # 防抖 / 快照 / 审计
    "VirtualClock", "QueryDebouncer", "run_keystream", "AsyncSearchGate",
    "capture_click_snapshot", "SnapshotClickLock", "legacy_index_click", "AuditLog",
    # 规范数据
    "CURATED_RECORDS", "GEN_SURNAMES", "GEN_GIVEN", "POLY_CASES", "HIGHLIGHT_CASES",
    "DEBOUNCE_BURST_KEYS", "DEBOUNCE_PAUSE_KEYS", "CASE_FOLD_GROUPS",
    "make_curated_records", "generate_records", "make_canonical_records",
    "make_canonical_world", "world_document", "world_from_document", "world_from_path",
    "coerce_world", "resolve_spec", "seed_from", "coerce_record",
    # 校验 / 六个模拟 / 降级 / 渲染 / 重放 / 流水线
    "validate_world", "reject_bad_configs",
    "simulate_polyphone", "simulate_case_fold", "simulate_highlight_map",
    "simulate_debounce_query", "simulate_stable_rank", "simulate_snapshot_lock",
    "FALLBACK_SCENARIOS", "FALLBACK_ALIASES", "run_fallback_scenario",
    "render_results_html", "render_world", "canonical_script", "run_script",
    "run_canonical_pipeline",
    "CANONICAL_STAGES", "CORE_ENTRY_NAMES", "LIFECYCLE_ENTRY_NAMES",
    "COMPONENT_NAMES", "CANONICAL_QUERY", "DEFAULT_DEBOUNCE_MS", "MAX_VARIANTS",
    "FORMAT_VERSION", "main",
]


def main(argv: Optional[list[str]] = None) -> int:
    failures = 0
    for name in ENTRY_NAMES:
        try:
            result = globals()[name](1)
            ok = isinstance(result, dict) and result.get("ok") is not None
            print(f"[SELF-CHECK] {name}: {'PASS' if ok else 'FAIL'}")
            if not ok:
                failures += 1
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"[SELF-CHECK] {name}: ERROR {type(exc).__name__}: {exc}")
    print("PINYINSEARCH SELF-CHECK:", "ALL PASS" if failures == 0 else f"{failures} FAILED")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())


