"""M3 任务 3.1 + 3.2 的语言层主流程：中文句子 -> gloss 序列。

一句话的加工链（``translate()`` 里按顺序做）::

    normalize            全角->半角、标点->空格
      -> 切原子          CJK 片段 / 拉丁数字片段（后者的出路是手指字母，不给 AC 看）
      -> AC 最大正向匹配 命中词表（别名同表，最长者胜出）
      -> 未登录片段分类  可删成分丢、人名走手指字母、其余记进 not_in_library
      -> 时间词前置      主语保留句首，时间词提到主语之后、其余成分之前
      -> 语气标记        疑问 / 否定 / 程度 -> non_manual
      -> 落 JSON         与 TASKS.md 任务 3.2 的 schema 一致

## 输出

固定四个键（和 TASKS.md 3.2 的约定一致）::

    {"gloss": [...], "non_manual": [{"index": n, "type": "..."}],
     "spatial": {"老师": "左上"}, "fingerspell": [{"text": "PPT", ...}]}

另外多三个**给回归用**的字段（模型不需要返回）：``display``（Web 端 gloss 输入框直接能吃）、
``not_in_library``（未登录词，M4 交给 LLM 或术语表）、``dropped``（删掉的虚词，方便复盘）。
``engine`` 标明这一份是谁算的（``rules`` / ``llm``）。

## 未登录片段的五种出路

1. **可删成分**（``DROPPABLE``）：的 / 了 / 吗 / 这 / 个 / 时候 / 的话…… 丢掉；
2. **拉丁字母、数字串**（PPT、AI、9.8）：逐字拼写（手指字母）；
3. **姓氏开头的片段**（王、张三）：当人名，逐字拼写；
4. **小 / 老 + 姓**（小张）：并成一个人名，把前面那个"小"从 gloss 里摘掉；
5. **其余**（数学、图书馆）：记进 ``not_in_library``，M4 交 LLM 或术语表——**不静默丢弃**。

## 语序与标记的两条口径（评测集就是照它标的）

* **主语保留句首**：若句首是 我 / 你 / 他 / 我们 / 老师 / 同学 / 学生，时间词留在主语之后
  （``老师 今天 上课``）；否则时间词提到最前（``明天 早上 有 考试``）。这条与 TASKS.md 任务 3.2
  的示例一致：``老师昨天讲的这个定理我没听懂`` -> ``老师 昨天 讲 定理 我 不懂``。
* **marker 的 index 是"覆盖区间的起点词序号"**（区间一直覆盖到句尾，和 Web 端
  ``marksToSpans`` 的语义一致）：疑问词在哪儿就从哪儿起算；是非问（吗 / 呢）从倒数第二个词起算；
  否定从否定词起算（``没有``/``不能``/``不懂``，裸"不、没"从它后面第一个词起算）；程度从被修饰的
  形容词起算。

用法::

    python gloss.py 老师昨天讲的这个定理我没听懂
    python gloss.py --file sentences.txt --json out.json
    python gloss.py --llm 现场自由说的句子…        # 走 LLM 兜底（没有 key 会自动退回规则引擎）
"""

from __future__ import annotations

import argparse
import json
import re
import unicodedata
from pathlib import Path

from gloss_lexicon import (
    ADJECTIVES,
    ALIASES,
    NAME_PREFIXES,
    NEGATION_CHARS,
    NEGATORS,
    PERSONS,
    QUESTION_WORDS,
    SUBJECTS,
    SURNAMES,
    TIME_WORDS,
    build_matcher,
    fingerspell,
    fingerspell_kind,
    lexicon_set,
    numeral_digits,
    segment,
    strip_droppable,
    unmatched_runs,
)

LATIN_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.·%+-]*")
DEGREE_ADVERBS = ["很", "太", "非常", "特别", "真", "更", "最"]
MARK_LABEL = {"question": "疑问", "negation": "否定", "strong": "程度"}


def normalize(text):
    """全角 -> 半角，标点 / 空白统一成空格（标点在手语里没有对应动作）。"""
    out = []
    for ch in unicodedata.normalize("NFKC", str(text)):
        if "\u4e00" <= ch <= "\u9fff" or ch.isalnum():
            out.append(ch)
        else:
            out.append(" ")
    return "".join(out)


def atoms(text):
    """切成原子：``("latin", 串)`` / ``("cjk", 串)``。拉丁数字串先摘出来，不给 AC 看。"""
    out = []
    i = 0
    while i < len(text):
        if text[i] == " ":
            i += 1
            continue
        match = LATIN_RUN.match(text, i)
        if match:
            out.append(("latin", match.group(0)))
            i = match.end()
            continue
        j = i
        while j < len(text) and text[j] != " " and not LATIN_RUN.match(text, j):
            j += 1
        out.append(("cjk", text[i:j]))
        i = j
    return out


def _fingerspell_item(text, fskind):
    initials, unknown = fingerspell(text)
    return {
        "kind": "fs",
        "text": text,
        "initials": initials,
        "fskind": fskind,
        "unknown_chars": unknown,
    }


def build_items(normalized, matcher):
    """把归一化后的句子切成有序成分：``word`` / ``fs`` / ``unknown`` / ``run``。"""
    items = []
    dropped = []
    not_in_library = []
    for kind, chunk in atoms(normalized):
        if kind == "latin":
            items.append(_fingerspell_item(chunk, fingerspell_kind(chunk)))
            continue

        segments = segment(chunk, matcher)
        pieces = [(start, end, word, mkind) for word, start, end, mkind in segments]
        pieces += [(start, end, chunk[start:end], "run")
                   for start, end in unmatched_runs(chunk, segments)]
        pieces.sort(key=lambda p: (p[0], p[1]))

        for _start, _end, payload, mkind in pieces:
            if mkind in ("word", "alias"):
                items.append({
                    "kind": "word",
                    "text": ALIASES[payload] if mkind == "alias" else payload,
                    "source": mkind,
                })
                continue

            left, removed = strip_droppable(payload)
            dropped.extend(removed)
            item = {
                "kind": "run",
                "text": payload,
                "left": left,
                "removed": removed,
                "negation": any(ch in removed for ch in NEGATION_CHARS),
            }
            items.append(item)
            prev = items[-2] if len(items) >= 2 else None
            prefix = bool(prev and prev["kind"] == "word" and prev["text"] in NAME_PREFIXES)
            if prefix and len(payload) == 1:
                # 小/老 + 一个字 = 人名（小张、小明……），前缀从 gloss 里摘掉。
                # 看的是**原文**而不是删完剩下的：张 既是姓也是量词，按量词删掉就凑不成名字了。
                item["merged"] = True
                prev.update(_fingerspell_item(prev["text"] + payload, "name"))
                continue
            if len(left) == 1 and left in SURNAMES:
                # 单个字、又像姓 -> 当人名走手指字母。
                # 两个字的"方向""李明"不敢猜（方向 的第一字也像姓），交给 not_in_library。
                item.update(_fingerspell_item(left, "name"))
                continue
            if len(left) == 2 and left[0] in NAME_PREFIXES and left[1] in SURNAMES:
                # "老" 不在 80 词表里（匹配不到），所以 老王 这种会整段落在未登录里；
                # 只有 老/小 + 姓 这一种组合敢猜成人名，别的两字片段一律交给 LLM。
                item.update(_fingerspell_item(left, "name"))
                continue
            if not left:
                continue

            digits = numeral_digits(left)
            if digits:
                item["merged"] = True
                item.update(_fingerspell_item(digits, "digit"))
                continue

            item["kind"] = "unknown"
            not_in_library.append(left)
    return items, dropped, not_in_library


def reorder_time(items):
    """时间词前置：主语保留句首，时间词提到主语之后、其余成分之前（原地改词槽）。"""
    slots = [i for i, item in enumerate(items) if item["kind"] == "word"]
    seq = [items[i]["text"] for i in slots]
    if not seq or seq[0] in TIME_WORDS:
        return items
    if len(seq) >= 2 and seq[0] in SUBJECTS and seq[1] in TIME_WORDS:
        return items
    head = [w for w in seq if w in TIME_WORDS]
    if not head:
        return items
    tail = [w for w in seq if w not in TIME_WORDS]
    for slot, word in zip(slots, head + tail):
        items[slot]["text"] = word
    return items


def word_index(items, position):
    """位置 position 之前有几个词 = 那个位置在 gloss 里的下标。"""
    return sum(1 for item in items[:position] if item["kind"] == "word")


def build_marks(items, gloss, normalized):
    marks = []
    wh = next((i for i, w in enumerate(gloss) if w in QUESTION_WORDS), None)
    if wh is None and gloss and ("吗" in normalized or "呢" in normalized):
        wh = max(len(gloss) - 2, 0)
    if wh is not None:
        marks.append({"index": wh, "type": "question"})

    negation = next((i for i, w in enumerate(gloss) if w in NEGATORS), None)
    if negation is None and gloss:
        bare = next((i for i, item in enumerate(items) if item.get("negation")), None)
        if bare is not None:
            negation = min(word_index(items, bare), len(gloss) - 1)
    if negation is not None:
        marks.append({"index": negation, "type": "negation"})

    if any(adv in normalized for adv in DEGREE_ADVERBS):
        adj = next((i for i, w in enumerate(gloss) if w in ADJECTIVES), None)
        if adj is not None:
            marks.append({"index": adj, "type": "strong"})
    marks.sort(key=lambda m: (m["index"], m["type"]))
    return marks


def to_display(gloss, marks):
    """Web 端 gloss 输入框的格式：``[疑问]`` 写在它要覆盖的起始词**前面**。

    Web 的 ``parseGloss`` 把标记的 ``from`` 记成"它前面已经出现过几个词"，
    所以插在起始词前面与 ``index`` 的语义正好对上。倒序插入，免得下标被撑动。
    """
    tokens = list(gloss)
    for mark in sorted(marks, key=lambda m: m["index"], reverse=True):
        label = MARK_LABEL.get(mark["type"])
        if not label:
            continue
        tokens.insert(max(0, min(mark["index"], len(tokens))), f"[{label}]")
    return " ".join(tokens)


def translate(text, matcher=None):
    """中文句子 -> gloss JSON。这是**规则引擎**：不联网、可复现、评测集就照它跑回归。"""
    matcher = matcher or build_matcher()
    known = lexicon_set()
    normalized = normalize(text)
    items, dropped, not_in_library = build_items(normalized, matcher)
    reorder_time(items)

    gloss = [item["text"] for item in items if item["kind"] == "word"]
    fingerspells = []
    for position, item in enumerate(items):
        if item["kind"] != "fs":
            continue
        fingerspells.append({
            "text": item["text"],
            "initials": item["initials"],
            "kind": item["fskind"],
            "position": word_index(items, position),
        })
        if item["unknown_chars"]:
            not_in_library.append("".join(item["unknown_chars"]))

    marks = build_marks(items, gloss, normalized)
    persons = [w for w in dict.fromkeys(gloss) if w in PERSONS]
    spatial = {w: ("左上" if i == 0 else "右上") for i, w in enumerate(persons[:2])} if len(persons) >= 2 else {}
    not_in_library += [w for w in gloss if w not in known]

    return {
        "input": str(text),
        "gloss": gloss,
        "non_manual": marks,
        "spatial": spatial,
        "fingerspell": fingerspells,
        "not_in_library": not_in_library,
        "dropped": dropped,
        "engine": "rules",
        "display": to_display(gloss, marks),
    }


def main():
    ap = argparse.ArgumentParser(description="M3 语言层：中文句子 -> gloss 序列")
    ap.add_argument("text", nargs="*", help="要转换的中文句子（可给多句）")
    ap.add_argument("--file", help="一行一句的文件")
    ap.add_argument("--json", help="把结果写到这个文件")
    ap.add_argument("--compact", action="store_true", help="单行输出")
    ap.add_argument("--llm", action="store_true", help="走 LLM 兜底（没有 key 会退回规则引擎）")
    args = ap.parse_args()

    sentences = list(args.text)
    if args.file:
        sentences += [line.strip() for line in Path(args.file).read_text(encoding="utf-8").splitlines() if line.strip()]
    if not sentences:
        sentences = ["老师昨天讲的这个定理我没听懂"]

    if args.llm:
        from llm_gloss import translate as llm_translate

        results = [llm_translate(s, when="fallback") for s in sentences]
    else:
        matcher = build_matcher()
        results = [translate(s, matcher) for s in sentences]

    for result in results:
        print(json.dumps(result, ensure_ascii=False, indent=None if args.compact else 2))
    if args.json:
        Path(args.json).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[gloss] {len(results)} 句 -> {args.json}")


if __name__ == "__main__":
    main()
