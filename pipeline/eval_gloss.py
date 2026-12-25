"""M3 任务 3.3：回归测试集上的 gloss 正确率。改词表或改 prompt 之后就跑它。

没有这个集合，改到最后没人知道是变好还是变坏——所以它不只是"跑一次验收"，
是每次动语言层都要过的**回归**（``check_all.py`` 的第 8 步也会跑）。

## 口径（写在报告里，别让人猜）

* ``word_acc``：``|多重集交集| / max(参考词数, 输出词数)`` —— **顺序错了但词齐全记 1.0**
  （TASKS.md 任务 3.3 的口径）；多打一个词、少打一个词都会被扣。
* ``order_ok``：序列完全一致。严格口径，专门盯"时间词前置 / 主语保留句首"有没有退化。
* ``mark_ok`` / ``mark_index_ok``：``non_manual`` 的 type 集合一致 / 连 index 也一致。
* ``fingerspell_ok``：手指字母 (text, initials) 集合一致。
* ``unknown_ok``：``not_in_library`` 与期望集合一致——词表外的词**一个不漏、也不冤枉**。
* **通过线**：固定句（30 句）平均 ``word_acc`` >= 0.85（TASKS.md M3 的验收标准）。

两套句子分开看：``sentences`` 是固定演示句（验收口径），``freeform`` 是现场自由说
（多半带词表外的词，规则引擎的判据是"词表内部分打得对 + 词表外的一个不漏"）。

用法::

    python eval_gloss.py                     # 规则引擎（默认，离线可复现）
    python eval_gloss.py --engine llm        # 走 LLM 兜底（没 key 的句子会自动退回规则引擎）
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent


def multiset_score(reference, output):
    """多重集交集 / max(两边词数)：顺序无关，但"多打/少打"要罚。"""
    if not reference and not output:
        return 1.0
    inter = sum((Counter(reference) & Counter(output)).values())
    return inter / max(len(reference), len(output))


def mark_types(marks):
    return tuple(sorted(m.get("type") for m in marks))


def mark_pairs(marks):
    return tuple(sorted((m.get("index"), m.get("type")) for m in marks))


def fingerspell_pairs(items):
    return tuple(sorted((item.get("text"), tuple(item.get("initials") or [])) for item in items))


def compare(sentence, result):
    reference = sentence["gloss"]
    output = result["gloss"]
    row = {
        "id": sentence["id"],
        "zh": sentence["zh"],
        "note": sentence.get("note", ""),
        "reference": reference,
        "output": output,
        "word_acc": round(multiset_score(reference, output), 4),
        "order_ok": reference == output,
        "mark_ok": mark_types(sentence.get("non_manual", [])) == mark_types(result["non_manual"]),
        "mark_index_ok": mark_pairs(sentence.get("non_manual", [])) == mark_pairs(result["non_manual"]),
        "fingerspell_ok": fingerspell_pairs(sentence.get("fingerspell", [])) == fingerspell_pairs(result["fingerspell"]),
        "unknown_ok": sorted(result.get("not_in_library", [])) == sorted(sentence.get("unknown", [])),
        "unknown_expected": sorted(sentence.get("unknown", [])),
        "not_in_library": result.get("not_in_library", []),
        "display": result.get("display", ""),
        "engine": result.get("engine", "rules"),
    }
    row["missing"] = sorted((Counter(reference) - Counter(output)).elements())
    row["extra"] = sorted((Counter(output) - Counter(reference)).elements())
    return row


def evaluate(sentences, engine="rules"):
    from gloss_lexicon import build_matcher
    from gloss import translate as rules_translate

    matcher = build_matcher()
    rows = []
    for sentence in sentences:
        if engine == "llm":
            from llm_gloss import translate as llm_translate

            result = llm_translate(sentence["zh"], when="fallback")
        else:
            result = rules_translate(sentence["zh"], matcher)
        rows.append(compare(sentence, result))
    return rows


def summarize(rows):
    count = len(rows)
    return {
        "count": count,
        "word_acc_mean": round(sum(r["word_acc"] for r in rows) / count, 4) if count else 0.0,
        "order_ok": sum(1 for r in rows if r["order_ok"]),
        "mark_ok": sum(1 for r in rows if r["mark_ok"]),
        "mark_index_ok": sum(1 for r in rows if r["mark_index_ok"]),
        "fingerspell_ok": sum(1 for r in rows if r["fingerspell_ok"]),
        "unknown_ok": sum(1 for r in rows if r["unknown_ok"]),
        "sentences_with_unknown": sum(1 for r in rows if r["not_in_library"]),
    }


def main():
    ap = argparse.ArgumentParser(description="M3 语言层回归测试：中文 -> gloss 正确率")
    ap.add_argument("--set", default=str(HERE / "eval_set.json"))
    ap.add_argument("--engine", choices=["rules", "llm"], default="rules")
    ap.add_argument("--report", default=str(HERE / "reports" / "m3-report.json"))
    ap.add_argument("--archive", default=str(HERE.parent / "docs" / "m3-gloss-report.json"),
                    help="另存一份到仓库里（reports/ 是 gitignore 的）")
    ap.add_argument("--threshold", type=float, default=0.85, help="平均 word_acc 通过线")
    ap.add_argument("--detail", action="store_true", help="把每句的差异都打出来")
    args = ap.parse_args()

    payload = json.loads(Path(args.set).read_text(encoding="utf-8"))
    sentences = payload["sentences"]
    rows = evaluate(sentences, args.engine)
    summary = summarize(rows)
    passed = summary["word_acc_mean"] >= args.threshold
    freeform = payload.get("freeform") or {}
    free_rows = evaluate(freeform["sentences"], args.engine) if freeform else []
    free_summary = summarize(free_rows) if free_rows else None
    free_passed = bool(free_rows) and free_summary["unknown_ok"] == free_summary["count"] \
        and free_summary["word_acc_mean"] >= args.threshold

    for row in rows:
        flag = "ok " if row["word_acc"] >= 1.0 and row["order_ok"] else "!! "
        line = (f"{flag}{row['id']} 词层面 {row['word_acc']:.2f}  序列{'一致' if row['order_ok'] else '不同'}"
                f"  标记{'一致' if row['mark_ok'] else '不同'}  {row['zh']}")
        print(line)
        if args.detail and (row["word_acc"] < 1.0 or not row["order_ok"]):
            if row["missing"] or row["extra"]:
                print(f"      少 {row['missing']} / 多 {row['extra']}")
            print(f"      参考 {row['reference']} -> 输出 {row['output']}   {row['display']}")

    print()
    print(f"[gloss] {summary['count']} 句：词层面正确率 {summary['word_acc_mean']:.3f}"
          f"（通过线 {args.threshold}）{'✅ 通过' if passed else '❌ 不通过'}")
    print(f"[gloss] 严格序列一致 {summary['order_ok']}/{summary['count']}"
          f" / 标记类型一致 {summary['mark_ok']}/{summary['count']}"
          f" / 标记(含下标)一致 {summary['mark_index_ok']}/{summary['count']}"
          f" / 手指字母一致 {summary['fingerspell_ok']}/{summary['count']}")
    print(f"[gloss] 有未登录词的句子：{summary['sentences_with_unknown']} 句")

    if free_rows:
        print()
        print(f"[gloss] 现场自由说 {free_summary['count']} 句：词表内部分 "
              f"{free_summary['word_acc_mean']:.3f} / 未登录词标对 "
              f"{free_summary['unknown_ok']}/{free_summary['count']} / 序列一致 "
              f"{free_summary['order_ok']}/{free_summary['count']}"
              f" -> {'✅ 规则引擎已经能定位所有打不出来的词' if free_passed else '❌ 有词没被发现'}")
        for row in free_rows:
            if not (row["unknown_ok"] and row["order_ok"] and row["word_acc"] >= 1.0):
                print(f"      {row['id']} {row['zh']} 词表内 {row['output']} "
                      f"未登录 {row['not_in_library']}（期望 {sorted(row.get('unknown_expected', []))}）")

    report = {
        "milestone": "M3 语言层：中文 -> gloss",
        "generated": dt.datetime.now().isoformat(timespec="seconds"),
        "engine": args.engine,
        "set": {"name": payload.get("name"), "path": str(Path(args.set).name),
                "note": payload.get("note"), "metric": payload.get("metric")},
        "threshold": args.threshold,
        "passed": passed,
        "summary": summary,
        "freeform": {
            "note": freeform.get("note"),
            "metric": freeform.get("metric"),
            "passed": free_passed,
            "summary": free_summary,
            "rows": free_rows,
        },
        "failures": [{"id": r["id"], "zh": r["zh"], "word_acc": r["word_acc"],
                      "missing": r["missing"], "extra": r["extra"],
                      "reference": r["reference"], "output": r["output"]}
                     for r in rows if r["word_acc"] < 1.0 or not r["order_ok"]],
        "rows": rows,
    }
    for path in (Path(args.report), Path(args.archive)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[gloss] 报告 -> {path}")

    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
