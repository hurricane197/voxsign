"""视频 -> 关键点（MediaPipe Holistic，离线跑）。

输出格式（retarget.py 与 Web 端都按这个读）::

    {
      "word": "谢谢", "source": "video:raw/谢谢.mp4", "fps": 30.0, "size": [1280, 720],
      "frames": [{"pose": [[x,y,z] | null] x 33, "lh": [...] x 21, "rh": [...] x 21}, ...]
    }

**手部漏检是这一步最常见的失败**：整只手丢了，数字人的手会突然消失或抽搐。
所以每段素材都会算手部检出率，低于 ``--min-coverage``（默认 90%）直接判"打回重录"，
把质量问题拦在流程里，而不是靠人眼抽查（TASKS.md 任务 2.1 的质检流水线）。

用法::

    python extract.py ../raw/谢谢.mp4                   # 输出 ../raw/谢谢.kp.json
    python extract.py ../raw/*.mp4 --out keypoints      # 批量
    python extract.py ../raw/谢谢.mp4 --visualize       # 额外画一份带骨架的视频，肉眼确认没漏检
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

POSE_POINTS = 33
HAND_POINTS = 21


def _holistic_module():
    try:
        import mediapipe as mp
    except ImportError as exc:  # pragma: no cover - 环境问题
        raise SystemExit("缺少 mediapipe：pip install -r requirements.txt（或只用 --synth 的占位素材）") from exc
    return mp


def to_list(landmarks, count):
    """关键点 -> [[x, y, z] | None]，缺失填 None（不要用 0 填，0 会被当成真实坐标）。"""
    if landmarks is None:
        return [None] * count
    return [[float(p.x), float(p.y), float(p.z)] for p in landmarks.landmark]


def extract_video(path, min_detection=0.5, min_tracking=0.5, model_complexity=1, smooth=True):
    import cv2

    mp = _holistic_module()
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise SystemExit(f"打不开视频：{path}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

    frames = []
    with mp.solutions.holistic.Holistic(
        static_image_mode=False,
        model_complexity=model_complexity,
        smooth_landmarks=smooth,
        min_detection_confidence=min_detection,
        min_tracking_confidence=min_tracking,
    ) as holistic:
        while cap.isOpened():
            ok, frame = cap.read()
            if not ok:
                break
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            res = holistic.process(rgb)
            frames.append(
                {
                    "pose": to_list(res.pose_landmarks, POSE_POINTS),
                    "lh": to_list(res.left_hand_landmarks, HAND_POINTS),
                    "rh": to_list(res.right_hand_landmarks, HAND_POINTS),
                }
            )
    cap.release()
    return {
        "word": Path(path).stem,
        "source": f"video:{path}",
        "fps": float(fps),
        "size": [width, height],
        "frames": frames,
    }


def quality(kp):
    """手部检出率与最长连续漏检——录制质量的第一道关。"""
    out = {}
    for key, label in (("lh", "左手"), ("rh", "右手")):
        present = [f[key][0] is not None for f in kp["frames"]]
        total = len(present) or 1
        out[key] = {
            "label": label,
            "coverage": sum(present) / total,
            "longest_gap": _longest_gap(present),
        }
    return out


def _longest_gap(flags):
    best = run = 0
    for flag in flags:
        run = 0 if flag else run + 1
        best = max(best, run)
    return best


def describe(kp):
    q = quality(kp)
    fps = kp.get("fps") or 30.0
    parts = []
    for item in q.values():
        parts.append(f"{item['label']}检出 {item['coverage'] * 100:.1f}%（最长连续漏检 {item['longest_gap']} 帧 / {item['longest_gap'] / fps:.2f}s）")
    return " | ".join(parts)


def visualize(kp, video_path, out_path):
    """把关键点画回视频，肉眼确认手没被漏检。"""
    import cv2

    mp = _holistic_module()
    cap = cv2.VideoCapture(str(video_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    writer = cv2.VideoWriter(str(out_path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))

    def draw(frame, points, color):
        if not points or points[0] is None:
            return
        for x, y, _z in points:
            cv2.circle(frame, (int(x * width), int(y * height)), 2, color, -1)

    i = 0
    while cap.isOpened() and i < len(kp["frames"]):
        ok, frame = cap.read()
        if not ok:
            break
        f = kp["frames"][i]
        draw(frame, f["pose"], (200, 200, 200))
        draw(frame, f["lh"], (0, 200, 0))
        draw(frame, f["rh"], (0, 128, 255))
        writer.write(frame)
        i += 1
    cap.release()
    writer.release()
    print(f"[visualize] -> {out_path}（{i} 帧）")


def main():
    ap = argparse.ArgumentParser(description="视频 -> 关键点")
    ap.add_argument("videos", nargs="+", help="录像文件（.mp4 / .mov）")
    ap.add_argument("--out", help="输出目录（默认与视频同目录）")
    ap.add_argument("--visualize", action="store_true", help="额外输出一份带关键点的视频")
    ap.add_argument("--min-coverage", type=float, default=0.90, help="手部检出率下限，低于就报错（默认 0.90）")
    args = ap.parse_args()

    from glob import glob as _glob

    paths = []
    for pattern in args.videos:
        paths += sorted(_glob(pattern)) if any(c in pattern for c in "*?[") else [pattern]

    failed = []
    for path in paths:
        kp = extract_video(path)
        stem = Path(path).stem
        out_dir = Path(args.out) if args.out else Path(path).parent
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / f"{stem}.kp.json"
        target.write_text(json.dumps(kp, ensure_ascii=False), encoding="utf-8")
        print(f"[extract] {Path(path).name}: {len(kp['frames'])} 帧 | {describe(kp)} -> {target}")
        if args.visualize:
            visualize(kp, path, out_dir / f"{stem}.debug.mp4")
        bad = [item for item in quality(kp).values() if item["coverage"] < args.min_coverage]
        if bad:
            failed.append((stem, bad))

    if failed:
        for stem, bad in failed:
            detail = "，".join(f"{b['label']} {b['coverage'] * 100:.1f}%" for b in bad)
            print(f"[质检不通过] {stem}: {detail} —— 打回重录（换纯色背景 / 补光 / 手别出画）")
        raise SystemExit(2)


if __name__ == "__main__":
    main()
