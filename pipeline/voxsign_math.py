"""VoxSign 动作管线共用数学：四元数、向量旋转、坐标系换算。

约定
----
* 四元数一律写成 ``[x, y, z, w]``，与 three.js / glTF 一致。
* MediaPipe 关键点：``x, y`` 分别按画面宽、高归一化到 [0, 1]，``z`` 与 ``x`` 同尺度（越小越靠近相机）。
* three.js 坐标系：``x`` 向右、``y`` 向上、``z`` 指向观察者，VRM 模型面朝 ``+Z``。

**坐标系换算只在 ``landmarks_metric()`` 一处做，而且是对"点"做，不是对"旋转"做**：
``(x, y, z) -> (x * aspect, -y, -z * aspect)``。它把 MediaPipe 的"y 向下、z 指向屏幕里"翻成
three.js 的"y 向上、z 指向观察者"，并顺手用 aspect 补掉 x 按画面宽、y 按画面高归一化带来的压缩
（16:9 下不补的话竖直方向会被压掉将近一半）。

点是这么变的，由点算出来的方向也就是这个坐标系里的方向，于是由方向算出来的旋转**天生就是**
three.js 坐标系里的旋转，不需要再对旋转量做一次共轭。这一点踩过坑：
如果对点做一次换算、对旋转又共轭一次，等于把轴翻了两次，动作会在中途整体翻 180 度，
静止时看不出来、一动就错得离谱（M1 的保真自检就是这么抓出来的）。
"""

from __future__ import annotations

import numpy as np

def unit(v):
    v = np.asarray(v, dtype=float)
    n = float(np.linalg.norm(v))
    if n < 1e-12:
        return np.zeros(3)
    return v / n


def rot_x(angle):
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]])


def mat_from_axes(y_dir, z_dir):
    """构造正交旋转矩阵：局部 +Y 指向 y_dir，局部 +Z（掌心法线）尽量指向 z_dir。"""
    y = unit(y_dir)
    z = np.asarray(z_dir, dtype=float)
    z = z - y * float(np.dot(z, y))
    if float(np.linalg.norm(z)) < 1e-9:
        fallback = np.array([1.0, 0.0, 0.0]) if abs(y[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
        z = fallback - y * float(np.dot(fallback, y))
    z = unit(z)
    x = np.cross(y, z)
    return np.column_stack([x, y, z])


def quat_from_mat(m):
    """旋转矩阵 -> 四元数 [x, y, z, w]（Shepperd 分支法，数值稳定）。"""
    m = np.asarray(m, dtype=float)
    trace = m[0, 0] + m[1, 1] + m[2, 2]
    if trace > 0.0:
        s = np.sqrt(trace + 1.0) * 2.0
        q = np.array([(m[2, 1] - m[1, 2]) / s, (m[0, 2] - m[2, 0]) / s, (m[1, 0] - m[0, 1]) / s, 0.25 * s])
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = np.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2]) * 2.0
        q = np.array([0.25 * s, (m[0, 1] + m[1, 0]) / s, (m[0, 2] + m[2, 0]) / s, (m[2, 1] - m[1, 2]) / s])
    elif m[1, 1] > m[2, 2]:
        s = np.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2]) * 2.0
        q = np.array([(m[0, 1] + m[1, 0]) / s, 0.25 * s, (m[1, 2] + m[2, 1]) / s, (m[0, 2] - m[2, 0]) / s])
    else:
        s = np.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1]) * 2.0
        q = np.array([(m[0, 2] + m[2, 0]) / s, (m[1, 2] + m[2, 1]) / s, 0.25 * s, (m[1, 0] - m[0, 1]) / s])
    return unit(q)


def mat_from_quat(q):
    x, y, z, w = unit(q)
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]
    )


def quat_mul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return np.array(
        [
            aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz,
        ]
    )


def quat_conj(q):
    q = np.asarray(q, dtype=float)
    return np.array([-q[0], -q[1], -q[2], q[3]])


def quat_rotate(q, v):
    return mat_from_quat(q) @ np.asarray(v, dtype=float)


def quat_angle(a, b):
    """两个旋转之间的夹角（弧度）。"""
    d = abs(float(np.dot(unit(a), unit(b))))
    return 2.0 * float(np.arccos(np.clip(d, -1.0, 1.0)))


def quat_slerp(a, b, t):
    a, b = unit(a), unit(b)
    dot = float(np.dot(a, b))
    if dot < 0.0:  # 走短弧
        b, dot = -b, -dot
    if dot > 0.9995:
        return unit(a + t * (b - a))
    theta0 = float(np.arccos(np.clip(dot, -1.0, 1.0)))
    theta = theta0 * t
    s0 = np.sin(theta0 - theta) / np.sin(theta0)
    s1 = np.sin(theta) / np.sin(theta0)
    return unit(s0 * a + s1 * b)


def rot_between(a, b):
    """从向量 a 转到向量 b 所需的最小旋转，返回 [x, y, z, w]。

    与 TASKS.md 里给出的实现等价，只是补齐了正负号与归一化。
    """
    a = unit(a)
    b = unit(b)
    if float(np.linalg.norm(a)) < 1e-9 or float(np.linalg.norm(b)) < 1e-9:
        return np.array([0.0, 0.0, 0.0, 1.0])
    v = np.cross(a, b)
    w = 1.0 + float(np.dot(a, b))
    if w < 1e-8:  # 反向 180 度，取任意垂直轴
        axis = np.array([1.0, 0.0, 0.0]) if abs(a[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
        v = np.cross(a, axis)
        w = 0.0
    q = np.array([v[0], v[1], v[2], w])
    return unit(q)


def landmarks_metric(lms, aspect):
    """把一帧的 N 个归一化关键点转成 three.js 度量方向的等价坐标，缺失记为 NaN。

    ``x`` 与 ``z`` 乘上 aspect：x 是按画面宽归一化的，y 是按画面高归一化的，
    不补这一项，竖直方向的动作会被图像宽高比压扁（16:9 下误差接近一倍）。
    """
    out = np.full((len(lms), 3), np.nan)
    if lms is None:
        return out
    for i, lm in enumerate(lms):
        if lm is None:
            continue
        x, y, z = float(lm[0]), float(lm[1]), float(lm[2])
        out[i] = (x * aspect, -y, -z * aspect)
    return out
