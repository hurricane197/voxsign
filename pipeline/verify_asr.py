"""M4 任务 4.1 的自检：热词、两种模式、流式行为、以及"没装 funasr 时不炸"。

六类检查，都要求拿数字说话：

1. **热词表**：20 个学科术语一个不少、空格分隔、和 ``words.py`` 同源（词表改了它必须跟着改）。
2. **真后端真的送了热词**：往 ``sys.modules`` 里塞一个假 ``funasr``，
   断言 ``AutoModel.generate`` 收到的 ``hotword`` 就是 ``build_hotwords()``，
   顺带查流式的 ``chunk_size`` / 左右看窗口、非流式的模型名。
   这条比"代码里确实写了 hotword="强，因为它验的是**运行时真的传进去了**。
3. **流式的中间结果只增不减**：真流式 ASR 的 partial 只会越吐越长；回放脚本照这个来，
   验收才能顺手查"中间结果有没有倒退"。
4. **热词救回了几句**：同一份演示稿开/关热词各跑一遍，数"术语听对了几个"。
   关热词必须**真的错**（错够好几个），否则这个对照没有说服力。
5. **没有 funasr 时的行为**：报一句能照着做的错（``pip install funasr``），
   而不是 ImportError 糊在脸上；采样率不对也直接报错，不"顺手猜"（猜错了听不出来，但识别率会掉）。
6. **PCM 小工具**：浮点↔16bit 往返、能量、时长——这三样错了，后面所有延迟数字都是假的。

用法::

    python verify_asr.py
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import types
from pathlib import Path

import asr as asr_mod
from asr import (
    FRAME_MS,
    SAMPLE_RATE,
    AsrUnavailable,
    OfflineFunAsr,
    ReplayAsr,
    StreamingFunAsr,
    build_hotwords,
    float32_to_pcm16,
    hotword_terms,
    iter_frames,
    ms_of,
    pcm16_to_float32,
    rms,
    silence,
)
from words import TERMS

HERE = Path(__file__).resolve().parent
DEMO = HERE / "asr_demo.json"


# ---------------------------------------------------------------- 1 热词表

def check_hotwords():
    problems = []
    terms = hotword_terms()
    hot = build_hotwords()
    if terms != list(TERMS):
        problems.append(f"热词与 words.py 的术语表不一致：{terms} vs {list(TERMS)}")
    if len(terms) != 20:
        problems.append(f"术语数量是 {len(terms)}，期望 20")
    if hot.split(" ") != terms:
        problems.append("热词串不是用单个空格分隔的术语序列（FunASR 按空格切）")
    if any(" " in term for term in terms):
        problems.append("术语本身含空格：热词串会被切坏")
    if len(set(terms)) != len(terms):
        problems.append("热词里有重复（重复会加倍偏置，属于手滑）")
    if [w for w in terms if w not in TERMS]:
        problems.append("热词里混进了词表外的词（会稀释术语偏置）")
    return problems, {"count": len(terms), "chars": len(hot), "hotwords": hot}


# ---------------------------------------------------------------- 2 真后端传参数

def _fake_funasr(record):
    """假 funasr 模块：AutoModel 只记账，generate 回一句假文本。"""
    module = types.ModuleType("funasr")

    class FakeModel:
        def __init__(self, **kwargs):
            record.append({"init": kwargs})

        def generate(self, **kwargs):
            record.append({"generate": {k: v for k, v in kwargs.items() if k != "input"}})
            is_final = kwargs.get("is_final", True)
            text = "老师" if is_final is False else "老师今天上课讲什么"
            return [{"text": text, "confidence": 0.91}]

    module.AutoModel = FakeModel
    return module


def _drive(engine, ms):
    """往引擎里灌 ms 毫秒静音，返回事件列表。"""
    events = list(engine.push(b""))
    for frame in iter_frames(silence(ms)):
        events += engine.push(frame)
    events += engine.finish()
    return events


def check_real_backend_hotwords():
    problems = []
    record = []
    original = sys.modules.get("funasr")
    sys.modules["funasr"] = _fake_funasr(record)
    hot = build_hotwords()
    try:
        streaming = StreamingFunAsr()
        streaming.start(SAMPLE_RATE, hot)
        events = _drive(streaming, 2000)
        partials = [e for e in events if e["type"] == "partial"]
        finals = [e for e in events if e["type"] == "final"]
        if not partials:
            problems.append("流式后端一块一块喂进去也没出 partial")
        if len(finals) != 1:
            problems.append(f"流式后端出了 {len(finals)} 个 final，期望 1")
        calls = [item["generate"] for item in record if "generate" in item and "is_final" in item["generate"]]
        if not calls:
            problems.append("流式后端没有按分块调用 generate（is_final 参数都没传）")
        for call in calls:
            if call.get("hotword") != hot:
                problems.append(f"generate 收到的 hotword 不是热词串：{call.get('hotword')!r}")
            if call.get("chunk_size") != [0, 10, 5]:
                problems.append(f"chunk_size 不是 [0, 10, 5]：{call.get('chunk_size')}")
            if call.get("encoder_chunk_look_back") != 4 or call.get("decoder_chunk_look_back") != 1:
                problems.append("左右看窗口没传对（这两个参数错了中间结果会抖）")
        if calls and calls[-1].get("is_final") is not True:
            problems.append("最后一块没有标记 is_final=True（流式不会 flush 出 final）")
        streaming_blocks = len(calls)
        streaming_models = [item["init"]["model"] for item in record if "init" in item]

        record.clear()
        offline = OfflineFunAsr()
        offline.start(SAMPLE_RATE, hot)
        events = _drive(offline, 1600)
        calls = [item["generate"] for item in record if "generate" in item]
        if len(calls) != 1:
            problems.append(f"非流式后端调了 {len(calls)} 次 generate，期望 1（整句一次）")
        elif calls[0].get("hotword") != hot:
            problems.append("非流式后端没有送热词")
        if [e for e in events if e["type"] == "partial"]:
            problems.append("非流式后端不该出 partial")
        # 两个后端各加载一次，模型名必须不同（先非流式后流式 = 两套模型）
        names = streaming_models + [item["init"]["model"] for item in record if "init" in item]
        calls_made = len(calls)
        if "paraformer-zh-streaming" not in names or "paraformer-zh" not in names:
            problems.append(f"两个后端用的模型名不对：{names}")
        if len(set(names)) != 2:
            problems.append(f"流式与非流式用的是同一个模型：{names}")
    finally:
        if original is None:
            sys.modules.pop("funasr", None)
        else:
            sys.modules["funasr"] = original
    return problems, {"streaming_blocks": streaming_blocks, "offline_calls": calls_made}


# ---------------------------------------------------------------- 3 流式单调

def check_streaming_monotone():
    problems = []
    growth = []
    engine = ReplayAsr.from_file(DEMO)
    engine.start(SAMPLE_RATE, build_hotwords())
    events = []
    for utterance in engine.utterances:
        # 一直喂到这句的 final 出来（不按估算帧数喂，理由见 docs/M4 那张表）
        for _ in range(80):
            batch = engine.push(silence(FRAME_MS))
            events += batch
            if any(e["type"] == "final" and e["utterance"] == utterance["id"] for e in batch):
                break
    events += engine.finish()
    by_utterance = {}
    for event in events:
        by_utterance.setdefault(event.get("utterance"), []).append(event)
    for utterance in engine.utterances:
        sequence = by_utterance.get(utterance["id"], [])
        partials = [e["text"] for e in sequence if e["type"] == "partial"]
        finals = [e["text"] for e in sequence if e["type"] == "final"]
        if not finals:
            problems.append(f"{utterance['id']} 没有 final")
            continue
        final = finals[-1]
        if len(partials) < 1:
            problems.append(f"{utterance['id']} 没有中间结果（流式就没意义了）")
        lengths = [len(text) for text in partials]
        if lengths != sorted(lengths) or len(set(lengths)) != len(lengths):
            problems.append(f"{utterance['id']} 中间结果长度不是严格递增：{lengths}")
        for text in partials:
            if not final.startswith(text):
                problems.append(f"{utterance['id']} 的中间结果不是 final 的前缀：{text!r} vs {final!r}")
        if partials:
            growth.append(len(partials))
    return problems, {"utterances": len(engine.utterances), "partials_per_utterance": growth}


# ---------------------------------------------------------------- 4 热词救回几句

def _term_sentences():
    payload = json.loads(DEMO.read_text(encoding="utf-8"))
    rows = []
    for utterance in payload["utterances"]:
        terms = [w for w in utterance["expected_gloss"] if w in TERMS]
        if terms:
            rows.append((utterance, terms))
    return rows


def _heard_terms(utterance, hotwords_enabled):
    """这句里期望的术语，有几个在识别文本里原样出现。"""
    asr = utterance["asr"]
    text = asr["final"] if hotwords_enabled else asr.get("no_hotword_final", asr["final"])
    return [w for w in utterance["expected_gloss"] if w in TERMS and w in text]


def check_hotword_rescue():
    problems = []
    rows = _term_sentences()
    expected_terms = sum(len(terms) for _, terms in rows)
    on = sum(len(_heard_terms(u, True)) for u, _ in rows)
    off = sum(len(_heard_terms(u, False)) for u, _ in rows)
    if off > expected_terms * 0.3:
        problems.append(f"关掉热词居然还听对了 {off}/{expected_terms} 个术语——这个对照太弱，救不回来也看不出来")
    # 本稿里 D07 的 集合 被听成 几何 是**故意留的残余错误**（热词也算不过常用词），
    # 所以门槛是 ≥90% 而不是 100%——刚好对上 M4 验收的 8/10。
    if on < expected_terms * 0.9:
        problems.append(f"开着热词也只听对 {on}/{expected_terms} 个术语（低于 90%）")
    if on <= off:
        problems.append("开热词没有变好，说明热词没生效")
    detail = []
    for utterance, terms in rows:
        before = _heard_terms(utterance, False)
        after = _heard_terms(utterance, True)
        detail.append({"id": utterance["id"], "terms": terms, "without_hotwords": before, "with_hotwords": after})
    return problems, {"term_sentences": len(rows), "terms": expected_terms,
                      "termed_heard_with_hotwords": on, "termed_heard_without": off,
                      "rescued": on - off, "detail": detail}


# ---------------------------------------------------------------- 5 缺 funasr / 采样率

def check_unavailable_paths():
    problems = []
    notes = []
    try:
        import funasr  # noqa: F401, PLC0415

        notes.append("本机装了 funasr：跳过「没装时的报错文案」这一项（换台机器跑才验得到）")
    except Exception:
        try:
            OfflineFunAsr().transcribe(silence(1000))
            problems.append("没装 funasr 却没报错——说明它悄悄用了别的后端")
        except AsrUnavailable as exc:
            if "pip install funasr" not in str(exc):
                problems.append(f"报错文案没告诉人怎么装：{exc}")
        except Exception as exc:                       # noqa: BLE001
            problems.append(f"没装 funasr 时抛的是 {type(exc).__name__}，应该抛 AsrUnavailable")

    # 采样率不对：必须在**加载模型之前**就报错（否则白等几分钟下模型）
    for engine in (StreamingFunAsr(), OfflineFunAsr()):
        try:
            engine.start(44100, build_hotwords())
            problems.append(f"{type(engine).__name__} 接受了 44.1kHz 的音频")
        except AsrUnavailable as exc:
            if "16000" not in str(exc):
                problems.append(f"采样率报错没提 16000Hz：{exc}")
    return problems, {"notes": notes}


# ---------------------------------------------------------------- 6 PCM 工具

def check_pcm_tools():
    problems = []
    samples = [0.0, 0.5, -0.5, 0.999, -1.0, 1.0, 2.0, -2.0]
    pcm = float32_to_pcm16(samples)
    back = pcm16_to_float32(pcm)
    for original, value in zip(samples, back):
        expected = max(-1.0, min(1.0, original))
        if abs(expected - value) > 1.0 / 32767 + 1e-9:
            problems.append(f"浮点往返误差过大：{original} -> {value}")
    if abs(rms(silence(100))) > 1e-6:
        problems.append("静音的能量不是 0")
    tone = [math.sin(2 * math.pi * 440 * i / SAMPLE_RATE) for i in range(1600)]
    if rms(float32_to_pcm16(tone)) < 0.5:
        problems.append("440Hz 正弦的能量算出来偏低（能量门限会误判成静音）")
    if abs(ms_of(silence(500)) - 500) > 1e-6:
        problems.append(f"时长换算不对：{ms_of(silence(500))}")
    return problems, {"frame_ms": FRAME_MS, "sample_rate": SAMPLE_RATE,
                      "frame_bytes": asr_mod.frame_bytes()}


# ---------------------------------------------------------------- 组装

def main():
    ap = argparse.ArgumentParser(description="M4 任务 4.1：ASR 接入自检")
    ap.add_argument("--demo", default=str(DEMO))
    ap.add_argument("--report", default=str(HERE / "reports" / "asr-report.json"))
    ap.add_argument("--archive", default=str(HERE.parent / "docs" / "m4-asr-report.json"))
    args = ap.parse_args()

    checks = []

    problems, info = check_hotwords()
    checks.append({"name": "热词表（20 个学科术语）", "passed": not problems,
                   "problems": problems, "info": info})

    problems, info = check_real_backend_hotwords()
    checks.append({"name": "真后端把热词/分块参数传进 generate", "passed": not problems,
                   "problems": problems, "info": info})

    problems, info = check_streaming_monotone()
    checks.append({"name": "流式中间结果只增不减且是 final 的前缀", "passed": not problems,
                   "problems": problems, "info": info})

    problems, info = check_hotword_rescue()
    checks.append({"name": "热词救回了多少术语", "passed": not problems,
                   "problems": problems, "info": info})

    problems, info = check_unavailable_paths()
    checks.append({"name": "缺 funasr / 采样率不对时的报错", "passed": not problems,
                   "problems": problems, "info": info})

    problems, info = check_pcm_tools()
    checks.append({"name": "PCM 浮点↔16bit / 能量 / 时长", "passed": not problems,
                   "problems": problems, "info": info})

    for check in checks:
        print(f"[{'ok' if check['passed'] else '!!'}] {check['name']}")
        for problem in check["problems"]:
            print(f"      {problem}")
        for note in check.get("info", {}).get("notes", []):
            print(f"      （{note}）")

    rescue = checks[3]["info"]
    print(f"\n[asr] 热词：术语听对 开热词 {rescue['termed_heard_with_hotwords']}/{rescue['terms']}"
          f"，关热词 {rescue['termed_heard_without']}/{rescue['terms']}"
          f" -> 救回 {rescue['rescued']} 个")
    passed = all(check["passed"] for check in checks)
    report = {
        "milestone": "M4 语音接入：ASR 自检（任务 4.1）",
        "passed": passed,
        "engine_installed": "funasr" in sys.modules or _has_funasr(),
        "checks": checks,
    }
    for path in (Path(args.report), Path(args.archive)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[asr] 报告 -> {path}")
    print(f"\n[asr] 自检{'全部通过' if passed else '有不通过项'}")
    if not passed:
        raise SystemExit(1)


def _has_funasr():
    try:
        import funasr  # noqa: F401, PLC0415

        return True
    except Exception:
        return False


if __name__ == "__main__":
    main()
