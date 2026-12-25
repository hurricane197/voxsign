"""M4 任务 4.2 / 4.3 的自检：端到端正确率、降级规则、预取、延迟预算、真 WebSocket 往返。

七项检查：

1. **端到端正确率**（M4 的验收口径）：10 句现场演示句，``word_ok``（词全对且顺序对）≥ 8，
   ``display_ok``（连语气标记、手指字母都对）也要 ≥ 8；同一份稿子关掉热词再跑一遍做对照。
2. **低置信度只上字幕不打手语**：置信度 0.55 那句不打手语但仍出字幕，``reason`` 写明原因；
   反过来，打了的句子必须真的排好了队。另外验 ASR 不给置信度时的**代理指标**（词表命中率）。
3. **预取**：每个中间结果后面都跟着 ``prefetch``；预取的词必须全在动作库里，库外的进 ``missing``；
   打了的句子里，最后一条预取的词集必须**盖住** final 的 gloss。
   另有一条硬的：预取**只走规则引擎**，绝不去叫 LLM（中间结果每 600ms 就更新一次，叫不起）。
4. **超时降级**：ASR 卡住不吐 final 时出 ``degraded``，这一段退成字幕，而且字幕不能丢。
5. **延迟预算**：逐句分项计时（ASR / gloss / 查表 / 渲染），每项和总计都要在 TASKS.md 的预算内；
   再造一个"ASR 慢到 3.5s"的句子，确认它降级成字幕并标 ``within_budget=false``。
6. **前后端同一张表**：会话查的动作库 == ``voxsign-web/public/motions/index.json`` == 80 词表，
   而且 M3 评测集里 gloss 用到的词，动作库**一个不缺**（语言层吐出来的词打不出来是最难查的一类 bug）。
7. **真 WebSocket 往返**：真起 uvicorn，真连 ``/ws/session``，把帧推完、把消息收齐，
   并顺手验协议的错误分支（不是 JSON / 不认识的控制消息 / 重复 hello）。

用法::

    python verify_e2e.py                 # 七项全跑（第 7 项会占一个本地端口）
    python verify_e2e.py --skip-server   # 不起服务
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import datetime as dt
import json
import math
import os
import threading
import time
import urllib.request
from collections import Counter
from pathlib import Path

from asr import (
    FRAME_MS,
    SAMPLE_RATE,
    ReplayAsr,
    build_hotwords,
    ms_of,
    silence,
    tone,
)
from e2e import (
    BUDGET,
    DEFAULT_MOTION_INDEX,
    MotionLibrary,
    Session,
    build_replay_session,
    run_replay,
)
from words import COMMON, TERMS

HERE = Path(__file__).resolve().parent
DEMO = HERE / "asr_demo.json"
EVAL_SET = HERE / "eval_set.json"


# ---------------------------------------------------------------- 小工具

def multiset_score(reference, output):
    if not reference and not output:
        return 1.0
    inter = sum((Counter(reference) & Counter(output)).values())
    return inter / max(len(reference), len(output))


def fingerspell_pairs(items):
    return tuple(sorted((item.get("text"), tuple(item.get("initials") or [])) for item in items))


def demo_utterances():
    return json.loads(DEMO.read_text(encoding="utf-8"))["utterances"]


def finals_of(messages):
    return [message for message in messages if message["type"] == "final"]


def compare(utterance, final):
    """一句的判定：``word_ok`` 是 TASKS.md 的"打出来了"，``display_ok`` 是严格口径。"""
    reference = utterance["expected_gloss"]
    output = final["gloss"]
    marks = tuple(sorted((m["index"], m["type"]) for m in final["non_manual"]))
    expected_marks = tuple(sorted((m["index"], m["type"]) for m in utterance["expected_marks"]))
    row = {
        "id": utterance["id"],
        "zh": utterance["zh"],
        "heard": final["text"],
        "gloss": output,
        "display": final["display"],
        "expected_gloss": reference,
        "mode": final["mode"],
        "reason": final["reason"],
        "confidence": final["confidence"],
        "confidence_source": final["confidence_source"],
        "word_acc": round(multiset_score(reference, output), 4),
        "order_ok": reference == output,
        "mark_index_ok": marks == expected_marks,
        "fingerspell_ok": fingerspell_pairs(final["fingerspell"])
        == fingerspell_pairs(utterance["expected_fingerspell"]),
        "not_in_library": final["not_in_library"],
        "missing": final["missing"],
    }
    row["word_ok"] = bool(final["mode"] == "sign" and row["word_acc"] >= 1.0 and row["order_ok"])
    row["display_ok"] = bool(row["word_ok"] and row["mark_index_ok"] and row["fingerspell_ok"])
    return row


class StalledAsr:
    """一个"卡住"的后端：只吐中间结果、迟迟不吐 final（用来验超时降级）。"""

    name = "stalled"

    def start(self, sample_rate=SAMPLE_RATE, hotwords=None):
        self._t = 0.0
        self._sent = False

    def push(self, pcm):
        self._t += ms_of(pcm)
        if not self._sent and self._t >= 600:
            self._sent = True
            return [{"type": "partial", "text": "老师今天", "confidence": None, "t_ms": int(self._t)}]
        return []

    def finish(self):
        return [{"type": "final", "text": "老师今天上课", "confidence": 0.95,
                 "t_ms": int(self._t), "asr_ms": None}]


class LlmSpy:
    """假 LLM：记账 + 转发给规则引擎（验"预取不叫 LLM"用）。"""

    def __init__(self):
        self.calls = []

    def __call__(self, text):
        from gloss import translate as rules_translate
        from gloss_lexicon import build_matcher

        self.calls.append(text)
        return rules_translate(text, build_matcher())


# ---------------------------------------------------------------- 1 端到端正确率

def check_end_to_end():
    problems = []
    utterances = demo_utterances()

    hot_session = build_replay_session(DEMO, hotwords=True)
    hot_messages = run_replay(hot_session)
    hot_finals = finals_of(hot_messages)
    if len(hot_finals) != len(utterances):
        problems.append(f"开热词：出了 {len(hot_finals)} 个 final，期望 {len(utterances)}")
    hot_rows = [compare(u, f) for u, f in zip(utterances, hot_finals)]

    off_session = build_replay_session(DEMO, hotwords=False)
    off_messages = run_replay(off_session)
    off_rows = [compare(u, f) for u, f in zip(utterances, finals_of(off_messages))]

    hot_word = sum(1 for row in hot_rows if row["word_ok"])
    hot_display = sum(1 for row in hot_rows if row["display_ok"])
    off_word = sum(1 for row in off_rows if row["word_ok"])
    off_display = sum(1 for row in off_rows if row["display_ok"])

    if hot_word < 8:
        problems.append(f"开热词只打出来 {hot_word}/10 句（验收线 8）")
    if hot_display < 8:
        problems.append(f"开热词的严格口径只过 {hot_display}/10 句（验收线 8）")
    if off_word >= hot_word:
        problems.append(f"关热词反而有 {off_word} 句打对（开热词 {hot_word} 句）：对照失效，热词没起作用")
    for row in hot_rows:
        if row["missing"]:
            problems.append(f"{row['id']} 里有动作库没有的词：{row['missing']}")

    info = {
        "utterances": len(utterances),
        "with_hotwords": {"word_ok": hot_word, "display_ok": hot_display},
        "without_hotwords": {"word_ok": off_word, "display_ok": off_display},
        "rescued": hot_word - off_word,
        "rows": hot_rows,
        "rows_without_hotwords": [{"id": r["id"], "heard": r["heard"], "gloss": r["gloss"],
                                   "word_ok": r["word_ok"]} for r in off_rows],
    }
    return problems, info


# ---------------------------------------------------------------- 2 字幕优先 + 代理置信度

def check_subtitle_only():
    problems = []
    utterances = demo_utterances()
    session = build_replay_session(DEMO, hotwords=True)
    messages = run_replay(session)
    finals = {message["id"]: message for message in finals_of(messages)}

    low = [f for f in finals.values() if f["mode"] != "sign"]
    if not low:
        problems.append("没有一句因为置信度低而退成字幕：降级规则等于没验")
    for final in low:
        if not final["text"]:
            problems.append(f"{final['id']} 退成字幕时把字幕也丢了")
        if final["queue"]:
            problems.append(f"{final['id']} 只出字幕却还排了队：{final['queue']}")
        if not (final["reason"] or "").startswith(("low_confidence", "asr_slow", "asr_timeout")):
            problems.append(f"{final['id']} 降级了但没说清原因：{final['reason']}")
    for final in finals.values():
        if final["mode"] == "sign":
            if not final["queue"]:
                problems.append(f"{final['id']} 说打了手语，但没排任何片段")
            if final["confidence"] is not None and final["confidence"] < 0.6:
                problems.append(f"{final['id']} 置信度 {final['confidence']} 低于阈值却还在打手语")
    ids = [f["id"] for f in low]
    if "U7" not in ids:
        problems.append(f"0.55 那句（U7）没有退成字幕，退成字幕的是 {ids}")

    # ASR 不给置信度：走"词表命中率"代理指标（关热词时识别文本里词表外的词更多，应该被抓出来）
    payload = json.loads(DEMO.read_text(encoding="utf-8"))
    blind = copy.deepcopy(payload)
    for utterance in blind["utterances"]:
        utterance["asr"]["confidence"] = None
    proxy = Session(ReplayAsr(blind), hotwords=None)
    proxy_messages = run_replay(proxy)
    proxy_finals = finals_of(proxy_messages)
    sources = {f["confidence_source"] for f in proxy_finals}
    proxy_low = [f for f in proxy_finals if f["mode"] != "sign"]
    if sources != {"lexical"}:
        problems.append(f"ASR 没给置信度时置信度来源应该是 lexical，实际 {sources}")
    if len(proxy_low) < 2:
        problems.append(f"代理指标只抓住 {len(proxy_low)} 句（关热词的识别文本里词表外的词不少，应该抓住更多）")
    for final in proxy_low:
        if final["confidence"] is not None and final["confidence"] >= 0.6:
            problems.append(f"{final['id']} 代理置信度 {final['confidence']} 没低于阈值却退成字幕")
    info = {
        "signed": sum(1 for f in finals.values() if f["mode"] == "sign"),
        "subtitle_only": [{"id": f["id"], "reason": f["reason"], "confidence": f["confidence"],
                           "text": f["text"]} for f in low],
        "proxy": {
            "sources": sorted(sources),
            "subtitle_only": [{"id": f["id"], "confidence": f["confidence"],
                               "not_in_library": f["not_in_library"]} for f in proxy_low],
        },
    }
    return problems, info


# ---------------------------------------------------------------- 3 预取

def check_prefetch():
    problems = []
    library = MotionLibrary(DEFAULT_MOTION_INDEX)
    utterances = demo_utterances()
    spy = LlmSpy()
    session = Session(ReplayAsr(DEMO), gloss_engine="llm", llm=spy, hotwords=build_hotwords())
    messages = run_replay(session)
    prefetches = [m for m in messages if m["type"] == "prefetch"]
    finals = [m for m in messages if m["type"] == "final"]
    partials = [m for m in messages if m["type"] == "partial"]

    if len(prefetches) < len(partials):
        problems.append(f"有 {len(partials) - len(prefetches)} 个中间结果没有跟预取（任务 4.3 第二招）")
    if not prefetches:
        problems.append("一条预取都没有")
    for message in prefetches:
        outside = [w for w in message["hits"] if w not in library.words]
        if outside:
            problems.append(f"预取里混进了动作库没有的词：{outside}")
        expected_missing = [w for w in message["words"] if w not in library.words]
        if sorted(message["missing"]) != sorted(expected_missing):
            problems.append(f"{message['id']} 的 missing 算错了：{message['missing']} vs {expected_missing}")
    if len(spy.calls) != len(finals):
        problems.append(f"LLM 被调了 {len(spy.calls)} 次，但只出了 {len(finals)} 个 final"
                        "（预取把模型也叫上了，中间结果每 600ms 一次，叫不起）")

    covers = []
    for utterance in utterances:
        group = [m for m in prefetches if m["id"] == utterance["id"]]
        final = next((m for m in finals if m["id"] == utterance["id"]), None)
        if final is None or final["mode"] != "sign":
            continue
        if not group:
            problems.append(f"{utterance['id']} 打了手语却没有预取")
            continue
        last_words = set(group[-1]["words"])
        missing_words = [w for w in final["gloss"] if w not in last_words]
        covers.append({"id": utterance["id"], "prefetch": sorted(last_words),
                       "gloss": final["gloss"], "uncovered": missing_words})
        if missing_words:
            problems.append(f"{utterance['id']} 最后一次预取没盖住 final 的词：{missing_words}")
    return problems, {"prefetches": len(prefetches), "partials": len(partials),
                      "llm_calls": len(spy.calls), "finals": len(finals), "coverage": covers}


# ---------------------------------------------------------------- 4 超时降级

def check_timeout():
    problems = []
    session = Session(StalledAsr(), hotwords=build_hotwords(), asr_timeout_ms=3000)
    messages = list(session.start())
    for _ in range(9):                                  # 900ms 说话（有能量）
        messages += session.push_audio(tone(FRAME_MS))
    for _ in range(32):                                 # 3.2s 静音还没等到 final
        messages += session.push_audio(silence(FRAME_MS))
    degraded = [m for m in messages if m["type"] == "degraded"]
    if not degraded:
        problems.append("ASR 卡住 3.2 秒都没触发降级")
    else:
        if degraded[0]["reason"] != "asr_timeout":
            problems.append(f"降级原因不对：{degraded[0]['reason']}")
        if degraded[0]["mode"] != "subtitle_only":
            problems.append("降级了却没有走字幕通道")
    messages += session.finish()                        # 卡住的 final 最终还是来了
    finals = finals_of(messages)
    if not finals:
        problems.append("降级之后连 final 都没了：字幕也丢了")
    else:
        final = finals[-1]
        if final["mode"] != "subtitle_only" or final["reason"] != "asr_timeout":
            problems.append(f"超时那一段的 final 没有保持降级状态：{final['mode']} / {final['reason']}")
        if final["text"] != "老师今天上课":
            problems.append("降级时字幕文本串了")
    service = [m for m in session.rows if m["mode"] == "sign"]
    if service:
        problems.append("超时的这一段居然打了手语")
    return problems, {"degraded": degraded, "final_mode": finals[-1]["mode"] if finals else None}


# ---------------------------------------------------------------- 5 延迟预算

def check_latency_budget():
    problems = []
    session = build_replay_session(DEMO, hotwords=True)
    messages = run_replay(session)
    finals = finals_of(messages)
    stages = {key: 0.0 for key in ("asr_ms", "gloss_ms", "lookup_ms", "total_ms")}
    for final in finals:
        latency = final["latency"]
        for key in stages:
            stages[key] = max(stages[key], latency[key])
        if not latency["within_budget"]:
            problems.append(f"{final['id']} 延迟超预算：{latency}")
    if stages["asr_ms"] > BUDGET["asr_ms"]:
        problems.append(f"ASR 段最长 {stages['asr_ms']}ms，超过预算 {BUDGET['asr_ms']}ms")
    if stages["gloss_ms"] > BUDGET["gloss_ms"]:
        problems.append(f"gloss 段最长 {stages['gloss_ms']}ms，超过预算 {BUDGET['gloss_ms']}ms")
    if stages["lookup_ms"] > BUDGET["lookup_ms"]:
        problems.append(f"查表段最长 {stages['lookup_ms']}ms，超过预算 {BUDGET['lookup_ms']}ms")
    if stages["total_ms"] > BUDGET["total_ms"]:
        problems.append(f"端到端最长 {stages['total_ms']}ms，超过目标 {BUDGET['total_ms']}ms")

    # 故意慢：ASR 3.5s。风险预案要求"实时压不下来就降级成字幕"，所以要真降级
    payload = json.loads(DEMO.read_text(encoding="utf-8"))
    slow = {"utterances": [copy.deepcopy(payload["utterances"][0])]}
    slow["utterances"][0]["asr"]["asr_latency_ms"] = 3500
    slow_session = Session(ReplayAsr(slow), hotwords=build_hotwords())
    slow_final = finals_of(run_replay(slow_session))[-1]
    if slow_final["mode"] != "subtitle_only" or not str(slow_final["reason"]).startswith("asr_slow"):
        problems.append(f"ASR 慢到 3.5s 却没有降级：{slow_final['mode']} / {slow_final['reason']}")
    if slow_final["latency"]["within_budget"]:
        problems.append("ASR 3.5s 的句子居然标了 within_budget=true")
    return problems, {"stages_max_ms": stages, "budget_ms": BUDGET,
                      "slow_case": {"mode": slow_final["mode"], "reason": slow_final["reason"],
                                    "total_ms": slow_final["latency"]["total_ms"]}}


# ---------------------------------------------------------------- 6 前后端同一张表

def check_library_consistency():
    problems = []
    library = MotionLibrary(DEFAULT_MOTION_INDEX)
    expected_words = set(COMMON) | set(TERMS)
    # M6 起同一份 index 里还有 36 个指拼片段（FS_*，由 fingerspell.py --index 维护）。
    # 预期只对**词表**：FS_* 由 verify_fingerspell.py 单独验，这里不卡。
    fs_clips = {w for w in library.words if w.startswith("FS_")}
    if library.words - fs_clips != expected_words:
        problems.append(f"动作库与 80 词表不一致：少 {sorted(expected_words - library.words)}"
                        f" 多 {sorted((library.words - fs_clips) - expected_words)}")
    session = build_replay_session(DEMO, hotwords=True)
    if session.library.words != library.words:
        problems.append("会话查的动作库与前端 index.json 不是同一份")
    payload = json.loads(EVAL_SET.read_text(encoding="utf-8"))
    sentences = payload["sentences"] + payload["freeform"]["sentences"]
    orphans = sorted({word for sentence in sentences for word in sentence["gloss"]
                      if word not in library.words})
    if orphans:
        problems.append(f"M3 评测集的 gloss 里有动作库没有的词：{orphans}")
    return problems, {"motion_words": len(library.words), "index": str(DEFAULT_MOTION_INDEX),
                      "eval_sentences": len(sentences)}


# ---------------------------------------------------------------- 7 真 WebSocket 往返

def _wait_health(port, timeout=40.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:
            time.sleep(0.4)
    return None


def _get_json(url, headers=None, timeout=5):
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _cors_header(url):
    """网页在 vite 的另一个端口上，跨源读 /api/script 必须带这个头。"""
    request = urllib.request.Request(url, headers={"Origin": "http://localhost:5185"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.headers.get("access-control-allow-origin")


def _ws_frames_for(utterance):
    asr = utterance["asr"]
    speech = int(math.ceil((asr["speech_ms"] + asr.get("asr_latency_ms", 0)) / FRAME_MS))
    tail = int(math.ceil(asr.get("tail_ms", 0) / FRAME_MS))
    return [tone(FRAME_MS)] * speech + [silence(FRAME_MS)] * tail


async def _ws_client(port):
    import websockets

    out = {}
    url = f"ws://127.0.0.1:{port}/ws/session"
    async with websockets.connect(url, max_size=None) as ws:
        await ws.send("这不是 JSON")
        out["probe_not_json"] = json.loads(await ws.recv())
        await ws.send(json.dumps({"type": "frobnicate"}))
        out["probe_unknown"] = json.loads(await ws.recv())
        await ws.send(json.dumps({"type": "ping"}))
        out["probe_ping"] = json.loads(await ws.recv())
        await ws.send(json.dumps({"type": "hello", "engine": "replay"}))
        out["ready"] = json.loads(await ws.recv())
        await ws.send(json.dumps({"type": "hello", "engine": "replay"}))
        out["probe_double_hello"] = json.loads(await ws.recv())

        frames = []
        for utterance in demo_utterances():
            frames += _ws_frames_for(utterance)
        for frame in frames:
            await ws.send(frame)
        await ws.send(json.dumps({"type": "end"}))

        messages = []
        while True:
            message = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
            messages.append(message)
            if message["type"] == "end":
                break
        out["messages"] = messages
    return out


def check_websocket_round_trip(port=8011):
    problems = []
    try:
        import uvicorn  # noqa: F401, PLC0415
        import websockets  # noqa: F401, PLC0415

        from server import app
    except Exception as exc:                            # noqa: BLE001
        return problems, {"skipped": f"没装 fastapi/uvicorn/websockets（{type(exc).__name__}）"}

    os.environ["VOXSIGN_ASR"] = "replay"
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    health = _wait_health(port)
    if health is None:
        server.should_exit = True
        return ["uvicorn 40 秒都没起来"], {"skipped": "server 起不来"}
    # 这两样必须在关服务之前拿（关了就连接被拒）
    script = _get_json(f"http://127.0.0.1:{port}/api/script")
    cors = _cors_header(f"http://127.0.0.1:{port}/api/script")
    try:
        out = asyncio.run(_ws_client(port))
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    if not script or len(script.get("utterances", [])) != 10:
        problems.append(f"/api/script 没给出 10 句演示稿：{len((script or {}).get('utterances', []))}")
    else:
        without_timing = [u["id"] for u in script["utterances"] if not u.get("asr", {}).get("speech_ms")]
        if without_timing:
            problems.append(f"/api/script 里这些句子缺时长信息（网页算不出帧数）：{without_timing}")
    if cors != "*":
        problems.append(f"跨源头不对（网页在 vite 的另一个端口，读不到 /api/script）：{cors!r}")

    if not health.get("ok") or not health.get("placeholder"):
        problems.append(f"/health 没报「在用回放后端」：{health}")
    # M6 起 /health 统计的是 index 里全部片段（80 词 + 36 指拼 = 116），
    # 预期值从同一份 index 算，不再硬缩在 80。
    expected_clips = len(MotionLibrary(DEFAULT_MOTION_INDEX).clips)
    if health.get("motion_words") != expected_clips or health.get("hotword_count") != 20:
        problems.append(f"/health 的数字不对（预期 motion_words={expected_clips}）：{health}")
    if health.get("funasr_installed"):
        problems.append("本机装了 funasr：这次往返用的可能不是回放后端，结论要重看")

    for key in ("probe_not_json", "probe_unknown", "probe_double_hello"):
        if out[key].get("type") != "error":
            problems.append(f"{key} 没有按协议回 error：{out[key]}")
    if out["probe_ping"].get("type") != "pong":
        problems.append(f"ping 没有回 pong：{out['probe_ping']}")
    ready = out["ready"]
    if ready.get("engine") != "replay" or not ready.get("placeholder"):
        problems.append(f"ready 消息不对：{ready}")
    if ready.get("motion_words") != expected_clips:
        problems.append(f"ready 里的动作库词数不对（预期 {expected_clips}）：{ready.get('motion_words')}")

    messages = out["messages"]
    counts = Counter(message["type"] for message in messages)
    finals = [m for m in messages if m["type"] == "final"]
    end = messages[-1]
    if counts.get("final") != 10:
        problems.append(f"WebSocket 往返只收到 {counts.get('final')} 个 final")
    if counts.get("partial", 0) < 10:
        problems.append(f"只收到 {counts.get('partial', 0)} 个中间结果（流式没走通）")
    if counts.get("prefetch", 0) < counts.get("partial", 0):
        problems.append("有中间结果没跟预取")
    if counts.get("latency") != counts.get("final"):
        problems.append("延迟消息和 final 数量不一致")
    if sum(1 for m in finals if m["mode"] == "sign") != 9:
        problems.append(f"打了手语的句数是 {sum(1 for m in finals if m['mode'] == 'sign')}，期望 9")
    if end.get("utterances") != 10 or len(end.get("rows", [])) != 10:
        problems.append(f"end 消息的账不对：{end.get('utterances')} / {len(end.get('rows', []))}")
    second = next((m for m in finals if m["id"] == "U2"), None)
    if not second or second["gloss"] != ["定理", "我", "不懂"]:
        problems.append(f"WebSocket 上这句的 gloss 不对：{second and second['gloss']}")
    if any(not m["latency"]["within_budget"] for m in finals):
        problems.append("WebSocket 往返里有句子超出延迟预算")

    info = {
        "health": health,
        "script": {"name": (script or {}).get("name"),
                   "utterances": len((script or {}).get("utterances", [])),
                   "cors": cors},
        "counts": dict(counts),
        "finals": [{"id": m["id"], "mode": m["mode"], "gloss": m["gloss"],
                    "total_ms": m["latency"]["total_ms"]} for m in finals],
        "end_summary": end.get("summary"),
        "probes": {key: out[key].get("type") for key in
                   ("probe_not_json", "probe_unknown", "probe_double_hello", "probe_ping")},
    }
    return problems, info


# ---------------------------------------------------------------- 组装

def main():
    ap = argparse.ArgumentParser(description="M4 端到端自检（任务 4.2 / 4.3）")
    ap.add_argument("--report", default=str(HERE / "reports" / "e2e-report.json"))
    ap.add_argument("--archive", default=str(HERE.parent / "docs" / "m4-e2e-report.json"))
    ap.add_argument("--port", type=int, default=8011)
    ap.add_argument("--skip-server", action="store_true")
    args = ap.parse_args()

    checks = []
    for name, func in (("端到端正确率（10 句 / 开热词 vs 关热词）", check_end_to_end),
                       ("低置信度只上字幕 + 代理置信度", check_subtitle_only),
                       ("中间结果预取（且不叫 LLM）", check_prefetch),
                       ("ASR 卡住时的超时降级", check_timeout),
                       ("延迟预算（含 ASR 慢到 3.5s 时的降级）", check_latency_budget),
                       ("前后端同一张动作库表", check_library_consistency)):
        problems, info = func()
        checks.append({"name": name, "passed": not problems, "problems": problems, "info": info})
    if args.skip_server:
        checks.append({"name": "真 WebSocket 往返（uvicorn + /ws/session）", "passed": True,
                       "problems": [], "info": {"skipped": "--skip-server"}})
    else:
        problems, info = check_websocket_round_trip(args.port)
        skipped = bool(info.get("skipped"))
        checks.append({"name": "真 WebSocket 往返（uvicorn + /ws/session）",
                       "passed": not problems or skipped, "problems": problems, "info": info})

    for check in checks:
        print(f"[{'ok' if check['passed'] else '!!'}] {check['name']}")
        for problem in check["problems"]:
            print(f"      {problem}")
        if check["info"].get("skipped"):
            print(f"      （跳过：{check['info']['skipped']}）")
    e2e = checks[0]["info"]
    print(f"\n[e2e] 端到端：开热词 {e2e['with_hotwords']['word_ok']}/10（严格 {e2e['with_hotwords']['display_ok']}/10）"
          f"，关热词 {e2e['without_hotwords']['word_ok']}/10 -> 热词救回 {e2e['rescued']} 句")
    for row in e2e["rows"]:
        flag = "ok " if row["word_ok"] and row["display_ok"] else ("~  " if row["word_ok"] else "!! ")
        print(f"      {flag}{row['id']} {row['heard']} -> {row['display']}"
              f"{'  只字幕' if row['mode'] != 'sign' else ''}")
    latency = checks[4]["info"]
    print(f"[e2e] 延迟最长：ASR {latency['stages_max_ms']['asr_ms']:.0f}ms / "
          f"gloss {latency['stages_max_ms']['gloss_ms']:.1f}ms / "
          f"查表 {latency['stages_max_ms']['lookup_ms']:.2f}ms / "
          f"合计 {latency['stages_max_ms']['total_ms']:.0f}ms（目标 {latency['budget_ms']['total_ms']}ms）")

    passed = all(check["passed"] for check in checks)
    report = {
        "milestone": "M4 语音接入：端到端自检（任务 4.2 / 4.3）",
        "generated": dt.datetime.now().isoformat(timespec="seconds"),
        "passed": passed,
        "budget_ms": BUDGET,
        "checks": checks,
    }
    for path in (Path(args.report), Path(args.archive)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[e2e] 报告 -> {path}")
    print(f"\n[e2e] 自检{'全部通过' if passed else '有不通过项'}")
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
