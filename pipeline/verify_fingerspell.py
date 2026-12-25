"""M6 任务 6.3 的自检：指拼片段（26 个字母 + 10 个数字）。

四件事：

1. **片段能打**：结构（帧/时长/骨骼/四元数）与保真（重定向出来的旋转是否忠实于输入关键点）
   直接复用 ``verify_clips.py`` —— 指拼片段和词库片段走的是同一条重定向链路，检查也该是同一条；
2. **字母两两可区分**：峰值姿势差异 >= 15 度（与 80 词库同一个门槛）。这是"能拼出词"的前提——
   两个字母长得一样，拼出来就是一串重复的手型。**数字组单独卡**，数字与字母之间只报告不卡：
   2/V、4/B、6/Y 本来同形（真人手势就是同一只手型），要卡它就等于故意把人做错；
3. **拼得出词**：``PPT`` 这种拉丁串经过语言层 -> ``queue``，要真的拿到 ``FS_P FS_P FS_T``
   三个片段（这一条是 M6.3 的验收原文）；
4. **打表对得上**：``fingerspell.LETTERS`` / ``DIGITS`` 与动作库里的片段一一对应，
   少一个字母就意味着有词拼不出来（不许静默通过）。

跑法::

    python verify_fingerspell.py
    python verify_fingerspell.py --motions ../voxsign-web/public/motions
"""

from __future__ import annotations

import argparse
import json
import sys
from itertools import combinations
from pathlib import Path

import numpy as np

import fingerspell
from verify_clips import check_fidelity, check_structure, clip_arrays, load_clip, pair_angle_deg, peak_pose

HERE = Path(__file__).resolve().parent
DEFAULT_MOTIONS = HERE.parent / "voxsign-web" / "public" / "motions"

# 数字手势与手指字母**本来同形**的几对（真人手语里就是同一只手型，不做区分）。
# 有意同形的数字/字母对（打法表里定义就相同，见 docs/手指字母打法表.md 与
# verify_clips.py 的注释）：2/V、4/B、6/Y、8/L、9/X。少了 8/L、9/X 时这两对
# 会被当成"跨组撞车"打红，但它们本来就是一个手型。
SAME_SHAPE = {("FS_2", "FS_V"), ("FS_4", "FS_B"), ("FS_6", "FS_Y"), ("FS_8", "FS_L"), ("FS_9", "FS_X")}

# 同手型、靠**运动**区分的同组对（J = I + 向下勾一下）：峰值姿势本来就相同，
# 峰值姿势度量分不开它们是度量的已知盲区（verify_clips 的文档里也写了
# 「同一位置、不同运动是常态」），不算撞车。
SAME_SHAPE_DIFFERENT_MOTION = {("FS_I", "FS_J")}


def group_of(name):
    """``FS_A`` -> 字母组；``FS_1`` -> 数字组。"""
    suffix = name.split("_", 1)[1]
    return "digit" if suffix.isdigit() else "letter"


def collect(motions, keypoints):
    names = list(fingerspell.table())
    report = {"clips": [], "missing": [], "passed": True}
    data = {}
    peaks = {}
    for name in names:
        path = motions / f"{name}.json"
        if not path.exists():
            report["missing"].append(name)
            continue
        clip = load_clip(path)
        times, series = clip_arrays(clip)
        problems = []
        check_structure(clip, times, series, problems)
        kp_path = keypoints / f"{name}.kp.json"
        kp = json.loads(kp_path.read_text(encoding="utf-8")) if kp_path.exists() else None
        if kp is None:
            problems.append("缺少关键点文件，未做保真检查")
            fidelity = None
        else:
            fidelity = check_fidelity(clip, kp, times, series)
        fidelity_worst = None
        if fidelity:
            fidelity_worst = max(p for _, p in fidelity.values())
            if fidelity_worst > 12.0:
                problems.append(f"保真 p90 误差 {fidelity_worst:.1f} 度 > 12")
        data[name] = series
        peaks[name] = peak_pose(series)[0]
        report["clips"].append(
            {
                "name": name,
                "group": group_of(name),
                "frames": len(times),
                "duration": clip["duration"],
                "bones": len(clip["bones"]),
                "body": clip.get("body"),
                "fidelity_p90_deg": None if fidelity_worst is None else round(float(fidelity_worst), 2),
                "problems": problems,
            }
        )
        if problems:
            report["passed"] = False

    pairs = []
    for a, b in combinations(sorted(peaks), 2):
        shared = [name for name in peaks[a] if name in peaks[b]]
        diff = max(pair_angle_deg(peaks[a][name], peaks[b][name]) for name in shared)
        same_group = group_of(a) == group_of(b)
        same_shape_motion = (a, b) in SAME_SHAPE_DIFFERENT_MOTION or (b, a) in SAME_SHAPE_DIFFERENT_MOTION
        pairs.append(
            {
                "pair": f"{a}/{b}",
                "same_group": same_group,
                "gated": same_group and not same_shape_motion,
                "max_bone_diff_deg": round(float(diff), 1),
                "known_same_shape": (a, b) in SAME_SHAPE or (b, a) in SAME_SHAPE,
            }
        )
    report["distinctness"] = pairs
    weak = [p for p in pairs if p["gated"] and p["max_bone_diff_deg"] < 15.0]
    report["weak_pairs"] = [p["pair"] for p in weak]
    if weak:
        report["passed"] = False
    cross = [p for p in pairs if not p["gated"]]
    report["cross_group_min_deg"] = round(min(p["max_bone_diff_deg"] for p in cross), 1) if cross else None
    report["cross_group_same_shape"] = sorted(
        {" / ".join(sorted(p["pair"].split("/"))) for p in cross if p["known_same_shape"]}
    )
    return report


def check_queue(report):
    """验收原文：输入 ``PPT 很重要``，queue 里要真的带出 FS_P FS_P FS_T。"""
    import e2e
    from gloss import translate
    from gloss_lexicon import build_matcher

    library = e2e.MotionLibrary()
    matcher = build_matcher()
    cases = [
        # 验收原文：字母要拼出来（"重要"不在 80 词表里，所以只在字幕/未登录词里出现）
        {"text": "PPT 很重要", "letters": ["FS_P", "FS_P", "FS_T"], "before": None, "after": None},
        # 有前后词的一句：指拼段要**插在词与词之间**（老师 / PPT / 讲 / 定理）
        {"text": "老师用PPT讲定理", "letters": ["FS_P", "FS_P", "FS_T"], "before": "老师", "after": "讲"},
    ]
    out = []
    passed = True
    for case in cases:
        result = translate(case["text"], matcher)
        plan = library.queue_plan(result)
        words = [item["word"] for item in plan["queue"]]
        letters = [w for w in words if w.startswith("FS_")]
        ok = letters == case["letters"]
        if case["before"] and case["after"]:
            try:
                ok = ok and words.index(case["before"]) < words.index("FS_P") < words.index(case["after"])
            except ValueError:
                ok = False
        if not letters or not all(w in library.words for w in letters):
            ok = False
        out.append(
            {
                "text": case["text"],
                "display": result["display"],
                "gloss": result["gloss"],
                "fingerspell": result["fingerspell"],
                "queue": words,
                "letters": letters,
                "passed": bool(ok),
            }
        )
        passed = passed and ok
    report["queue"] = {"cases": out, "passed": passed}
    if not passed:
        report["passed"] = False
    return report["queue"]


def check_table(report):
    """打表与片段一一对应（少一个字母就有一个词拼不出来）。"""
    names = set(fingerspell.table())
    clips = {clip["name"] for clip in report["clips"]}
    missing = sorted(names - clips)
    extra = sorted(clips - names)
    report["table"] = {"letters": len(fingerspell.LETTERS), "digits": len(fingerspell.DIGITS),
                       "missing_clip": missing, "extra_clip": extra, "passed": not missing and not extra}
    if not report["table"]["passed"]:
        report["passed"] = False
    return report["table"]


def main():
    ap = argparse.ArgumentParser(description="M6 任务 6.3 自检：指拼片段")
    ap.add_argument("--motions", default=str(DEFAULT_MOTIONS))
    ap.add_argument("--keypoints", default=str(HERE / "keypoints"))
    ap.add_argument("--report", default=str(HERE / "reports" / "fingerspell-report.json"))
    ap.add_argument("--archive", default=str(HERE.parent / "docs" / "m6-fingerspell-report.json"))
    args = ap.parse_args()

    report = collect(Path(args.motions), Path(args.keypoints))
    check_table(report)
    check_queue(report)

    gated = [p for p in report["distinctness"] if p["gated"]]
    worst = sorted(gated, key=lambda p: p["max_bone_diff_deg"])[:5]
    print(f"指拼片段：{len(report['clips'])} 个（缺 {len(report['missing'])}）")
    print(f"同组两两峰值差异：{len(gated)} 对，最小 {worst[0]['max_bone_diff_deg'] if worst else '—'} 度，"
          f"低于 15 度的 {len(report['weak_pairs'])} 对")
    print("最接近的 5 对:", ", ".join(f"{p['pair']}={p['max_bone_diff_deg']}度" for p in worst))
    print(f"跨组（数字 vs 字母）最小差异 {report['cross_group_min_deg']} 度；"
          f"已知同形：{'、'.join(report['cross_group_same_shape']) or '（无）'}")
    for case in report["queue"]["cases"]:
        print(f"queue：{case['text']} -> {' '.join(case['queue'])}"
              f"{'（指拼 ' + ' '.join(case['letters']) + '）' if case['letters'] else ''}")
    print(f"打表：字母 {report['table']['letters']} / 数字 {report['table']['digits']}，缺片段 {report['table']['missing_clip'] or '（无）'}")
    print("结论:", "全部通过" if report["passed"] else "有不通过项，见报告")

    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    archive = Path(args.archive)
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告：{out}（存档 {archive}）")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
