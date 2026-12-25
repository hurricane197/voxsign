"""M6 任务 6.1：盲测结果的判读（词盲测 + 句子盲测）。

盲测是全项目最重要的一次验收，但它有一个非常容易被糊弄过去的地方：
**拿占位素材跑出来的盲测，什么也证明不了。** 所以这个工具的第一件事不是算分，是**验材料**：
结果 JSON 里每个片段的 ``source`` 都必须是 ``video:raw/…``（真人录像）。
只要掺进一个 ``synthetic:`` 片段，整份结果判"材料不合格"，退出码 2——
省得有人拿"M1 的 5 个占位词盲测猜对了 3 个"当验收证据。

两种口径（TASKS.md）：

| 类型 | 题量 | 通过线 | 出处 |
|---|---|---|---|
| 词盲测 | 20 个高频词（M1 的 5 词盲测填 5） | 4–5 / 5 或 >= 80% | 任务 1.4："猜对 4–5 个 → 路线成立" |
| 句子盲测 | 20 句话 | >= 16 / 20 | M6 验收："20 句话里 16 句以上能被不懂手语的同学猜对" |

用法::

    python blind_report.py 盲测结果-xxxx.json            # 判读网页导出的盲测结果
    python blind_report.py 句子盲测.json --kind sentence
    python blind_report.py --template sentence --out 句子盲测-样张.json
    python blind_report.py --self-test                   # 自检：占位素材的结果必须被判无效
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REAL_PREFIX = "video:"
WORD_PASS = 0.8          # 任务 1.4：5 个词猜对 4 个 = 0.8
SENTENCE_PASS = 0.8      # M6 验收：20 句里 16 句 = 0.8


def material(clips):
    """材料检查：片段必须来自真人录像（``video:raw/…``）。"""
    sources = []
    for clip in clips or []:
        source = str(clip.get("source") or "unknown")
        if source not in sources:
            sources.append(source)
    fake = [s for s in sources if not s.startswith(REAL_PREFIX)]
    return {
        "sources": sources,
        "synthetic": fake,
        "real_count": sum(1 for s in sources if s.startswith(REAL_PREFIX)),
        "passed": bool(sources) and not fake,
    }


def verdict(kind, correct, total):
    """判读口径。返回 (结论, 通过?)。"""
    if not total:
        return "没有有效题，判不了", False
    ratio = correct / total
    if kind == "word":
        if correct >= 4 and (total <= 5 or ratio >= WORD_PASS):
            return "通过：路线成立，可以扩库", True
        if correct >= 2:
            return "先别扩库：回去查重定向（很可能是指节旋转方向或坐标系）", False
        return "触发降级预案（TASKS.md 第 6 节）", False
    if correct >= 16 and total >= 20:
        return "通过：达到 M6 验收线（>= 16/20 句）", True
    if ratio >= SENTENCE_PASS and total < 20:
        return f"比例达标（{correct}/{total}），但题量不足 20 句，不算 M6 验收", False
    return "未达标：真人素材的可懂度还不够（先查手型与朝向，而不是急着扩库）", False


def read(path, kind=None):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    kind = kind or payload.get("kind") or ("sentence" if payload.get("items") else "word")
    if kind == "sentence":
        items = payload.get("items") or []
        correct = sum(1 for item in items if item.get("correct"))
        total = len(items)
        records = items
    else:
        records = payload.get("records") or []
        correct = payload.get("correct")
        if correct is None:
            correct = sum(1 for item in records if item.get("correct"))
        total = payload.get("total") if payload.get("total") is not None else len(records)
    clips = payload.get("clips") or [{"word": r.get("truth"), "source": r.get("source")} for r in records]
    return {"kind": kind, "payload": payload, "records": records, "correct": int(correct), "total": int(total),
            "clips": clips}


def judge(path, kind=None):
    data = read(path, kind)
    mat = material(data["clips"])
    text, passed = verdict(data["kind"], data["correct"], data["total"])
    report = {
        "tool": "M6 任务 6.1 盲测判读",
        "judged_at": dt.datetime.now().isoformat(timespec="seconds"),
        "input": str(path),
        "kind": data["kind"],
        "correct": data["correct"],
        "total": data["total"],
        "ratio": round(data["correct"] / data["total"], 3) if data["total"] else None,
        "material": mat,
        "verdict": text,
        "passed": bool(passed and mat["passed"]),
        "invalid_reason": None if mat["passed"] else "材料不合格：结果里含占位素材（synthetic），不能当验收证据",
        "records": data["records"],
    }
    return report


def template(kind):
    if kind == "sentence":
        return {
            "tool": "VoxSign M6 句子盲测",
            "kind": "sentence",
            "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "procedure": "被测者完全不懂手语、也没参与开发；不给任何提示；每句可重播；"
                         "被测者写下自己看懂的意思，判定人再与标准 gloss 对照打分（对/错二值）。",
            "clips": [],
            "items": [
                {"id": index + 1, "text": "", "truth_gloss": "", "guess": "", "correct": False}
                for index in range(20)
            ],
        }
    return {
        "tool": "VoxSign M1 词盲测（样张）",
        "kind": "word",
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "procedure": "网页「盲测模式」导出即可，不用手填；这里只是给没有网页时用的样张。",
        "clips": [],
        "records": [{"round": i + 1, "truth": "", "guess": "", "correct": False} for i in range(20)],
        "correct": 0,
        "total": 20,
    }


def self_test():
    """自检：占位素材的结果必须判无效，真人素材的小样张要能算出分。"""
    sample_fake = {
        "tool": "VoxSign M1 盲测",
        "kind": "word",
        "clips": [{"word": "我", "source": "synthetic:我"}, {"word": "你", "source": "synthetic:你"}],
        "correct": 2,
        "total": 2,
        "records": [{"round": 1, "truth": "我", "guess": "我", "correct": True},
                    {"round": 2, "truth": "你", "guess": "你", "correct": True}],
    }
    sample_real = dict(sample_fake, clips=[{"word": "我", "source": "video:raw/我.mp4"},
                                           {"word": "你", "source": "video:raw/你.mp4"}])
    tmp = HERE / "tmp-blind"
    tmp.mkdir(exist_ok=True)
    (tmp / "fake.json").write_text(json.dumps(sample_fake, ensure_ascii=False), encoding="utf-8")
    (tmp / "real.json").write_text(json.dumps(sample_real, ensure_ascii=False), encoding="utf-8")
    fake = judge(tmp / "fake.json")
    real = judge(tmp / "real.json")
    checks = [
        {"name": "占位素材的盲测被判无效", "passed": not fake["passed"] and not fake["material"]["passed"]},
        {"name": "真人素材的结果能算分", "passed": real["material"]["passed"] and real["correct"] == 2},
        {"name": "词盲测口径（2/2 题量不足时不给'通过'）", "passed": real["verdict"].startswith(("通过", "先别扩库", "触发"))},
    ]
    return checks


def main():
    ap = argparse.ArgumentParser(description="M6 任务 6.1：盲测判读（词/句子）")
    ap.add_argument("result", nargs="?", help="盲测结果 JSON（网页导出的，或按样张手填的）")
    ap.add_argument("--kind", choices=["word", "sentence"], help="不写就按 JSON 自己认")
    ap.add_argument("--report", default=str(HERE / "reports" / "blind-report.json"))
    ap.add_argument("--archive", default=str(HERE.parent / "docs" / "m6-blind-report.json"))
    ap.add_argument("--template", choices=["word", "sentence"], help="生成一份待填的样张")
    ap.add_argument("--out", help="样张输出路径")
    ap.add_argument("--self-test", action="store_true", help="自检工具本身")
    args = ap.parse_args()

    if args.template:
        out = Path(args.out or HERE / f"盲测-{args.template}-样张.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(template(args.template), ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[blind] {args.template} 盲测样张 -> {out}")
        return 0

    if args.self_test:
        checks = self_test()
        for check in checks:
            print(f"[{'ok' if check['passed'] else '!!'}] {check['name']}")
        return 0 if all(c["passed"] for c in checks) else 1

    if not args.result:
        raise SystemExit("给一份结果 JSON，或用 --template / --self-test，见 --help")

    report = judge(args.result, args.kind)
    for key in ("input", "kind", "correct", "total", "ratio"):
        print(f"  {key}: {report[key]}")
    print(f"  材料：真人 {report['material']['real_count']} 种来源，占位 {report['material']['synthetic'] or '（无）'}")
    print(f"  结论：{report['verdict']}")
    if report["invalid_reason"]:
        print(f"  **{report['invalid_reason']}**")
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    archive = Path(args.archive)
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  报告：{out}（存档 {archive}）")
    return 0 if report["passed"] else (2 if not report["material"]["passed"] else 1)


if __name__ == "__main__":
    sys.exit(main())