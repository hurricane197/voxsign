"""M5 界面侧验收（不依赖 Playwright 的 node 驱动）。

项目原有的四道浏览器侧验收（``verify-m1/m2/m4/m5.mjs``）都跑在 Playwright 的 **node 驱动**上：
node 负责起 vite、起 python 后端、拉起 Chromium。但有些受限环境里 node **启动子进程会被拒**
（``spawn EPERM``），浏览器就拉不起来——浏览器侧验收于是整条跑不动。

这个脚本把同样一批 M5 检查换个跑法：**Python 起 Chromium，直接用 CDP（Chrome DevTools
Protocol）跟它说话**。页面侧的钩子完全一样（``window.__voxsign.m5.*``），所以两个脚本的结论
可以互相对照；哪个环境能用就用哪个。

    python verify_m5_ui.py                      # 自己起 vite + 后端 + 浏览器
    python verify_m5_ui.py --url http://localhost:5183 --ws ws://127.0.0.1:8019/ws/session
    python verify_m5_ui.py --skip-browser       # 只检查前两步（调试用）

为什么要 ``--url``/``--ws``：本机跑的时候经常已经有 vite 和 python 后端在跑，不必再拉一套。
传了地址就**复用**它们（拿 ``/health`` 探一下）；没传就自己起，跑完自己关。

证据：``../docs/m5-report-ui.json``、截图 ``../docs/m5-ui.png`` / ``../docs/m5-admin.png``。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import websockets

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
WEB = ROOT / "voxsign-web"
DOCS = ROOT / "docs"

DEFAULT_VITE_PORT = 5187
DEFAULT_WS_PORT = 8021


# ---------------------------------------------------------------- 起服务

def first_free_port(start):
    for port in range(start, start + 40):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise RuntimeError("找不到空闲端口")


def http_ok(url, timeout=2.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def wait_http(url, timeout_s=60.0):
    started = time.monotonic()
    while time.monotonic() - started < timeout_s:
        if http_ok(url):
            return True
        time.sleep(0.5)
    return False


def spawn(command, cwd, log_path):
    log = open(log_path, "w", encoding="utf-8")
    return subprocess.Popen(command, cwd=str(cwd), stdout=log, stderr=subprocess.STDOUT)


def ensure_vite(url_arg, port, logs):
    """vite 在就复用；不在就自己起（``node vite.js``，不经过 npm，少一层壳）。"""
    if url_arg:
        return None
    base = f"http://localhost:{port}/"
    if http_ok(base):
        return None
    child = spawn(["node", "node_modules/vite/bin/vite.js", "--port", str(port), "--strictPort"], WEB, logs / "vite.log")
    if not wait_http(base, 90):
        child.terminate()
        raise RuntimeError(f"vite 起不来（看 {logs / 'vite.log'}）")
    return child


def ensure_backend(health_url, port, logs):
    if http_ok(health_url, 1.5):
        return None
    child = spawn([sys.executable, "server.py", "--asr", "replay", "--port", str(port)], HERE, logs / "backend.log")
    if not wait_http(health_url, 90):
        child.terminate()
        raise RuntimeError(f"python 后端起不来（看 {logs / 'backend.log'}）")
    return child


def chrome_binary():
    """找 Playwright 下好的 Chromium（本项目本来就用它跑 verify-m*.mjs）。"""
    roots = [Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright",
             Path(os.environ.get("USERPROFILE", "")) / ".cache" / "ms-playwright"]
    candidates = []
    for root in roots:
        if root.exists():
            candidates += sorted(root.glob("chromium-*/chrome-win64/chrome.exe"))
            candidates += sorted(root.glob("chromium-*/chrome-linux/chrome"))
    if not candidates:
        raise RuntimeError("找不到 Chromium：先 `npx playwright install chromium`（或 --chrome 指定路径）")
    return str(candidates[-1])


# ---------------------------------------------------------------- CDP

class Cdp:
    """一个够用就行的 CDP 客户端：call 发命令，events 收事件（只关心报错那一类）。"""

    def __init__(self, ws_url):
        self.ws_url = ws_url
        self.ws = None
        self._id = 0
        self.events = []
        self.console_errors = []

    async def __aenter__(self):
        self.ws = await websockets.connect(self.ws_url, max_size=None, ping_interval=None)
        await self.call("Runtime.enable")
        await self.call("Log.enable")
        await self.call("Page.enable")
        return self

    async def __aexit__(self, *exc):
        if self.ws:
            await self.ws.close()

    async def call(self, method, params=None, timeout=60.0):
        self._id += 1
        message_id = self._id
        await self.ws.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"CDP {method} 超时")
            raw = await asyncio.wait_for(self.ws.recv(), timeout=remaining)
            message = json.loads(raw)
            if message.get("id") == message_id:
                if "error" in message:
                    raise RuntimeError(f"CDP {method} 报错：{message['error']}")
                return message.get("result", {})
            self._on_event(message)

    def _on_event(self, message):
        self.events.append(message)
        method = message.get("method")
        params = message.get("params") or {}
        if method == "Log.entryAdded" and (params.get("entry") or {}).get("level") == "error":
            self.console_errors.append((params["entry"].get("text") or "")[:400])
        elif method == "Runtime.exceptionThrown":
            detail = ((params.get("exceptionDetails") or {}).get("exception") or {})
            self.console_errors.append(str(detail.get("description") or detail.get("value"))[:400])
        elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            parts = [str(arg.get("value", arg.get("description", ""))) for arg in params.get("args", [])]
            self.console_errors.append(" ".join(parts)[:400])

    async def drain(self, seconds=0.6):
        """把已经排到队列里的事件读干净（报错要收全）。"""
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            self._on_event(json.loads(raw))

    async def evaluate(self, expression, timeout=60.0):
        result = await self.call("Runtime.evaluate", {
            "expression": expression, "awaitPromise": True, "returnByValue": True, "userGesture": True,
        }, timeout=timeout)
        if result.get("exceptionDetails"):
            detail = result["exceptionDetails"].get("exception") or {}
            raise RuntimeError(f"页面里抛异常：{detail.get('description') or detail.get('value')}")
        return (result.get("result") or {}).get("value")

    async def wait_for(self, expression, timeout_s=60.0, interval=0.3):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if await self.evaluate(expression):
                return True
            await asyncio.sleep(interval)
        return False

    async def screenshot(self, path):
        result = await self.call("Page.captureScreenshot", {"format": "png"})
        data = base64.b64decode(result["data"])
        Path(path).write_bytes(data)
        return len(data)

    async def set_viewport(self, width, height):
        await self.call("Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})


async def page_ws_url(port, page_filter=None, timeout_s=30.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as response:
                targets = json.loads(response.read())
        except Exception:
            await asyncio.sleep(0.4)
            continue
        pages = [t for t in targets if t.get("type") == "page"]
        if page_filter:
            pages = [t for t in pages if page_filter in (t.get("url") or "")]
        if pages:
            return pages[0]["webSocketDebuggerUrl"]
        await asyncio.sleep(0.4)
    raise RuntimeError("没等到可调试的页面（chromium 起来了吗？）")


# ---------------------------------------------------------------- 检查

class Report:
    def __init__(self):
        self.problems = []
        self.errors = []
        self.data = {}

    def check(self, ok, message):
        if not ok:
            self.problems.append(message)
        return bool(ok)

    @property
    def passed(self):
        return not self.problems and not self.errors


async def run_checks(cdp, report, args):
    m5 = "window.__voxsign.m5"
    await cdp.wait_for("window.__voxsign?.state?.().ready === true", 90)
    await cdp.wait_for(f"Boolean({m5})", 30)

    # ---- 5.1 双通道界面
    layout = await cdp.evaluate(f"{m5}.layout()")
    report.data["layout"] = layout
    report.check(layout.get("canvasInStage"), "数字人画布不在左侧舞台里（任务 5.1 要求左数字人）")
    report.check(layout.get("stageLeftOfPanel"), f"字幕流没有在数字人右边：{layout}")
    panel = layout.get("panel") or {}
    report.check((panel.get("w") or 0) >= 200, f"字幕流太窄：{panel}")
    canvas, stage = layout.get("canvas") or {}, layout.get("stage") or {}
    report.check(canvas.get("w", 0) >= stage.get("w", 1) * 0.9 and canvas.get("h", 0) >= stage.get("h", 1) * 0.9,
                 f"画布没有铺满左侧舞台：canvas={canvas} stage={stage}")

    controls = await cdp.evaluate(
        "({term: Boolean(document.getElementById('btn-term') && document.getElementById('term-query')),"
        " rate: Boolean(document.getElementById('rate')),"
        " replay: Boolean(document.getElementById('btn-replay')),"
        " feedback: Boolean(document.getElementById('btn-feedback'))})")
    report.data["controls"] = controls
    for name, ok in controls.items():
        report.check(ok, f"任务 5.1 的控件缺了：{name}")

    # 手动「打这句话」也进右栏字幕流
    await cdp.evaluate(f"{m5}.clearSubtitles()")
    manual = await cdp.evaluate(f"{m5}.manual('今天 讲 函数 方程')")
    after_manual = await cdp.evaluate(
        "({dom: window.__voxsign.asr.dom().subtitles, stream: window.__voxsign.asr.subtitles()})")
    report.data["manual"] = {"plan": manual, "dom": after_manual["dom"],
                             "stream": [f"{s['id']}:{s.get('source')}" for s in after_manual["stream"]]}
    report.check(manual and len(manual.get("words") or []) == 4, f"手动打这句话没排上词：{manual}")
    report.check(after_manual["dom"] == 1, f"手动打的句子没进字幕流（DOM={after_manual['dom']}）")
    first = (after_manual["stream"] or [{}])[0]
    report.check(first.get("source") == "manual", "手动那句在字幕流里没标成 manual")
    report.check(first.get("display") == "今天 讲 函数 方程", f"手动那句的 display 不对：{first.get('display')}")
    replay = await cdp.evaluate(f"{m5}.replay()")
    report.data["replay"] = replay
    report.check(replay and replay.get("text") == "今天 讲 函数 方程", f"重播没有播回上一句：{replay}")

    # 术语点查
    known = await cdp.evaluate(f"{m5}.lookup('定理')")
    unknown = await cdp.evaluate(f"{m5}.lookup('量子隧穿')")
    report.data["lookup"] = {"known": known, "unknown": unknown}
    report.check(known and known.get("in_library"), "术语点查：定理 应该在动作库里")
    report.check(known and known.get("has_term"), "术语点查：定理 应该有约定打法")
    report.check(known and known.get("fingers"), "术语点查：定理 应该带手指字母")
    report.check(not (unknown or {}).get("in_library"), "术语点查：量子隧穿 不该在动作库里")

    # ---- 5.2 术语后台
    admin = await cdp.evaluate(f"{m5}.adminOpen()")
    report.data["admin_initial"] = {"counts": admin.get("counts"), "terms": len(admin.get("terms") or [])}
    report.check((admin.get("counts") or {}).get("terms") == 20, f"术语后台没读到 20 条术语：{admin.get('counts')}")
    before_fingers = next((t["fingers"] for t in admin.get("terms") or [] if t["word"] == "定理"), None)

    fingers_mark = "D L X UI"
    after_set = await cdp.evaluate(
        f"{m5}.adminSet('定理', {json.dumps(fingers_mark, ensure_ascii=False)}, "
        f"{json.dumps('右手食指先点一下，再沿左掌心向右上划一条线（界面验收用）', ensure_ascii=False)})")
    term_after = next((t for t in after_set.get("terms") or [] if t["word"] == "定理"), {})
    report.data["admin_set"] = {"term": term_after, "doc": after_set.get("doc")}
    report.check(term_after.get("source") == "override", f"改完术语后来源不是 override：{term_after}")
    report.check(term_after.get("fingers") == fingers_mark, f"改完术语后手指字母没生效：{term_after.get('fingers')}")
    doc = await cdp.evaluate(f"{m5}.adminDoc()")
    report.data["admin_doc"] = {"path": doc.get("path"), "has_fingers": fingers_mark in (doc.get("markdown") or ""),
                                "has_tag": "后台改" in (doc.get("markdown") or "")}
    report.check(doc.get("exists"), f"约定表文件不存在：{doc.get('path')}")
    report.check(fingers_mark in (doc.get("markdown") or ""), "约定表没有立刻写上新打法（「改完立刻生效」没成立）")
    report.check("后台改" in (doc.get("markdown") or ""), "约定表没有标出这一行来自后台改动")

    # 上传 / 替换动作片段
    clip_text = await cdp.evaluate("fetch('/motions/谢谢.json').then((r) => r.text())")
    clip = json.loads(clip_text)
    # CDP 的 evaluate 只收一个表达式、带不了参数，所以把片段当字面量拼进去
    bad = await cdp.evaluate(
        "async () => { const bad = %s; bad.word = '我';"
        " try { await window.__voxsign.m5.uploadMotion('谢谢', bad); return {ok: true}; }"
        " catch (err) { return {ok: false, detail: String(err.message)}; } }"
        % json.dumps(clip, ensure_ascii=False))
    report.data["bad_upload"] = bad
    report.check(not bad.get("ok"), "word 不一致的坏片段居然被接受了")
    report.check(("不一致" in (bad.get("detail") or "")) or ("word" in (bad.get("detail") or "")),
                 f"坏片段的报错没说清原因：{bad.get('detail')}")

    good_upload = await cdp.evaluate(
        "async () => { const clip = %s; const info = await window.__voxsign.m5.uploadMotion('谢谢', clip);"
        " return {ok: true, replaced: info.replaced, duration: info.duration,"
        " clips: info.index.clips, missing: info.index.missing_clip}; }" % json.dumps(clip, ensure_ascii=False))
    report.data["good_upload"] = good_upload
    report.check(good_upload.get("clips") == 80, f"替换片段后索引里的片段数不是 80：{good_upload}")

    rebuild = await cdp.evaluate(f"{m5}.adminRebuild()")
    report.data["rebuild"] = rebuild
    report.check(rebuild.get("clips") == 80, f"重建索引后片段数不是 80：{rebuild.get('clips')}")
    report.check(not rebuild.get("missing_clip"), f"有术语没有动作片段：{rebuild.get('missing_clip')}")

    after_reset = await cdp.evaluate(f"{m5}.adminReset('定理')")
    term_reset = next((t for t in after_reset.get("terms") or [] if t["word"] == "定理"), {})
    report.data["admin_reset"] = term_reset
    report.check(term_reset.get("source") == "default", f"恢复默认后来源不是 default：{term_reset}")
    report.check(term_reset.get("fingers") == before_fingers,
                 f"恢复默认后打法没变回原样：{term_reset.get('fingers')} vs {before_fingers}")

    # ---- 5.3 课前预生成
    lesson_text = "大家好。\n今天讲函数和方程。\n作业写在黑板上。\n这个定理我不懂。"
    await cdp.evaluate(f"{m5}.pregenOpen()")
    pregen_state = await cdp.evaluate(f"{m5}.pregenRun({json.dumps(lesson_text, ensure_ascii=False)})")
    pregen_last = pregen_state.get("last") or {}
    report.data["pregen"] = pregen_last
    report.data["pregen_cache"] = pregen_state.get("cache")
    report.check(pregen_last.get("sentences") == 4, f"预生成没出 4 句：{pregen_last}")
    report.check((pregen_state.get("cache") or {}).get("entries", 0) >= 4,
                 f"课前缓存没写进去：{pregen_state.get('cache')}")
    for key in ("大家好", "今天讲函数和方程", "作业写在黑板上", "这个定理我不懂"):
        report.check(key in (pregen_last.get("keys") or []), f"缓存的键少了「{key}」")

    # 课中命中：同一句话经真 WebSocket 打出来
    await cdp.evaluate(f"{m5}.clearSubtitles()")
    cache_utterance = {
        "id": "C1", "zh": "今天讲函数和方程。",
        "expected_gloss": ["今天", "讲", "函数", "方程"], "expected_marks": [],
        "expected_spatial": {}, "expected_fingerspell": [],
        "asr": {"final": "今天讲函数和方程", "confidence": 0.95, "speech_ms": 1600,
                "asr_latency_ms": 300, "tail_ms": 300,
                "partials": [{"at_ms": 700, "text": "今天讲"}, {"at_ms": 1300, "text": "今天讲函数和方程"}]},
    }
    await cdp.evaluate(f"window.__voxsign.asr.script({json.dumps([cache_utterance], ensure_ascii=False)})")
    matched = await cdp.wait_for(
        "window.__voxsign.asr.subtitles().some((s) => s.id === 'C1' && s.cached === true)", 90)
    report.check(matched, "课前缓存命中那句没有出 final（或没标 cached）")
    cached = await cdp.evaluate(
        "({subtitles: window.__voxsign.asr.subtitles(), latency: window.__voxsign.asr.latency(),"
        " played: window.__voxsign.asr.played()})")
    entry = next((s for s in cached["subtitles"] if s["id"] == "C1"), {})
    latency = cached.get("latency") or {}
    report.data["cache_hit"] = {"mode": entry.get("mode"), "cached": entry.get("cached"),
                                "source": entry.get("source"), "display": entry.get("display"),
                                "gloss": entry.get("gloss"), "latency": latency}
    report.check(entry.get("cached") is True, f"课中命中缓存没标出来：cached={entry.get('cached')}")
    report.check(entry.get("source") == "cache", f"命中缓存的 final 的 source 不是 cache：{entry.get('source')}")
    report.check(entry.get("mode") == "sign", f"缓存命中的句子没有打手语：mode={entry.get('mode')}")
    report.check(entry.get("gloss") == ["今天", "讲", "函数", "方程"],
                 f"缓存命中的 gloss 不对：{entry.get('gloss')}")
    report.check(latency.get("gloss_ms") == 0, f"命中缓存时 gloss 那一段应该真的没跑（{latency.get('gloss_ms')}）")
    report.check(latency.get("lookup_ms") == 0, f"命中缓存时查表那一段应该真的没跑（{latency.get('lookup_ms')}）")
    report.check(any("缓存" in note for note in (latency.get("notes") or [])),
                 f"latency 没说明「命中课前缓存」：{latency.get('notes')}")
    report.check(latency.get("within_budget"), "命中缓存的句子居然超出预算")

    # 对照：没预生成的句子必须走实时通道
    miss_utterance = {
        "id": "C2", "zh": "我们一起学习。",
        "expected_gloss": ["我们", "一起", "学习"], "expected_marks": [],
        "expected_spatial": {}, "expected_fingerspell": [],
        "asr": {"final": "我们一起学习", "confidence": 0.95, "speech_ms": 1500,
                "asr_latency_ms": 300, "tail_ms": 300,
                "partials": [{"at_ms": 900, "text": "我们一起学习"}]},
    }
    await cdp.evaluate(f"window.__voxsign.asr.script({json.dumps([miss_utterance], ensure_ascii=False)})")
    await cdp.wait_for("window.__voxsign.asr.subtitles().some((s) => s.id === 'C2')", 90)
    miss = await cdp.evaluate("window.__voxsign.asr.subtitles().find((s) => s.id === 'C2')")
    report.data["cache_miss"] = {"mode": miss.get("mode"), "cached": miss.get("cached"), "source": miss.get("source")}
    report.check(not miss.get("cached"), "没预生成的句子居然也标了缓存")
    report.check(miss.get("source") == "realtime", f"未命中缓存的句子 source 不是 realtime：{miss.get('source')}")

    # ---- 5.4 演示排练（连跑 3 遍）
    script = await cdp.evaluate(f"{m5}.demoOpen()")
    report.data["demo_script"] = script
    report.check(len(script.get("steps") or []) == 5, f"演示脚本不是 5 步：{len(script.get('steps') or [])}")
    for step in script.get("steps") or []:
        if step.get("kind") == "admin":
            continue
        report.check(step.get("display"), f"演示第 {step['id']} 步没有 display（后端没算出来）")
        report.check(not step.get("missing"), f"演示第 {step['id']} 步有动作库没有的词：{step.get('missing')}")

    runs = []
    for index in range(1, 4):
        run = await cdp.evaluate(f"{m5}.demoRun({{fast: true}})")
        runs.append({"passed": run.get("passed"), "durationMs": run.get("durationMs"),
                     "steps": [f"{s['id']}{'ok' if s['ok'] else 'FAIL'}" for s in run.get("steps") or []]})
        if not run.get("passed"):
            failed = "；".join(f"{s['id']} {s['detail']}" for s in run.get("steps") or [] if not s["ok"])
            report.problems.append(f"演示第 {index} 遍没通过：{failed}")
    demo_state = await cdp.evaluate(f"{m5}.demo()")
    report.data["demo_runs"] = {"runs": runs, "consecutive": demo_state.get("consecutive")}
    report.check((demo_state.get("consecutive") or 0) >= 3,
                 f"演示脚本没有连绿 3 遍（consecutive={demo_state.get('consecutive')}）")
    doc_after = await cdp.evaluate(f"{m5}.adminDoc()")
    report.check("后台改" in (doc_after.get("markdown") or ""), "演示改词后约定表没有立刻更新")
    await cdp.evaluate(f"{m5}.adminReset('定理')")     # 收场：别把仓库里的约定表留成改过的

    # 「看不懂」反馈标记
    await cdp.evaluate(f"{m5}.clearSubtitles()")
    await cdp.evaluate(f"{m5}.manual('老师 今天 上课')")
    flagged = await cdp.evaluate(f"{m5}.feedback('老师 今天 上课')")
    flag_state = await cdp.evaluate(
        "({log: window.__voxsign.m5.feedbackLog(),"
        " dom: document.querySelectorAll('#asr-subtitles li[data-flag=\"1\"]').length})")
    report.data["feedback"] = {"flagged": flagged, "log": flag_state["log"], "dom": flag_state["dom"]}
    report.check(flagged, "「看不懂」反馈没记上")
    report.check(len(flag_state["log"]) == 1, f"反馈日志不是 1 条：{len(flag_state['log'])}")
    report.check(flag_state["dom"] == 1, f"页面上没标出「看不懂」：dom={flag_state['dom']}")


# ---------------------------------------------------------------- 组装

async def main_async(args):
    report = Report()
    logs = HERE / "tmp-m5ui-logs"
    logs.mkdir(parents=True, exist_ok=True)
    DOCS.mkdir(parents=True, exist_ok=True)

    base_url = args.url
    ws_url = args.ws
    vite_port = args.vite_port or DEFAULT_VITE_PORT
    ws_port = args.ws_port or DEFAULT_WS_PORT
    vite = backend = chrome = None
    profile = HERE / "tmp-m5ui-profile"
    try:
        vite = ensure_vite(args.url, vite_port, logs)
        if not base_url:
            base_url = f"http://localhost:{vite_port}/"
        http_base = "http://127.0.0.1:%d" % ws_port
        backend = ensure_backend(f"{http_base}/health", ws_port, logs)
        if not ws_url:
            ws_url = f"ws://127.0.0.1:{ws_port}/ws/session"
        print(f"[m5ui] vite {base_url} / 后端 {ws_url}")

        if args.skip_browser:
            print("[m5ui] --skip-browser：只确认了两台服务起得来")
            return report

        binary = args.chrome or chrome_binary()
        debug_port = first_free_port(9222)
        profile.mkdir(parents=True, exist_ok=True)
        page_url = f"{base_url}{'&' if '?' in base_url else '?'}ws={ws_url}"
        chrome = spawn([binary, f"--remote-debugging-port={debug_port}", "--headless=new", "--no-sandbox",
                        "--no-first-run", "--no-default-browser-check", "--no-proxy-server", "--mute-audio",
                        "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
                        "--window-size=1440,900", f"--user-data-dir={profile}", page_url], WEB, logs / "chrome.log")
        ws_target = await page_ws_url(debug_port, page_filter=base_url.split("//")[-1].split("/")[0])
        async with Cdp(ws_target) as cdp:
            await cdp.set_viewport(1440, 900)
            await run_checks(cdp, report, args)
            await cdp.screenshot(DOCS / "m5-ui.png")
            await cdp.evaluate("window.__voxsign.m5.adminOpen()")
            await asyncio.sleep(0.8)
            await cdp.screenshot(DOCS / "m5-admin.png")
            await cdp.drain(1.0)
            report.errors.extend(cdp.console_errors)
    finally:
        for child in (chrome, vite, backend):
            if child is not None:
                try:
                    child.terminate()
                except Exception:
                    pass
    return report


def main():
    ap = argparse.ArgumentParser(description="M5 界面侧验收（Python + CDP，不需要 Playwright 的 node 驱动）")
    ap.add_argument("--url", help="已经在跑的 vite 地址（给了就复用，不起 vite）")
    ap.add_argument("--ws", help="已经在跑的 python 后端 WebSocket 地址")
    ap.add_argument("--vite-port", type=int, default=0)
    ap.add_argument("--ws-port", type=int, default=0)
    ap.add_argument("--chrome", help="Chromium/Chrome 可执行文件路径")
    ap.add_argument("--skip-browser", action="store_true", help="只起服务，不开浏览器")
    ap.add_argument("--report", default=str(DOCS / "m5-report-ui.json"))
    args = ap.parse_args()

    report = asyncio.run(main_async(args))

    payload = {
        "milestone": "M5 产品化：界面侧验收（任务 5.1 / 5.2 / 5.3 / 5.4）",
        "generated": dt.datetime.now().isoformat(timespec="seconds"),
        "passed": report.passed,
        "problems": report.problems,
        "console_errors": report.errors,
        **report.data,
    }
    Path(args.report).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    for name, value in (("布局", report.data.get("layout")), ("术语后台", report.data.get("admin_initial")),
                        ("课前缓存", report.data.get("pregen_cache")), ("演示排练", report.data.get("demo_runs"))):
        if value:
            print(f"[m5ui] {name}：{json.dumps(value, ensure_ascii=False)[:200]}")
    hit = report.data.get("cache_hit") or {}
    if hit:
        print(f"[m5ui] 课中命中缓存：cached={hit.get('cached')} gloss_ms={(hit.get('latency') or {}).get('gloss_ms')}")
    for problem in report.problems:
        print(f"      !! {problem}")
    print("[m5ui] 控制台报错:", " | ".join(report.errors) if report.errors else "(none)")
    print("[m5ui] 结论:", "通过" if report.passed else "有问题")
    print(f"[m5ui] 报告 -> {args.report}（截图 docs/m5-ui.png / docs/m5-admin.png）")
    raise SystemExit(0 if report.passed else 1)


if __name__ == "__main__":
    main()
