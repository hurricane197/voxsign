"""一条命令走完动作库的链路：素材 -> 关键点 -> 骨骼旋转片段 -> Web 端词典。

素材有两个来源：

* ``--synth``：用 synth_signs.py 生成 5 个**占位**手势（没有真人录像时的兜底，管线可测）；
* ``--library``（M2 任务 2.1）：按 words.py 的 **80 词表**生成整套占位动作，
  Web 端就有一套 80 词的库可玩（前 5 个仍是 M1 的手写动作）；
* ``--raw raw``：读 ``raw/*.mp4`` 真人录像，走 extract.py 的 MediaPipe 提取。
  文件名即词名（``raw/谢谢.mp4``），录完直接跑，Web 端一行都不用改。
  **每个词都过一遍质检**（手部检出率 < ``--min-coverage`` 直接打回重录，不产出片段），
  打回清单写进 ``reports/library-qc.json``，逐词明细在 ``review/<词>.json``：
  质量靠流程保证，不靠人眼抽查。

顺带把 ``--out`` 目录里**实际存在的**片段重新扫一遍写 index.json，
所以手动丢进来的片段也能被 Web 端认出来。

用法::

    python build_clips.py --synth                     # 5 个占位素材，跑通全链路
    python build_clips.py --library                   # M2：80 词占位库（一次建完）
    python build_clips.py --raw raw                   # 真人录像
    python build_clips.py --index-only                # 只重建 index.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

import retarget
import synth_signs

DEFAULT_OUT = Path(__file__).resolve().parent.parent / "voxsign-web" / "public" / "motions"


def write_clip(out_dir, clip):
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{clip['word']}.json"
    path.write_text(json.dumps(clip, ensure_ascii=False), encoding="utf-8")
    return path


def rebuild_index(out_dir):
    clips = []
    for path in sorted(out_dir.glob("*.json")):
        if path.name == "index.json":
            continue
        try:
            clip = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"[index] 跳过无法解析的文件：{path.name}")
            continue
        if "word" not in clip or "frames" not in clip:
            continue
        clips.append(
            {
                "word": clip["word"],
                "label": clip.get("label", clip["word"]),
                "file": f"motions/{path.name}",
                "duration": clip.get("duration"),
                "frames": len(clip["frames"]),
                "bones": len(clip.get("bones", [])),
                "source": clip.get("source", "unknown"),
            }
        )
    clips.sort(key=lambda c: c["word"])
    index = {
        "generated_by": "pipeline/build_clips.py",
        "space": "three-delta-local",
        "note": "片段是相对静止姿态的局部差值旋转，坐标系已转到 three.js；播放端见 src/motionPlayer.js",
        "clips": clips,
    }
    (out_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    return clips


def make_args(**over):
    """retarget.build_clip 需要的那几个参数。"""
    ns = argparse.Namespace()
    ns.rest_frames = over.get("rest_frames", 8)
    ns.smooth = over.get("smooth", 5)
    ns.pad = over.get("pad", 0.08)
    ns.trim_deg = over.get("trim_deg", 2.5)
    ns.trim_ratio = over.get("trim_ratio", 0.06)
    ns.trim = over.get("trim", True)
    ns.normalize_duration = over.get("normalize_duration", 0.0)
    ns.max_deg_per_frame = over.get("max_deg_per_frame", 14.0)
    ns.chain_max_deg_per_frame = over.get("chain_max_deg_per_frame", 24.0)
    ns.limit_smooth = over.get("limit_smooth", 3)
    return ns


def main():
    ap = argparse.ArgumentParser(description="动作片段构建（M1 单动作 / M2 动作库）")
    ap.add_argument("--synth", action="store_true", help="用合成占位手势（无真人素材时）")
    ap.add_argument("--library", action="store_true", help="M2：按 words.py 的 80 词表建整套占位动作")
    ap.add_argument("--raw", help="真人录像目录（*.mp4，文件名即词名）")
    ap.add_argument("--words", nargs="+", help="只处理这些词（默认全部）")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录（默认为 Web 端 public/motions）")
    ap.add_argument("--keypoints", default="keypoints", help="中间关键点目录")
    ap.add_argument("--review", default="review", help="逐词质检明细目录（默认 review/）")
    ap.add_argument("--min-coverage", type=float, default=0.90, help="手部检出率下限，低于就打回重录（默认 0.90）")
    ap.add_argument("--qc-report", default="reports/library-qc.json", help="质检汇总报告")
    ap.add_argument("--index-only", action="store_true", help="只重建 index.json")
    ap.add_argument("--normalize-duration", type=float, default=0.0, help="缩放到统一时长（秒，0 = 保持原速）")
    ap.add_argument("--no-trim", dest="trim", action="store_false", help="不裁切静止首尾")
    ap.add_argument("--noise", type=float, default=0.0, help="（仅合成）关键点抖动幅度")
    ap.add_argument("--dropout", type=float, default=0.0, help="（仅合成）手部整帧漏检概率")
    ap.add_argument("--smooth", type=int, help="滑动平均窗口（默认：干净素材 1 关，带抖动 3）")
    ap.add_argument(
        "--max-deg-per-frame",
        type=float,
        default=16.0,
        help="相邻帧旋转差上限（度/帧，0 关闭）：挡「手在 1/30 秒里翻 150 度」这类抽搐",
    )
    ap.add_argument(
        "--chain-max-deg-per-frame",
        type=float,
        default=24.0,
        help="世界速度**上界**的限速阈值（度/帧，0 关闭）：挡住「录像空间互相抵消、到模型上同向叠加」的手腕速度",
    )
    ap.add_argument("--limit-smooth", type=int, default=3, help="限速后叠加的平滑窗口（帧，0 关闭）")
    args = ap.parse_args()

    out_dir = Path(args.out)
    # 平滑是在"去抖动"和"保真"之间做取舍：干净的合成素材不需要平滑（开着反而滞后 20-30 度），
    # 真人录像有 MediaPipe 逐帧抖动，才需要 3 帧窗口压一下。
    smooth = args.smooth if args.smooth is not None else (3 if (args.noise or args.dropout) else 1)
    retarget_args = make_args(
        trim=args.trim,
        normalize_duration=args.normalize_duration,
        smooth=smooth,
        max_deg_per_frame=args.max_deg_per_frame,
        chain_max_deg_per_frame=args.chain_max_deg_per_frame,
        limit_smooth=args.limit_smooth,
    )
    print(f"[build] 平滑窗口 = {smooth}")

    if not args.index_only:
        kp_dir = Path(args.keypoints)
        jobs = []  # (word, kp_dict, truth_dict)

        if args.synth or args.library:
            factories = synth_signs.library_factories() if args.library else dict(synth_signs.WORDS)
            words = args.words or list(factories)
            rng = np.random.default_rng(7)
            for word in words:
                if word not in factories:
                    raise SystemExit(f"未知词：{word}（--library 时见 words.py 的 80 词表）")
                kp, truth = synth_signs.build_word(word, factories[word], rng, args.noise, args.dropout)
                kp_dir.mkdir(parents=True, exist_ok=True)
                (kp_dir / f"{word}.kp.json").write_text(json.dumps(kp, ensure_ascii=False), encoding="utf-8")
                (kp_dir / f"{word}.truth.json").write_text(json.dumps(truth, ensure_ascii=False), encoding="utf-8")
                jobs.append((word, kp))
            what = "80 词占位库" if args.library else "占位素材"
            print(f"[build] 合成{what} {len(jobs)} 个词（注意：这不是手语，只用来验证管线与拼接引擎）")

        if args.raw:
            import extract  # 延迟导入：没有 mediapipe 也能跑 --synth

            raw_dir = Path(args.raw)
            videos = sorted([p for p in raw_dir.glob("*.mp4")] + [p for p in raw_dir.glob("*.mov")])
            if not videos:
                raise SystemExit(f"{raw_dir} 里没有 *.mp4 / *.mov，先按 pipeline/raw/README.md 录 5 个词")
            review_dir = Path(args.review)
            rejected = []
            quality_log = []
            for video in videos:
                word = video.stem
                if args.words and word not in args.words:
                    continue
                kp = extract.extract_video(video)
                kp_dir.mkdir(parents=True, exist_ok=True)
                (kp_dir / f"{word}.kp.json").write_text(json.dumps(kp, ensure_ascii=False), encoding="utf-8")
                print(f"[extract] {video.name}: {kp['frames']} 帧 | {extract.describe(kp)}")
                q = extract.quality(kp)
                bad = [item for item in q.values() if item["coverage"] < args.min_coverage]
                verdict = "打回重录" if bad else "通过"
                quality_log.append({"word": word, "verdict": verdict, "quality": q, "source": kp["source"]})
                review_dir.mkdir(parents=True, exist_ok=True)
                (review_dir / f"{word}.json").write_text(
                    json.dumps({"word": word, "verdict": verdict, "quality": q, "source": kp["source"]}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                if bad:
                    detail = "，".join(f"{b['label']} {b['coverage'] * 100:.1f}%" for b in bad)
                    rejected.append({"word": word, "detail": detail})
                    print(f"[质检不通过] {word}: {detail}（下限 {args.min_coverage * 100:.0f}%）—— 打回重录，本次不产出片段")
                    continue
                jobs.append((word, kp))
            report_path = Path(args.qc_report)
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(
                json.dumps(
                    {
                        "generated_by": "pipeline/build_clips.py",
                        "min_coverage": args.min_coverage,
                        "passed": [item["word"] for item in quality_log if item["verdict"] == "通过"],
                        "rejected": rejected,
                        "words": quality_log,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            print(f"[qc] 通过 {len(jobs)} 个 / 打回 {len(rejected)} 个 -> {report_path}")
            if rejected:
                print("[qc] 打回的词：" + "，".join(f"{r['word']}（{r['detail']}）" for r in rejected))

        if not jobs and not args.raw:
            raise SystemExit("要么给 --synth，要么给 --raw <目录>，见 --help")

        for word, kp in jobs:
            clip = retarget.build_clip(kp, word, retarget_args)
            path = write_clip(out_dir, clip)
            print(f"[clip] {word}: {len(clip['frames'])} 帧 / {clip['duration']:.2f}s -> {path}")

    clips = rebuild_index(out_dir)
    print(f"[index] {out_dir / 'index.json'} 收录 {len(clips)} 个片段：" + ", ".join(f"{c['word']}({c['duration']}s)" for c in clips))


if __name__ == "__main__":
    main()
