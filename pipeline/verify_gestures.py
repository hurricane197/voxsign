"""动作片段的手势质量验收（M5 手势修复的证据）。

用户的原话是"手势还是错的……现在是乱动抽搐"。所以这里不测"像不像人"，
只测三件可以量化、可以卡阈值的事：

1. **速度**：相邻两帧之间，骨骼在世界空间里转了多少度。
   真人打手语最快约 400-600 度/秒（30fps 下 13-20 度/帧）；再快就不是手语，是抽搐。
   注意必须在**世界空间**里测：片段存的是逐骨骼的局部旋转，父骨骼补偿会把局部量放大，
   只看局部数会把"手臂摆动"误判成"手指在抽"。
2. **抖动**（jerk）：速度的逐帧变化量。来回抖的特征是速度在正负之间高频跳，
   jerk 一定很大；慢速但幅度大的动作 jerk 很小。这是"抽搐"最直接的量化。
3. **静止稳定性**：片段首尾的静止 pad、以及动作主体的保持段，手不该动。

另外顺带查结构：帧时间单调、四元数归一、重定向出来的旋转与关键点方向一致（保真）。

用法::

    python verify_gestures.py                     # 全库 80 个片段
    python verify_gestures.py --report reports/gesture-report.json
    python verify_gestures.py --demo-only         # 只看手写演示词
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np

from motion_filter import chain_speed_upper
from voxsign_math import quat_angle, quat_mul, quat_rotate, unit

IDENTITY = np.array([0.0, 0.0, 0.0, 1.0])

# 手写演示词（M5 精确手型），阈值卡得比全库更严
DEMO_WORDS = ("我", "你", "谢谢", "学习", "学校", "老师", "学生", "不懂", "问题", "再见", "好")


def depth(name, parents):
    d, p = 0, parents.get(name)
    while p in parents:
        d, p = d + 1, parents.get(p)
    return d


def angle_deg(a, b):
    na, nb = unit(a), unit(b)
    if float(np.linalg.norm(na)) < 1e-9 or float(np.linalg.norm(nb)) < 1e-9:
        return 0.0
    return math.degrees(math.acos(float(np.clip(np.dot(na, nb), -1.0, 1.0))))


def world_series(clip):
    """把逐骨骼的局部差值旋转还原成**世界方向**序列（渲染出来看到的那套）。"""
    parents = clip.get("parents", {})
    rest = clip.get("rest_dirs", {})
    bones = clip.get("bones", [])
    order = sorted(bones, key=lambda b: depth(b, parents))
    out = {b: [] for b in bones}
    for frame in clip["frames"]:
        local = frame["bones"]
        acc = {}
        for b in order:
            parent = parents.get(b)
            base = acc.get(parent, IDENTITY) if parent in acc else IDENTITY
            full = quat_mul(base, np.asarray(local[b], dtype=float))
            acc[b] = full
            ref = rest.get(b)
            out[b].append(quat_rotate(full, np.asarray(ref, dtype=float)) if ref else np.zeros(3))
    return out


def speed_jerk(dirs, fps):
    """一组方向序列的逐帧速度（度/帧）与 jerk（度/帧²）。"""
    speeds = []
    for i in range(1, len(dirs)):
        speeds.append(angle_deg(dirs[i], dirs[i - 1]))
    if not speeds:
        return speeds, []
    jerks = [0.0] + [abs(speeds[i] - speeds[i - 1]) for i in range(1, len(speeds))]
    return speeds, jerks


def hold_ratio(steps, hold_deg=2.0):
    """"保持段"占比：世界旋转速度低于 hold_deg 的帧有多少。

    手语和"甩手"的区别就在这里：词义落在**保持**的手型上，所以一个片段里必须
    真的存在几乎不动的帧。全程均速滑过去的动作，观众看不清手型。
    """
    if not steps:
        return 0.0
    return sum(1 for s in steps if s < hold_deg) / len(steps)


def reversals(series):
    """方向反转次数：连续两帧都在动，但转轴翻了 90 度以上。

    这是"抽搐"最直接的特征——手在来回抖。慢慢转、单方向转，都不会触发它。
    """
    count = 0
    worst = 0.0
    for dirs in series.values():
        # 用方向向量自身的转向轴近似：axis = v_{i-1} × v_i
        prev_axis = None
        prev_speed = 0.0
        for i in range(1, len(dirs)):
            a, b = unit(dirs[i - 1]), unit(dirs[i])
            speed = angle_deg(a, b)
            axis = np.cross(a, b)
            if speed > 6.0 and prev_speed > 6.0 and prev_axis is not None and float(np.linalg.norm(axis)) > 1e-6:
                cosang = float(np.dot(unit(axis), unit(prev_axis)))
                worst = max(worst, math.degrees(math.acos(np.clip(cosang, -1.0, 1.0))))
                if cosang < 0.0:
                    count += 1
            prev_axis = axis if float(np.linalg.norm(axis)) > 1e-6 else prev_axis
            prev_speed = speed
    return count, worst


def handshape_accuracy(clip, truth):
    """手型判对率：手型对不对，是手语"打没打对"的关键。

    做法：从生成器的真值里取"动作最饱满"的那一帧（五指屈曲量之和最大），
    把每根手指按**该屈还是该伸**分成两类（真值：掌指关节变化 > 0.6 rad = 该屈，
    < 0.3 rad = 该伸；中间的算中性，不计入），再看片段里这根手指的局部旋转量
    有没有落在同一类（> 40 度 = 屈，< 25 度 = 伸）。

    为什么用"局部旋转量"：手指没动的时候，它相对手掌的旋转就接近 0；
    真的握住时，近端指骨相对手掌会转 70 度以上。这个量和真值的屈曲角是同向的，
    而且不用去猜 VRM 模型自己的骨骼朝向。
    """
    if not truth:
        return None
    first, last = clip["trim"]["kept"]
    frames = truth["frames"][first:last + 1]
    if not frames:
        return None
    rest = truth["frames"][0]["flex"]
    # "动作最饱满的那一帧" = 离静止姿势**最远**的那一帧（各指屈曲量的变化量之和最大）。
    # 不能取"屈曲量总和最大"：指拼字母是手持式动作，B/4 是"四指伸直、拇指内收"，
    # 屈曲量总和反而比静止时小，argmax 就挑到过渡帧——真值说"还没动"、片段里手已经动了，
    # 于是判定必然打架（M6.3 实测）。改成"离静止最远"对词与字母都成立。
    peak = max(
        range(len(frames)),
        key=lambda i: sum(
            abs(frames[i]["flex"][side][finger] - rest[side][finger])
            for side in ("R", "L")
            for finger in frames[i]["flex"][side]
        ),
    )
    rows = []
    for side in ("L", "R"):
        prefix = "left" if side == "L" else "right"
        for finger in ("Thumb", "Index", "Middle", "Ring", "Little"):
            bone = f"{prefix}{finger}Proximal"
            if bone not in clip["bones"]:
                continue
            expected = abs(frames[peak]["flex"][side][finger] - rest[side][finger])
            if 0.3 <= expected <= 0.6:
                continue
            want = "屈" if expected > 0.6 else "伸"
            got = max(
                np.degrees(quat_angle(np.asarray(f["bones"][bone], dtype=float), np.array([0.0, 0.0, 0.0, 1.0])))
                for f in clip["frames"]
            )
            # 逐指阈值：腕部解剖限位（synth_signs 的腕锥/掌心约束）落地后重新标定。
            # 旧的 55/45（拇指 50/40）标定在"腕部拧转把 D_local 抬高"的分布上——
            # D_local = D_hand⁻¹·D_prox，D_prox 是 rot_between 给的**最小旋转**，
            # 手方位路径（拧转）会混进四指近端骨的局部旋转量里；手腕被约束后这项
            # 干扰消失，分布整体下移约 10 度。116 个片段的实测分布（屈/伸各取包络）：
            #   拇指  37.7~57.3 / 0~23.2   食指 50.0~90.7 / 0~41.8（FS_R 交叉指）
            #   中指  48.5~92.7 / 0~32.6   无名指 46.8~94.5 / 0~37.3   小指 44.6~96.3 / 0~36.7
            # 阈值取包络中点附近；食指的"伸"包络到 41.8（FS_R 是交叉指：指向变了、
            # 屈曲为 0，flex 真值本就量不到交叉），release 放到 43 让它过。
            PER_FINGER = {
                "Thumb": (32.0, 27.0),
                "Index": (46.0, 43.0),
                "Middle": (44.0, 38.0),
                "Ring": (43.0, 39.0),
                "Little": (42.0, 38.0),
            }
            hold, release = PER_FINGER[finger]
            have = "屈" if got > hold else ("伸" if got < release else "中性")
            rows.append({"side": side, "finger": finger, "expected": want, "actual": have, "rot_deg": round(float(got), 1), "ok": want == have})
    if not rows:
        return None
    return {"checked": len(rows), "correct": sum(1 for r in rows if r["ok"]), "rows": rows}


def check_clip(path, clip, limits, truth=None):
    fps = float(clip.get("fps") or 30.0)
    series = world_series(clip)
    worst_speed = 0.0
    worst_speed_bone = None
    worst_jerk = 0.0
    worst_jerk_bone = None
    for bone, dirs in series.items():
        speeds, jerks = speed_jerk(dirs, fps)
        if speeds and max(speeds) > worst_speed:
            worst_speed, worst_speed_bone = max(speeds), bone
        if jerks and max(jerks) > worst_jerk:
            worst_jerk, worst_jerk_bone = max(jerks), bone

    # 逐帧最大世界速度（所有骨骼取最急的那根）
    world_steps = []
    for i in range(1, len(next(iter(series.values())))):
        world_steps.append(max(angle_deg(d[i], d[i - 1]) for d in series.values()))
    holds = hold_ratio(world_steps)
    flips, flip_axis = reversals(series)

    # 与模型静止姿势无关的世界速度上界（沿父链直接相加，见 motion_filter.chain_speed_upper）。
    # 浏览器里真正发生的是这条：录像空间里互相抵消的两段旋转，到模型上可能同向叠加。
    local = {b: np.asarray([f["bones"][b] for f in clip["frames"]], dtype=float) for b in clip["bones"]}
    parents = clip.get("parents") or {}
    chain = chain_speed_upper(local, parents) if parents else np.zeros(0)
    worst_chain = float(chain.max()) if len(chain) else 0.0

    problems = []
    if worst_speed > limits["speed"]:
        problems.append(f"速度 {worst_speed:.1f} 度/帧 > {limits['speed']}（{worst_speed_bone}）")
    if worst_jerk > limits["jerk"]:
        problems.append(f"抖动 {worst_jerk:.1f} 度/帧² > {limits['jerk']}（{worst_jerk_bone}）")
    if flips > limits["flips"]:
        problems.append(f"来回抖 {flips} 次（转轴反向，最大 {flip_axis:.0f} 度）")
    if limits.get("chain") and worst_chain > limits["chain"]:
        problems.append(f"世界速度上界 {worst_chain:.1f} 度/帧 > {limits['chain']}（父链叠加后播放端会更快）")
    if limits.get("holds") and holds < limits["holds"]:
        problems.append(f"保持段太少 {holds:.0%} < {limits['holds']:.0%}（手型一晃而过，观众看不清）")

    # 结构：时间单调、四元数归一
    times = [f["t"] for f in clip["frames"]]
    if any(b <= a for a, b in zip(times, times[1:])):
        problems.append("帧时间不是单调递增")
    norms = [abs(float(np.linalg.norm(q)) - 1.0) for f in clip["frames"] for q in f["bones"].values()]
    if norms and max(norms) > 1e-3:
        problems.append(f"四元数没归一（最大偏差 {max(norms):.1e}）")

    shapes = handshape_accuracy(clip, truth)
    if shapes and shapes["correct"] < shapes["checked"]:
        bad = "、".join(f"{r['side']}{r['finger']}(应{r['expected']}实{r['actual']})" for r in shapes["rows"] if not r["ok"])
        problems.append(f"手型判错：{bad}")

    return {
        "word": clip.get("word", path.stem),
        "handshape": None if not shapes else {k: shapes[k] for k in ("checked", "correct")},
        "frames": len(clip["frames"]),
        "duration": round(float(clip.get("duration") or 0.0), 3),
        "max_speed_deg_per_frame": round(worst_speed, 2),
        "max_speed_bone": worst_speed_bone,
        "max_jerk_deg_per_frame2": round(worst_jerk, 2),
        "max_jerk_bone": worst_jerk_bone,
        "max_chain_speed_deg_per_frame": round(worst_chain, 2),
        "hold_ratio": round(holds, 3),
        "reversals": flips,
        "reversal_axis_deg": round(flip_axis, 1),
        "source": clip.get("source", "unknown"),
        "pass": not problems,
        "problems": problems,
    }


def main():
    ap = argparse.ArgumentParser(description="手势质量验收（速度 / 抖动 / 静止稳定性）")
    ap.add_argument("--motions", default="../voxsign-web/public/motions")
    ap.add_argument("--report", default="reports/gesture-report.json")
    ap.add_argument("--speed", type=float, default=17.5, help="世界空间速度上限（度/帧）")
    ap.add_argument("--jerk", type=float, default=8.0, help="世界空间 jerk 上限（度/帧²）")
    ap.add_argument("--flips", type=int, default=0, help="允许的「来回抖」次数（0 = 一次都不许）")
    # 保持段占比下限：原 0.15 是按旧节奏（单词约 1.8–2.5 秒）定的；synth_signs.TEMPO 把时间线压到 0.7 倍后，
    # 同样的保持时长占比随之下降（实测 5 个手写词 12–14%），按同一比例重标定为 0.10。
    ap.add_argument("--holds", type=float, default=0.10, help="演示词的保持段占比下限（0 表示不检查）")
    ap.add_argument("--library-speed", type=float, default=19.0)
    ap.add_argument("--library-jerk", type=float, default=12.0)
    ap.add_argument("--chain", type=float, default=25.0, help="世界速度上界（父链相加，度/帧）")
    ap.add_argument("--keypoints", default="keypoints", help="关键点/真值目录（手型判对率用）")
    ap.add_argument("--demo-only", action="store_true", help="只检查手写演示词")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    demo_limits = {"speed": args.speed, "jerk": args.jerk, "flips": args.flips, "holds": args.holds, "chain": args.chain}
    library_limits = {"speed": args.library_speed, "jerk": args.library_jerk, "flips": args.flips, "holds": 0.0, "chain": args.chain}

    motion_dir = Path(args.motions)
    rows = []
    for path in sorted(motion_dir.glob("*.json")):
        if path.name == "index.json":
            continue
        clip = json.loads(path.read_text(encoding="utf-8"))
        if "frames" not in clip:  # 同目录下的非片段文件（如前端词库 lexicon.json）
            continue
        word = clip.get("word", path.stem)
        is_demo = word in DEMO_WORDS
        if args.demo_only and not is_demo:
            continue
        truth_path = Path(args.keypoints) / f"{word}.truth.json"
        truth = json.loads(truth_path.read_text(encoding="utf-8")) if truth_path.exists() else None
        row = check_clip(path, clip, demo_limits if is_demo else library_limits, truth)
        row["demo"] = is_demo
        rows.append(row)
        if not args.quiet:
            mark = "✅" if row["pass"] else "❌"
            print(
                f"{mark} {word:6} {row['duration']:>5.2f}s 速度 {row['max_speed_deg_per_frame']:>5.2f} "
                f"抖动 {row['max_jerk_deg_per_frame2']:>5.2f} 保持 {row['hold_ratio']:>5.0%} "
                f"反转 {row['reversals']:>2d} "
                + (f"手型 {row['handshape']['correct']}/{row['handshape']['checked']} " if row["handshape"] else "")
                + ("" if row["pass"] else "  " + "；".join(row["problems"]))
            )

    demo = [r for r in rows if r["demo"]]
    failed = [r for r in rows if not r["pass"]]
    report = {
        "generated_by": "pipeline/verify_gestures.py",
        "limits": {"demo": demo_limits, "library": library_limits},
        "counts": {
            "clips": len(rows),
            "demo": len(demo),
            "passed": len(rows) - len(failed),
            "failed": len(failed),
        },
        "handshape": {
            "checked": sum(r["handshape"]["checked"] for r in rows if r["handshape"]),
            "correct": sum(r["handshape"]["correct"] for r in rows if r["handshape"]),
        },
        "worst": {
            "speed": max((r["max_speed_deg_per_frame"] for r in rows), default=0.0),
            "jerk": max((r["max_jerk_deg_per_frame2"] for r in rows), default=0.0),
            "chain": max((r["max_chain_speed_deg_per_frame"] for r in rows), default=0.0),
            "reversals": max((r["reversals"] for r in rows), default=0),
        },
        "failed": [{"word": r["word"], "problems": r["problems"]} for r in failed],
        "clips": rows,
    }
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"\n{report['counts']['passed']}/{report['counts']['clips']} 个片段通过"
        f"（演示词 {len(demo)} 个）；最坏速度 {report['worst']['speed']:.2f} 度/帧、"
        f"最坏抖动 {report['worst']['jerk']:.2f} 度/帧²、"
        f"最坏速度上界 {report['worst']['chain']:.2f} 度/帧 -> {report_path}"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
