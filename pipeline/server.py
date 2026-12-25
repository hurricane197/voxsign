"""M4 任务 4.2：用 FastAPI + WebSocket 把网页和 Python 后端连起来。

这一层**只做搬运**：收音频帧 → 交给 ``e2e.Session`` → 把消息原样发回去。
所有判断（置信度、降级、预取、延迟）都在 Session 里，所以它能在没有网络、
没有浏览器的情况下被验收（见 ``verify_e2e.py``）。这里唯一的副作用是
"CPU 活别堵住事件循环"——每个 Session 调用都丢进线程池跑。

## WebSocket 协议（``/ws/session``）

客户端 → 服务端::

    {"type": "hello", "engine": "replay"|"funasr"|"auto", "hotwords": true, "script": [...]}
    <binary>                                  # PCM16LE 单声道 16kHz 的一帧（默认 100ms）
    {"type": "end"}                           # 这一段说完了
    {"type": "ping"}

服务端 → 客户端:  ``e2e.Session`` 的原样输出

    {"type": "ready", "engine": "replay", "placeholder": true, ...}
    {"type": "partial", "text": "老师今天", ...}
    {"type": "prefetch", "hits": ["老师", "今天"], "missing": [], ...}
    {"type": "final", "mode": "sign"|"subtitle_only", "gloss": [...], "display": "...", "queue": [...], ...}
    {"type": "latency", "asr_ms": ..., "total_ms": ..., "within_budget": true}
    {"type": "degraded", "reason": "asr_timeout", ...}
    {"type": "error", "detail": "..."}
    {"type": "end", "rows": [...], "summary": {...}}

``hello`` 里的 ``script`` **只在 replay 后端下生效**（VOXSIGN_ASR=replay 或 auto 且没装 funasr）：
它让"没麦克风的机器"也能跑完整的浏览器联调（``voxsign-web/verify-m4.mjs`` 就是这么测的）。
真后端下忽略它，免得一个请求就能让服务端按别人的稿子"识别"。

用法::

    python server.py                                   # 默认 auto：装了 funasr 就用真模型，否则回放
    python server.py --asr replay --script asr_demo.json
    python server.py --asr funasr --port 8000
    curl http://127.0.0.1:8000/health
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

import lexicon_admin
import pregen
from asr import AsrUnavailable, ReplayAsr, build_hotwords, engine_from_env
from e2e import DEFAULT_MOTION_INDEX, Session
from gloss import translate as rules_translate
from gloss_lexicon import build_matcher
from pregen import CacheProvider

HERE = Path(__file__).resolve().parent
DEFAULT_SCRIPT = HERE / "asr_demo.json"
DEFAULT_DEMO_SCRIPT = HERE / "demo_script.json"

app = FastAPI(title="VoxSign M4 语音接入", version="0.1")

# 演示页是 vite 在另一个端口上跑的，所以 /api/* 必须允许跨源。
# M5 起 /api 里有了写接口（术语后台 / 片段上传 / 预生成），allow_methods 就不能只留 GET：
# 浏览器对 POST 会先发 preflight，只允许 GET 会被判成 "Disallowed CORS method"，整条写接口全废。
# 这里全放开只是为了演示；真部署要收紧到具体来源与方法。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _asr_mode(payload_mode=None):
    return (payload_mode or os.environ.get("VOXSIGN_ASR") or "auto").lower()


def load_script(path=None):
    path = Path(path or os.environ.get("VOXSIGN_ASR_SCRIPT") or DEFAULT_SCRIPT)
    return json.loads(path.read_text(encoding="utf-8"))


def make_session(payload=None, script_path=None, motion_index=None):
    """按 ``hello`` 的内容建一个 Session（每个连接一个，互相不干扰）。"""
    payload = payload or {}
    mode = _asr_mode(payload.get("engine"))
    want_hotwords = payload.get("hotwords", True)
    hotwords = build_hotwords() if want_hotwords else None

    script = payload.get("script")
    if script is None and mode in ("replay", "auto"):
        script = load_script(script_path)
    engine = engine_from_env(mode, script=script)
    # M5 任务 5.3：把课前预生成的讲稿缓存接到会话上（课中命中就跳过 gloss + 查表）。
    cache = CacheProvider(cache_dir=payload.get("cache_dir") or pregen.DEFAULT_CACHE) \
        if payload.get("cache", True) else None
    return Session(
        engine,
        motion_index=motion_index or DEFAULT_MOTION_INDEX,
        gloss_engine=payload.get("gloss_engine", "rules"),
        hotwords=hotwords,
        cache=cache,
    )


@app.get("/health")
def health():
    """给前端/部署脚本看的一行状态：后端用的哪个 ASR、库里有几个词。"""
    mode = _asr_mode()
    available = {"replay": True, "auto": True, "funasr": _funasr_available(),
                 "streaming": _funasr_available(), "offline": _funasr_available()}
    session = None
    try:
        session = make_session({"engine": "replay" if not _funasr_available() else mode})
    except AsrUnavailable:
        session = None
    return {
        "ok": True,
        "requested_engine": mode,
        "funasr_installed": _funasr_available(),
        "effective_engine": session.engine.name if session else None,
        "placeholder": bool(session and session.engine.name == "replay"),
        "hotword_count": len((session.hotwords or "").split()) if session else 0,
        "motion_words": len(session.library.words) if session else 0,
        "terms": len(lexicon_admin.TERMS),
        "term_overrides": len(lexicon_admin.load_overrides()),
        "pregen_cache_entries": len(pregen.load_cache()),
        "motion_index": str(DEFAULT_MOTION_INDEX),
        "ws": "/ws/session",
    }


@app.get("/api/script")
def api_script():
    """演示脚本（网页"离线回放"按它算帧数）。

    放在 HTTP 上，是为了**前后端用同一份稿子**：网页不自己存一份拷贝，
    改脚本只改 ``pipeline/asr_demo.json``，两边不会走偏。
    """
    payload = load_script()
    return {
        "name": payload.get("name"),
        "note": payload.get("note"),
        "engine": _asr_mode(),
        "utterances": payload.get("utterances", []),
    }


def _funasr_available():
    try:
        import funasr  # noqa: F401, PLC0415

        return True
    except Exception:
        return False


# ---------------------------------------------------------------- M5：产品化（任务 5.2 / 5.3 / 5.4）

@app.get("/api/lexicon")
def api_lexicon():
    """术语词表管理后台的首屏数据（任务 5.2）。"""
    return lexicon_admin.collect()


@app.post("/api/lexicon/term")
def api_lexicon_set_term(payload: dict):
    """改一条术语打法；顺手重生成《约定表》——"改完立刻生效"。"""
    try:
        row = lexicon_admin.set_term(payload.get("word"), payload.get("fingers"), payload.get("gesture"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "term": row, "doc": str(lexicon_admin.CONVENTIONS_DOC)}


@app.post("/api/lexicon/reset")
def api_lexicon_reset_term(payload: dict):
    """撤销覆盖，回到 words.py 的默认打法（后台改坏了能一键收场）。"""
    try:
        row = lexicon_admin.reset_term(payload.get("word"))
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "term": row}


@app.post("/api/lexicon/rebuild")
def api_lexicon_rebuild():
    """一键重建词表索引（重扫片段目录 + 重生成约定表）。"""
    return {"ok": True, "index": lexicon_admin.rebuild()}


@app.get("/api/lexicon/doc")
def api_lexicon_doc():
    """当前《学科术语手语打法约定表》的正文（后台里直接看得到"改完立刻生效"）。"""
    path = lexicon_admin.CONVENTIONS_DOC
    return {
        "path": str(path),
        "exists": path.exists(),
        "markdown": path.read_text(encoding="utf-8") if path.exists() else "",
    }


@app.post("/api/motions/{word}")
def api_replace_motion(word: str, payload: dict):
    """上传 / 替换一个词的动作片段（body 就是一份 retarget.build_clip 的 JSON）。"""
    try:
        info = lexicon_admin.replace_motion(word, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **info}


@app.post("/api/pregen")
def api_pregen(payload: dict):
    """课前预生成通道（任务 5.3）：讲稿 -> 整节课手语方案，并写进缓存。"""
    text = payload.get("text") or ""
    if not text.strip() and payload.get("path"):
        text = Path(payload["path"]).read_text(encoding="utf-8")
    if not text.strip():
        raise HTTPException(status_code=400, detail="讲稿是空的：给 text 或 path")
    lesson = pregen.pregen_lesson(text, name=payload.get("name"))
    saved = pregen.store_lesson(lesson, payload.get("cache_dir") or pregen.DEFAULT_CACHE)
    return {"ok": True, "lesson": lesson, "saved": saved}


@app.get("/api/pregen/cache")
def api_pregen_cache():
    """缓存现状（`--stats` 的 HTTP 版）。"""
    store = pregen.load_cache()
    return {
        "entries": len(store),
        "total_duration_ms": round(sum(plan.get("duration_ms", 0) for plan in store.values()), 1),
        "path": str(pregen.cache_path()),
        "keys": sorted(store)[:50],
    }


@app.get("/api/demo-script")
def api_demo_script():
    """3 分钟演示脚本（任务 5.4）。``display`` 由 M3 语言层**现算**——脚本与系统不分家。"""
    payload = json.loads(DEFAULT_DEMO_SCRIPT.read_text(encoding="utf-8"))
    matcher = build_matcher()
    library = Session(None, motion_index=DEFAULT_MOTION_INDEX).library  # 只借它的动作库，不跑会话
    for step in payload.get("steps", []):
        for source, prefix in (("zh", ""), ("contrast_zh", "contrast_")):
            text = step.get(source)
            if not text:
                continue
            result = rules_translate(text, matcher)
            step[f"{prefix}display"] = result["display"]
            step[f"{prefix}gloss"] = result["gloss"]
            step[f"{prefix}non_manual"] = result["non_manual"]
            step[f"{prefix}missing"] = [w for w in result["gloss"] if w not in library.words]
    return payload


@app.post("/api/say")
def api_say(payload: dict):
    """文本直打（M6 任务 6.3）：一句中文 -> gloss + 指拼 -> 动作队列（含指拼段）。

    走的是和语音通道**同一个后端**（同一个语言层、同一张动作库），所以"网页打的"和
    "说出来的"不会出现两种结果。``PPT`` 这类拉丁串会在这里变成 ``FS_P FS_P FS_T``。
    """
    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text 是空的")
    library = Session(None, motion_index=DEFAULT_MOTION_INDEX).library  # 只借动作库，不跑会话
    result = rules_translate(text, build_matcher())
    plan = library.queue_plan(result)
    return {
        "ok": True,
        "text": text,
        "display": result["display"],
        "gloss": result["gloss"],
        "non_manual": result["non_manual"],
        "fingerspell": result["fingerspell"],
        "not_in_library": result["not_in_library"],
        "queue": plan["queue"],
        "queue_non_manual": library.queue_marks(result["non_manual"], plan["queue"]),
        "missing": plan["missing"],
        "duration_ms": round(sum(float(item.get("duration") or 0) for item in plan["queue"]) * 1000, 1),
    }


@app.websocket("/ws/session")
async def ws_session(websocket: WebSocket):
    await websocket.accept()
    session = None

    async def emit(messages):
        for message in messages:
            await websocket.send_json(message)

    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break

            audio = message.get("bytes")
            if audio is not None:
                if session is None:                     # 客户端没发 hello 就直接推音频也认
                    session = await asyncio.to_thread(make_session, {})
                    await emit(await asyncio.to_thread(session.start))
                await emit(await asyncio.to_thread(session.push_audio, audio))
                continue

            text = message.get("text")
            if text is None:
                continue
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                await emit([{"type": "error", "detail": "控制消息不是合法 JSON"}])
                continue

            kind = payload.get("type")
            if kind == "hello":
                if session is not None:
                    await emit([{"type": "error", "detail": "这个会话已经开工了，先 end 再 hello"}])
                    continue
                try:
                    session = await asyncio.to_thread(make_session, payload)
                except AsrUnavailable as exc:
                    await emit([{"type": "error", "detail": str(exc)}])
                    continue
                await emit(await asyncio.to_thread(session.start))
            elif kind == "end":
                if session is None:
                    await emit([{"type": "error", "detail": "还没开工"}])
                    continue
                # 注意：end 之后 session 置空，下一句要重新 hello（一句一会话，状态不会串）
                await emit(await asyncio.to_thread(session.finish))
                session = None
            elif kind == "ping":
                await websocket.send_json({"type": "pong"})
            else:
                await emit([{"type": "error", "detail": f"不认识的控制消息 {kind!r}"}])
    except WebSocketDisconnect:
        pass
    except Exception as exc:                            # 兜底：任何异常都告诉前端，别静默断线
        try:
            await websocket.send_json({"type": "error", "detail": f"{type(exc).__name__}: {exc}"})
        except Exception:
            pass


def serve(host="127.0.0.1", port=8000, script=None, asr=None):
    """起服务。``asr`` 为空时读环境变量 ``VOXSIGN_ASR``（默认 auto）。"""
    import uvicorn

    if script:
        os.environ["VOXSIGN_ASR_SCRIPT"] = str(script)
    if asr:
        os.environ["VOXSIGN_ASR"] = asr
    uvicorn.run(app, host=host, port=int(port), log_level="warning")


def main():
    ap = argparse.ArgumentParser(description="M4 语音接入的 WebSocket 服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--asr", choices=["auto", "replay", "funasr", "streaming", "offline"],
                    help="默认 auto：装了 funasr 用真模型，否则回放")
    ap.add_argument("--script", default=str(DEFAULT_SCRIPT), help="回放脚本（replay 用）")
    args = ap.parse_args()
    mode = args.asr or os.environ.get("VOXSIGN_ASR") or "auto"
    print(f"[server] ws://{args.host}:{args.port}/ws/session  ASR={mode}"
          f"  funasr={'已装' if _funasr_available() else '未装'}")
    serve(host=args.host, port=args.port, script=args.script, asr=args.asr)


if __name__ == "__main__":
    main()
