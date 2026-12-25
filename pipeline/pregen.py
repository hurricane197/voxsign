"""M5 任务 5.3：课前预生成通道。

TASKS.md 原话：「上传讲稿 → 离线批量生成整节课的手语视频（可以走更慢但更高质量的参数）
→ 课前缓存。课中讲稿内容直接命中缓存，实时通道只处理互动，延迟问题直接绕过。」

这条通道的可验收核心就是**缓存**：把讲稿切成句、逐句算 gloss、查动作库，
写出一份"整节课手语方案"（JSON）。课中 ``Session`` 先查这张缓存——
命中就**跳过 gloss 与查表**（这正是分项预算里那两段），把预先算好的词与时长直接交给前端。

## 缓存的键：归一化后的句子

键 = ``gloss.normalize(text)`` 去掉所有空白后的串（全角→半角、标点→空格）。
于是 ASR 出来的"老师今天上课讲什么"能命中讲稿里的"老师今天上课讲什么？"——
**标点与全角半角的差异不会让缓存失效**，这是它真能在课堂上用的前提。

## 一份句子方案长什么样

    {"key": "今天讲函数和方程", "text": "今天讲函数和方程。",
     "display": "今天 讲 函数 方程", "gloss": ["今天","讲","函数","方程"],
     "non_manual": [], "queue": [{"word":"今天","clip":"motions/今天.json","duration":1.3}, ...],
     "duration_ms": 5200, "missing": [], "quality": "pregen"}

``quality="pregen"`` 只为记来源：课中命中时 final 消息带 ``cached: true``，
前端据此给字幕挂一个"缓存"角标——演示时一眼能看出这句没走实时通道。

用法::

    python pregen.py --script lecture.txt          # 预生成 + 写缓存
    python pregen.py --text "今天讲函数和方程。"    # 单句试一下
    python pregen.py --stats                       # 缓存里现在有多少句
    python pregen.py --clear                        # 清空缓存
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
from pathlib import Path

from e2e import MotionLibrary
from gloss import normalize, translate as rules_translate
from gloss_lexicon import build_matcher

HERE = Path(__file__).resolve().parent
DEFAULT_CACHE = HERE / "cache"
CACHE_NAME = "pregen.json"

# 句末标点 + 换行切句；逗号不切——一句话中间的停顿不是新句子
SENTENCE_SPLIT = re.compile(r"[。！？!?；;\n\r]+")


def _now():
    return dt.datetime.now().isoformat(timespec="seconds")


def split_sentences(text):
    """讲稿 -> 句子列表（丢掉空段）。"""
    return [chunk.strip() for chunk in SENTENCE_SPLIT.split(str(text or "")) if chunk.strip()]


def cache_key(text):
    """归一化后的句子文本当缓存键（对全角/标点/空白不敏感）。"""
    return "".join(normalize(text).split())


def plan_for(sentence, matcher, library):
    """一句话的离线手语方案（gloss + 标记 + 动作队列 + 时长）。"""
    result = rules_translate(sentence, matcher)
    if not result["gloss"]:
        return None
    # M6 任务 6.3：队列里带上指拼段（PPT 这类），整节课的视频导出才拼得出字母
    plan = library.queue_plan(result)
    duration_ms = sum(float(item.get("duration") or 0) for item in plan["queue"]) * 1000
    return {
        "key": cache_key(sentence),
        "text": sentence,
        "display": result["display"],
        "gloss": result["gloss"],
        "non_manual": result["non_manual"],
        "spatial": result["spatial"],
        "fingerspell": result["fingerspell"],
        "not_in_library": result["not_in_library"],
        "missing": list(plan["missing"]),
        "queue": plan["queue"],
        "queue_non_manual": library.queue_marks(result["non_manual"], plan["queue"]),
        "words": len(result["gloss"]),
        "duration_ms": round(duration_ms, 1),
        "quality": "pregen",
    }


def pregen_lesson(text, *, matcher=None, library=None, name=None):
    """整节课：逐句出方案，并排一条累计时间轴（照着它渲染就是"整节课的手语视频"）。"""
    matcher = matcher or build_matcher()
    library = library or MotionLibrary()
    sentences = [plan_for(s, matcher, library) for s in split_sentences(text)]
    sentences = [s for s in sentences if s]
    timeline = []
    cursor = 0.0
    for plan in sentences:
        timeline.append({"key": plan["key"], "text": plan["text"],
                         "start_ms": round(cursor, 1), "duration_ms": plan["duration_ms"]})
        cursor += plan["duration_ms"]
    return {
        "generated_by": "pipeline/pregen.py",
        "generated_at": _now(),
        "name": name or "未命名讲稿",
        "fingerprint": hashlib.sha1(str(text).encode("utf-8")).hexdigest()[:12],
        "quality": "pregen（离线批量；课中实时通道命中它）",
        "sentences": sentences,
        "timeline": timeline,
        "counts": {
            "sentences": len(sentences),
            "words": sum(s["words"] for s in sentences),
            "missing_clip": sorted({w for s in sentences for w in s["missing"]}),
            "total_duration_ms": round(cursor, 1),
        },
    }


# ---------------------------------------------------------------- 缓存读写

def cache_path(cache_dir=DEFAULT_CACHE):
    return Path(cache_dir) / CACHE_NAME


def load_cache(cache_dir=DEFAULT_CACHE):
    path = cache_path(cache_dir)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return payload.get("sentences", {}) if isinstance(payload, dict) else {}


def save_cache(sentences, cache_dir=DEFAULT_CACHE):
    """把若干句子方案并进缓存文件（同一句再预生成一次＝覆盖，不会越攒越多）。"""
    path = cache_path(cache_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    store = load_cache(cache_dir)
    store.update(sentences)
    payload = {
        "generated_by": "pipeline/pregen.py",
        "updated_at": _now(),
        "note": "课中实时通道按归一化后的句子文本查这里；命中就跳过 gloss + 查表",
        "sentences": store,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def store_lesson(lesson, cache_dir=DEFAULT_CACHE):
    """把整节课方案写进缓存，并留一份 manifest（课前的"视频方案"存档）。"""
    saved = save_cache({plan["key"]: plan for plan in lesson["sentences"]}, cache_dir)
    lessons_dir = Path(cache_dir) / "lessons"
    lessons_dir.mkdir(parents=True, exist_ok=True)
    manifest = lessons_dir / f"{lesson['fingerprint']}.json"
    manifest.write_text(json.dumps(lesson, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"cache": str(saved), "manifest": str(manifest), "sentences": len(lesson["sentences"])}


class CacheProvider:
    """课中实时通道要查的缓存（``Session(cache=...)`` 收它）。"""

    def __init__(self, sentences=None, *, cache_dir=DEFAULT_CACHE, autoload=True):
        self.cache_dir = Path(cache_dir)
        if sentences is not None:
            self.sentences = dict(sentences)
        else:
            self.sentences = load_cache(self.cache_dir) if autoload else {}
        self.lookups = 0
        self.hits = 0
        # 缓存是"课前算、课中读"的，但预生成面板 / 后台随时可能把它刷新一遍，
        # 而课中的 WebSocket 是长连接：只在建连接时读一次的话，讲稿刚生成完课中照样命中不了。
        # 所以记住缓存文件的时间戳，查表前发现变了就重读（一次 stat，代价可以忽略）。
        self._watch = sentences is None and autoload
        self._stamp = self._cache_stamp()

    def _cache_stamp(self):
        try:
            return cache_path(self.cache_dir).stat().st_mtime_ns
        except OSError:
            return None

    def _refresh_if_stale(self):
        if not self._watch:
            return
        stamp = self._cache_stamp()
        if stamp != self._stamp:
            self.sentences = load_cache(self.cache_dir)
            self._stamp = stamp

    def lookup(self, text):
        self._refresh_if_stale()
        key = cache_key(text)
        self.lookups += 1
        plan = self.sentences.get(key)
        if plan:
            self.hits += 1
        return plan

    def reload(self):
        self.sentences = load_cache(self.cache_dir)
        self._stamp = self._cache_stamp()
        return self

    def stats(self):
        return {
            "enabled": True,
            "entries": len(self.sentences),
            "lookups": self.lookups,
            "hits": self.hits,
            "keys": sorted(self.sentences)[:20],
        }


def write_lesson_manifest(lesson, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lesson, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def main():
    ap = argparse.ArgumentParser(description="M5 课前预生成通道（任务 5.3）")
    ap.add_argument("--script", help="讲稿文件（一行一句或整段都行）")
    ap.add_argument("--text", help="直接给一段文字")
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    ap.add_argument("--out", help="把整节课方案写到这个 JSON")
    ap.add_argument("--stats", action="store_true", help="看缓存现状")
    ap.add_argument("--clear", action="store_true", help="清空缓存")
    args = ap.parse_args()

    if args.clear:
        path = cache_path(args.cache_dir)
        path.unlink(missing_ok=True)
        print(f"[pregen] 缓存已清空：{path}")
        return

    text = args.text or ""
    if args.script:
        text += "\n" + Path(args.script).read_text(encoding="utf-8")
    if text.strip():
        lesson = pregen_lesson(text, name=Path(args.script).name if args.script else "命令行输入")
        info = store_lesson(lesson, args.cache_dir)
        counts = lesson["counts"]
        print(f"[pregen] {counts['sentences']} 句 / {counts['words']} 个词 / "
              f"整节课 {counts['total_duration_ms'] / 1000:.1f}s -> 缓存 {info['sentences']} 句")
        if counts["missing_clip"]:
            print(f"[pregen] 库里没有的词：{' '.join(counts['missing_clip'])}")
        for row in lesson["timeline"]:
            print(f"  +{row['start_ms'] / 1000:6.1f}s  {row['text']}")
        if args.out:
            print(f"[pregen] 方案 -> {write_lesson_manifest(lesson, args.out)}")

    if args.stats or not text.strip():
        store = load_cache(args.cache_dir)
        total = sum(plan.get("duration_ms", 0) for plan in store.values())
        print(f"[pregen] 缓存 {len(store)} 句（合计 {total / 1000:.1f}s）："
              f"{cache_path(args.cache_dir)}")
        for key in sorted(store)[:20]:
            print(f"  {key}")


if __name__ == "__main__":
    main()
