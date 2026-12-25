"""M5 任务 5.2：术语词表管理后台（后端）。

TASKS.md 原话：「这个后台就是"系统"和"demo"的分界线，答辩时要重点讲。」
它让老师**不改代码、不重启进程**就能做三件事：

1. 增改术语打法（手指字母 + 描述性手势）；
2. 上传 / 替换某个词的动作片段；
3. 一键重建词表索引（顺带校验"术语表里的词是不是都有片段"）。

## 数据落盘（都能进版本库、都能被别人复核）

===============  ==================================================  ==========
内容              位置                                                 说明
===============  ==================================================  ==========
术语打法覆盖      ``pipeline/data/terms.json``                         **只存改过的那几条**；
                                                                     没改的仍用
                                                                     words.TERM_CONVENTIONS
动作片段          ``voxsign-web/public/motions/<词>.json``             上传/替换直接落这里
词表索引          ``voxsign-web/public/motions/index.json``             一键重建（复用
                                                                     build_clips.rebuild_index）
约定表文档        ``docs/学科术语手语打法约定表.md``                    每次改术语都重生成——
                                                                     "改完立刻生效"就是这条
===============  ==================================================  ==========

## 为什么存"覆盖"而不是"整表覆盖"

默认打法写在 ``words.py`` 里、带版本号（v0.1、待签字）；后台只往上叠改动，
于是"哪几条被老师改过、什么时候改的"一眼能看出来。答辩被问"这打法谁定的"答得上来，
也能一键 ``--reset`` 回到默认——后台改坏了不至于收不了场。

用法::

    python lexicon_admin.py --list
    python lexicon_admin.py --set 定理 --fingers "D L X" --gesture "右手食指先点一下再向右上划线"
    python lexicon_admin.py --replace-motion 谢谢 --from clip.json
    python lexicon_admin.py --rebuild
    python lexicon_admin.py --reset 定理          # 撤销覆盖，回到 words.py 的默认打法
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path

import build_clips
import words

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

DEFAULT_STORE = HERE / "data" / "terms.json"
MOTIONS_DIR = build_clips.DEFAULT_OUT
DEFAULT_MOTION_INDEX = MOTIONS_DIR / "index.json"
CONVENTIONS_DOC = ROOT / "docs" / "学科术语手语打法约定表.md"

TERMS = list(words.TERMS)
DEFAULT_CONVENTIONS = {word: (fingers, gesture) for word, fingers, gesture in words.TERM_CONVENTIONS}

# 一个动作片段至少要有的字段（retarget.build_clip 的产物）
CLIP_REQUIRED = ("word", "duration", "bones", "frames", "rest_dirs")


def _now():
    return dt.datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- 术语覆盖的读写

def load_overrides(path=DEFAULT_STORE):
    """读术语打法的覆盖表；文件不存在＝没有覆盖（全用默认）。"""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"术语覆盖文件不是合法 JSON：{path}（{exc}）") from exc
    raw = payload.get("terms", payload) if isinstance(payload, dict) else payload
    out = {}
    for row in raw or []:
        word = row.get("word") if isinstance(row, dict) else None
        if word:
            out[word] = row
    return out


def save_overrides(overrides, path=DEFAULT_STORE):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not overrides:
        # 没有覆盖就别留一个空壳文件——"文件不在"＝"全用默认"，比空文件更好读
        path.unlink(missing_ok=True)
        return path
    payload = {
        "generated_by": "pipeline/lexicon_admin.py",
        "note": "只存与 words.TERM_CONVENTIONS 不同的覆盖；删掉这里的一条＝回到默认打法",
        "updated_at": _now(),
        "terms": [overrides[word] for word in sorted(overrides)],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _clip_index(index_path=None):
    index_path = Path(index_path or DEFAULT_MOTION_INDEX)
    if not index_path.exists():
        return {}
    payload = json.loads(index_path.read_text(encoding="utf-8"))
    clips = payload.get("clips", payload) if isinstance(payload, dict) else payload
    return {clip["word"]: clip for clip in clips}


def term_rows(overrides=None, index_path=None):
    """后台表格的数据：20 个术语 × （默认/覆盖 打法）+ 动作片段的情况。"""
    overrides = load_overrides() if overrides is None else overrides
    clips = _clip_index(index_path)
    rows = []
    for word in TERMS:
        fingers, gesture = DEFAULT_CONVENTIONS[word]
        row = {"word": word, "fingers": fingers, "gesture": gesture,
               "source": "default", "updated_at": None}
        if word in overrides:
            override = overrides[word]
            row["fingers"] = override.get("fingers", fingers)
            row["gesture"] = override.get("gesture", gesture)
            row["source"] = "override"
            row["updated_at"] = override.get("updated_at")
        row["in_library"] = word in clips
        row["clip"] = clips.get(word)
        rows.append(row)
    return rows


def collect(overrides=None, index_path=None):
    """后台首屏要的全部数据（``GET /api/lexicon``）。"""
    overrides = load_overrides() if overrides is None else overrides
    rows = term_rows(overrides, index_path)
    return {
        "generated_at": _now(),
        "store": str(DEFAULT_STORE),
        "doc": str(CONVENTIONS_DOC),
        "terms": rows,
        "counts": {
            "terms": len(rows),
            "overrides": sum(1 for r in rows if r["source"] == "override"),
            "in_library": sum(1 for r in rows if r["in_library"]),
            "missing_clip": [r["word"] for r in rows if not r["in_library"]],
        },
    }


def set_term(word, fingers=None, gesture=None, *, store=DEFAULT_STORE, doc=CONVENTIONS_DOC,
             index_path=None):
    """增改一条术语打法，并立刻重生成《约定表》文档（改完立刻生效）。"""
    if word not in DEFAULT_CONVENTIONS:
        raise ValueError(
            f"{word!r} 不在术语表里；只有这 20 个学科术语可改打法：" + "、".join(TERMS)
        )
    overrides = load_overrides(store)
    default_fingers, default_gesture = DEFAULT_CONVENTIONS[word]
    current = overrides.get(word, {})
    next_row = {
        "word": word,
        "fingers": (fingers if fingers is not None
                    else current.get("fingers", default_fingers)).strip(),
        "gesture": (gesture if gesture is not None
                    else current.get("gesture", default_gesture)).strip(),
        "updated_at": _now(),
    }
    if not next_row["fingers"] or not next_row["gesture"]:
        raise ValueError("手指字母与描述性手势都不能为空")
    overrides[word] = next_row
    save_overrides(overrides, store)
    write_conventions_doc(overrides, doc)
    return next(row for row in term_rows(overrides, index_path) if row["word"] == word)


def reset_term(word, *, store=DEFAULT_STORE, doc=CONVENTIONS_DOC, index_path=None):
    """撤销覆盖，回到 words.py 的默认打法（后台改坏了能收场）。"""
    overrides = load_overrides(store)
    overrides.pop(word, None)
    save_overrides(overrides, store)
    write_conventions_doc(overrides, doc)
    return next(row for row in term_rows(overrides, index_path) if row["word"] == word)


def write_conventions_doc(overrides=None, path=CONVENTIONS_DOC):
    """把《学科术语手语打法约定表》重写成当前状态（默认 + 后台覆盖）。"""
    overrides = load_overrides() if overrides is None else overrides
    path = Path(path)
    lines = [
        "# 学科术语手语打法约定表",
        "",
        "> 由 `pipeline/lexicon_admin.py` 生成（M5 任务 5.2 的术语后台）。",
        "> M2 的默认约定见 `pipeline/words.py`；下表里被后台改过的行会在「来源」栏标出来。",
        "> 改打法 = 改这份表，也等于要重录对应的 `raw/<术语>.mp4`。",
        "",
        "| # | 术语 | 手指字母 | 描述性手势 | 来源 | 约定人 / 日期 |",
        "|---|---|---|---|---|---|",
    ]
    for i, word in enumerate(TERMS, 1):
        default_fingers, default_gesture = DEFAULT_CONVENTIONS[word]
        override = overrides.get(word)
        if override:
            fingers = override.get("fingers", default_fingers)
            gesture = override.get("gesture", default_gesture)
            source = f"后台改（{override.get('updated_at') or '未记时间'}）"
        else:
            fingers, gesture, source = default_fingers, default_gesture, "words.py 默认（v0.1）"
        lines.append(f"| {i} | {word} | {fingers} | {gesture} | {source} | |")
    lines += [
        "",
        "## 约定流程（留档用）",
        "",
        "1. 先把上表按候选打法填一版（可由懂手语的老师改）。",
        "2. 与特教老师 / 手语社同学逐条过一遍：能不能懂、会不会与常用词撞形。",
        "3. 定稿后录演示视频，让 2 位不懂手语的同学看一遍——他们能猜出来才算过关。",
        "4. 打法一旦改动，对应的 `raw/<术语>.mp4` 必须重录，并重跑 `build_clips.py`。",
        "",
        "> 版本：v0.1 + 后台覆盖（见上表「来源」栏）。约定人签字栏空着是有意为之——没签字的约定不算数。",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- 动作片段：上传/替换

def validate_clip(clip, word):
    """片段必须像 retarget.build_clip 的产物——**宁可打回，也不让坏片段进库**。"""
    if not isinstance(clip, dict):
        raise ValueError("片段必须是一个 JSON 对象")
    missing = [key for key in CLIP_REQUIRED if key not in clip]
    if missing:
        raise ValueError(f"片段缺字段：{'、'.join(missing)}（要的是 retarget.build_clip 的产物）")
    if clip["word"] != word:
        raise ValueError(f"片段里的 word={clip['word']!r} 与要替换的词 {word!r} 不一致")
    if not isinstance(clip["frames"], list) or not clip["frames"]:
        raise ValueError("frames 必须是非空数组")
    if not isinstance(clip["bones"], list) or not clip["bones"]:
        raise ValueError("bones 必须是非空数组")
    try:
        duration = float(clip["duration"])
    except (TypeError, ValueError) as exc:
        raise ValueError("duration 必须是数字") from exc
    if duration <= 0:
        raise ValueError("duration 必须 > 0")
    first = clip["frames"][0]
    if not isinstance(first, dict) or "t" not in first or "bones" not in first:
        raise ValueError("frames 每帧要有 t 与 bones")
    return clip


def replace_motion(word, clip, *, motions_dir=MOTIONS_DIR, doc=CONVENTIONS_DOC, store=DEFAULT_STORE):
    """上传 / 替换一个词的动作片段，然后立刻重建索引。"""
    validate_clip(clip, word)
    motions_dir = Path(motions_dir)
    motions_dir.mkdir(parents=True, exist_ok=True)
    target = motions_dir / f"{word}.json"
    payload = dict(clip)
    payload.setdefault("source", "admin-upload")
    previous = None
    if target.exists():
        try:
            previous = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            previous = None
    target.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    rebuilt = rebuild(motions_dir=motions_dir, doc=doc, store=store)
    return {
        "word": word,
        "file": f"motions/{target.name}",
        "duration": payload.get("duration"),
        "frames": len(payload.get("frames", [])),
        "source": payload.get("source"),
        "replaced": previous is not None,
        "index": rebuilt,
    }


def rebuild(*, motions_dir=MOTIONS_DIR, doc=CONVENTIONS_DOC, store=DEFAULT_STORE):
    """一键重建词表索引：重扫片段目录 + 重生成约定表 + 校验术语都有片段。"""
    motions_dir = Path(motions_dir)
    clips = build_clips.rebuild_index(motions_dir)
    write_conventions_doc(load_overrides(store), doc)
    in_index = {clip["word"] for clip in clips}
    return {
        "clips": len(clips),
        "terms": len(TERMS),
        "missing_clip": [word for word in TERMS if word not in in_index],
        "index": str(motions_dir / "index.json"),
        "doc": str(doc),
        "rebuilt_at": _now(),
    }


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="M5 术语词表管理后台（任务 5.2）")
    ap.add_argument("--list", action="store_true", help="列出 20 条术语的当前打法")
    ap.add_argument("--set", metavar="词", help="改一条术语的打法")
    ap.add_argument("--fingers", help="手指字母（配 --set）")
    ap.add_argument("--gesture", help="描述性手势（配 --set）")
    ap.add_argument("--reset", metavar="词", help="撤销覆盖，回到默认打法")
    ap.add_argument("--replace-motion", metavar="词", help="用 --from 的 JSON 替换该词的动作片段")
    ap.add_argument("--from", dest="clip_file", help="片段 JSON 文件（配 --replace-motion）")
    ap.add_argument("--rebuild", action="store_true", help="一键重建词表索引")
    args = ap.parse_args()

    if args.set:
        row = set_term(args.set, args.fingers, args.gesture)
        print(f"[admin] {row['word']} 打法已更新（{row['source']}）：{row['fingers']} / {row['gesture']}")
        print(f"[admin] 约定表已重生成 -> {CONVENTIONS_DOC}")
    if args.reset:
        row = reset_term(args.reset)
        print(f"[admin] {row['word']} 已回到默认打法（{row['source']}）：{row['fingers']} / {row['gesture']}")
    if args.replace_motion:
        clip = json.loads(Path(args.clip_file).read_text(encoding="utf-8"))
        info = replace_motion(args.replace_motion, clip)
        print(f"[admin] {info['word']} 片段已{'替换' if info['replaced'] else '新增'}："
              f"{info['file']}（{info['duration']}s / {info['frames']} 帧）-> 索引 {info['index']['clips']} 个片段")
    if args.rebuild:
        info = rebuild()
        print(f"[admin] 重建索引：{info['clips']} 个片段 / 术语 {info['terms']} 条 / "
              f"缺片段 {info['missing_clip'] or '无'}")
    if args.list or not any([args.set, args.reset, args.replace_motion, args.rebuild]):
        data = collect()
        print(f"[admin] 术语 {data['counts']['terms']} 条 / 覆盖 {data['counts']['overrides']} 条 / "
              f"有片段 {data['counts']['in_library']} 条")
        for row in data["terms"]:
            flag = "改" if row["source"] == "override" else "  "
            clip = row["clip"]["duration"] if row["clip"] else None
            print(f"  [{flag}] {row['word']:>4}  {row['fingers']:<8}  {row['gesture'][:24]}"
                  f"{'…' if len(row['gesture']) > 24 else ''}  ({'片段 ' + str(clip) + 's' if clip else '无片段'})")


if __name__ == "__main__":
    main()
