"""手型：按**关节角**定义的五指形状（M5 手势修复的核心之一）。

为什么要重做手型
----------------
原来每个手指只有一个"屈曲角"标量，再乘 1.1 / 0.8 当成三个关节——"握拳"算下来
指尖要往掌心里转 250 度以上，几何上根本不成立。数字人做出来就是手指拧成一团、
一抖一抖地抽。手型是手语里**信息量最大**的东西（同一个位置换个手型就是另一个词），
所以这里按真人手指的关节范围重新定义：

* 每个手指给三个关节角：MCP（掌指）、PIP（近端指间）、DIP（远端指间），单位度；
* 拇指给三个：CMC（腕掌）、MCP、IP；
* 正运动学（FK）逐关节累加，指尖到掌心的位置由几何决定，不再靠"拧得越狠越像拳"。

关节范围取常见解剖学上限：MCP 0-90°、PIP 0-100°、DIP 0-70°、拇指 CMC 0-40° / MCP 0-50° / IP 0-80°。

**第四个分量：外展角（abduction，度）**（M6 加）。手指除了屈伸，也能在掌面内张开/并拢——
手指字母里的 V/W/K/R 全靠它（V 是食指与中指**分开**、U 是**并拢**）：只写屈伸角，
这两组数字一样、做出来一模一样。外展角是**绕掌心法线**的旋转，只改手指的初始方向，
不参与屈伸累加（``curl_deg`` 只累加前三个角）。三元的写法照旧（默认外展 0°），
已有手型与片段的行为一点不变。
"""

from __future__ import annotations

import numpy as np

from voxsign_math import unit

# ---------------------------------------------------------------- 静止骨架（右手）
# 右手、手指朝上（局部 +Y）、掌心朝观察者（局部 +Z）。
SEGMENTS = {
    "Index": (0.038, 0.024, 0.019),
    "Middle": (0.042, 0.027, 0.020),
    "Ring": (0.039, 0.025, 0.019),
    "Little": (0.031, 0.019, 0.017),
}
MCP_ORIGIN = {
    "Index": (0.022, 0.085, 0.000),
    "Middle": (0.008, 0.090, 0.000),
    "Ring": (-0.008, 0.086, 0.000),
    "Little": (-0.022, 0.078, 0.000),
}
BASE_DIR = {
    "Index": (0.06, 1.0, 0.0),
    "Middle": (0.02, 1.0, 0.0),
    "Ring": (-0.02, 1.0, 0.0),
    "Little": (-0.07, 1.0, 0.0),
}
FINGERS = ("Index", "Middle", "Ring", "Little")
THUMB_CMC_ORIGIN = (0.030, 0.012, -0.008)
THUMB_SEGMENTS = (0.033, 0.030, 0.024)
THUMB_BASE_DIR = (0.62, 0.70, 0.35)

# ---------------------------------------------------------------- 手型表（度）
# 键是手指名，"*" 表示没写的手指都用它；每个值是三个关节角（度）。
SHAPE_SPECS = {
    # 摊平（"书 / 黑板 / 平面"这类描述性打法的底手）
    "flat": {"*": (6, 8, 5), "Thumb": (14, 10, 6)},
    # 自然张开（挥手、招呼）
    "open": {"*": (12, 14, 8), "Thumb": (22, 14, 8)},
    # 五指张开（"五"、"全部"）
    "spread": {"*": (0, 2, 0), "Thumb": (8, 4, 2)},
    # 握拳
    "fist": {"*": (78, 92, 58), "Thumb": (28, 48, 45)},
    # 食指指（"我 / 你 / 问题 / 一"）
    "point": {"Index": (4, 3, 2), "*": (78, 92, 58), "Thumb": (26, 44, 42)},
    # 拇指（"好 / 可以 / 对"）
    "thumbup": {"*": (78, 92, 58), "Thumb": (4, 3, 2)},
    # 半握（端碗、托物、抓取）
    "cup": {"*": (42, 55, 38), "Thumb": (30, 38, 32)},
    # 钩手（"抓 / 拉"）
    "hook": {"*": (72, 58, 18), "Thumb": (26, 40, 28)},
    # L 形（拇指 + 食指，术语"角 / 直角"）
    "lshape": {"Index": (4, 3, 2), "*": (78, 92, 58), "Thumb": (4, 3, 2)},
    # 掌心向上托（"给 / 请 / 学生"）
    "palm_up": {"*": (10, 16, 10), "Thumb": (28, 16, 10)},
    # 拇指与食指相捏（"小 / 一点"）
    "pinch": {"Index": (34, 52, 26), "Middle": (78, 92, 58), "Ring": (78, 92, 58), "Little": (78, 92, 58), "Thumb": (18, 44, 26)},
}

SHAPE_NAMES = tuple(sorted(SHAPE_SPECS))


def shape_joints(shape):
    """手型名 -> {手指: (关节1, 关节2, 关节3)}，单位弧度。"""
    spec = SHAPE_SPECS[shape] if isinstance(shape, str) else shape
    out = {}
    fallback = spec.get("*")
    for finger in FINGERS:
        angles = spec.get(finger, fallback)
        if angles is None:
            raise KeyError(f"手型没有定义 {finger}，而且没有 '*' 兜底：{spec}")
        out[finger] = tuple(np.radians(float(a)) for a in angles)
    thumb = spec.get("Thumb", fallback)
    if thumb is None:
        raise KeyError(f"手型没有定义 Thumb，而且没有 '*' 兜底：{spec}")
    out["Thumb"] = tuple(np.radians(float(a)) for a in thumb)
    return out


def flex_scalar(joints):
    """给 truth/自检用的单值"屈曲量"（弧度）。

    四指取第一个关节（掌指关节）；**拇指取第二个**。拇指的三个关节是
    (掌骨 CMC, 掌指 MCP, 指间 IP)，而"拇指有没有收到掌心/压向食指"主要落在掌指关节上，
    这也正是 M5 的手型自检量到的那一根（右/左 ThumbProximal 相对手掌的旋转量）。
    以前拇指也取 [0]（掌骨角），于是 B / 4 / 0 / E 这类"拇指内收"的手型在真值里看着像"伸"，
    自检报假失败——M6.3 实测 18 个字母段全败在这一条（详见 docs/M6-手臂与骨链修复.md）。
    """
    out = {finger: float(joints[finger][0]) for finger in ("Index", "Middle", "Ring", "Little")}
    thumb = joints["Thumb"]
    out["Thumb"] = float(thumb[1] if len(thumb) > 1 else thumb[0])
    return {finger: out[finger] for finger in ("Thumb", "Index", "Middle", "Ring", "Little")}


def _rot_x(angle):
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]])


def _rot_z(angle):
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])


def hand_local_points(joints):
    """按关节角做正向运动学，返回 21x3 的手部局部坐标（手腕在原点）。"""
    pts = [np.zeros(3)]

    def chain(origin, direction, lengths, angles):
        point = np.asarray(origin, dtype=float)
        # 第四个角（可选）是外展：先把手指的初始方向在掌面内转开，再逐节屈伸
        spread = float(angles[3]) if len(angles) > 3 else 0.0
        d = unit(_rot_z(spread) @ np.asarray(direction, dtype=float))
        out = [point]
        for length, angle in zip(lengths, angles[:3]):
            d = _rot_x(angle) @ d
            point = point + d * length
            out.append(point)
        return out

    pts += chain(THUMB_CMC_ORIGIN, THUMB_BASE_DIR, THUMB_SEGMENTS, joints["Thumb"])
    for finger in FINGERS:
        pts += chain(MCP_ORIGIN[finger], BASE_DIR[finger], SEGMENTS[finger], joints[finger])
    return np.asarray(pts)


def tips(joints):
    """指尖位置（调试/自检用）：{手指: (x, y, z)}。"""
    pts = hand_local_points(joints)
    index = {"Thumb": 4, "Index": 8, "Middle": 12, "Ring": 16, "Little": 20}
    return {finger: tuple(float(v) for v in pts[i]) for finger, i in index.items()}


def curl_deg(joints):
    """每根手指的"总屈曲"（三关节角之和，度）——用来判"握没握住"。"""
    return {finger: round(float(np.degrees(sum(joints[finger][:3]))), 1) for finger in joints}
