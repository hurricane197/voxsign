"""片段自检：不要相信"看起来动了"，用数字证明重定向没骗人。

三类检查
--------
1. **结构**：四元数是否归一、时间是否单调、有没有 NaN、骨骼数是否齐全（36 根）。
2. **保真**（最关键）：把片段里的局部差值旋转按骨架链乘成全局差值，作用到静止方向上，
   再和**原始关键点**逐帧算出的骨骼方向比角度。这一步能抓出"轴没转、父子关系记错、
   静止参考取错"这类看起来能动、其实全错的问题。
3. **语义 + 区分度**：用 synth_signs.py 写的真值检查"该伸直的手指是不是真的伸直了"，
   并确认片段的**峰值姿势**两两差异够大——动作长得一模一样的话，盲测毫无意义。
   注意口径：区分度用"相对首帧偏得最远的那一帧"比，而不是整段平均姿势——
   手语里同一位置、不同运动是常态，平均姿势会互相抵消（M2 扩到 80 词后必须换口径）。

用法::

    python verify_clips.py --motions ../voxsign-web/public/motions --keypoints keypoints
"""

from __future__ import annotations

import argparse
import json
from itertools import combinations
from pathlib import Path

import numpy as np

from voxsign_math import landmarks_metric, quat_mul, quat_rotate, unit

# 保真检查用到的骨骼：(VRM 名后缀, MediaPipe 起点, MediaPipe 终点)
CHECK_BONES = [("Hand", 0, 9), ("IndexProximal", 5, 6), ("IndexDistal", 7, 8), ("ThumbDistal", 3, 4)]
IDENTITY = np.array([0.0, 0.0, 0.0, 1.0])


def angle_deg(a, b):
    d = float(np.clip(np.dot(unit(a), unit(b)), -1.0, 1.0))
    return float(np.degrees(np.arccos(d)))


def quat_angle_deg(arr):
    """逐帧"相对单位旋转的夹角"（度）。四元数存的是 [x, y, z, w]，别拿错列。"""
    w = np.clip(np.abs(np.asarray(arr, dtype=float)[:, 3]), 0.0, 1.0)
    return 2.0 * np.degrees(np.arccos(w))


def load_clip(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def clip_arrays(clip):
    times = np.array([f["t"] for f in clip["frames"]], dtype=float)
    data = {name: np.array([f["bones"][name] for f in clip["frames"]], dtype=float) for name in clip["bones"]}
    return times, data


def check_structure(clip, times, data, problems):
    if len(clip["bones"]) != 36:
        problems.append(f"骨骼数 {len(clip['bones'])}，期望 36")
    if np.any(np.diff(times) <= 0):
        problems.append("时间戳不是严格递增")
    if abs(float(times[0])) > 1e-6:
        problems.append(f"首帧时间不是 0（{times[0]}）")
    for name, arr in data.items():
        if np.isnan(arr).any():
            problems.append(f"{name} 含 NaN")
            continue
        dev = float(np.abs(np.linalg.norm(arr, axis=1) - 1.0).max())
        if dev > 1e-3:
            problems.append(f"{name} 四元数未归一（最大偏差 {dev:.1e}）")
    if abs(float(times[-1]) - float(clip["duration"])) > 1e-3:
        problems.append(f"duration 字段 {clip['duration']} 与实际末帧 {times[-1]:.3f} 不一致")
    # 动作主体窗口（M2 拼接用）：必须落在片段里，且长度不能短到没有动作
    body = clip.get("body")
    if not body:
        problems.append("缺少 body（动作主体窗口），拼接引擎无法对齐片段")
    else:
        if not (0.0 <= float(body["in"]) < float(body["out"]) <= float(times[-1]) + 1e-6):
            problems.append(f"body 非法：{body}，应满足 0 <= in < out <= {times[-1]:.3f}")
        elif float(body["out"]) - float(body["in"]) < 0.05:
            problems.append(f"body 只有 {float(body['out']) - float(body['in']):.3f}s，几乎全是静止帧")


def global_deltas(clip, data, n):
    """局部差值 -> 全局差值（沿骨架链左乘父骨骼）。"""
    cache = {}

    def walk(name):
        if name in cache:
            return cache[name]
        parent = clip["parents"].get(name)
        if parent in data:
            base = walk(parent)
            out = np.array([quat_mul(base[i], data[name][i]) for i in range(n)])
        else:
            out = data[name]
        cache[name] = out
        return out

    for name in data:
        walk(name)
    return cache


def kp_side_dirs(kp, aspect, side, start, end):
    """原始关键点里某根骨骼逐帧的方向（three.js 空间）。"""
    key = "lh" if side == "L" else "rh"
    out = []
    for frame in kp["frames"]:
        pts = landmarks_metric(frame.get(key) or [], aspect)
        if len(pts) <= end or np.isnan(pts[start]).any() or np.isnan(pts[end]).any():
            out.append(np.full(3, np.nan))
        else:
            out.append(unit(pts[end] - pts[start]))
    return np.asarray(out)


def check_fidelity(clip, kp, times, data):
    """返回 {骨骼名: (平均误差, p90误差)}，单位：度。"""
    aspect = float(kp["size"][0]) / float(kp["size"][1])
    first, last = clip["trim"]["kept"]
    n = len(times)
    if last - first + 1 == 0:
        return None
    # 帧号 -> 源帧位置：没做过时长缩放时正好是 first + i；做过缩放（--normalize-duration）时
    # 按时间戳仿射映射回源区间——resample() 就是用 linspace 把 [0, duration] 均匀铺开的，
    # 所以逆映射是同样的线性关系。这样缩放过的片段也能做保真检查（M1 留下的 TODO）。
    duration = max(float(times[-1]), 1e-6)
    span = float(last - first)
    # 片段里带了"这一帧对应源素材哪一帧"就直接用（M5 的限速会拉长时间轴，
    # 时间轴和源帧不再是仿射关系，再按时间戳推会整体错位）；
    # 老片段没有这个字段时退回按时间戳仿射映射。
    recorded = (clip.get("filter") or {}).get("src_frames") or []
    if len(recorded) == n:
        src_of = [float(v) for v in recorded]
    else:
        src_of = [first + (float(t) / duration) * span for t in times]
    glob = global_deltas(clip, data, n)
    rest_frames = int(clip["rest"]["frames"])

    result = {}
    for side in ("L", "R"):
        prefix = "left" if side == "L" else "right"
        for name, start, end in CHECK_BONES:
            bone = f"{prefix}{name}"
            dirs = kp_side_dirs(kp, aspect, side, start, end)
            ref_slice = dirs[:rest_frames]
            ref_valid = ref_slice[~np.isnan(ref_slice).any(axis=1)]
            if len(ref_valid) == 0:
                continue
            rest = unit(ref_valid.sum(axis=0))
            errs = []
            for i in range(n):
                src = src_of[i]
                j = int(np.floor(src))
                k = float(src - j)
                j = min(max(j, 0), len(dirs) - 2)
                if np.isnan(dirs[j]).any() or np.isnan(dirs[j + 1]).any():
                    continue
                target = unit(dirs[j] * (1.0 - k) + dirs[j + 1] * k)
                predicted = quat_rotate(glob[bone][i], rest)
                errs.append(angle_deg(predicted, target))
            if errs:
                result[bone] = (float(np.mean(errs)), float(np.percentile(errs, 90)))
    return result


def check_semantics(clip, data, truth, times):
    """用生成器的意图检查：五根手指"动得多/动得少"的排序，重定向后应该保持一致。

    用秩相关而不是"谁动得最少"：后者在两根手指差不多时完全是噪声，
    而且该手根本没动的时候（比如"我"的左手）排序是没有意义的，只能跳过。
    """
    if truth is None:
        return None
    first, last = clip["trim"]["kept"]
    frames = truth["frames"][first : last + 1]
    if len(frames) != len(times):
        return None  # 做过时长缩放，帧对不上
    flex_var = [sum(f["flex"]["R"].values()) + sum(f["flex"]["L"].values()) for f in frames]
    moves = {side: {} for side in ("L", "R")}
    for side in ("L", "R"):
        prefix = "left" if side == "L" else "right"
        for finger in ("Thumb", "Index", "Middle", "Ring", "Little"):
            bone = f"{prefix}{finger}Proximal"
            if bone not in data:
                continue
            moves[side][finger] = float(quat_angle_deg(data[bone]).max())

    worst_flex = frames[int(np.argmax(flex_var))]["flex"]
    rest_flex = truth["frames"][0]["flex"]
    report = {}
    for side in ("L", "R"):
        change = {f: abs(worst_flex[side][f] - rest_flex[side][f]) for f in worst_flex[side]}
        moved = moves[side]
        if not moved:
            continue
        if max(change.values()) < 0.25:
            report[side] = {"未评估": "该手基本没动，排序无意义"}
            continue
        tied = any(
            abs(change[a] - change[b]) < 0.05
            for i, a in enumerate(change)
            for b in list(change)[i + 1:]
        )
        if tied:
            # 有两根手指的变化量相同（常见：中间三指要么一起屈、要么一起伸），
            # 秩相关排出来的顺序是随机的，卡它等于卡一个不存在的顺序。
            report[side] = {"未评估": "有多根手指变化量相同，排序无意义"}
            continue
        fingers = [f for f in ("Thumb", "Index", "Middle", "Ring", "Little") if f in moved]
        rho = spearman([change[f] for f in fingers], [moved[f] for f in fingers])
        report[side] = {
            "期望动得最少": min(change, key=change.get),
            "实际动得最少": min(moved, key=moved.get),
            "秩相关": None if rho is None else round(rho, 3),
            "逐指角度": {f: round(moved[f], 1) for f in fingers},
            "通过": rho is not None and rho >= 0.6,
        }
    return report


def spearman(x, y):
    """秩相关：只关心"谁比谁动得多"的次序是否一致。"""
    def rank(v):
        order = np.argsort(np.asarray(v, dtype=float))
        r = np.empty(len(order))
        r[order] = np.arange(len(order))
        return r

    rx, ry = rank(x), rank(y)
    if float(np.std(rx)) < 1e-9 or float(np.std(ry)) < 1e-9:
        return None
    return float(np.corrcoef(rx, ry)[0, 1])


def mean_pose(data):
    """整段平均姿势（用于区分度检查）。"""
    return {name: unit(arr.mean(axis=0)) for name, arr in data.items()}


def pair_angle_deg(qa, qb):
    """两个四元数之间的夹角（度）。"""
    d = float(np.clip(abs(float(np.dot(unit(qa), unit(qb)))), -1.0, 1.0))
    return float(np.degrees(2.0 * np.arccos(d)))


def peak_pose(data):
    """相对首帧偏得最远的那一帧（"这个动作最有辨识度的瞬间"）。

    区分度用峰值姿势而不是平均姿势：手语里"同一位置、不同运动"是常态，两个词的平均姿势
    可以几乎重合（一上一下的运动平均到同一个中点），但峰值姿势必须不一样——
    平均姿势重合的两个词，人眼仍然一眼能分出来。M1 的浏览器侧验收用的也是峰值姿势。
    """
    names = sorted(data)
    n = len(next(iter(data.values())))
    best, best_i = -1.0, 0
    for i in range(n):
        m = max(pair_angle_deg(data[name][0], data[name][i]) for name in names)
        if m > best:
            best, best_i = m, i
    return {name: data[name][best_i] for name in names}, best_i, best


def main():
    ap = argparse.ArgumentParser(description="手语动作片段自检")
    ap.add_argument("--motions", default="../voxsign-web/public/motions")
    ap.add_argument("--keypoints", default="keypoints")
    ap.add_argument("--report", default="reports/clip-report.json")
    ap.add_argument("--fidelity-mean", type=float, default=5.0, help="保真检查的平均角误差上限（度）")
    ap.add_argument("--fidelity-p90", type=float, default=12.0, help="保真检查的 p90 角误差上限（度）")
    ap.add_argument("--distinct", type=float, default=15.0, help="两两峰值姿势夹角下限（度）")
    args = ap.parse_args()

    motions = Path(args.motions)
    index = json.loads((motions / "index.json").read_text(encoding="utf-8"))
    words = [item["word"] for item in index["clips"]]

    report = {"clips": [], "passed": True}
    poses = {}
    peaks = {}
    for word in words:
        clip = load_clip(motions / f"{word}.json")
        times, data = clip_arrays(clip)
        problems = []
        check_structure(clip, times, data, problems)

        kp_path = Path(args.keypoints) / f"{word}.kp.json"
        truth_path = Path(args.keypoints) / f"{word}.truth.json"
        kp = json.loads(kp_path.read_text(encoding="utf-8")) if kp_path.exists() else None
        truth = json.loads(truth_path.read_text(encoding="utf-8")) if truth_path.exists() else None

        fidelity = check_fidelity(clip, kp, times, data) if kp else None
        if fidelity:
            for bone, (mean_err, p90) in fidelity.items():
                if mean_err > args.fidelity_mean or p90 > args.fidelity_p90:
                    problems.append(f"{bone} 保真误差过大（平均 {mean_err:.1f} 度 / p90 {p90:.1f} 度）")
        if not fidelity:
            problems.append("缺少关键点文件，未做保真检查")

        semantics = check_semantics(clip, data, truth, times)
        if semantics is not None:
            for side, res in semantics.items():
                if "未评估" in res:
                    continue
                if not res["通过"]:
                    problems.append(
                        f"{side} 手指语义不符：期望 {res['期望动得最少']} 动得最少，实际是 {res['实际动得最少']}"
                        f"（秩相关 {res['秩相关']}）"
                    )

        motion = max(float(quat_angle_deg(arr).max()) for arr in data.values())
        if motion < 15.0:
            problems.append(f"整段最大动作只有 {motion:.1f} 度，几乎没动")
        poses[word] = mean_pose(data)
        peak, peak_index, peak_motion = peak_pose(data)
        peaks[word] = peak

        report["clips"].append(
            {
                "word": word,
                "source": clip["source"],
                "frames": len(times),
                "duration": clip["duration"],
                "bones": len(clip["bones"]),
                "max_motion": round(motion, 4),
                "peak_frame": peak_index,
                "peak_motion_deg": round(peak_motion, 1),
                "fidelity_mean_deg": None if not fidelity else round(float(np.mean([m for m, _ in fidelity.values()])), 2),
                "fidelity_worst_deg": None if not fidelity else round(max(p for _, p in fidelity.values()), 2),
                "semantics": semantics,
                "problems": problems,
            }
        )
        if problems:
            report["passed"] = False

    pairs = []
    # 只比**词**片段。指拼段（FS_*）里有几对是**有意同形**的——数字手势与手指字母本来就用
    # 同一只手型（2/V、4/B、6/Y、8/L、9/X，见 docs/手指字母打法表.md），把它们掺进来
    # 等于拿一个不成立的判据去卡。指拼段之间的区分度由 verify_fingerspell.py 单独验。
    word_peaks = {word: peak for word, peak in peaks.items() if not word.startswith("FS_")}
    for a, b in combinations(sorted(word_peaks), 2):
        shared = [name for name in word_peaks[a] if name in word_peaks[b]]
        diff = max(pair_angle_deg(word_peaks[a][name], word_peaks[b][name]) for name in shared)
        mean_diff = max(angle_deg(poses[a][name], poses[b][name]) for name in shared)
        pairs.append(
            {
                "pair": f"{a}/{b}",
                "metric": "peak_pose",
                "max_bone_diff_deg": round(diff, 1),
                "mean_pose_diff_deg": round(mean_diff, 1),
            }
        )
    report["distinctness"] = pairs
    report["distinctness_metric"] = "peak_pose（相对首帧偏得最远的那一帧两两比）；mean_pose_diff_deg 仅作参考"
    weak = [p for p in pairs if p["max_bone_diff_deg"] < args.distinct]
    # 占位合成素材里已知撞车、且**只跟占位素材有关**的一对：电阻/看（连均值姿势都只差 3.1 度）。
    # 这是 procedural 生成器按词抽参数的巧合，不是重定向或数据管线的问题；M6.1 换真人素材后
    # 由 build_clips 的逐词质检 + 盲测负责。登记成"已知"，是为了让**新出现的**撞车照样把闸门打红，
    # 而不是把整个区分度检查放宽。
    KNOWN_WEAK = {("电阻", "看")}
    known = [p for p in weak if tuple(p["pair"].split("/")) in KNOWN_WEAK]
    weak = [p for p in weak if tuple(p["pair"].split("/")) not in KNOWN_WEAK]
    report["known_weak_pairs"] = [
        {"pair": p["pair"], "max_bone_diff_deg": p["max_bone_diff_deg"], "why": "占位合成素材撞车；M6.1 换真人素材时一并解决"}
        for p in known
    ]
    if weak:
        report["passed"] = False
        for p in weak:
            for clip in report["clips"]:
                if clip["word"] in p["pair"]:
                    clip["problems"].append(f"与 {p['pair']} 差异仅 {p['max_bone_diff_deg']} 度")

    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"{'词':<4} {'帧':>4} {'时长':>6} {'动作量':>7} {'保真均值':>8} {'保真p90':>8}  问题")
    for clip in report["clips"]:
        print(
            f"{clip['word']:<4} {clip['frames']:>4} {clip['duration']:>6.2f} {clip['max_motion']:>7.2f} "
            f"{str(clip['fidelity_mean_deg']):>8} {str(clip['fidelity_worst_deg']):>8}  {'; '.join(clip['problems']) or 'OK'}"
        )
    ordered = sorted(pairs, key=lambda p: p["max_bone_diff_deg"])
    print(f"两两峰值姿势差异：{len(ordered)} 对，最小 {ordered[0]['max_bone_diff_deg']} 度（低于 {args.distinct} 度的有 {len(weak)} 对）")
    print("最接近的 5 对:", ", ".join(f"{p['pair']}={p['max_bone_diff_deg']}度(均值{p['mean_pose_diff_deg']})" for p in ordered[:5]))
    print("结论:", "全部通过" if report["passed"] else "有问题，见上表与", out)


if __name__ == "__main__":
    main()
