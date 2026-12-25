"""M6 任务 6.3：指拼动作——26 个手指字母 + 10 个数字手势。

TASKS.md 原话：「26 个手指字母各录一段动作片段，命名 ``FS_A`` … ``FS_Z``，进同一个动作库。
语言层已经在输出 fingerspell（PPT、人名、未登录词走指拼），但动作库没有对应片段，所以现在数字人
拼不出来。补上之后 ``queue`` 里就能带上指拼段，``display`` 不用改。」

真人素材没到位之前，这里按**关节角**生成"初版"字母动作（与 synth_signs.py 同一个占位思路，
**不是真手语素材**，只是把指拼这条链路的每一环跑通），几条设计上的硬要求：

1. **字母之间的区别落在两处：手指的关节角、掌心朝向。** 26 个字母里有一半靠"哪几根手指伸直"
   区分，另一半（E/O、M/N、U/V/W、K/R）靠屈伸量与**外展**（handshapes.py 的第四个关节角）区分。
   两两峰值姿势差异不得低于 15 度——``verify_fingerspell.py`` 卡这条，和 80 词库同一个门槛。
2. **朝向在生成端写死**（``UP``/``SIDE``/``DOWN`` 三个预设）。M5 遗留的"手掌朝向（roll）不受控"
   在字母上最致命：E/O 这些字本来就靠掌心朝向分辨，靠模型静止姿势继承就散了。
3. **数字手势与几个字母本来同形**（2/V、4/B、6/Y）——真人手语里也是同一只手型，所以不减分；
   ``verify_fingerspell.py`` 把这几对列进报告，别当成缺陷改。
4. **命名与语言层对齐**：动作片段叫 ``FS_P``，而语言层输出的是首字母 ``"P"``，
   中间那一层映射在 ``e2e.MotionLibrary.queue_plan()``（就一处，好查）。

真人素材到位后，把 ``raw/FS_A.mp4`` … ``raw/FS_Z.mp4`` 交给 ``build_clips.py --raw`` 替换即可：
片段格式完全一样，Web 端与语言层一行都不用改。

用法::

    python fingerspell.py                                  # 生成 26 个字母 + 10 个数字
    python fingerspell.py --words FS_P FS_P_typo           # 只生成某几个
    python fingerspell.py --markdown ../docs/手指字母打法表.md
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

import build_clips
import retarget
import synth_signs

HERE = Path(__file__).resolve().parent
DEFAULT_OUT = HERE.parent / "voxsign-web" / "public" / "motions"

# ---------------------------------------------------------------- 朝向预设
# 与 synth_signs 的 _hand_axes 同一套参数：yaw/pitch 定"手指指向"，roll 绕手指轴转"掌心朝哪"。
#   pitch=90 手指朝上、pitch=0 手指朝观众、pitch=-80 手指朝下；
#   yaw=0 手指朝观众、yaw=90 手指朝观众右侧；roll=180 掌心朝观众、roll=0 手背朝观众。
UP = {"pitch": 90.0, "yaw": 0.0, "roll": 180.0}
SIDE = {"pitch": 0.0, "yaw": 90.0, "roll": 0.0}
DOWN = {"pitch": -80.0, "yaw": 0.0, "roll": 180.0}
LOOKS = {"up": UP, "side": SIDE, "down": DOWN}

# ---------------------------------------------------------------- 手型
# 三个关节角：MCP/PIP/DIP（拇指是 CMC/MCP/IP），单位度；第四个角是外展（度，可省）。
FIST = (78, 92, 58)   # 握起
STR = (4, 3, 2)       # 伸直


def F(star, thumb, **over):
    """手型：``*`` 兜底 + 拇指，个别手指可以单独覆盖（例：``Index=STR``）。"""
    spec = {"*": tuple(star), "Thumb": tuple(thumb)}
    for name, value in over.items():
        spec[name] = tuple(value)
    return spec


# ---------------------------------------------------------------- 26 个手指字母
# 每一行：手型 / 朝向 / 运动 / 说明。说明直接进《手指字母打法表》，是给特教老师改的底稿。
LETTERS = {
    "A": (F(FIST, (16, 30, 22)), "up", "hold", "握拳，拇指压在食指侧面"),
    "B": (F(STR, (48, 62, 42)), "up", "hold", "四指并拢伸直，拇指弯向掌心"),
    "C": (F(FIST, (10, 20, 14), Index=(30, 38, 24)), "up", "hold", "拇指与食指成 C 形，其余三指弯曲"),
    "D": (F((70, 84, 50), (18, 52, 34), Index=STR), "up", "hold", "食指伸直，其余指弯曲、指尖搭在拇指上"),
    "E": (F((66, 80, 50), (34, 58, 40)), "up", "hold", "五指弯曲、指尖聚拢"),
    "F": (F(FIST, (18, 44, 26), Index=(30, 46, 28), Middle=STR, Ring=STR, Little=STR), "up", "hold",
          "拇指与食指相捏成圆，其余三指伸直分开"),
    "G": (F(FIST, (26, 44, 42), Index=STR), "side", "hold", "食指横伸（指尖朝侧方），其余指握起"),
    "H": (F(FIST, (26, 44, 42), Index=STR, Middle=STR), "side", "hold", "食指中指并拢横伸"),
    "I": (F(FIST, (28, 48, 45), Little=STR), "up", "hold", "小指伸直，其余指握起"),
    "J": (F(FIST, (28, 48, 45), Little=STR), "up", "hook", "小指伸直，再向下勾一下"),
    "K": (F(FIST, (6, 24, 16), Index=(4, 3, 2, -16), Middle=(4, 3, 2, 16)), "up", "hold",
          "食指中指伸直、分开成 V，拇指抵在中间"),
    "L": (F(FIST, STR, Index=STR), "up", "hold", "拇指与食指成 L 形"),
    "M": (F((86, 100, 66), (50, 76, 52)), "up", "hold", "四指弯曲，拇指收在三指之下"),
    "N": (F((86, 100, 66), (40, 56, 32)), "up", "hold", "四指弯曲，拇指收在两指之下"),
    "O": (F((44, 54, 36), (26, 48, 34)), "up", "hold", "拇指与四指弯曲成圆形"),
    "P": (F(FIST, (26, 44, 42), Index=STR, Middle=STR), "down", "hold", "食指中指并拢、指尖朝下"),
    "Q": (F(FIST, (26, 44, 42), Index=STR), "down", "hold", "食指指尖朝下，其余指握起"),
    "R": (F(FIST, (26, 44, 42), Index=(14, 10, 6, 30), Middle=(14, 10, 6, -30)), "up", "hold",
          "食指与中指交叉（外展相反）"),
    "S": (F((72, 86, 54), (2, 8, 4)), "up", "hold", "握拳，拇指平压在食指上"),
    "T": (F((62, 76, 46), (62, 88, 58)), "up", "hold", "拇指穿在食指与中指之间"),
    "U": (F(FIST, (26, 44, 42), Index=STR, Middle=STR), "up", "hold", "食指中指并拢伸直"),
    "V": (F(FIST, (26, 44, 42), Index=(4, 3, 2, -18), Middle=(4, 3, 2, 18)), "up", "hold",
          "食指中指伸直、分开成 V"),
    "W": (F(FIST, (26, 44, 42), Index=(4, 3, 2, -20), Ring=(4, 3, 2, 20)), "up", "hold",
          "食指中指无名指分开，拇指压住小指"),
    "X": (F(FIST, (26, 44, 42), Index=(58, 30, 20)), "up", "hold", "食指弯曲成钩"),
    "Y": (F(FIST, STR, Little=STR), "up", "hold", "拇指与小指伸直，其余指握起"),
    "Z": (F(FIST, (26, 44, 42), Index=STR), "up", "zigzag", "食指在空中划一个 Z"),
}

# ---------------------------------------------------------------- 10 个数字手势
# 数字也走指拼（M3：阿拉伯数字进 fingerspell，kind=digit），所以动作库得有对应片段。
# 其中 2/V、4/B、6/Y 与字母**本来同形**（真人手势就是同一只手型），不减分，报告里单独列。
DIGITS = {
    "0": (F(FIST, (22, 46, 30), Index=(34, 50, 30)), "up", "hold", "拇指与食指相捏成圆圈（零）"),
    "1": (F(FIST, (26, 44, 42), Index=STR), "up", "hold", "食指伸直，其余指握起"),
    "2": (F(FIST, (26, 44, 42), Index=(4, 3, 2, -18), Middle=(4, 3, 2, 18)), "up", "hold",
          "食指中指分开成 V（与字母 V 同形）"),
    "3": (F(FIST, (STR), Index=STR, Middle=STR), "up", "hold", "拇指、食指、中指伸直"),
    "4": (F(STR, (48, 62, 42)), "up", "hold", "四指并拢伸直，拇指收向掌心（与字母 B 同形）"),
    "5": (F((0, 2, 0, -8), (8, 4, 2), Index=(0, 2, 0, -8), Middle=(0, 2, 0, 0), Ring=(0, 2, 0, 8),
            Little=(0, 2, 0, 14)), "up", "hold", "五指张开（拇指外展最大）"),
    "6": (F(FIST, STR, Little=STR), "up", "hold", "拇指与小指伸直（与字母 Y 同形）"),
    "7": (F(FIST, (14, 40, 26), Index=(30, 44, 26), Middle=(30, 44, 26)), "up", "hold",
          "拇指与食指中指相捏、其余两指弯曲（七）"),
    "8": (F(FIST, STR, Index=STR, Middle=(78, 92, 58)), "up", "hold", "拇指与食指伸直成八字（枪形）"),
    "9": (F(FIST, (26, 44, 42), Index=(58, 30, 20)), "up", "hold", "食指弯曲成钩，其余指握起"),
}


def table():
    """字母 + 数字合成一张表：``名字 -> (手型, 朝向, 运动, 说明, 分组)``。"""
    out = {}
    for name, (shape, look, motion, note) in LETTERS.items():
        out[f"FS_{name}"] = (shape, look, motion, note, "手指字母")
    for name, (shape, look, motion, note) in DIGITS.items():
        out[f"FS_{name}"] = (shape, look, motion, note, "数字手势")
    return out


# ---------------------------------------------------------------- 时间线
DURATION = 1.50          # 静态字母：起手 0.45s / 保持 0.6s / 收势回去
IN_T, OUT_T = 0.45, 1.05
MOTION_DURATION = 1.85   # J / Z 要划一笔，长一点


def letter_frames(spec, duration=DURATION):
    """一个字母的关键帧：静止 -> 字母姿势（保持）-> 静止。

    手语的词义在保持里：字母没有保持段就成了"手划过去"，看的人来不及认。
    """
    shape, look, motion, _note, _group = spec
    look = LOOKS[look]
    base = synth_signs._over("center", look["yaw"], look["pitch"], look["roll"], shape, 0.0)
    if motion == "hold":
        return [synth_signs.P(0.0)] + synth_signs.hold(IN_T, OUT_T, right=base) + [synth_signs.P(duration)]
    if motion == "hook":  # J：小指勾下去再回来
        low = dict(base, wrist=(base["wrist"][0], base["wrist"][1] - 0.10, base["wrist"][2]))
        low = dict(low, elbow=(base["elbow"][0], base["elbow"][1] - 0.04, base["elbow"][2]))
        return (
            [synth_signs.P(0.0)]
            + synth_signs.hold(IN_T, IN_T + 0.18, right=base)
            + synth_signs.hold(IN_T + 0.42, IN_T + 0.56, right=low)
            + synth_signs.hold(IN_T + 0.80, IN_T + 0.92, right=base)
            + [synth_signs.P(duration)]
        )
    if motion == "zigzag":  # Z：食指自左上 -> 右下 -> 左 -> 右，划一个 Z
        def moved(dx, dy):
            wrist = (base["wrist"][0] + dx, base["wrist"][1] + dy, base["wrist"][2])
            return dict(base, wrist=wrist)

        stops = [(IN_T, base), (IN_T + 0.16, moved(-0.10, 0.06)), (IN_T + 0.30, moved(0.10, -0.02)),
                 (IN_T + 0.44, moved(-0.06, -0.02)), (IN_T + 0.58, moved(0.12, -0.06))]
        frames = [synth_signs.P(0.0)]
        for t, over in stops:
            frames.append(synth_signs.P(t, right=over))
        frames.append(synth_signs.P(duration))
        return frames
    raise ValueError(f"未知运动：{motion}")


def factories():
    """``名字 -> 关键帧工厂``（与 synth_signs.WORDS / build_clips 的约定一致）。"""
    out = {}
    for name, spec in table().items():
        duration = MOTION_DURATION if spec[2] in ("hook", "zigzag") else DURATION
        out[name] = (lambda s=spec, d=duration: letter_frames(s, d))
    return out


# ---------------------------------------------------------------- 文档
def markdown():
    lines = [
        "# 手指字母（指拼）打法表",
        "",
        "M6 任务 6.3 的产物。数字人打出 ``PPT``、人名、数字，靠的就是这 26 个字母 + 10 个数字动作。",
        "**版本 v0.1（占位手型，待与特教老师逐条定稿）**：手型按关节角写（MCP/PIP/DIP + 外展角），",
        "朝向在生成端写死；真人素材到位后逐条替换 ``raw/FS_*.mp4`` 即可，格式与动作库其余词完全一致。",
        "",
        "| 名字 | 分组 | 手型与朝向 | 运动 | 说明 | 定稿人 / 日期 |",
        "|---|---|---|---|---|---|",
    ]
    for name, (shape, look, motion, note, group) in table().items():
        where = {"up": "上", "side": "侧", "down": "下"}[look]
        what = {"hold": "保持", "hook": "勾一下", "zigzag": "划 Z"}[motion]
        lines.append(f"| `{name}` | {group} | 手指朝{where}、掌心朝观众 | {what} | {note} | |")
    lines += [
        "",
        "## 与数字手势同形的字母",
        "",
        "| 字母 | 数字 | 说明 |",
        "|---|---|---|",
        "| `FS_V` | `FS_2` | 食指中指分开，本来就是同一个手型 |",
        "| `FS_B` | `FS_4` | 四指并拢伸直、拇指收向掌心 |",
        "| `FS_Y` | `FS_6` | 拇指与小指伸直 |",
        "",
        "> 这三对**不做区分**：真人手语里数字手势与手指字母本来就用同一只手型，硬拆成两套反而错。",
        "> 判别靠上下文（在拼字母还是在报数），数字人这边靠 ``display`` 上的原文。",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 生成
def build(words=None, out_dir=DEFAULT_OUT, kp_dir=HERE / "keypoints", verbose=True):
    """生成指拼片段（返回写出的文件名列表）。"""
    all_factories = factories()
    names = words or list(all_factories)
    unknown = [w for w in names if w not in all_factories]
    if unknown:
        raise SystemExit(f"不认识的指拼名字：{' '.join(unknown)}（见 fingerspell.py 的 LETTERS / DIGITS）")

    rng = np.random.default_rng(7)
    args = build_clips.make_args(smooth=1, max_deg_per_frame=16.0, chain_max_deg_per_frame=24.0)
    kp_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name in names:
        kp, truth = synth_signs.build_word(name, all_factories[name], rng, 0.0, 0.0)
        (kp_dir / f"{name}.kp.json").write_text(json.dumps(kp, ensure_ascii=False), encoding="utf-8")
        (kp_dir / f"{name}.truth.json").write_text(json.dumps(truth, ensure_ascii=False), encoding="utf-8")
        clip = retarget.build_clip(kp, name, args)
        clip["group"] = "fingerspell"
        clip["label"] = clip.get("label", name)
        path = build_clips.write_clip(out_dir, clip)
        written.append(path)
        if verbose:
            print(f"[fingerspell] {name}: {len(clip['frames'])} 帧 / {clip['duration']:.2f}s -> {path.name}")
    return written


def main():
    ap = argparse.ArgumentParser(description="M6 任务 6.3：指拼动作（26 个手指字母 + 10 个数字）")
    ap.add_argument("--words", nargs="+", help="只生成这些（默认全部，名字形如 FS_P）")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="片段输出目录（默认 Web 端 public/motions）")
    ap.add_argument("--keypoints", default=str(HERE / "keypoints"), help="关键点中间产物目录")
    ap.add_argument("--markdown", help="导出《手指字母打法表》")
    ap.add_argument("--index", action="store_true", help="生成后重建 Web 端的 index.json")
    args = ap.parse_args()

    if args.markdown:
        path = Path(args.markdown)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown(), encoding="utf-8")
        print(f"[fingerspell] 手指字母打法表 -> {path}")

    written = build(words=args.words, out_dir=Path(args.out), kp_dir=Path(args.keypoints))
    if args.index:
        clips = build_clips.rebuild_index(Path(args.out))
        print(f"[index] 收录 {len(clips)} 个片段")
    print(f"[fingerspell] 共 {len(written)} 个指拼片段")


if __name__ == "__main__":
    main()
