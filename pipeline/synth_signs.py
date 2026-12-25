"""占位手语动作生成器：在没有真人录像时，造出与 extract.py 同构的关键点序列。

**这不是手语。** 它是形状差异明显的占位手势，用来把"关键点 -> 数字人"这条
链路的每一环都跑通、可测：数据格式、静帧首尾、裁切、重定向、Web 端播放、拼接引擎。
真正的手语素材必须来自真人录像（见 pipeline/raw/README.md），
拿到录像后重跑 build_clips.py，Web 端一行都不用改。

两个模式
--------
* 默认（M1）：5 个手写动作 ``我 / 你 / 谢谢 / 学习 / 学校``，用于 M1 的验收；
* ``--library``（M2 任务 2.1）：按 words.py 的 80 词表生成整套占位动作——前 5 个
  仍是手写动作，其余 75 个由 ``procedural_frames()`` 按词的稳定哈希挑一组
  「手型 × 位置 × 运动 × 朝向」，签名唯一就不重样，用来验证**动作库与拼接引擎**
  （80 词的库、8–10 个词的句子能不能连贯打完）。

占位动作的手指屈曲是**常量**，所以不参与手指语义检查（verify_clips.py 会判"未评估"）——
它们本来就不是手语，不该拿手指语义给自己背书。

副产品：每段动作会写一份 ``.truth.json``（手部朝向 / 各指屈曲角的真值），
verify_clips.py 用它来检查"重定向出来的旋转是否忠实于输入关键点"。

用法::

    python synth_signs.py --out keypoints --words 我 你 谢谢 学习 学校
    python synth_signs.py --out keypoints --library                     # M2：80 词占位库
    python synth_signs.py --out keypoints --noise 0.0004 --dropout 0.05   # 抖动/漏检压力测试
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from pathlib import Path

import numpy as np

from voxsign_math import (
    mat_from_axes,
    mat_from_quat,
    quat_angle,
    quat_conj,
    quat_from_mat,
    quat_mul,
    quat_rotate,
    quat_slerp,
    rot_between,
    rot_x,
    unit,
)

# ---------------------------------------------------------------- 相机与投影
FPS = 30
SIZE = (1280, 720)
ASPECT = SIZE[0] / SIZE[1]
CAM = np.array([0.0, 1.30, 1.70])  # three.js 空间，相机在 +Z 侧看向 -Z
FY = 1.4                           # 焦距（以画面高度为单位），约 39 度竖直视场
DEPTH0 = CAM[2]                    # z 的参考深度：髋部所在的平面 z=0


def project(p):
    """three.js 空间点 -> MediaPipe 归一化关键点 [x, y, z]。"""
    p = np.asarray(p, dtype=float)
    depth = max(CAM[2] - p[2], 0.3)
    fx = FY / ASPECT
    u = 0.5 + (p[0] - CAM[0]) * fx / depth
    v = 0.5 - (p[1] - CAM[1]) * FY / depth
    z = (depth - DEPTH0) * fx / DEPTH0
    return [float(u), float(v), float(z)]


# ---------------------------------------------------------------- 手部骨架
# 手型的几何与关节角定义在 handshapes.py（M5 手势修复）：那里按真人手指的关节范围
# 定义「摊平 / 张开 / 握拳 / 食指指 / 拇指 / 半握 ……」，本模块只负责把
# **手型 + 位置 + 朝向** 组合成时间线。
# 原来"一个标量当三个关节"的写法，握拳算下来指尖要在掌心里转 250 度，几何上不成立，
# 数字人做出来就是一抽一抽的一大团。
from handshapes import SHAPE_NAMES, curl_deg, flex_scalar, hand_local_points, shape_joints  # noqa: E402


def mirror_x(points):
    out = np.array(points, dtype=float)
    out[:, 0] *= -1.0
    return out


# ---------------------------------------------------------------- 姿势参数
# 一个姿势 = 手型（shape，见 handshapes）+ 手腕/肘位置 + 手部朝向。
# 朝向用两个轴定死：``y`` 是手指指向，``z`` 是掌心法线；``pitch`` 是额外绕腕部横轴的俯仰。
REST = {
    "R": dict(
        shoulder=(-0.18, 1.42, 0.00),
        elbow=(-0.20, 1.12, 0.02),
        wrist=(-0.17, 0.85, 0.05),
        y=(0.06, -1.0, -0.10),
        z=(1.0, 0.10, 0.0),
        pitch=0.0,
        shape="open",
    ),
    "L": dict(
        shoulder=(0.18, 1.42, 0.00),
        elbow=(0.20, 1.12, 0.02),
        wrist=(0.17, 0.85, 0.05),
        y=(-0.06, -1.0, -0.10),
        z=(-1.0, 0.10, 0.0),
        pitch=0.0,
        shape="open",
    ),
}


def P(t, right=None, left=None):
    """以静止姿势为底，覆盖某只手的若干字段。"""
    sides = {}
    for key, over in (("R", right), ("L", left)):
        base = dict(REST[key])
        for k, v in (over or {}).items():
            base[k] = v
        sides[key] = base
    return {"t": float(t), **sides}


def hold(t0, t1, right=None, left=None):
    """从 t0 保持同一个姿势到 t1：手语的词义在"保持"里，没有保持就只是一道影子。"""
    return [P(t0, right, left), P(t1, right, left)]


# ---------------------------------------------------------------- 手写手势（M5：精确手型）
# 节奏是刻意写的：**静止 →（≥0.3s 到位）→ 保持（≥0.2s）→[第二个动作]→ 回位（≥0.35s）**。
# 一句 8 个词的句子大约 12 秒；再快就成了"糊成一团的影子"，评审看不清手型。
# 手型名见 handshapes.SHAPE_SPECS：point = 食指指、flat = 摊平、palm_up = 掌心向上托、
# thumbup = 竖拇指、lshape = 拇指与食指成 L、cup = 半握、spread = 五指张开。


def _hand(wrist, elbow, y, z, shape, pitch=0.0):
    # 肘往前送（自然感）：手在脸前 / 胸前时，肘如果还贴着身体，小臂就只能竖起来（"鸡翅膀"）。
    # 真人打手语时肘是往前、往外离开躯干的，小臂接近斜向。手比肘更靠前时，把肘往前推一些。
    wrist = np.asarray(wrist, dtype=float)
    elbow = np.asarray(elbow, dtype=float)
    lead = float(wrist[2] - elbow[2])
    if lead > 0:
        elbow = elbow + np.array([0.0, -0.02, min(0.10, lead * 0.5)])
    return dict(wrist=tuple(wrist), elbow=tuple(elbow), y=y, z=z, shape=shape, pitch=pitch)


def tl_wo():
    """我：右手食指指，指肚点向自己胸口。"""
    reach = _hand(
        wrist=(-0.11, 1.21, 0.20),
        elbow=(-0.31, 1.19, 0.16),
        y=(0.57, 0.21, -0.79),
        z=(-0.35, 0.90, 0.25),
        shape="point",
    )
    return [P(0.0)] + hold(0.46, 0.88, right=reach) + [P(1.38)]


def tl_ni():
    """你：右手食指指，指向对方。"""
    reach = _hand(
        wrist=(-0.12, 1.30, 0.28),
        elbow=(-0.30, 1.27, 0.18),
        y=(0.12, 0.06, 0.99),
        z=(-0.30, 0.94, 0.10),
        shape="point",
    )
    return [P(0.0)] + hold(0.38, 0.72, right=reach) + [P(1.30)]


def tl_xiexie():
    """谢谢：右手摊平、掌心向前，向下弯两下（谢意在手型与重复里）。"""
    up = _hand(
        wrist=(-0.16, 1.22, 0.32),
        elbow=(-0.30, 1.18, 0.16),
        y=(0.14, 0.86, 0.49),
        z=(0.20, 0.15, 0.97),
        shape="flat",
    )
    down = dict(up, wrist=(-0.15, 1.05, 0.34), elbow=(-0.30, 1.10, 0.16))
    return (
        [P(0.0)]
        + hold(0.36, 0.52, right=up)
        + hold(0.72, 0.84, right=down)
        + hold(1.02, 1.14, right=up)
        + hold(1.34, 1.44, right=down)
        + [P(1.85)]
    )


def tl_xuexi():
    """学习：左手摊平当"书"，右手在上方从张开收成半握，像把知识抓起来。"""
    book = _hand(
        wrist=(0.10, 1.02, 0.30),
        elbow=(0.29, 1.16, 0.12),
        y=(-0.55, 0.05, 0.83),
        z=(0.05, 0.98, 0.15),
        shape="flat",
    )
    grab_open = _hand(
        wrist=(0.00, 1.06, 0.30),
        elbow=(-0.26, 1.13, 0.10),
        y=(-0.35, 0.25, 0.90),
        z=(0.15, 0.95, 0.25),
        shape="open",
    )
    grab_close = dict(grab_open, wrist=(-0.06, 1.26, 0.30), elbow=(-0.28, 1.23, 0.14), shape="cup")
    return (
        [P(0.0)]
        + hold(0.34, 0.52, right=grab_open, left=book)
        + hold(0.78, 1.02, right=grab_close, left=book)
        + [P(1.45)]
    )


def tl_xuexiao():
    """学校：两手在胸前摊平、掌心相对，再向两侧分开。"""

    def pair(spread):
        return dict(
            right=_hand(
                wrist=(-spread, 1.24, 0.26),
                elbow=(-0.28, 1.19, 0.12),
                y=(0.10, 0.97, 0.20),
                z=(0.97, 0.05, 0.20),
                shape="flat",
            ),
            left=_hand(
                wrist=(spread, 1.24, 0.26),
                elbow=(0.28, 1.19, 0.12),
                y=(-0.10, 0.97, 0.20),
                z=(-0.97, 0.05, 0.20),
                shape="flat",
            ),
        )

    near = pair(0.10)
    far = pair(0.30)
    return [P(0.0)] + hold(0.38, 0.56, **near) + hold(0.86, 1.16, **far) + [P(1.55)]


def tl_laoshi():
    """老师：右手拇指与食指成 L 形放在嘴前，向前点两下（约定打法）。"""
    at_mouth = _hand(
        wrist=(-0.10, 1.34, 0.30),
        elbow=(-0.30, 1.22, 0.12),
        y=(0.20, 0.42, 0.88),
        z=(0.10, 0.90, 0.42),
        shape="lshape",
    )
    forward = dict(at_mouth, wrist=(-0.12, 1.28, 0.40), elbow=(-0.30, 1.20, 0.16))
    return (
        [P(0.0)]
        + hold(0.38, 0.54, right=at_mouth)
        + hold(0.72, 0.84, right=forward)
        + hold(1.02, 1.16, right=at_mouth)
        + [P(1.55)]
    )


def tl_xuesheng():
    """学生：右手食指在额前点一下（"学"），再摊掌向前推出（"人"）——约定打法。"""
    point = _hand(
        wrist=(-0.10, 1.36, 0.26),
        elbow=(-0.30, 1.24, 0.10),
        y=(0.10, 0.60, 0.79),
        z=(0.10, 0.82, 0.56),
        shape="point",
    )
    push = _hand(
        wrist=(-0.06, 1.18, 0.42),
        elbow=(-0.28, 1.16, 0.12),
        y=(0.05, 0.55, 0.83),
        z=(0.05, 0.98, 0.18),
        shape="flat",
    )
    return [P(0.0)] + hold(0.36, 0.56, right=point) + hold(0.84, 1.10, right=push) + [P(1.50)]


def tl_budong():
    """不懂：右手摊平、掌心向上在胸前左右摆两下（"没有 / 不清楚"）。"""
    center = _hand(
        wrist=(-0.06, 1.16, 0.32),
        elbow=(-0.28, 1.14, 0.10),
        y=(0.05, 0.35, 0.94),
        z=(0.0, 0.97, 0.20),
        shape="palm_up",
    )
    left_swing = dict(center, wrist=(-0.22, 1.18, 0.30))
    right_swing = dict(center, wrist=(0.08, 1.14, 0.32))
    return (
        [P(0.0)]
        + hold(0.36, 0.50, right=center)
        + hold(0.68, 0.78, right=left_swing)
        + hold(0.94, 1.04, right=right_swing)
        + [P(1.42)]
    )


def tl_wenti():
    """问题：右手食指指在胸前画一个小小的问号（两个点 + 一道弧）。"""
    a = _hand(
        wrist=(-0.14, 1.30, 0.30),
        elbow=(-0.32, 1.22, 0.14),
        y=(0.30, 0.35, 0.89),
        z=(0.10, 0.92, 0.38),
        shape="point",
    )
    b = dict(a, wrist=(0.02, 1.24, 0.32), y=(0.55, 0.10, 0.83))
    c = dict(a, wrist=(-0.10, 1.12, 0.30), y=(0.28, -0.45, 0.85))
    return [P(0.0)] + hold(0.36, 0.54, right=a) + hold(0.72, 0.88, right=b) + hold(1.02, 1.18, right=c) + [P(1.60)]


def tl_zaijian():
    """再见：右手自然张开举到肩前，左右摆两下。"""
    up = _hand(
        wrist=(-0.20, 1.34, 0.26),
        elbow=(-0.34, 1.24, 0.10),
        y=(0.25, 0.94, 0.22),
        z=(0.30, 0.20, 0.93),
        shape="open",
    )
    left = dict(up, wrist=(-0.30, 1.36, 0.24), y=(0.05, 0.97, 0.24))
    right = dict(up, wrist=(-0.10, 1.32, 0.28), y=(0.40, 0.90, 0.18))
    return (
        [P(0.0)]
        + hold(0.36, 0.50, right=up)
        + hold(0.66, 0.80, right=left)
        + hold(0.96, 1.10, right=right)
        + [P(1.50)]
    )


def tl_hao():
    """好：右手竖起拇指，在胸前向上举一下。"""
    up = _hand(
        wrist=(-0.12, 1.20, 0.30),
        elbow=(-0.30, 1.16, 0.12),
        y=(0.10, 0.95, 0.30),
        z=(0.15, 0.25, 0.95),
        shape="thumbup",
    )
    higher = dict(up, wrist=(-0.12, 1.34, 0.30), elbow=(-0.30, 1.22, 0.12))
    return [P(0.0)] + hold(0.36, 0.54, right=up) + hold(0.80, 1.00, right=higher) + [P(1.38)]


# 手写词的节奏整体放慢 1.2 倍：上面每个词的时刻是按"看起来自然"写的，
# 但换算成"每帧转多少度"还是偏快。放慢一点，手型在保持段里看得清，
# 世界空间速度也就落在真人手语的范围内（30fps 下 13-20 度/帧）。
SLOWDOWN = 1.2


def _slowed(factory, factor=SLOWDOWN):
    def make():
        return [dict(frame, t=frame["t"] * factor) for frame in factory()]

    return make


WORDS = {
    "我": tl_wo,
    "你": tl_ni,
    "谢谢": tl_xiexie,
    "学习": tl_xuexi,
    "学校": tl_xuexiao,
    "老师": tl_laoshi,
    "学生": tl_xuesheng,
    "不懂": tl_budong,
    "问题": tl_wenti,
    "再见": tl_zaijian,
    "好": tl_hao,
}

# ---------------------------------------------------------------- M2：80 词占位库
# 动作库要能扩到 80 个词，但真人素材一时凑不齐，所以先造一套**签名互不重复**的占位动作，
# 让"库 + 拼接引擎"能在一句话里被真实验证（而不是只测 5 个词）。
# 每个词的稳定哈希决定「手型 × 位置 × 运动 × 朝向」四件事；哈希撞车就换一个种子重挑，
# 直到签名唯一——这样 80 个词两两不会长成一样，verify_clips.py 的区分度检查才有意义。

# 手腕在胸前区域的落点（three.js 空间；这里是**右手**的坐标，左手沿 x 镜像）
SPOTS = {
    "center": (-0.02, 1.16, 0.30),
    "high": (-0.05, 1.34, 0.28),
    "low": (-0.04, 0.98, 0.32),
    "left": (0.24, 1.14, 0.28),
    "right": (-0.26, 1.12, 0.26),
    "side": (-0.34, 1.06, 0.18),
    "front": (-0.10, 1.20, 0.44),
}

# 手型直接用 handshapes 的关节角表（上面 import 的 SHAPE_NAMES）：
# 占位动作的手指屈曲是**常量**（一个词一个手型），所以不参与手指语义检查，
# verify_clips.py 会判"未评估"——它们本来就不是手语，不该拿手指语义给自己背书。

MOVEMENTS = ("hold", "vsweep", "hsweep", "circle", "double", "push", "wipe")
HANDS = ("right", "left", "both")
YAW_CHOICES = (-24.0, -12.0, 0.0, 12.0, 24.0)    # 桧/尺偏（真人约 ±25°）
PITCH_CHOICES = (-35.0, -18.0, 0.0, 18.0, 35.0)  # 腕屈伸（真人约 ±75°，但与侧偏合成锥角 ≤ 60°）
ROLL_CHOICES = (-45.0, 0.0, 45.0)                # 绕携带基准的掌心翻滚（无前臂旋前/旋后通道，≤ ±60°）


def _hand_axes(yaw_deg, pitch_deg, roll_deg):
    """(手指指向, 掌心法线)：用 yaw/pitch/roll 定死手部朝向，手型之间才拉得开。"""
    yaw, pitch, roll = np.radians(yaw_deg), np.radians(pitch_deg), np.radians(roll_deg)
    y = np.array([np.cos(pitch) * np.sin(yaw), np.sin(pitch), np.cos(pitch) * np.cos(yaw)])
    ref = np.cross(y, np.array([0.0, 1.0, 0.0]))
    if float(np.linalg.norm(ref)) < 1e-6:
        ref = np.cross(y, np.array([1.0, 0.0, 0.0]))
    ref = unit(ref)
    z = unit(ref * np.cos(roll) + np.cross(y, ref) * np.sin(roll))
    return tuple(y), tuple(z)


# 双手词：两只手腕各留在本侧，与身体中线至少隔这么远（手腕宽约 8cm；取 12cm 时五指张开的词指尖仍会相碰）。
# 不隔的话，落点在中线附近的 spot（center/high/low）镜像后两手会叠在一起、小臂交叉成 X。
BOTH_HAND_GAP = 0.15


def _over(spot, yaw, pitch, roll, shape, dz=0.0, min_abs_x=None):
    """一只**右手**在指定位置/朝向下的一帧覆盖项（供 P() 使用）。

    M-手势修复：朝向不再按**世界系**挑（世界系角与肘位无关，量出来腕锥 90°+、
    掌心翻滚 170°，数字人上就是腕关节被拧断），改成**相对小臂**：

    1. 先按 _natural_arm 从肩/腕反解出自然肘位，得到小臂方向 f；
    2. 手指指向从 f 出发：pitch 绕腕部横轴（屈伸）、yaw 绕掌心法线（桧/尺偏）；
    3. 掌心法线从「携带基准」（静止掌心随小臂刚体转过来）出发，绕手指轴偏 roll。

    这样腕锥角 ≈ |pitch|+|yaw|、掌心翻滚 ≈ |roll|，构造上就在解剖范围内，
    resolve() 的限位只剩保险丝的作用。掌心翻滚的零位是携带基准而不是世界系——
    真人翻掌靠前臂旋前/旋后，重定向骨架没有这个通道，偏离携带基准超过 60° 的
    掌心朝向在本骨架上本来就做不出来。
    """
    wrist0 = np.asarray(SPOTS[spot], dtype=float) + np.array([0.0, 0.0, float(dz)])
    if min_abs_x is not None:
        # 右手在 x<0 一侧：越过（或贴近）中线的落点推回本侧
        wrist0 = wrist0.copy()
        wrist0[0] = -max(abs(float(wrist0[0])), float(min_abs_x))
    shoulder = np.array([-0.18, 1.42, 0.00])
    elbow_seed = (shoulder + wrist0) / 2 + np.array([-0.16, -0.08, 0.10])
    elbow, wrist = _natural_arm("R", tuple(shoulder), tuple(elbow_seed), tuple(wrist0))
    elbow = np.asarray(elbow, dtype=float)
    wrist = np.asarray(wrist, dtype=float)
    f = unit(wrist - elbow)
    rest = REST["R"]
    carry = rot_between(unit(np.subtract(rest["wrist"], rest["elbow"])), f)
    z_base = quat_rotate(carry, unit(np.asarray(rest["z"], dtype=float)))
    z_base = z_base - f * float(np.dot(z_base, f))
    if float(np.linalg.norm(z_base)) < 1e-6:
        z_base = np.cross(f, np.array([0.0, 1.0, 0.0]))
        if float(np.linalg.norm(z_base)) < 1e-6:
            z_base = np.cross(f, np.array([1.0, 0.0, 0.0]))
    z_base = unit(z_base)
    x_base = unit(np.cross(f, z_base))
    yaw_r, pitch_r, roll_r = np.radians(yaw), np.radians(pitch), np.radians(roll)
    # 屈伸（绕 x_base）再侧偏（绕 z_base）：合成锥角 = |pitch| + |yaw|
    y = f * np.cos(pitch_r) + np.cross(x_base, f) * np.sin(pitch_r)
    y = unit(y * np.cos(yaw_r) + np.cross(z_base, y) * np.sin(yaw_r))
    # 掌心翻滚：绕手指轴偏离携带基准
    z = z_base * np.cos(roll_r) + np.cross(y, z_base) * np.sin(roll_r)
    z = unit(z - y * float(np.dot(z, y)))
    # arm="natural"：肘/腕已经是 _natural_arm 的结果，resolve() 不要再过一遍
    # （CHEST_LIFT 不幂等，过两遍手腕会被收两次）
    return dict(wrist=tuple(wrist), elbow=tuple(elbow), y=tuple(y), z=tuple(z), shape=shape, arm="natural")


def _mirror(over):
    """右手的一帧 -> 左手（沿 x 镜像，掌心法线跟着翻）。"""
    out = dict(
        wrist=(-over["wrist"][0], over["wrist"][1], over["wrist"][2]),
        elbow=(-over["elbow"][0], over["elbow"][1], over["elbow"][2]),
        y=(-over["y"][0], over["y"][1], over["y"][2]),
        z=(-over["z"][0], over["z"][1], over["z"][2]),
        shape=over["shape"],
    )
    if over.get("arm"):
        out["arm"] = over["arm"]
    return out


def _gap(plan):
    """双手词的两手最小中线距离；单手词不限。"""
    return BOTH_HAND_GAP if plan["hand"] == "both" else None


def _movement_specs(movement, yaw, pitch, roll, spot):
    """动作主体：[(相对时刻 0–1, yaw, pitch, roll, 落点, z 偏移)]。

    M5 修：起手从 0.15 挪到 0.32、收势从 0.85 挪到 0.78 —— 原来"静止→第一个关键姿势"
    只占 0.8s 的 15%（约 0.12s），手掌要在这段时间里翻 150 度，实测 55-60 度/帧，
    数字人看着就是在抽。现在每一段的朝向变化都控制在 40 度以内。
    """
    if movement == "hold":
        return [(0.32, yaw, pitch, roll, spot, 0.0), (0.78, yaw, pitch, roll, spot, 0.0)]
    if movement == "vsweep":
        return [(0.32, yaw, pitch - 18.0, roll, spot, 0.0), (0.78, yaw, pitch + 22.0, roll, spot, 0.0)]
    if movement == "hsweep":
        return [(0.32, yaw - 20.0, pitch, roll, spot, 0.0), (0.78, yaw + 20.0, pitch, roll, spot, 0.0)]
    if movement == "circle":
        return [
            (0.32, yaw - 16.0, pitch - 8.0, roll, spot, 0.0),
            (0.50, yaw + 10.0, pitch + 10.0, roll + 20.0, spot, 0.02),
            (0.68, yaw + 22.0, pitch - 10.0, roll - 20.0, spot, 0.0),
            (0.82, yaw - 6.0, pitch + 6.0, roll, spot, 0.0),
        ]
    if movement == "double":
        return [
            (0.36, yaw + 14.0, pitch + 14.0, roll, spot, 0.04),
            (0.52, yaw - 6.0, pitch - 6.0, roll, spot, 0.0),
            (0.68, yaw + 14.0, pitch + 14.0, roll, spot, 0.04),
            (0.82, yaw, pitch, roll, spot, 0.0),
        ]
    if movement == "push":
        return [(0.34, yaw, pitch, roll, spot, 0.0), (0.78, yaw - 8.0, pitch, roll, spot, 0.12)]
    if movement == "wipe":
        return [(0.34, yaw + 10.0, pitch, roll - 30.0, spot, 0.0), (0.78, yaw - 10.0, pitch, roll + 30.0, spot, 0.0)]
    raise ValueError(f"未知动作：{movement}")


def _anatomy_ok(plan, margin_deg=5.0):
    """解剖校验：这个 plan 的每个关键姿势都不超腕锥/掌心限位，限位函数才不用出手。

    没有它，生成器会挑出「右手伸到身体左侧」这类本身违反解剖的组合——
    腕锥角 90 度、掌心翻滚 170 度——resolve() 的限位把所有超限姿势都压到同一个
    锥面上，两个不同的词（如 原子/请）做完限位就长得一样了，签名查重防不住这种
    「编排各异、限位后重合」的碰撞。所以校验放在挑参数这一步：不合格直接换
    下一组哈希。限位函数留着当保险丝（真人素材/手写手势仍可能超限）。
    """
    for _t, yaw, pitch, roll, spot, dz in _movement_specs(
        plan["movement"], plan["yaw"], plan["pitch"], plan["roll"], plan["spot"]
    ):
        over = _over(spot, yaw, pitch, roll, plan["shape"], dz, _gap(plan))
        if plan["hand"] == "left":
            over = _mirror(over)
        side = "L" if plan["hand"] == "left" else "R"
        rest = REST[side]
        # _over 已按 _natural_arm 反解过肘位（并标了 arm="natural"），直接用最终值量角度；
        # 再过一遍 _natural_arm 会把 CHEST_LIFT 收两次，量出来的不是真实姿态。
        elbow = np.asarray(over["elbow"], dtype=float)
        wrist = np.asarray(over["wrist"], dtype=float)
        y = unit(np.asarray(over["y"], dtype=float))
        # 腕锥：手指指向与小臂夹角（人体约 75 度，留 margin）
        f = unit(wrist - elbow)
        cone = float(np.degrees(np.arccos(np.clip(np.dot(f, y), -1.0, 1.0))))
        if cone > WRIST_MAX_DEG - margin_deg:
            return False
        # 掌心翻滚：掌心法线相对「搬运基准」（小臂从静止转到当前所带着的掌心）的夹角
        carry = rot_between(
            unit(np.asarray(rest["wrist"], dtype=float) - np.asarray(rest["elbow"], dtype=float)), f
        )
        z_carry = quat_rotate(carry, unit(np.asarray(rest["z"], dtype=float)))
        z_carry = z_carry - y * float(np.dot(z_carry, y))
        if float(np.linalg.norm(z_carry)) < 1e-6:
            continue
        z_carry = unit(z_carry)
        z_auth = np.asarray(over["z"], dtype=float)
        z_auth = unit(z_auth - y * float(np.dot(z_auth, y)))
        roll_now = float(np.degrees(np.arccos(np.clip(np.dot(z_carry, z_auth), -1.0, 1.0))))
        if roll_now > PALM_MAX_DEG - margin_deg:
            return False
    return True


def _plan_peak_pose(plan):
    """峰值姿势签名：直接跑 retarget 管线，与 verify_clips 的度量逐位一致。

    编排层的近似度量（resolve 空间的全局差值四元数）与 verify 在重定向片段上量
    出来的数对不上（实测 下午/错 代理 32.7°、verify 13.7°——局部差值四元数经过
    父骨骼共轭、限速重采样后峰值帧也会挪位）。所以这里把候选 plan 直接喂给
    build_word + retarget.build_clip（与 build_clips --library 完全同参数），
    在产出的片段上取峰值帧的 36 根骨骼四元数当签名——查重判的就是验收量的。
    """
    import argparse

    import retarget

    rng = np.random.default_rng(7)
    kp, _truth = build_word("_dedup_", lambda p=plan: procedural_frames(p), rng, 0.0, 0.0)
    ns = argparse.Namespace(
        rest_frames=8, smooth=1, pad=0.08, trim_deg=2.5, trim_ratio=0.06,
        trim=True, normalize_duration=0.0, max_deg_per_frame=16.0,
        chain_max_deg_per_frame=24.0, limit_smooth=3,
    )
    clip = retarget.build_clip(kp, "_dedup_", ns)
    names = sorted(clip["frames"][0]["bones"])
    series = {name: [np.asarray(f["bones"][name], dtype=float) for f in clip["frames"]] for name in names}
    # 峰值帧 = 离首帧偏得最远的那一帧（与 verify_clips.peak_pose 同式）
    best, best_i = -1.0, 0
    for i in range(len(clip["frames"])):
        m = max(float(np.degrees(quat_angle(series[name][0], series[name][i]))) for name in names)
        if m > best:
            best, best_i = m, i
    return {name: series[name][best_i] for name in names}


def _peak_pose_diff(a, b):
    """两个峰值姿势签名的差异（度）：共享骨骼四元数夹角的最大值（与 verify 同式）。"""
    shared = [name for name in a if name in b]
    if not shared:
        return 999.0
    return max(float(np.degrees(quat_angle(a[name], b[name]))) for name in shared)


# 词间峰值姿势差异下限（度）。verify_clips 的判据是 15°；_plan_peak_pose 跑的是
# 同一条 retarget 管线、同一个峰值帧选法，度量逐位一致，只需 1° 余量挡四舍五入。
MIN_PEAK_DIFF = 16.0


def procedural_plan(word, used, peaks=None):
    """按词的稳定哈希挑一组互不重复的占位动作参数（同一句话每次生成结果一致）。

    两道查重：
    * 签名（手 / 落点 / 手型 / yaw / pitch / roll）互不重复——参数层面不重样；
    * 峰值姿势差异 ≥ MIN_PEAK_DIFF——签名不同不代表**看起来**不同（实测 下午/错
      签名不同但峰值姿势只差 13.7°），verify_clips 的区分度判据在生成时就满足。
    """
    for attempt in range(256):
        rng = random.Random(hashlib.sha1(f"{word}|{attempt}".encode("utf-8")).hexdigest())
        plan = dict(
            hand=rng.choice(HANDS),
            movement=rng.choice(MOVEMENTS),
            shape=rng.choice(SHAPE_NAMES),
            spot=rng.choice(sorted(SPOTS)),
            yaw=rng.choice(YAW_CHOICES),
            pitch=rng.choice(PITCH_CHOICES),
            roll=rng.choice(ROLL_CHOICES),
        )
        if not _anatomy_ok(plan):
            continue
        signature = (plan["hand"], plan["shape"], plan["spot"], plan["yaw"], plan["pitch"], plan["roll"])
        if signature in used:
            continue
        if peaks is not None:
            pose = _plan_peak_pose(plan)
            if any(_peak_pose_diff(pose, prev) < MIN_PEAK_DIFF for prev in peaks.values()):
                continue
            used.add(signature)
            plan["signature"] = signature
            peaks[word] = pose
            return plan
        used.add(signature)
        plan["signature"] = signature
        return plan
    raise RuntimeError(f"占位动作的签名空间用尽：{word}")


def procedural_frames(plan, duration=1.9):
    """把参数变成关键帧时间线：前后各留静止，动作主体在中间。

    时长比 M2 的 1.45s 长：M5 把动作幅度收小、起手放慢，同一个词要 1.7s 左右才不显抽。
    真人素材不受这个影响（那是录像本身的节奏）。
    """
    start = 0.55
    span = duration - start - 0.30
    frames = [P(0.0)]
    for t, yaw, pitch, roll, spot, dz in _movement_specs(
        plan["movement"], plan["yaw"], plan["pitch"], plan["roll"], plan["spot"]
    ):
        over = _over(spot, yaw, pitch, roll, plan["shape"], dz, _gap(plan))
        right = over if plan["hand"] in ("right", "both") else None
        left = _mirror(over) if plan["hand"] in ("left", "both") else None
        frames.append(P(start + span * t, right=right, left=left))
    frames.append(P(duration))
    return frames


def library_factories(with_plans=False):
    """M2 的 80 词占位库：M1 的 5 个手写词保持原样，其余按词表程序生成。"""
    import words as word_module

    used = set()
    peaks = {}  # 词 -> 峰值姿势签名（区分度查重，见 _plan_peak_pose）
    out = {}
    plans = {}
    for item in word_module.word_bank():
        word = item["word"]
        if word in WORDS:
            out[word] = _slowed(WORDS[word])
            continue
        plan = procedural_plan(word, used, peaks)
        plans[word] = plan
        out[word] = (lambda p=plan: procedural_frames(p))
    return (out, plans) if with_plans else out


HEAD_STILL = 0.5  # 动作前后各留 0.5 秒静止（TASKS.md 任务 1.1 的录制规范）
TEMPO = 0.7      # 整条时间线的压缩比：原时间预算按"评审逐词看清手型"定（单词约 1.8–2.5 秒），
                 # 而真人打手语约每秒 1 个词。压缩后单词约 1.2–1.7 秒（含起手），句子约每词 0.9–1.4 秒。


# 到位过冲（M-自然感）：真人做手势不会恰好停在目标姿势上，会冲过一点点再落回来。
# 这里把 smoothstep 的插值参数在中段略微抬过 1（峰值约 +6% 位移），落回 1 的那一段就是回弹。
# 位置（线性 mix）与旋转（quat_slerp）对 t>1 都是线性/球面外推，下游不用改；
# 过冲带来的额外速度由 build_clips 的限速（16 度/帧）兜底。
OVERSHOOT = 0.15
# 跟随与弧线（自然感）：真人的手臂先动、手腕朝向慢半拍跟上；手腕轨迹也不是直线而是微弧。
ORI_LAG = 0.06    # 手部朝向相对手腕位置的延迟（秒）
ARC = 0.06        # 弧线鼓起 = 路径长度 × 这个比例


def ease(t):
    s = t * t * (3.0 - 2.0 * t)
    return s + OVERSHOOT * float(np.sin(np.pi * s)) * (1.0 - s)


def _arc_wrist(pa, pb, k):
    """手腕沿微弧插值：鼓起方向取与路径垂直、指向身体外侧的水平方向（退化时向前）。"""
    pa = np.asarray(pa, dtype=float)
    pb = np.asarray(pb, dtype=float)
    straight = pa * (1 - k) + pb * k
    d = pb - pa
    dist = float(np.linalg.norm(d))
    if dist < 1e-6:
        return straight
    n = np.array([-d[2], 0.0, d[0]])
    if float(np.linalg.norm(n)) < 1e-6:
        return straight + np.array([0.0, 0.0, 1.0]) * dist * ARC * float(np.sin(np.pi * k))
    mid = (pa + pb) / 2
    if float(np.dot(n, mid)) < 0:
        n = -n
    n = unit(n)
    return straight + n * dist * ARC * float(np.sin(np.pi * k))


# 手臂骨骼长度（按 REST 量：肩→肘 0.30，肘→腕 0.27）；手语区：手腕最低抬到肩高的一半位置
UPPER_LEN = float(np.linalg.norm(np.subtract(REST["R"]["elbow"], REST["R"]["shoulder"])))
FOREARM_LEN = float(np.linalg.norm(np.subtract(REST["R"]["wrist"], REST["R"]["elbow"])))
SHOULDER_Y = REST["R"]["shoulder"][1]
CHEST_LIFT = 0.5


def _natural_arm(side, shoulder, elbow, wrist):
    """把一只手摆成真人的样子。

    * 手腕：低于肩的，按 CHEST_LIFT 往上收，落进胸前手语区（真人打手语手在胸口前，不在肚子前）；
      过高够不着时把手往回收一点，不让手臂被拉长。
    * 肘：不再由每个词各写各的，而是按上臂 / 小臂的真实长度从肩和腕反解出来，
      并让它落在"向下、略向外、略向后"的那一侧——肘在手腕下方、贴着肋骨，
      这就是真人托着小臂打手语的姿态（肘比肩还靠外 = 鸡翅膀，是之前最不自然的一处）。
    """
    shoulder = np.asarray(shoulder, dtype=float)
    wrist = np.asarray(wrist, dtype=float)
    if wrist[1] < SHOULDER_Y:
        wrist = wrist.copy()
        wrist[1] = SHOULDER_Y - (SHOULDER_Y - wrist[1]) * CHEST_LIFT
    reach = wrist - shoulder
    dist = float(np.linalg.norm(reach))
    if dist < 1e-6:
        return elbow, tuple(wrist)
    dist = min(dist, (UPPER_LEN + FOREARM_LEN) * 0.98)
    u = reach / float(np.linalg.norm(reach))
    wrist = shoulder + u * dist
    a = (UPPER_LEN ** 2 - FOREARM_LEN ** 2 + dist ** 2) / (2 * dist)
    h = float(np.sqrt(max(UPPER_LEN ** 2 - a ** 2, 0.0)))
    pole = np.array([-0.35 if side == "R" else 0.35, -1.0, -0.15])
    pole = pole - u * float(np.dot(pole, u))
    if np.linalg.norm(pole) < 1e-6:
        pole = np.array([-1.0 if side == "R" else 1.0, 0.0, 0.0])
    pole = pole / float(np.linalg.norm(pole))
    return tuple(shoulder + u * a + pole * h), tuple(wrist)


# 手腕解剖学约束（M-手势修复）：真人手腕只有屈伸（约 ±75°）与桡/尺偏（约 ±25°），
# **不能**绕小臂轴拧、更不能整体折过去。占位动作的朝向（yaw/pitch/roll）是按**世界系**挑的，
# 与肘位无关，量出来 35/80 个词的手指指向与小臂夹角超过 75°、最坏 144°——
# 数字人上就是"手腕折断"的样子（重定向忠实还原关键点，不做任何关节限位）。
# 这里在 resolve() 里把手指指向夹进"以小臂为轴、半角 WRIST_MAX_DEG 的圆锥"里：
# 超出的沿最小旋转拉回锥面，掌心法线由 mat_from_axes 对新 y 正交化，自然保持。
WRIST_MAX_DEG = 65.0

# 掌心翻滚约束：掌心法线相对"搬运基准"（静止掌心跟着小臂刚体转过去的位置）的偏角上限。
# 真人翻掌 180° 靠的是前臂旋前/旋后，而重定向骨架里没有前臂旋转通道（lowerArm 只跟肘→腕方向），
# 掌心大翻转会全部压在腕上——静止掌心朝外、动作要求掌心朝内的词，中途就是"拧麻花"。
# 夹到 PALM_MAX_DEG 内：腕 + 腕骨能吃下的幅度，剩下的翻掌重定向阶段不做。
PALM_MAX_DEG = 60.0


def _constrain_wrist(elbow, wrist, y_dir):
    """手指指向与小臂的夹角超过 WRIST_MAX_DEG 时，沿最小旋转拉回锥面。"""
    f = unit(np.asarray(wrist, dtype=float) - np.asarray(elbow, dtype=float))
    y = unit(np.asarray(y_dir, dtype=float))
    cosang = float(np.clip(np.dot(f, y), -1.0, 1.0))
    excess = float(np.degrees(np.arccos(cosang)) - WRIST_MAX_DEG)
    if excess <= 0.0:
        return tuple(y)
    axis = np.cross(y, f)
    if float(np.linalg.norm(axis)) < 1e-6:   # 几乎反向：任意取一根垂直轴
        axis = np.cross(y, np.array([0.0, 0.0, 1.0]))
        if float(np.linalg.norm(axis)) < 1e-6:
            axis = np.cross(y, np.array([0.0, 1.0, 0.0]))
    axis = unit(axis)
    # Rodrigues：绕 axis 转 excess 度，y 朝 f 方向落到锥面上
    c, s = np.cos(np.radians(excess)), np.sin(np.radians(excess))
    y = y * c + np.cross(axis, y) * s + axis * float(np.dot(axis, y)) * (1.0 - c)
    return tuple(unit(y))


# 手腕跟随（M-手势修复）：插值不再把手的朝向按世界系 slerp（那公与肘腕位置各自插值，
# 大搬运时两条路径不同步，中途手腕相对小臂能拧出 120°，再见 t=0.7 实测），
# 也不再挂固定参考轴的小臂系（小臂扫过参考轴时参考面翻转 180°，实测帧间跳变 150°）。
# 改成逐段"刚体搬运 + 腕部 slerp"（见 params_at）：
#   rot(t) = rot_between(f_a, f(t)) · slerp(R_a, rot_between(f_a,f_b)⁻¹·R_b)
# 搬运部分把静止手型刚体跟着小臂转过去，腕部只做两端点之间的小幅 slerp——
# 真人抬手时手腕相对小臂不动，正是这个行为。两端点精确等于关键帧姿势。


def _clamp_palm(side, elbow, wrist, y, z):
    """掌心法线相对搬运基准的翻滚夹角（绕手指轴，±PALM_MAX_DEG）。"""
    y = unit(np.asarray(y, dtype=float))
    rest = REST[side]
    f_rest = unit(np.asarray(rest["wrist"]) - np.asarray(rest["elbow"]))
    f_now = unit(np.asarray(wrist) - np.asarray(elbow))
    carry = rot_between(f_rest, f_now)
    # 搬运基准掌心：静止掌心跟着小臂刚体转过去；再正交化到当前手指轴上
    z_carry = quat_rotate(carry, unit(np.asarray(rest["z"], dtype=float)))
    z_carry = z_carry - y * float(np.dot(z_carry, y))
    if float(np.linalg.norm(z_carry)) < 1e-6:
        return z
    z_carry = unit(z_carry)
    z_auth = np.asarray(z, dtype=float)
    z_auth = unit(z_auth - y * float(np.dot(z_auth, y)))
    cosang = float(np.clip(np.dot(z_carry, z_auth), -1.0, 1.0))
    ang = float(np.degrees(np.arccos(cosang)))
    if ang <= PALM_MAX_DEG:
        return tuple(z_auth)
    excess = ang - PALM_MAX_DEG
    axis = unit(np.cross(z_auth, z_carry))  # 绕手指轴把掌心转回限位锥面（朝 z_carry 方向）
    c, s = np.cos(np.radians(excess)), np.sin(np.radians(excess))
    return tuple(unit(z_auth * c + np.cross(axis, z_auth) * s))


def resolve(frame):
    """把关键帧解析成可直接插值的参数（旋转矩阵 + 位置 + 关节角）。"""
    out = {"t": float(frame["t"])}
    for side in ("R", "L"):
        p = frame[side]
        elbow, wrist = p["elbow"], p["wrist"]
        # pitch（绕腕部横轴的俯仰）是手指指向的一部分，先并入再夹角——
        # 之后叠会把手指又顶出锥面（实测 30/80 个词仍超 75°）
        y_dir = np.asarray(p["y"], dtype=float)
        pitch = float(p.get("pitch", 0.0) or 0.0)
        if pitch:
            y_dir = rot_x(pitch) @ y_dir
        if tuple(wrist) != tuple(REST[side]["wrist"]):   # 静止姿势不动，只整动手语中的手
            # arm="natural"（程序生成的姿势）的肘/腕已经是 _natural_arm 的结果，
            # 不再过一遍——CHEST_LIFT 不幂等，过两遍手腕会被收两次。
            if p.get("arm") != "natural":
                elbow, wrist = _natural_arm(side, p["shoulder"], elbow, wrist)
            y_dir = _constrain_wrist(elbow, wrist, y_dir)
            z_dir = _clamp_palm(side, elbow, wrist, y_dir, p["z"])
        else:
            z_dir = p["z"]
        out[side] = dict(
            shoulder=tuple(p["shoulder"]),
            elbow=elbow,
            wrist=wrist,
            rot=mat_from_axes(y_dir, z_dir),
            joints=shape_joints(p["shape"]),
            shape=p["shape"],
        )
    return out


def params_at(frames, t):
    """逐关节插值：两端的分量数可能不同（外展角可省写），少的一侧按 0 补。"""
    def mix(a, b, k):
        n = max(len(a), len(b))
        av = tuple(a) + (0.0,) * (n - len(a))
        bv = tuple(b) + (0.0,) * (n - len(b))
        return tuple(av[i] * (1 - k) + bv[i] * k for i in range(n))

    if t <= frames[0]["t"]:
        return frames[0]
    if t >= frames[-1]["t"]:
        return frames[-1]
    for a, b in zip(frames, frames[1:]):
        if a["t"] <= t <= b["t"]:
            span = max(b["t"] - a["t"], 1e-6)
            x = (t - a["t"]) / span
            k = ease(x)
            # 朝向比位置慢半拍：延迟在两端归零（关键帧处朝向仍精确到位，段交界才不会跳）
            # 朝向比位置慢半拍：延迟在两端归零（关键帧处朝向仍精确到位，段交界才不会跳）。
            # 占比封顶 0.15：段尾 sin 包络强制追平时的角速度 ≈ (1+L·π)×平均速度，
            # 短段（0.15s）不加封顶时 L 能到 0.4+，实测把 44% 的旋转压进最后一帧（62°/帧）。
            lag_frac = min(0.15, ORI_LAG / span)
            k_ori = ease(max(0.0, x - lag_frac * float(np.sin(np.pi * min(max(x, 0.0), 1.0)))))
            out = {"t": t}
            for side in ("R", "L"):
                pa, pb = a[side], b[side]
                elbow_t = np.asarray(pa["elbow"]) * (1 - k) + np.asarray(pb["elbow"]) * k
                wrist_t = _arc_wrist(pa["wrist"], pb["wrist"], k)
                # 手腕跟随：刚体搬运 + 腕部 slerp（见文件头部注释）。
                # 搬运 = 小臂方向从 f_a 转到 f(t) 的最小旋转；腕部 = 两端手型在搬运坐标系里的 slerp
                f_a = unit(np.asarray(pa["wrist"]) - np.asarray(pa["elbow"]))
                f_b = unit(np.asarray(pb["wrist"]) - np.asarray(pb["elbow"]))
                f_t = unit(np.asarray(wrist_t) - np.asarray(elbow_t))
                q_carry = rot_between(f_a, f_t)
                wrist_a = quat_from_mat(pa["rot"])
                wrist_b = quat_mul(quat_conj(rot_between(f_a, f_b)), quat_from_mat(pb["rot"]))
                q_hand = quat_mul(q_carry, quat_slerp(wrist_a, wrist_b, k_ori))
                out[side] = dict(
                    shoulder=tuple(pa["shoulder"]),
                    elbow=tuple(elbow_t),
                    wrist=tuple(wrist_t),
                    rot=mat_from_quat(q_hand),
                    # 手型之间逐关节插值（"学习"要从张开收成半握），不是把整个手型硬切过去
                    joints={f: mix(pa["joints"][f], pb["joints"][f], k) for f in pa["joints"]},
                    shape=pa["shape"] if k < 0.5 else pb["shape"],
                )
            return out
    return frames[-1]


def frame_landmarks(params):
    """一帧的 (pose33, left_hand21, right_hand21)，three.js 空间（未投影）。"""
    pose = [None] * 33
    hands = {}
    for side in ("R", "L"):
        p = params[side]
        pose[11 if side == "L" else 12] = list(p["shoulder"])
        pose[13 if side == "L" else 14] = list(p["elbow"])
        pose[15 if side == "L" else 16] = list(p["wrist"])
        local = hand_local_points(p["joints"])
        if side == "L":
            local = mirror_x(local)
        hands[side] = [np.asarray(p["wrist"]) + p["rot"] @ q for q in local]
    return pose, hands["L"], hands["R"]


def build_word(word, factory, rng, noise, dropout):
    frames = [resolve(f) for f in factory()]
    t0 = frames[0]["t"]
    for f in frames:
        f["t"] = HEAD_STILL + (f["t"] - t0) * TEMPO
    total = frames[-1]["t"]
    count = int(round(total * FPS)) + 1

    kp_frames, truth_frames = [], []
    for i in range(count):
        t = i / FPS
        params = params_at(frames, t)
        pose, lh, rh = frame_landmarks(params)
        kp_frames.append(
            {
                "pose": [project(p) if p is not None else None for p in pose],
                "lh": [project(p) for p in lh],
                "rh": [project(p) for p in rh],
            }
        )
        truth_frames.append(
            {
                "t": round(t, 4),
                "hand_dir": {
                    "lh": list(unit(lh[9] - lh[0])),
                    "rh": list(unit(rh[9] - rh[0])),
                },
                "wrist": {"lh": list(lh[0]), "rh": list(rh[0])},
                "flex": {s: flex_scalar(params[s]["joints"]) for s in ("R", "L")},
            }
        )

    if noise > 0.0:  # 模拟 MediaPipe 的逐帧抖动
        for f in kp_frames:
            for key in ("pose", "lh", "rh"):
                for lm in f[key]:
                    if lm is not None:
                        lm[0] += float(rng.normal(0.0, noise))
                        lm[1] += float(rng.normal(0.0, noise))
                        lm[2] += float(rng.normal(0.0, noise))
    if dropout > 0.0:  # 模拟手部漏检：整只手整帧丢失
        for f in kp_frames:
            for key in ("lh", "rh"):
                if rng.random() < dropout:
                    f[key] = [None] * 21

    return (
        {"word": word, "source": f"synthetic:{word}", "fps": FPS, "size": list(SIZE), "frames": kp_frames},
        {"word": word, "source": "synthetic", "fps": FPS, "size": list(SIZE), "frames": truth_frames},
    )


def main():
    ap = argparse.ArgumentParser(description="生成占位手语动作关键点")
    ap.add_argument("--out", default="keypoints", help="输出目录（默认 keypoints/）")
    ap.add_argument("--words", nargs="+", help="要生成哪些词（默认：--library 时是 80 词表，否则 M1 的 5 个）")
    ap.add_argument("--library", action="store_true", help="M2：按 words.py 的 80 词表生成整套占位动作")
    ap.add_argument("--noise", type=float, default=0.0, help="关键点抖动幅度（归一化坐标）")
    ap.add_argument("--dropout", type=float, default=0.0, help="手部整帧漏检概率")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(args.seed)

    factories = library_factories() if args.library else dict(WORDS)
    words = args.words or list(factories)
    if args.library:
        print(f"[synth] 占位动作库：{len(words)} 个词（其中 {sum(1 for w in words if w in WORDS)} 个是 M1 的手写动作）")
    for word in words:
        if word not in factories:
            raise SystemExit(f"未知词：{word}（--library 时为词表里没有的词；不加 --library 时可选：{' '.join(WORDS)}）")
    for word in words:
        kp, truth = build_word(word, factories[word], rng, args.noise, args.dropout)
        (out / f"{word}.kp.json").write_text(json.dumps(kp, ensure_ascii=False), encoding="utf-8")
        (out / f"{word}.truth.json").write_text(json.dumps(truth, ensure_ascii=False), encoding="utf-8")
        print(f"[synth] {word}: {len(kp['frames'])} 帧 / {len(kp['frames']) / kp['fps']:.2f}s")


if __name__ == "__main__":
    main()
