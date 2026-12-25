"""M3 任务 3.1 的词表与匹配：AC 自动机 + 最大正向匹配。

词表 = M2 的 80 个词（``words.word_bank()``，M2 已经把它们做成了动作片段）再加几张**小表**。
小表不是新词，是"汉语里有、手语里不要"的东西：

| 表 | 作用 | 例 |
|---|---|---|
| ``DROPPABLE`` | 汉语有、gloss 里不出现的成分：虚词 / 指示词 / 量词 / 方位 / 结构助词 | 的 了 吗 是 很 这 个 时候 的话 |
| ``ALIASES`` | 同义归一化到词表里**已有的**词（gloss 词必须能打出动作） | 上午→早上、请问→请、没听懂→不懂 |
| ``SURNAMES`` / ``NAME_PREFIXES`` | 单字未登录但像人名 → 走手指字母；小/老 + 姓 合成人名 | 王、小张、老王 |
| ``TIME_WORDS`` / ``SUBJECTS`` / ``ADJECTIVES`` | 语序（时间词前置）与语气（程度标记）规则要用 | 今天、老师、多 |

## 一次扫描，两种输出

AC 自动机（Aho–Corasick）一趟扫完给出"所有候选匹配"，再由 ``segment()`` 做
**最大正向匹配**（leftmost-longest、不重叠）定出切分。分成两步是因为：

1. 朴素最大正向匹配每前进一格都要拿词表往下试一遍；AC 建一次失败指针就能一趟扫完。
2. 验收需要知道"漏了什么"——``find_all()`` 的全部候选正好拿去和暴力实现**对拍**
   （``verify_gloss.py``：随机句子下两者切分必须逐字相同）。

**别名表和词表共用同一个 AC**（同一位置最长者胜出）。否则会出现 ``没听懂`` 先被切成
``听`` + ``懂`` 的情况：一个词的内部被拆开，否定就丢了。

## 手指字母（拼音首字母）

``hanzi_initials.json`` 是**离线生成**的声母表（汉字 → 拼音首字母），所以 M3 只用标准库，
系统 python 就能跑（不用装 mediapipe 那套）。表里没有的字会进 ``unknown_chars``，
不是静默失败。重新生成::

    pip install --target .tmp-pypinyin pypinyin    # 只在生成表时临时用
    python gloss_lexicon.py --gen-initials
"""

from __future__ import annotations

import argparse
import json
from collections import deque
from pathlib import Path

from words import word_bank

HERE = Path(__file__).resolve().parent
INITIALS_PATH = HERE / "hanzi_initials.json"

# ---------------------------------------------------------------- 小表
# 虚词 / 指示词 / 量词 / 方位 / 结构助词：汉语语法需要，手语不必出现。
# 只作用在"未登录"的片段上，所以不会伤到 上课、没有、不懂 这类词表内的多字词。
DROPPABLE = [
    "的话", "时候", "这个", "那个", "这些", "那些", "一边",
    "的", "了", "吗", "呢", "啊", "吧", "呀", "嘛", "着", "过", "是", "地", "得",
    "就", "都", "也", "还", "又", "再", "才", "而", "和", "跟", "与", "在", "把",
    "被", "给", "来", "去", "用", "会", "很", "太", "非常", "特别", "真", "更", "最",
    "不", "没", "别", "之", "这", "那", "个", "些", "位", "点", "遍", "次", "们",
    "话", "中", "里", "面", "边", "上", "下", "前", "后", "内", "外",
    "道", "张", "条", "只", "件", "台", "本", "支", "第",
]

# 中文数字 -> 阿拉伯数字：手语里数字走"数字手势"，而且动作库里也没有数字片段，
# 所以和字母缩写一样记进 fingerspell（kind=digit），不塞进 gloss。
NUMERALS = {
    "零": "0", "一": "1", "二": "2", "两": "2", "三": "3", "四": "4", "五": "5",
    "六": "6", "七": "7", "八": "8", "九": "9", "十": "10", "百": "100",
    "千": "1000", "万": "10000",
}

# 同义归一化：**只许归到 80 词表内**——归到词表外，数字人就打不出来。
ALIASES = {
    "上午": "早上",
    "请问": "请",
    "咱们": "我们",
    "课本": "书",
    "为啥": "为什么",
    "怎么样": "怎么",
    "咋": "怎么",
    "没听懂": "不懂",
    "听不懂": "不懂",
    "没懂": "不懂",
    "不可以": "不能",
    "没有了": "没有",
}

SURNAMES = (
    "王李张刘陈杨黄赵吴周徐孙马朱胡郭何林高罗郑梁谢宋唐许韩冯邓曹彭曾肖田董袁潘蒋蔡"
    "余杜叶程苏魏吕丁沈任姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱江尹薛段雷侯"
    "龙史陶黎贺顾毛郝龚邵万钱严武戴莫孔向汤温康施文牛樊葛邢安齐易乔伍庞颜倪庄聂章鲁"
)
# 人名前缀：只认"小/老 + 一个字"（小张、老王）。不收"大"——"大人"这种会误伤。
NAME_PREFIXES = ("小", "老")

TIME_WORDS = ["今天", "明天", "昨天", "现在", "早上", "下午", "时间"]
SUBJECTS = ["我", "你", "他", "我们", "老师", "同学", "学生"]
ADJECTIVES = ["好", "对", "错", "多", "少", "大", "小", "快", "慢"]
QUESTION_WORDS = ["什么", "为什么", "哪里", "怎么"]
NEGATORS = ["没有", "不能", "不懂"]
NEGATION_CHARS = ["不", "没"]
PERSONS = ["我", "你", "他", "我们", "老师", "同学", "学生"]


def lexicon_words():
    """80 个词（M2 的动作库清单）。gloss 里的词都应该来自这里。"""
    return [item["word"] for item in word_bank()]


def lexicon_set():
    return set(lexicon_words())


# ---------------------------------------------------------------- AC 自动机
class AhoCorasick:
    """goto 表 + 失败指针 + 命中词表。子节点的 out 沿失败链合并，扫描时不用再爬链。"""

    def __init__(self, words=()):
        self.goto = [{}]
        self.fail = [0]
        self.out = [[]]
        self.kind = {}      # 命中词 -> "word" / "alias"，扫描时区分
        for word in words:
            self.add(word)

    def add(self, word, kind="word"):
        node = 0
        for ch in word:
            nxt = self.goto[node].get(ch)
            if nxt is None:
                self.goto.append({})
                self.fail.append(0)
                self.out.append([])
                nxt = len(self.goto) - 1
                self.goto[node][ch] = nxt
            node = nxt
        if word not in self.out[node]:
            self.out[node].append(word)
        self.kind[word] = kind
        return self

    def build(self):
        queue = deque()
        for child in self.goto[0].values():
            self.fail[child] = 0
            queue.append(child)
        while queue:
            node = queue.popleft()
            for ch, child in self.goto[node].items():
                queue.append(child)
                f = self.fail[node]
                while f and ch not in self.goto[f]:
                    f = self.fail[f]
                self.fail[child] = self.goto[f].get(ch, 0)
                if self.fail[child] == child:      # 只可能是根自环，防一手
                    self.fail[child] = 0
                for word in self.out[self.fail[child]]:
                    if word not in self.out[child]:
                        self.out[child].append(word)
        self.built = True
        return self

    def find_all(self, text):
        """所有候选匹配 ``[(start, end, word)]``（end 开区间），重叠的也在。"""
        if not getattr(self, "built", False):
            self.build()
        node = 0
        hits = []
        for i, ch in enumerate(text):
            while node and ch not in self.goto[node]:
                node = self.fail[node]
            node = self.goto[node].get(ch, 0)
            for word in self.out[node]:
                hits.append((i + 1 - len(word), i + 1, word))
        return hits


def build_matcher():
    ac = AhoCorasick()
    for word in lexicon_words():
        ac.add(word, kind="word")
    for key in ALIASES:
        ac.add(key, kind="alias")
    return ac.build()


def brute_force_segment(text, matcher):
    """暴力最大正向匹配：只用来和 AC 版对拍，实现故意写得笨。"""
    keys = set(matcher.kind)
    picked = []
    i = 0
    while i < len(text):
        hit = None
        for j in range(len(text), i, -1):
            if text[i:j] in keys:
                hit = (text[i:j], i, j)
                break
        if hit:
            picked.append(hit)
            i = hit[2]
        else:
            i += 1
    return picked


def segment(text, matcher=None):
    """最大正向匹配：``[(word, start, end, kind)]``，不重叠、按位置有序。"""
    matcher = matcher or build_matcher()
    by_start = {}
    for start, end, word in matcher.find_all(text):
        by_start.setdefault(start, []).append((end, word))
    picked = []
    i = 0
    while i < len(text):
        best = None
        for end, word in by_start.get(i, ()):
            if best is None or end > best[0]:
                best = (end, word)
        if best:
            picked.append((best[1], i, best[0], matcher.kind[best[1]]))
            i = best[0]
        else:
            i += 1
    return picked


def unmatched_runs(text, segments):
    """被匹配段隔出来的未登录片段：``[(start, end)]``。"""
    runs = []
    cursor = 0
    for _word, start, end, _kind in segments:
        if start > cursor:
            runs.append((cursor, start))
        cursor = end
    if cursor < len(text):
        runs.append((cursor, len(text)))
    return runs


def drop_terms():
    """可删成分，长的排前面（一个片段要先试长词）。"""
    return sorted(DROPPABLE, key=len, reverse=True)


def strip_droppable(chunk):
    """挑出片段里的可删成分，返回 ``(剩下的字, 删掉的成分)``。"""
    left = []
    removed = []
    terms = drop_terms()
    i = 0
    while i < len(chunk):
        hit = next((t for t in terms if chunk.startswith(t, i)), None)
        if hit:
            removed.append(hit)
            i += len(hit)
        else:
            left.append(chunk[i])
            i += 1
    return "".join(left), removed


# ---------------------------------------------------------------- 手指字母
_INITIALS_CACHE = None


def initials_table():
    global _INITIALS_CACHE
    if _INITIALS_CACHE is None:
        if INITIALS_PATH.exists():
            _INITIALS_CACHE = json.loads(INITIALS_PATH.read_text(encoding="utf-8"))
        else:
            _INITIALS_CACHE = {}
    return _INITIALS_CACHE


def fingerspell(text):
    """逐字拼写：字母 / 数字原样，汉字取拼音首字母。返回 ``(initials, unknown_chars)``。"""
    table = initials_table()
    initials = []
    unknown = []
    for ch in text:
        if ch.isascii() and ch.isalnum():
            initials.append(ch.upper())
        elif ch in ".·%+-":
            continue
        elif not table:
            unknown.append(ch)
            initials.append("?")
        elif table.get(ch):
            initials.append(table[ch])
        else:
            unknown.append(ch)
            initials.append("?")
    return initials, unknown


def fingerspell_kind(text):
    if any(ch.isdigit() for ch in text):
        return "digit"
    if any(ch.isascii() and ch.isalpha() for ch in text):
        return "letter"
    return "name"


def numeral_digits(chunk):
    """整段都是中文数字 -> 阿拉伯数字串；否则 None（"一下子"这种混着的不能当数字）。"""
    if chunk and all(ch in NUMERALS for ch in chunk):
        return "".join(NUMERALS[ch] for ch in chunk)
    return None


# 生成声母表时垫底的一批常用字（免得"评测集里没出现 = 不支持"）。
COMMON_SEED = (
    "我们你他她它们的是不了在有和都这个人上下中大小多少好老师同学学生学校教室上课下课"
    "问题答案作业考试书讲黑板时间今天明天昨天现在早上下午知道懂听说看写学习想对错"
    "快慢开始结束帮助谢谢对不起再见请可以不能为怎起定函数方程导积矩阵向量概集合列"
    "电路压阻流分原细胞重加速化学反题句词话语意思东西南北左右早晚年月周星期"
)


def collect_chars():
    """生成声母表要覆盖的字：词表 + 各小表 + 姓氏 + 常用字 + 评测集。"""
    chunks = [
        "".join(lexicon_words()),
        "".join(DROPPABLE),
        "".join(ALIASES) + "".join(ALIASES.values()),
        SURNAMES,
        "".join(NAME_PREFIXES),
        "".join(TIME_WORDS + SUBJECTS + ADJECTIVES + QUESTION_WORDS + PERSONS),
        COMMON_SEED,
    ]
    eval_path = HERE / "eval_set.json"
    if eval_path.exists():
        raw = json.loads(eval_path.read_text(encoding="utf-8"))
        groups = [raw] + ([raw["freeform"]] if raw.get("freeform") else [])
        for group in groups:
            chunks.append("".join(item["zh"] for item in group.get("sentences", [])))
    chars = set()
    for chunk in chunks:
        chars.update(ch for ch in chunk if "\u4e00" <= ch <= "\u9fff")
    return sorted(chars)


def gen_initials(path=INITIALS_PATH):
    """用 pypinyin 生成声母表（只在需要重做表时跑，运行时不需要这个依赖）。"""
    from pypinyin import Style, lazy_pinyin

    table = {}
    for ch in collect_chars():
        letters = lazy_pinyin(ch, style=Style.FIRST_LETTER, errors=lambda x: [""])
        table[ch] = (letters[0] or "").upper()
    path.write_text(json.dumps(table, ensure_ascii=False, indent=0, sort_keys=True), encoding="utf-8")
    return len(table)


def main():
    ap = argparse.ArgumentParser(description="M3 词表：AC 自动机 + 最大正向匹配")
    ap.add_argument("--gen-initials", action="store_true", help="用 pypinyin 重新生成声母表")
    ap.add_argument("--segment", nargs="*", help="对一句话做最大正向匹配：--segment 老师今天上课")
    args = ap.parse_args()

    if args.gen_initials:
        print(f"[gloss] 声母表 {gen_initials()} 个字 -> {INITIALS_PATH}")
    if args.segment:
        matcher = build_matcher()
        for text in args.segment:
            segs = segment(text, matcher)
            print("[gloss]", text, "->", " | ".join(f"{w}" for w, _s, _e, _k in segs))
            for start, end in unmatched_runs(text, segs):
                left, removed = strip_droppable(text[start:end])
                print(f"        未登录 '{text[start:end]}' -> 删 {removed} / 剩 {left!r}")
    if not (args.gen_initials or args.segment):
        matcher = build_matcher()
        print(f"[gloss] 词表 {len(lexicon_words())} 词 + 别名 {len(ALIASES)} 条 "
              f"-> AC 节点 {len(matcher.goto)} 个")
        print(f"[gloss] 可删成分 {len(DROPPABLE)} 条 / 声母表 "
              f"{'已生成（%d 字）' % len(initials_table()) if initials_table() else '缺失（跑 --gen-initials）'}")


if __name__ == "__main__":
    main()
