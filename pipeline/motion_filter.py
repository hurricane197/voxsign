"""动作序列的"防抽搐"滤波：限速 + 平滑（M5 手势修复）。

为什么需要单独一层
------------------
"数字人手指乱动抽搐"有两个来源，**都在数据里**，播放端怎么淡入淡出都救不回来：

1. **不物理的速度**：一只手在 1/30 秒里翻 150 度（实测 55-60 度/帧，最坏 177 度/帧）。
   真人打手语最快也就 400-600 度/秒（≈ 15-20 度/帧），再快就是抽搐。
2. **逐帧抖动**：MediaPipe 关键点的噪声，以及极短的手指数段被透视投影放大后的噪声。

所以这里做两件事，**顺序不能反**：

* ``limit_speed``：按弧长重建时间轴，把相邻帧的最大旋转差压到上限以内。
  注意它是**把动作拉长**，不是把幅度削平——削平会把动作改小，拉长只是变慢。
  所有骨骼共用同一条时间轴（由"最急的那根骨骼"决定），骨骼之间不会错位。
* ``smooth_rows``：对限速后的序列做窗口平均（四元数先统一符号再平均），
  把限速引入的拐点磨圆，同时压掉抖动。

这一段对**真人素材同样适用**：换真人录像后，MediaPipe 的抖动还是要靠它压。
"""

from __future__ import annotations

import numpy as np

from voxsign_math import quat_angle, quat_mul, quat_slerp, unit

IDENTITY = np.array([0.0, 0.0, 0.0, 1.0])


def smooth_rows(rows, window):
    """滑动平均（四元数先统一符号再平均，否则 q 与 -q 会互相抵消）。"""
    arr = np.asarray(rows, dtype=float)
    if window is None or window < 2 or len(arr) == 0:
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


def speed_deg(rows):
    """逐帧旋转差（度）：第 i 项是 i-1 -> i 的变化量，第 0 项为 0。"""
    arr = np.asarray(rows, dtype=float)
    out = np.zeros(len(arr))
    for i in range(1, len(arr)):
        out[i] = np.degrees(quat_angle(arr[i], arr[i - 1]))
    return out


def _resample(rows, times, new_times):
    out = np.empty((len(new_times), 4), dtype=float)
    for i, t in enumerate(new_times):
        if t <= times[0]:
            out[i] = rows[0]
            continue
        if t >= times[-1]:
            out[i] = rows[-1]
            continue
        j = int(np.searchsorted(times, t, side="right") - 1)
        j = min(max(j, 0), len(times) - 2)
        k = (t - times[j]) / max(times[j + 1] - times[j], 1e-9)
        out[i] = quat_slerp(rows[j], rows[j + 1], k)
    return out


def _depth(name, parents):
    d, p = 0, parents.get(name)
    while p in parents:
        d, p = d + 1, parents.get(p)
    return d


def world_speeds(rows, parents):
    """把所有骨骼的局部旋转沿父链合成后，逐帧比较**世界旋转**的变化量（度）。

    为什么要合成：片段里存的是每根骨骼相对父骨骼的局部差值。父骨骼补偿会让局部量
    放大——手臂在摆、手在空间里相对不动时，手的局部旋转看起来能到几十度/帧，
    但观众看到的是世界空间里的手，它其实没动。反过来，几根骨骼各自的局部速度
    加起来，世界速度会比任何单根骨骼都快。所以"会不会看着抽搐"只能在世界空间里量。
    """
    names = list(rows)
    if not names:
        return np.zeros(0)
    n = len(rows[names[0]])
    order = sorted(names, key=lambda b: _depth(b, parents))
    prev = None
    out = np.zeros(n)
    for i in range(n):
        acc = {}
        for b in order:
            parent = parents.get(b)
            base = acc.get(parent, IDENTITY) if parent in acc else IDENTITY
            acc[b] = quat_mul(base, np.asarray(rows[b][i], dtype=float))
        if prev is not None:
            out[i] = max(np.degrees(quat_angle(acc[b], prev[b])) for b in order)
        prev = acc
    return out


def chain_speed_upper(rows, parents):
    """世界速度的**上界**：沿父链把所有局部速度**直接相加**（假设最坏情况下同向叠加）。

    为什么还要这一条：``world_speeds`` 量的是"录像空间里的合成世界速度"，而模型自己的静止
    姿势是 T-pose。播放端把每根骨骼的局部差值共轭到模型静止坐标系之后，各关节的旋转轴和
    录像空间并不同向——录像里互相抵消的两段旋转（前臂向前 + 手腕后收），到模型上可能变成
    同向叠加。M5 实测：录像空间合成 16 度/帧的片段（"说"、"不懂"），浏览器里手指的世界速
    度到了 30-37 度/帧，多出来的部分正是手腕那一段贡献的。

    这条上界与模型无关：不管共轭到哪套坐标系，一根骨骼的世界角速度都不会超过它自己和它
    所有祖先的局部角速度之和。限住它，播放端就一定不会更快。
    """
    names = list(rows)
    if not names:
        return np.zeros(0)
    n = len(rows[names[0]])
    local = {name: speed_deg(rows[name]) for name in names}
    order = sorted(names, key=lambda b: _depth(b, parents))
    out = np.zeros(n)
    for b in order:
        total = local[b].copy()
        p = parents.get(b)
        while p is not None:
            if p in local:
                total = total + local[p]
            p = parents.get(p)
        out = np.maximum(out, total)
    return out


def limit_speed(series, fps, max_deg_per_frame, smooth_window=0, passes=2, parents=None,
               chain_max_deg_per_frame=None):
    """把一组骨骼序列限速到 ``max_deg_per_frame`` 以内，并可选地磨圆拐点。

    :param series: {骨骼名: n×4 四元数数组}
    :param fps: 帧率
    :param max_deg_per_frame: 相邻帧的旋转差上限（度）。<=0 表示关闭。
    :param chain_max_deg_per_frame: 世界速度**上界**的限速阈值（度/帧，见 chain_speed_upper）。
        它不依赖模型静止姿势，用来挡住"录像空间里互相抵消、到模型上却同向叠加"的那部分手腕速度。
    :param smooth_window: 限速后叠加的滑动平均窗口（帧）
    :returns: (新序列, 新时间轴, 源帧号)——源帧号是"这一帧对应原始素材的哪一帧"，
              限速会拉长时间轴，下游（保真检查）靠它对齐，没拉长时就是 0,1,2,…
    """
    names = list(series)
    dt = 1.0 / max(fps, 1e-6)
    times = np.arange(len(next(iter(series.values()))), dtype=float) * dt
    if max_deg_per_frame is None or max_deg_per_frame <= 0:
        rows = {name: np.asarray(series[name], dtype=float) for name in names}
        return rows, times, np.arange(len(times), dtype=float)

    rows = {name: np.asarray(series[name], dtype=float) for name in names}
    src_of = np.arange(len(times), dtype=float)      # 每帧对应的源帧号
    for _ in range(max(1, passes)):
        # 相邻帧的最大旋转差由「最急的骨骼」决定：所有骨骼共用一条时间轴，
        # 各骨骼限速互不影响。取最大值意味着动作节奏由最急的那根骨骼定，慢了的那根跟着变慢。
        n = len(next(iter(rows.values())))
        speed = world_speeds(rows, parents or {}) if parents else np.zeros(n)
        if not parents:
            for name in names:
                speed = np.maximum(speed, speed_deg(rows[name]))
        if parents and chain_max_deg_per_frame and chain_max_deg_per_frame > 0:
            # 换算成"等效世界速度"，和上面那条共用同一个 need 公式
            speed = np.maximum(
                speed,
                chain_speed_upper(rows, parents) * (max_deg_per_frame / chain_max_deg_per_frame),
            )
        new_times = [0.0]
        for i in range(1, n):
            need = speed[i] / max_deg_per_frame * dt       # 按当前速度算出"至少要花多久"
            new_times.append(new_times[-1] + max(dt, float(need)))
        new_times = np.asarray(new_times, dtype=float)
        if new_times[-1] <= times[-1] + 1e-9:              # 已经够慢，不用拉长
            break
        count = max(2, int(round(new_times[-1] / dt)) + 1)
        grid = np.linspace(0.0, new_times[-1], count)
        rows = {name: _resample(rows[name], new_times, grid) for name in names}
        # 源帧号也跟着走一遍同样的映射：新时间轴上的每个时刻，对应原来的哪一帧
        src_of = np.interp(grid, new_times, src_of)
        times = grid
        if smooth_window and smooth_window >= 2:
            rows = {name: smooth_rows(rows[name], smooth_window) for name in names}
    return rows, times, src_of


def clip_motion_stats(series, fps, bone_of_interest=None):
    """一个片段的动作统计：用来判"是不是在抽搐"。

    * ``max_speed``：逐帧最大旋转差（度/帧）—— 速度指标；
    * ``max_jerk``：逐帧速度的变化量（度/帧²）—— **抽搐指标**（来回抖动的特征是高 jerk）；
    * ``hold_drift``：静止/保持段里的最大漂移速度 —— 保持一个手势时手不该动。
    """
    worst_speed = 0.0
    worst_speed_bone = None
    worst_jerk = 0.0
    worst_jerk_bone = None
    for name, rows in series.items():
        v = speed_deg(rows)
        if len(v) > 1 and float(v.max()) > worst_speed:
            worst_speed, worst_speed_bone = float(v.max()), name
        if len(v) > 2:
            a = np.abs(np.diff(v))
            if float(a.max()) > worst_jerk:
                worst_jerk, worst_jerk_bone = float(a.max()), name
    return {
        "fps": fps,
        "max_speed_deg_per_frame": round(worst_speed, 3),
        "max_speed_bone": worst_speed_bone,
        "max_jerk_deg_per_frame2": round(worst_jerk, 3),
        "max_jerk_bone": worst_jerk_bone,
    }
