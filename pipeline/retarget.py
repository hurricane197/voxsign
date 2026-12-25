"""关键点 -> 关节旋转（重定向）。全项目技术含量最高的一步。

思路（与 TASKS.md 任务 1.3 一致）
--------------------------------
MediaPipe 给的是**点**，VRM 要的是**每根骨骼的旋转四元数**。
两点定一根骨骼的方向，于是：

1. ``D[bone] = rot_between(静止方向, 当前方向)`` —— 相对静止姿态的全局差值旋转；
2. 骨骼是有父子的，真正要写进 VRM 的是**相对父骨骼**的局部量：
   ``D_local[bone] = D[parent]^-1 * D[bone]``（这一步在 MediaPipe 空间里是精确的）；
3. 写进片段文件——坐标系换算已经在 voxsign_math.landmarks_metric() 对"点"做过一次了，
   这里得到的旋转天生就在 three.js 坐标系里，**不要再共轭一次**（否则中途整体翻 180 度）。

**静止方向取录像开头那 0.5 秒静帧**（TASKS.md 任务 1.1 的录制规范），
所以"差值旋转为零"= 数字人保持自己的静止姿势，不需要手工标定 T-pose。

输出片段格式（Web 端 motionPlayer.js 直接吃）::

    {
      "word": "我", "space": "three-delta-local", "fps": 30, "duration": 1.4,
      "parents": {"leftIndexProximal": "leftHand", ...},
      "frames": [{"t": 0.0, "bones": {"leftIndexProximal": [x, y, z, w], ...}}, ...]
    }

``space`` 的含义：这些四元数是**相对静止姿态的局部差值**，坐标系是 three.js（x 右 / y 上 / z 朝观察者）。
Web 端还要按模型自己的静止姿态做一次共轭：
``L_new = Wp_rest^-1 * D * Wp_rest * L_rest``，见 motionPlayer.js。

用法::

    python retarget.py keypoints/我.kp.json -o ../voxsign-web/public/motions/我.json
    python retarget.py keypoints/*.kp.json -o out/ --normalize-duration 1.2 --no-trim
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from voxsign_math import (
    landmarks_metric,
    quat_angle,
    quat_conj,
    quat_mul,
    quat_rotate,
    quat_slerp,
    rot_between,
    unit,
)
from motion_filter import clip_motion_stats, limit_speed

FINGERS = {
    "Thumb": [(1, 2, "ThumbMetacarpal"), (2, 3, "ThumbProximal"), (3, 4, "ThumbDistal")],
    "Index": [(5, 6, "IndexProximal"), (6, 7, "IndexIntermediate"), (7, 8, "IndexDistal")],
    "Middle": [(9, 10, "MiddleProximal"), (10, 11, "MiddleIntermediate"), (11, 12, "MiddleDistal")],
    "Ring": [(13, 14, "RingProximal"), (14, 15, "RingIntermediate"), (15, 16, "RingDistal")],
    "Little": [(17, 18, "LittleProximal"), (18, 19, "LittleIntermediate"), (19, 20, "LittleDistal")],
}
HAND_DIR = (0, 9)  # 手腕 -> 中指根，用来定手掌（leftHand/rightHand）的朝向


def side_bones(pose, hand, side):
    """返回 {骨骼名: (起点, 终点, 父骨骼名)}；坐标缺失时给 None。"""
    prefix = "left" if side == "L" else "right"
    shoulder, elbow, wrist = (11, 13, 15) if side == "L" else (12, 14, 16)
    bones = {
        f"{prefix}UpperArm": (pose[shoulder], pose[elbow], f"{prefix}Shoulder"),
        f"{prefix}LowerArm": (pose[elbow], pose[wrist], f"{prefix}UpperArm"),
        f"{prefix}Hand": (hand[HAND_DIR[0]], hand[HAND_DIR[1]], f"{prefix}LowerArm"),
    }
    for chain in FINGERS.values():
        parent = f"{prefix}Hand"
        for start, end, name in chain:
            bones[f"{prefix}{name}"] = (hand[start], hand[end], parent)
            parent = f"{prefix}{name}"
    return bones


def frame_dirs(pose_m, lh_m, rh_m):
    """一帧里所有骨骼的方向向量；漏检的骨骼填 NaN。"""
    dirs = {}
    for side, hand in (("L", lh_m), ("R", rh_m)):
        for name, (a, b, _parent) in side_bones(pose_m, hand, side).items():
            if a is None or b is None or np.isnan(a).any() or np.isnan(b).any():
                dirs[name] = np.full(3, np.nan)
            else:
                dirs[name] = unit(np.asarray(b, dtype=float) - np.asarray(a, dtype=float))
    return dirs


def mean_dir(values):
    stack = np.asarray([v for v in values if not np.isnan(v).any()])
    if len(stack) == 0:
        return None
    return unit(stack.sum(axis=0))


IDENTITY = np.array([0.0, 0.0, 0.0, 1.0])


def bone_parents():
    """骨架父子关系（VRM 规范名）。父骨骼不在我们的关键点里时，它的差值旋转按单位旋转处理。"""
    pose, hand, out = [None] * 33, [None] * 21, {}
    for side in ("L", "R"):
        for name, (_a, _b, parent) in side_bones(pose, hand, side).items():
            out[name] = parent
    return out


def body_window(series, fps, floor_deg=3.0, ratio=0.08, pad=0.04):
    """"离静止姿势有多远"的窗口：裁切静止首尾与拼接对齐都用它。

    **为什么不用"逐帧角速度"**：动作起手和收势是缓入缓出的，前几帧几乎不动，
    角速度阈值会把这段真的动作误判成静止帧切掉——片段就从"动作半途"开始了，
    剪出来的第一帧离静止姿势差着几十度，接缝处自然一顶一顶的（M2 实测踩到过）。
    用**偏离量**就没有这个问题：静止段偏离恒等于 0，缓入段的偏离是单调涨上去的。

    另外它天然把"缓慢回到静止姿势"的那一段划在窗口之外——那段属于**过渡**，
    留给交叉淡化正好，两段拼接不会出现"手先垂回去、再抬起来"的多余动作。
    """
    ref = {name: arr[0] for name, arr in series.items()}
    n = len(next(iter(series.values())))
    dev = np.zeros(n)
    for name, arr in series.items():
        for i in range(n):
            dev[i] = max(dev[i], quat_angle(arr[i], ref[name]))
    peak = float(dev.max())
    if peak < np.radians(floor_deg):
        return 0, n - 1, peak
    thresh = max(np.radians(floor_deg), ratio * peak)
    idx = np.nonzero(dev > thresh)[0]
    if len(idx) == 0:
        return 0, n - 1, peak
    pad_frames = int(round(pad * fps))
    return max(0, int(idx[0]) - pad_frames), min(n - 1, int(idx[-1]) + pad_frames), peak


def resample(series, times, fps, target_duration):
    """把片段整体缩放到标准时长（M2 的语速控制会复用这个函数）。"""
    count = max(2, int(round(target_duration * fps)) + 1)
    new_times = np.linspace(float(times[0]), float(times[0]) + target_duration, count)
    out = {}
    for name, arr in series.items():
        rows = []
        for t in new_times:
            if t <= times[0]:
                rows.append(arr[0])
                continue
            if t >= times[-1]:
                rows.append(arr[-1])
                continue
            j = int(np.searchsorted(times, t, side="right") - 1)
            j = min(max(j, 0), len(times) - 2)
            k = (t - times[j]) / max(times[j + 1] - times[j], 1e-9)
            rows.append(quat_slerp(arr[j], arr[j + 1], k))
        out[name] = np.asarray(rows)
    return out, new_times


def pad_rows(arr, n):
    if len(arr) >= n:
        return arr[:n]
    return np.vstack([arr, np.full((n - len(arr), 3), np.nan)])


def build_clip(kp, word, args):
    fps = float(kp.get("fps") or 30.0)
    size = kp.get("size") or [1280, 720]
    aspect = float(size[0]) / float(size[1])

    all_dirs = []
    for f in kp["frames"]:
        pose = pad_rows(landmarks_metric(f.get("pose") or [], aspect), 33)
        lh = pad_rows(landmarks_metric(f.get("lh") or [], aspect), 21)
        rh = pad_rows(landmarks_metric(f.get("rh") or [], aspect), 21)
        all_dirs.append(frame_dirs(pose, lh, rh))

    parents = bone_parents()
    ref, _ref_frame = reference_dirs(all_dirs, args.rest_frames)
    series = local_deltas(all_dirs, ref, parents)
    series = {name: fill_gaps(arr) for name, arr in series.items()}
    series = {name: smooth(arr, args.smooth) for name, arr in series.items()}

    # 防抽搐：先限速（把"1/30 秒翻 150 度"这类不物理的片段拉长），再磨圆拐点。
    # 在裁切之前做，body 窗口才会落在滤波后的序列上。
    series, times, src_frames = limit_speed(
        series,
        fps,
        getattr(args, "max_deg_per_frame", 0.0),
        smooth_window=getattr(args, "limit_smooth", 0),
        parents=parents,
        chain_max_deg_per_frame=getattr(args, "chain_max_deg_per_frame", 0.0),
    )
    motion = clip_motion_stats(series, fps)
    src_frames = np.asarray(src_frames, dtype=float)
    if args.trim:
        first, last, peak = body_window(series, fps, floor_deg=args.trim_deg, ratio=args.trim_ratio, pad=args.pad)
    else:
        first, last, peak = 0, len(times) - 1, float("nan")
    series = {name: arr[first : last + 1] for name, arr in series.items()}
    times = times[first : last + 1] - times[first]
    src_frames = src_frames[first : last + 1]

    if args.normalize_duration and args.normalize_duration > 0:
        series, times = resample(series, times, fps, args.normalize_duration)
        src_frames = np.linspace(src_frames[0], src_frames[-1], len(times)) if len(src_frames) else src_frames

    # 动作主体窗口（M2 任务 2.2 的"片段裁剪"）：`trim` 已经把首尾静帧切到只剩 pad，
    # 这里在**裁切之后**再找一次"离静止姿势多远"，作为拼接时的接缝位置。
    # 拼接引擎用 body 对齐片段：静止 pad 与"回位"段都落进交叉淡化区，动作之间才不会顶一下。
    body_first, body_last, _body_peak = body_window(series, fps, floor_deg=2.5, ratio=0.06, pad=0.04)
    body = {"in": round(float(times[body_first]), 4), "out": round(float(times[body_last]), 4)}

    frames = [
        {"t": round(float(times[i]), 4), "bones": {name: [round(float(v), 6) for v in arr[i]] for name, arr in series.items()}}
        for i in range(len(times))
    ]
    return {
        "word": word,
        "label": word,
        "space": "three-delta-local",
        "source": kp.get("source", "unknown"),
        "fps": round(fps, 4),
        "duration": round(float(frames[-1]["t"]), 4),
        "rest": {"frames": args.rest_frames, "seconds": round(args.rest_frames / fps, 4)},
        "smoothing": {"window": args.smooth},
        # peak_dev：动作过程中"离静止姿势最远"的角度（弧度）——裁切与拼接都按它定阈值
        "trim": {"kept": [int(first), int(last)], "total": len(all_dirs), "peak_dev": None if np.isnan(peak) else round(peak, 5)},
        "body": body,
        "filter": {
            # 每一帧对应的**源素材帧号**：限速把时间轴拉长后，保真检查要靠它对齐
            "src_frames": [round(float(v), 4) for v in src_frames],
            "max_deg_per_frame": float(getattr(args, "max_deg_per_frame", 0.0) or 0.0),
            "chain_max_deg_per_frame": float(getattr(args, "chain_max_deg_per_frame", 0.0) or 0.0),
            "limit_smooth": int(getattr(args, "limit_smooth", 0) or 0),
            "smooth": int(getattr(args, "smooth", 1) or 1),
            "motion": motion,
        },
        "bones": sorted(series),
        "parents": parents,
        # 真人静止时的骨骼方向（three.js 空间）。数字人的静止姿势是 T-pose，和录像里的自然站姿
        # 不一样，播放端要用它做一次"静止姿势对齐"，否则动作会整体偏掉（详见 motionPlayer.js）。
        "rest_dirs": {name: [round(float(v), 6) for v in ref[name]] for name in sorted(series)},
        "frames": frames,
    }


def main():
    ap = argparse.ArgumentParser(description="关键点 -> 骨骼旋转片段")
    ap.add_argument("inputs", nargs="+", help="关键点 JSON（extract.py 或 synth_signs.py 的产物）")
    ap.add_argument("-o", "--out", required=True, help="输出文件或目录（多个输入时必须是目录）")
    ap.add_argument("--rest-frames", type=int, default=8, help="用开头多少帧当静止参考（默认 8 帧 ≈ 0.27s）")
    ap.add_argument("--smooth", type=int, default=5, help="滑动平均窗口（帧，0/1 关闭）")
    ap.add_argument(
        "--max-deg-per-frame",
        type=float,
        default=16.0,
        help="相邻帧旋转差上限（度/帧，0 关闭）。真人手语最快约 15-20 度/帧，默认 16 挡抽搐",
    )
    ap.add_argument("--limit-smooth", type=int, default=3, help="限速后叠加的平滑窗口（帧，0 关闭）")
    ap.add_argument("--pad", type=float, default=0.08, help="裁切后前后各保留多少秒（默认 0.08）")
    ap.add_argument("--trim-deg", type=float, default=2.5, help="判定「已离开静止姿势」的角度下限（度）")
    ap.add_argument("--trim-ratio", type=float, default=0.06, help="相对峰值偏离量的比例阈值（默认 0.06）")
    ap.add_argument("--no-trim", dest="trim", action="store_false", help="不裁切静止首尾")
    ap.add_argument("--normalize-duration", type=float, default=0.0, help="缩放到指定时长（秒，0 表示不缩放）")
    args = ap.parse_args()

    paths = []
    for pattern in args.inputs:
        if any(ch in pattern for ch in "*?["):
            from glob import glob as _glob

            paths += sorted(_glob(pattern))
        else:
            paths.append(pattern)
    if not paths:
        raise SystemExit("没有匹配到输入文件")

    out = Path(args.out)
    multi = len(paths) > 1
    if multi:
        out.mkdir(parents=True, exist_ok=True)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)

    for path in paths:
        kp = json.loads(Path(path).read_text(encoding="utf-8"))
        word = kp.get("word") or Path(path).name.split(".")[0]
        clip = build_clip(kp, word, args)
        target = out / f"{word}.json" if multi else out
        target.write_text(json.dumps(clip, ensure_ascii=False), encoding="utf-8")
        print(
            f"[retarget] {word}: {len(clip['frames'])} 帧 / {clip['duration']:.2f}s "
            f"| 骨骼 {len(clip['bones'])} 根 | 裁切 {clip['trim']['kept']} (共 {clip['trim']['total']} 帧)"
            f" -> {target}"
        )


def reference_dirs(all_dirs, rest_frames):
    """静止参考方向：录像开头 rest_frames 帧的平均方向。"""
    ref, ref_frame = {}, {}
    for name in all_dirs[0]:
        d = mean_dir([f[name] for f in all_dirs[: max(rest_frames, 1)]])
        if d is None:  # 开头就在漏检，退到全片第一个有效帧
            for i, f in enumerate(all_dirs):
                if not np.isnan(f[name]).any():
                    d, ref_frame[name] = f[name], i
                    break
        if d is None:
            raise SystemExit(f"整段都没有检测到 {name}，这段素材不能用（检查手部漏检）")
        ref[name] = d
        ref_frame.setdefault(name, 0)
    return ref, ref_frame


def local_deltas(all_dirs, ref, parents):
    """算出每根骨骼相对父骨骼、相对静止姿态的局部差值旋转（MediaPipe 空间）。

    自根向下递推，每根骨骼只和**父骨骼当前的坐标系**打交道：

        D_local[b] = rot_between(静止方向[b], F_parent^-1 * 当前方向[b])
        F[b]       = F_parent * D_local[b]

    为什么不用更直觉的 ``conj(D_parent) * D_bone``：那个写法要先算
    ``D_bone = rot_between(静止方向, 当前方向)``，而手指完全握拳时这个夹角会逼近 180 度，
    正反方向无法区分，重定向结果会逐帧翻转（实测跳变 100 度/帧以上，数字人手指抽搐）。
    改成父坐标系里的**相对**夹角后，夹角上限就是关节自身的弯曲量，永远不会撞上 180 度歧义。
    """
    n = len(all_dirs)
    names = list(ref)

    def depth(name):
        d, p = 0, parents.get(name)
        while p in parents:
            d, p = d + 1, parents.get(p)
        return d

    order = sorted(names, key=depth)
    frame = {}
    out = {}
    for name in order:
        parent = parents.get(name)
        parent_frame = frame.get(parent, np.tile(IDENTITY, (n, 1)))
        rows = np.tile(IDENTITY, (n, 1))
        for i in range(n):
            v = all_dirs[i][name]
            if np.isnan(v).any() or np.isnan(parent_frame[i]).any():
                rows[i] = np.nan
            else:
                rows[i] = rot_between(ref[name], quat_rotate(quat_conj(parent_frame[i]), v))
        out[name] = rows
        frame[name] = np.asarray([quat_mul(parent_frame[i], rows[i]) for i in range(n)])
    return out


def fill_gaps(arr):
    """漏检帧：先向前保持，再向后回填（比补零安全得多，动作不会突然抽搐）。"""
    arr = np.array(arr, dtype=float)
    n = len(arr)
    valid = [i for i in range(n) if not np.isnan(arr[i]).any()]
    if not valid:
        raise SystemExit("整段没有有效帧")
    for i in range(n):
        if not np.isnan(arr[i]).any():
            continue
        prev = [j for j in valid if j < i]
        nxt = [j for j in valid if j > i]
        if prev and nxt:  # 中间的空洞：线性插值（四元数先对齐符号）
            a, b = prev[-1], nxt[0]
            k = (i - a) / (b - a)
            out = quat_slerp(arr[a], arr[b], k)
        elif prev:
            out = arr[prev[-1]]
        else:
            out = arr[nxt[0]]
        arr[i] = out
    return arr


def smooth(arr, window):
    """滑动平均（先统一符号再平均，否则 q 和 -q 会互相抵消）。"""
    if window < 2:
        return arr
    n = len(arr)
    out = np.array(arr, dtype=float)
    half = window // 2
    for i in range(n):
        lo, hi = max(0, i - half), min(n, i + half + 1)
        acc = np.zeros(4)
        base = arr[i]
        for j in range(lo, hi):
            v = arr[j] if float(np.dot(arr[j], base)) >= 0 else -arr[j]
            acc += v
        out[i] = unit(acc)
    return out


if __name__ == "__main__":
    main()
