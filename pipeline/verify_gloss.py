"""M3 语言层自检：六类检查，都要求"用数字说话"，不是跑一遍没报错就算过。

1. **词表一致性**：别名只能归到 80 词表内（否则 gloss 里会出现打不出来的词）、
   各规则表里的词都得在词表里、评测集的参考 gloss 也得在词表里、标记下标不越界。
   这一条最便宜也最值：它拦的是"改词表的时候顺手写了个打不出来的词"。
2. **AC 对拍**：AC 自动机 + 最大正向匹配，和一份故意写得笨的暴力实现比。
   拿评测集 + 200 条随机串（词表词、别名、噪声字拼起来）跑，切分必须逐段相同。
3. **结构 + Web 往返**：每句话的输出过 schema；``display`` 再用一份与
   ``voxsign-web/src/main.js`` 的 ``parseGloss`` 等价的实现解析回来，
   words 必须等于 gloss、标记必须等于 non_manual —— 也就是 Web 端读到的和语言层想说的是同一件事。
4. **手指字母**：声母表覆盖评测集用到的字；拉丁字母/数字原样；表外的字要进 unknown_chars
   （不是静默给个错答案）。
5. **LLM 兜底**：用四个假 backend（断网 / 回话不是 JSON / JSON 里带词表外的词 / 正常回话）
   验证"能退的退、能用的用"，并且"没有未登录词时不叫模型"。
6. **prompt 自检**：固定 prompt 必须含 TASKS.md 的四条规则原文、80 词表、"只输出 JSON"。

用法::

    python verify_gloss.py
"""

from __future__ import annotations

import argparse
import json
import random
import re
from pathlib import Path

from gloss import MARK_LABEL, translate
from gloss_lexicon import (
    ADJECTIVES,
    ALIASES,
    NEGATORS,
    NUMERALS,
    PERSONS,
    QUESTION_WORDS,
    SUBJECTS,
    TIME_WORDS,
    brute_force_segment,
    build_matcher,
    collect_chars,
    fingerspell,
    initials_table,
    lexicon_set,
    lexicon_words,
    segment,
)
import llm_gloss

HERE = Path(__file__).resolve().parent
# 只查"落到 gloss 里的词"：别名的**值**必须在词表内（键本来就该是词表外的汉语说法）。
RULE_TABLES = {
    "ALIASES 的值": list(ALIASES.values()),
    "TIME_WORDS": TIME_WORDS,
    "SUBJECTS": SUBJECTS,
    "ADJECTIVES": ADJECTIVES,
    "QUESTION_WORDS": QUESTION_WORDS,
    "NEGATORS": NEGATORS,
    "PERSONS": PERSONS,
}
# 人名前缀表不进这项检查：它是**靠相邻关系**起作用的（"老"本身不是词表词）。

# 和 voxsign-web/src/main.js 的 parseGloss / markerAlias 对齐
MARKER_ALIAS = {
    "疑问": "question", "question": "question",
    "否定": "negation", "negation": "negation",
    "程度": "strong", "程度强": "strong", "strong": "strong",
}


def parse_display(text):
    """Web 端 ``parseGloss`` 的等价实现：words + 每个标记的起始词下标。"""
    words = []
    marks = []
    for token in re.split(r"\s+", re.sub(r"[,，、]", " ", str(text)).strip()):
        if not token:
            continue
        marker = re.match(r"^[\[【](.+?)[\]】]$", token)
        if marker:
            marks.append({"index": len(words), "type": MARKER_ALIAS.get(marker.group(1))})
            continue
        words.append(token)
    return words, marks


def check_lexicon_consistency(payload):
    problems = []
    known = lexicon_set()
    for table, words in RULE_TABLES.items():
        outside = [w for w in words if w not in known]
        if outside:
            problems.append(f"{table} 里有词表外的词：{outside}")
    for sentence in payload["sentences"] + payload["freeform"]["sentences"]:
        outside = [w for w in sentence["gloss"] if w not in known]
        if outside:
            problems.append(f"{sentence['id']} 的参考 gloss 里有词表外的词：{outside}")
        for mark in sentence.get("non_manual", []):
            if not 0 <= mark["index"] < max(len(sentence["gloss"]), 1):
                problems.append(f"{sentence['id']} 标记下标越界：{mark}")
            if mark["type"] not in MARK_LABEL:
                problems.append(f"{sentence['id']} 标记类型不认识：{mark}")
    return problems


def random_probe_sentences(count, seed=20261027):
    """随机串探针：词表词 + 别名键 + 噪声字混着拼，专门制造"重叠匹配"。"""
    rng = random.Random(seed)
    vocab = lexicon_words() + list(ALIASES)
    noise = [ch for ch in "图书馆方向解完结构们这那个是很太点儿化习数题"]
    probes = []
    for _ in range(count):
        parts = []
        for _ in range(rng.randint(1, 6)):
            if rng.random() < 0.75:
                parts.append(rng.choice(vocab))
            else:
                parts.append("".join(rng.choice(noise) for _ in range(rng.randint(1, 3))))
        probes.append("".join(parts))
    return probes


def check_ac_agreement(payload, probes):
    matcher = build_matcher()
    texts = [s["zh"] for s in payload["sentences"] + payload["freeform"]["sentences"]] + probes
    mismatches = []
    for text in texts:
        ac = [(w, s, e) for w, s, e, _k in segment(text, matcher)]
        brute = brute_force_segment(text, matcher)
        if ac != brute:
            mismatches.append({"text": text, "ac": ac, "brute": brute})
    return len(texts), mismatches


def check_schema_and_display(payload):
    matcher = build_matcher()
    problems = []
    for sentence in payload["sentences"] + payload["freeform"]["sentences"]:
        result = translate(sentence["zh"], matcher)
        missing = [key for key in llm_gloss.REQUIRED_KEYS if key not in result]
        if missing:
            problems.append(f"{sentence['id']} 缺键 {missing}")
            continue
        llm_gloss.validate({key: result[key] for key in llm_gloss.REQUIRED_KEYS})
        words, marks = parse_display(result["display"])
        if words != result["gloss"]:
            problems.append(f"{sentence['id']} display 解析回来的词与 gloss 不一致：{words} vs {result['gloss']}")
        want = [(m["index"], m["type"]) for m in result["non_manual"]]
        got = [(m["index"], m["type"]) for m in marks]
        if want != got:
            problems.append(f"{sentence['id']} display 里的标记与 non_manual 不一致：{got} vs {want}")
    return problems


def check_fingerspell(payload):
    problems = []
    matcher = build_matcher()
    table = initials_table()
    if not table:
        return ["声母表缺失（跑 gloss_lexicon.py --gen-initials）"]
    chars = {ch for sentence in payload["sentences"] + payload["freeform"]["sentences"]
             for ch in sentence["zh"] if "\u4e00" <= ch <= "\u9fff"}
    # 中文数字走的是数字那条路（不需要拼音），不算没覆盖
    uncovered = sorted(ch for ch in chars
                       if ch not in table and ch not in lexicon_set() and ch not in NUMERALS)
    if uncovered:
        problems.append(f"评测集里有字不在声母表：{uncovered}")
    # 不只是评测集：词表和各小表用到的字也必须都在表里，否则以后加个姓氏就会静默拼错
    needed = set(collect_chars())
    missing = sorted(ch for ch in needed if ch not in table)
    if missing:
        problems.append(f"声母表缺这些字（跑 python gloss_lexicon.py --gen-initials 重生成）：{missing}")
    if fingerspell("PPT") != (["P", "P", "T"], []):
        problems.append("拉丁字母串没有逐字母拼写")
    if fingerspell("9.8") != (["9", "8"], []):
        problems.append("数字串拼写不对")
    initials, unknown = fingerspell("囧")
    if "囧" not in unknown or initials != ["?"]:
        problems.append("表外的字没有进 unknown_chars")
    for sentence in payload["sentences"] + payload["freeform"]["sentences"]:
        for item in sentence.get("fingerspell", []):
            got = translate(sentence["zh"], matcher)
            if not any(fs["text"] == item["text"] and fs["initials"] == item["initials"]
                       for fs in got["fingerspell"]):
                problems.append(f"{sentence['id']} 期望的手指字母没出现：{item}")
    return problems


def check_llm_fallback():
    """四个假 backend + 两次调用策略检查。真调用留给 --live。"""
    problems = []
    original = llm_gloss.call_llm
    hard = "图书馆在哪里？"        # 有未登录词 -> fallback 策略下会叫模型
    easy = "老师今天上课。"        # 词表内 -> 不该叫模型
    calls = []

    def swap(reply, record=False):
        """reply 是字符串就返回它，是异常就抛它；record=True 时记下这次调用。"""
        def fake(prompt, **kwargs):
            if record:
                calls.append(prompt)
            if isinstance(reply, Exception):
                raise reply
            return reply

        llm_gloss.call_llm = fake

    try:
        swap(RuntimeError("断网"))
        result = llm_gloss.translate(hard, when="fallback")
        if result["engine"] != "rules" or "fallback" not in result:
            problems.append("断网时没有退回规则引擎（或没记 fallback 原因）")

        swap("这句话我觉得应该这样打……")
        result = llm_gloss.translate(hard, when="fallback")
        if result["engine"] != "rules" or "fallback" not in result:
            problems.append("回话不是 JSON 时没有退回规则引擎")

        swap(json.dumps(
            {"gloss": ["图书馆", "哪里"], "non_manual": [], "spatial": {}, "fingerspell": []},
            ensure_ascii=False))
        result = llm_gloss.translate(hard, when="fallback")
        if result["engine"] != "rules" or "词表外" not in result.get("fallback", ""):
            problems.append("模型用了词表外的词却没过判失败（坏结果会一路打到数字人身上）")

        swap("```json\n" + json.dumps(
            {"gloss": ["哪里"], "non_manual": [{"index": 0, "type": "疑问"}],
             "spatial": {}, "fingerspell": [{"text": "图书馆", "initials": ["T", "S", "G"],
                                             "kind": "name", "position": 0}]}, ensure_ascii=False) + "\n```")
        result = llm_gloss.translate(hard, when="fallback")
        if result["engine"] != "llm" or result["gloss"] != ["哪里"]:
            problems.append("合规的回话没有被采用")
        elif result["non_manual"][0]["type"] != "question":
            problems.append("中文标记名（疑问）没有归一化成内码（question）")
        elif result["display"] != "[疑问] 哪里":
            problems.append(f"LLM 结果的 display 拼得不对：{result['display']}")

        calls.clear()
        swap("{}", record=True)
        llm_gloss.translate(easy, when="fallback")
        if calls:
            problems.append("词表内的句子也去叫了模型（fallback 策略失效，白花钱）")

        calls.clear()
        swap(json.dumps({"gloss": ["老师", "今天", "上课"], "non_manual": [],
                         "spatial": {}, "fingerspell": []}, ensure_ascii=False), record=True)
        llm_gloss.translate(easy, when="always")
        if not calls:
            problems.append("when=always 没有调用模型")
    finally:
        llm_gloss.call_llm = original
    return problems


def check_prompt():
    prompt = llm_gloss.build_prompt("测试句")
    problems = []
    for line in llm_gloss.RULES.splitlines():
        if line not in prompt:
            problems.append(f"prompt 里缺规则原文：{line}")
    if len(lexicon_words()) != 80 or not all(w in prompt for w in lexicon_words()):
        problems.append("prompt 里没有带全 80 词表")
    for needle in ("只输出 JSON", "non_manual", "fingerspell", "index"):
        if needle not in prompt:
            problems.append(f"prompt 里缺 {needle}")
    return problems


def main():
    ap = argparse.ArgumentParser(description="M3 语言层自检")
    ap.add_argument("--set", default=str(HERE / "eval_set.json"))
    ap.add_argument("--report", default=str(HERE / "reports" / "gloss-report.json"))
    ap.add_argument("--probes", type=int, default=200, help="AC 对拍的随机串条数")
    args = ap.parse_args()

    payload = json.loads(Path(args.set).read_text(encoding="utf-8"))
    checks = []

    problems = check_lexicon_consistency(payload)
    checks.append({"name": "词表一致性", "passed": not problems, "problems": problems})

    count, mismatches = check_ac_agreement(payload, random_probe_sentences(args.probes))
    checks.append({"name": f"AC 对拍（{count} 条：评测集 + {args.probes} 条随机串）",
                   "passed": not mismatches, "problems": [m["text"] for m in mismatches[:5]]})

    problems = check_schema_and_display(payload)
    checks.append({"name": "结构 + Web display 往返", "passed": not problems, "problems": problems})

    problems = check_fingerspell(payload)
    checks.append({"name": "手指字母", "passed": not problems, "problems": problems})

    problems = check_llm_fallback()
    checks.append({"name": "LLM 兜底与回退", "passed": not problems, "problems": problems})

    problems = check_prompt()
    checks.append({"name": "固定 prompt 自检", "passed": not problems, "problems": problems})

    for check in checks:
        print(f"[{'ok' if check['passed'] else '!!'}] {check['name']}")
        for problem in check["problems"]:
            print(f"      {problem}")

    passed = all(check["passed"] for check in checks)
    report = {
        "milestone": "M3 语言层：自检",
        "passed": passed,
        "checks": checks,
        "lexicon": {"words": len(lexicon_words()), "aliases": len(ALIASES),
                    "initials_in_table": len(initials_table())},
    }
    path = Path(args.report)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[gloss] 自检{'全部通过' if passed else '有不通过项'} -> {path}")
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
