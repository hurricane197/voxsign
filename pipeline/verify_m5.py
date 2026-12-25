"""M5 任务 5.2 / 5.3 / 5.4 的自检：术语后台、课前预生成、演示脚本。

六项检查，全部**不依赖浏览器**（浏览器侧见 ``voxsign-web/verify-m5.mjs``）：

1. **术语后台的读写**（5.2）：只存覆盖、改完立刻重写《约定表》、非法输入被打回、
   撤销覆盖能回到默认——后台是"系统"和"demo"的分界，它本身必须经得起改。
2. **动作片段上传 / 替换**（5.2）：坏片段（缺字段 / word 不一致 / 空帧 / 时长非法）
   必须被打回；好片段落盘后索引立刻重建（在**临时目录**里验机制，再对真目录验一次数目）。
3. **一键重建索引**（5.2）：80 个片段 + 20 条术语一个不缺。
4. **课前预生成**（5.3）：切句 / 缓存键对全角与标点不敏感 / 整节课时间轴单调 /
   缓存落盘与读回。
5. **课中命中缓存**（5.3）：讲稿里的句子走 ``Session`` 时 ``cached=true``，
   gloss 与查表两段**真的没跑**（按 0 计）；讲稿外的一律走实时通道。两条路摆在一起对照。
6. **演示脚本**（5.4）：5 个台阶、每步的 display 由 M3 语言层现算、动作库一个词不缺，
   疑问句那一步真的带疑问标记、它的对照陈述句不带。

用法::

    python verify_m5.py
    python verify_m5.py --report reports/m5-report.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
from pathlib import Path

import lexicon_admin
import pregen
from e2e import DEFAULT_MOTION_INDEX, Session, run_replay
from words import TERMS

HERE = Path(__file__).resolve().parent
MOTIONS = DEFAULT_MOTION_INDEX.parent
ROOT = HERE.parent


# ---------------------------------------------------------------- 小工具

def expect_error(func, *args, **kwargs):
    """跑一段应当报错的逻辑，返回它抛出的那句话（没抛就返回 None）。"""
    try:
        func(*args, **kwargs)
    except (ValueError, KeyError) as exc:
        return str(exc)
    return None


def sample_clip(word):
    return json.loads((MOTIONS / f"{word}.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 1) 术语后台

def check_admin(tmp):
    problems = []
    store = tmp / "terms.json"
    doc = tmp / "约定表.md"
    info = {}

    data = lexicon_admin.collect(overrides={}, index_path=DEFAULT_MOTION_INDEX)
    info["terms"] = data["counts"]["terms"]
    if data["counts"]["terms"] != 20:
        problems.append(f"术语不是 20 条：{data['counts']['terms']}")
    if data["counts"]["in_library"] != 20:
        problems.append(f"有术语没有动作片段：{data['counts']['missing_clip']}")

    # 只存覆盖：没有覆盖时不该留下一个空壳文件（"文件不在"＝"全用默认"更好读）
    lexicon_admin.save_overrides({}, store)
    info["empty_store_removed"] = not store.exists()
    if store.exists():
        problems.append("没有覆盖时不该留下一个空的覆盖文件")

    row = lexicon_admin.set_term("定理", "D L X", "右手食指先点一下再向右上划线", store=store, doc=doc)
    info["set_source"] = row["source"]
    if row["source"] != "override" or row["fingers"] != "D L X":
        problems.append(f"改术语没生效：{row}")
    if not doc.exists():
        problems.append("改术语后《约定表》没有生成")
    else:
        text = doc.read_text(encoding="utf-8")
        info["doc_mentions"] = "D L X" in text and "后台改" in text
        if "D L X" not in text:
            problems.append("《约定表》没写上新打法")
        if "后台改" not in text:
            problems.append("《约定表》没标出这一行来自后台改动")
    stored = json.loads(store.read_text(encoding="utf-8"))
    info["store_rows"] = len(stored["terms"])
    if len(stored["terms"]) != 1:
        problems.append(f"覆盖文件里应该只有 1 条改动，实际 {len(stored['terms'])} 条")

    # 只改 fingers 时 gesture 要保留原值（部分更新）
    row2 = lexicon_admin.set_term("定理", fingers="D L X Y", store=store, doc=doc)
    info["partial_update_keeps_gesture"] = row2["gesture"] == "右手食指先点一下再向右上划线"
    if not info["partial_update_keeps_gesture"]:
        problems.append(f"部分更新把原来的手势弄丢了：{row2['gesture']}")

    bad_word = expect_error(lexicon_admin.set_term, "量子隧穿", "A", "B", store=store, doc=doc)
    info["bad_word_error"] = bad_word
    if not bad_word:
        problems.append("词表外的词居然能改打法")
    if not expect_error(lexicon_admin.set_term, "定理", "  ", "  ", store=store, doc=doc):
        problems.append("空的打法居然被接受")

    row3 = lexicon_admin.reset_term("定理", store=store, doc=doc)
    info["reset_source"] = row3["source"]
    if row3["source"] != "default" or row3["fingers"] != "D L":
        problems.append(f"撤销覆盖没回到默认：{row3}")
    if store.exists():
        problems.append("撤销唯一的覆盖后，覆盖文件该被删掉")
    defaults = {w: (f, g) for w, f, g in lexicon_admin.words.TERM_CONVENTIONS}
    if defaults["定理"][0] != row3["fingers"]:
        problems.append("默认打法与 words.py 不一致（后台和词表分家了）")
    return problems, info


# ---------------------------------------------------------------- 2) 动作片段

def check_motion_upload(tmp):
    problems = []
    info = {}
    clip = sample_clip("谢谢")

    lexicon_admin.validate_clip(clip, "谢谢")     # 好片段必须能过

    cases = {
        "缺字段": {k: v for k, v in clip.items() if k != "rest_dirs"},
        "word 不一致": {**clip, "word": "我"},
        "空帧": {**clip, "frames": []},
        "时长非法": {**clip, "duration": 0},
        "不是对象": ["not", "a", "clip"],
    }
    info["rejected"] = {}
    for name, bad in cases.items():
        message = expect_error(lexicon_admin.validate_clip, bad, "谢谢")
        info["rejected"][name] = bool(message)
        if not message:
            problems.append(f"坏片段「{name}」居然过了校验")

    # 机制：在一个空目录里上传 -> 先新增、再替换；索引立刻重建
    work = tmp / "motions"
    doc = tmp / "约定表.md"
    store = tmp / "terms.json"
    first = lexicon_admin.replace_motion("谢谢", clip, motions_dir=work, doc=doc, store=store)
    info["first"] = {"replaced": first["replaced"], "clips": first["index"]["clips"]}
    if first["replaced"]:
        problems.append("空目录里的第一次上传被当成「替换」")
    if first["index"]["clips"] != 1:
        problems.append(f"空目录上传后索引里该只有 1 个片段：{first['index']['clips']}")
    if not (work / "index.json").exists():
        problems.append("上传后没有重建 index.json")
    second = lexicon_admin.replace_motion("谢谢", clip, motions_dir=work, doc=doc, store=store)
    info["second_replaced"] = second["replaced"]
    if not second["replaced"]:
        problems.append("同名的第二次上传没有被当成「替换」")

    # 真目录里也走一遍（内容与原文件相同，等于无害写回），验 80 个片段一个不少
    real = lexicon_admin.replace_motion("谢谢", sample_clip("谢谢"), doc=tmp / "文档.md", store=store)
    info["real"] = {"clips": real["index"]["clips"], "missing": real["index"]["missing_clip"]}
    if real["index"]["clips"] != 80:
        problems.append(f"真目录上传后片段数不是 80：{real['index']['clips']}")
    if real["index"]["missing_clip"]:
        problems.append(f"有术语没有动作片段：{real['index']['missing_clip']}")

    rebuilt = lexicon_admin.rebuild(doc=tmp / "文档.md", store=store)
    info["rebuild"] = {"clips": rebuilt["clips"], "terms": rebuilt["terms"]}
    if rebuilt["clips"] != 80 or rebuilt["terms"] != 20:
        problems.append(f"一键重建索引的账不对：{rebuilt}")
    return problems, info


# ---------------------------------------------------------------- 3) 课前预生成

def check_pregen(tmp):
    problems = []
    info = {}
    text = "大家好。\n今天讲函数和方程。\n作业写在黑板上。\n这个定理我不懂。"
    sentences = pregen.split_sentences(text)
    info["sentences"] = sentences
    if len(sentences) != 4:
        problems.append(f"切句不对：{sentences}")

    # 缓存键：全角/标点/空白都不能让缓存失效（否则 ASR 出来的句子永远命中不了）
    keys = {
        pregen.cache_key("今天讲函数和方程。"),
        pregen.cache_key("今天讲函数和方程"),
        pregen.cache_key(" 今天讲函数和方程！ "),
        pregen.cache_key("今天讲函数和方程？"),
    }
    info["key_variants"] = len(keys)
    if len(keys) != 1:
        problems.append(f"标点/全角不同的同一句话生成了不同的缓存键：{keys}")

    lesson = pregen.pregen_lesson(text, name="测试讲稿")
    info["counts"] = lesson["counts"]
    if lesson["counts"]["sentences"] != 4:
        problems.append(f"整节课没出 4 句：{lesson['counts']}")
    if lesson["counts"]["missing_clip"]:
        problems.append(f"讲稿里有动作库没有的词：{lesson['counts']['missing_clip']}")
    starts = [row["start_ms"] for row in lesson["timeline"]]
    if starts != sorted(starts) or len(set(starts)) != len(starts):
        problems.append(f"整节课的时间轴不单调：{starts}")

    cache_dir = tmp / "cache"
    saved = pregen.store_lesson(lesson, cache_dir)
    info["saved_sentences"] = saved["sentences"]
    store = pregen.load_cache(cache_dir)
    info["cache_entries"] = len(store)
    if len(store) != 4:
        problems.append(f"缓存里不是 4 句：{len(store)}")
    if not Path(saved["manifest"]).exists():
        problems.append("整节课的方案没有存成 manifest")
    for sentence in sentences:
        if pregen.cache_key(sentence) not in store:
            problems.append(f"缓存里少了「{sentence}」")

    provider = pregen.CacheProvider(cache_dir=cache_dir)
    hit = provider.lookup("今天讲函数和方程。")
    miss = provider.lookup("量子隧穿实验")
    info["provider"] = provider.stats()
    if not hit:
        problems.append("缓存提供者没查到已预生成的句子")
    if miss:
        problems.append("缓存提供者查到了没预生成的句子")
    if provider.hits != 1 or provider.lookups != 2:
        problems.append(f"缓存的命中统计不对：{provider.stats()}")
    return problems, info


# ---------------------------------------------------------------- 4) 课中命中缓存

CACHED_SENTENCE = "今天讲函数和方程"
MISS_SENTENCE = "我们一起学习"


def _utterance(uid, final, zh, gloss):
    return {
        "id": uid,
        "zh": zh,
        "expected_gloss": gloss,
        "expected_marks": [],
        "expected_spatial": {},
        "expected_fingerspell": [],
        "asr": {
            "final": final,
            "confidence": 0.95,
            "speech_ms": 1600,
            "asr_latency_ms": 300,
            "tail_ms": 300,
            "partials": [{"at_ms": 900, "text": final}],
        },
    }


def check_cache_hit(tmp):
    """讲稿里的句子（缓存命中）与讲稿外的句子（实时）摆在一起对照。"""
    problems = []
    info = {}
    cache_dir = tmp / "cache"
    pregen.store_lesson(pregen.pregen_lesson("今天讲函数和方程。", name="单句"), cache_dir)

    script = {
        "name": "缓存命中自检",
        "utterances": [
            _utterance("C1", CACHED_SENTENCE, "今天讲函数和方程。", ["今天", "讲", "函数", "方程"]),
            _utterance("C2", MISS_SENTENCE, "我们一起学习。", ["我们", "一起", "学习"]),
        ],
    }
    from asr import ReplayAsr

    provider = pregen.CacheProvider(pregen.load_cache(cache_dir))
    session = Session(ReplayAsr(script), cache=provider)
    messages = run_replay(session)
    finals = {m["id"]: m for m in messages if m["type"] == "final"}
    # 注：``Session`` 自己按"第几句"编号（U1、U2），脚本里的 id 只是标注
    if set(finals) != {"U1", "U2"}:
        problems.append(f"没跑出两句：{sorted(finals)}")
        return problems, info

    hit, miss = finals["U1"], finals["U2"]
    info["hit"] = {"cached": hit["cached"], "source": hit["source"],
                   "gloss_ms": hit["latency"]["gloss_ms"], "lookup_ms": hit["latency"]["lookup_ms"],
                   "notes": hit["latency"]["notes"]}
    info["miss"] = {"cached": miss["cached"], "source": miss["source"]}
    if not hit["cached"] or hit["source"] != "cache":
        problems.append(f"讲稿里的句子没有命中缓存：{hit['cached']} / {hit['source']}")
    if hit["latency"]["gloss_ms"] != 0 or hit["latency"]["lookup_ms"] != 0:
        problems.append("命中缓存时 gloss / 查表两段还在计时（说明它们并没有被跳过）")
    if not any("缓存" in note for note in hit["latency"]["notes"]):
        problems.append(f"命中缓存的延迟里没说明原因：{hit['latency']['notes']}")
    if miss["cached"] or miss["source"] != "realtime":
        problems.append(f"讲稿外的句子不该命中缓存：{miss['cached']} / {miss['source']}")
    if hit["gloss"] != ["今天", "讲", "函数", "方程"]:
        problems.append(f"命中缓存的 gloss 应该是讲稿里那份：{hit['gloss']}")
    if hit["mode"] != "sign" or not hit["queue"]:
        problems.append("命中的句子没有排好动作队列（课中就打不出来了）")
    if provider.hits != 1:
        problems.append(f"缓存命中次数不是 1：{provider.hits}")
    info["summary_cached"] = session.summary()["cached"]
    if info["summary_cached"] != 1:
        problems.append(f"小结里的缓存命中数不对：{info['summary_cached']}")
    return problems, info


# ---------------------------------------------------------------- 5) 演示脚本

def check_demo_script(tmp):
    problems = []
    info = {}
    try:
        import server
    except Exception as exc:                      # pragma: no cover - 只有没装 fastapi 时走到
        info["skipped"] = f"没装 fastapi，跳过（{type(exc).__name__}: {exc}）"
        return problems, info

    steps = server.api_demo_script()["steps"]
    info["steps"] = [f"{s['id']}·{s['kind']}" for s in steps]
    if len(steps) != 5:
        problems.append(f"演示脚本不是 5 步：{len(steps)}")
    kinds = [s["kind"] for s in steps]
    if kinds != ["speak", "speak", "question", "feedback", "admin"]:
        problems.append(f"演示脚本的台阶顺序不对：{kinds}")

    library = Session(None, motion_index=DEFAULT_MOTION_INDEX).library
    for step in steps:
        if step["kind"] == "admin":
            if step.get("word") not in TERMS:
                problems.append(f"演示要改的术语不在词表里：{step.get('word')}")
            continue
        for field in ("display", "gloss"):
            if not step.get(field):
                problems.append(f"{step['id']} 缺少 {field}（语言层没算出来）")
        if step.get("missing"):
            problems.append(f"{step['id']} 的动作库缺词：{step['missing']}")
        for word in step.get("gloss", []):
            if word not in library.words:
                problems.append(f"{step['id']} 的 gloss 里有动作库没有的词：{word}")

    question = next((s for s in steps if s["kind"] == "question"), None)
    if not question:
        problems.append("演示脚本里没有疑问句那一步")
    else:
        info["question"] = {
            "display": question["display"],
            "marks": [m["type"] for m in question.get("non_manual", [])],
            "contrast": question.get("contrast_display"),
            "contrast_marks": [m["type"] for m in question.get("contrast_non_manual", [])],
        }
        if not any(m["type"] == "question" for m in question.get("non_manual", [])):
            problems.append("疑问句那一步没有疑问标记（表情差异就演不出来了）")
        if question.get("contrast_non_manual"):
            problems.append(f"疑问句的对照陈述句不该有标记：{question['contrast_non_manual']}")
        if not question.get("contrast_display"):
            problems.append("疑问句那一步没有对照的陈述句")
    return problems, info


# ---------------------------------------------------------------- 组装

def main():
    ap = argparse.ArgumentParser(description="M5 自检（任务 5.2 / 5.3 / 5.4）")
    ap.add_argument("--report", default=str(HERE / "reports" / "m5-report.json"))
    ap.add_argument("--archive", default=str(ROOT / "docs" / "m5-backend-report.json"))
    args = ap.parse_args()

    # 临时目录放在 pipeline/ 下、**用 mkdir 建**（不是 tempfile.mkdtemp）：
    # 受限环境下 mkdtemp 建的目录会写不进去（实测 PermissionError），mkdir 的可以。跑完就删。
    tmp = HERE / f"tmp-m5-{os.getpid()}"
    tmp.mkdir(parents=True, exist_ok=True)
    checks = []
    try:
        for name, func in (
            ("术语后台的读写（5.2）", check_admin),
            ("动作片段上传 / 替换（5.2）", check_motion_upload),
            ("课前预生成与缓存（5.3）", check_pregen),
            ("课中命中缓存（5.3，与实时通道对照）", check_cache_hit),
            ("3 分钟演示脚本（5.4）", check_demo_script),
        ):
            problems, info = func(tmp)
            checks.append({"name": name, "passed": not problems, "problems": problems, "info": info})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    for check in checks:
        print(f"[{'ok' if check['passed'] else '!!'}] {check['name']}")
        for problem in check["problems"]:
            print(f"      {problem}")
        if check["info"].get("skipped"):
            print(f"      （跳过：{check['info']['skipped']}）")
    admin = checks[0]["info"]
    lesson = checks[2]["info"]
    hit = checks[3]["info"]
    print(f"\n[m5] 术语后台：{admin.get('terms')} 条术语 / 改完立刻重写约定表={admin.get('doc_mentions')}"
          f" / 撤销能回到默认={admin.get('reset_source') == 'default'}")
    print(f"[m5] 课前预生成：{lesson.get('counts', {}).get('sentences')} 句 -> 缓存 "
          f"{lesson.get('cache_entries')} 条；键对全角/标点不敏感={lesson.get('key_variants') == 1}")
    if hit.get("hit"):
        print(f"[m5] 课中命中：cached={hit['hit']['cached']}（gloss_ms={hit['hit']['gloss_ms']}）"
              f" vs 讲稿外 cached={hit.get('miss', {}).get('cached')}")

    passed = all(check["passed"] for check in checks)
    report = {
        "milestone": "M5 产品化：后端自检（任务 5.2 / 5.3 / 5.4）",
        "generated": dt.datetime.now().isoformat(timespec="seconds"),
        "passed": passed,
        "checks": checks,
    }
    for path in (Path(args.report), Path(args.archive)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[m5] 报告 -> {path}")
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
