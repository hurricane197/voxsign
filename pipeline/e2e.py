"""M4 任务 4.2 + 4.3：把 ASR、语言层、动作库串成端到端管线，并管住延迟。

    麦克风 → ASR(流式) → 文本规整 → gloss(词表+LLM) → 查表取片段 → 数字人排队播放

`Session` 是这条链路的**全部逻辑**，而且**不依赖任何 Web 框架**：FastAPI 那层
（``server.py``）只是把 WebSocket 的帧喂进来、把返回的消息发出去。这样拆的三个好处：

1. 验收可以脱离浏览器和网络跑（``verify_e2e.py`` 直接喂假音频）；
2. 延迟口径测得准——框架那层不做任何"顺手"的事，预算里每一段都能单独计时；
3. 前端换掉（网页 → 桌面端）不影响这里一行代码。

## 三条降级规则（任务 4.3，宁可不打不能打错）

| 触发 | 动作 | 为什么 |
|---|---|---|
| 置信度 < ``confidence_threshold`` | ``mode="subtitle_only"``：只出字幕，不打手语 | 打错的手语比不打更糟：聋人观众会以为那是内容 |
| 一段话超过 ``asr_timeout_ms`` 还没出 final | ``degraded``：这一段降级成字幕，并继续等 | 现场网络/模型卡住时不能整场哑掉 |
| gloss 里的词不在动作库 | 该词进 ``missing``，跳过继续打其余的词 | 一个词没素材，不该让整句话都不打 |

## 置信度：ASR 不给的时候用什么

FunASR 的 paraformer **不返回逐句置信度**。这时用**词表命中率**当代理指标：

    confidence = 落在词表里的实词**字数** / 识别出来的实词**字数**

这个代理指标很朴素，但正好卡在要害上：ASR 听成词表外的胡话（定里、盖率、几何）时它立刻掉下去，
于是自动退成"只上字幕"。两路置信度的来源都写在消息的 ``confidence_source`` 里
（``asr`` / ``lexical``），现场能一眼看出这句话凭什么被打出来。

为什么按**字数**而不是按"词表外的片段条数"：词表外的连串会被合成一条（"盖率几何"算 1 条），
按条数算，"今天讲盖率和几何"能拿 0.67 分蒙混过关（3 条命中 / 4 条），按字数算是 3/7 = 0.43，
该退就退。这个坑是 ``verify_e2e.py`` 的代理指标那一项抓出来的。

## 延迟（任务 4.3）

预算照 TASKS.md 抄：ASR 400ms + gloss 300ms + 查表 50ms + 渲染 200ms，目标 ≤ 2s。
`gloss` 与 `查表` 是**真跑真计时**；ASR 那一段取事件自带的 ``asr_ms``
（回放脚本里有；真模型时用能量门限算出"说完话到 final 出来"的间隔），
`渲染` 是给前端留的预算常数（浏览器侧的真值由 ``voxsign-web/verify-m4.mjs`` 量）。

用法::

    python e2e.py --demo                     # 用 asr_demo.json 离线跑一遍，打印逐句表
    python e2e.py --demo --no-hotwords       # 对照：关掉热词
    python e2e.py                            # 起 WebSocket 服务（等价于 python server.py）
"""

from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path

import asr as asr_mod
from asr import (
    DEFAULT_THRESHOLD,
    DEFAULT_TIMEOUT_MS,
    FRAME_MS,
    SAMPLE_RATE,
    ReplayAsr,
    build_hotwords,
    engine_from_env,
    ms_of,
    rms,
)
from gloss import normalize, translate as rules_translate
from gloss_lexicon import build_matcher

HERE = Path(__file__).resolve().parent
DEFAULT_MOTION_INDEX = HERE.parent / "voxsign-web" / "public" / "motions" / "index.json"

# TASKS.md 任务 4.3 的分项预算（毫秒）
BUDGET = {"asr_ms": 400, "gloss_ms": 300, "lookup_ms": 50, "render_ms": 200, "total_ms": 2000}


# ---------------------------------------------------------------- 动作库查表

class MotionLibrary:
    """M2 的 80 词动作库（``voxsign-web/public/motions/index.json``）。

    只读它、不重新扫目录：**前端和后端必须查同一张表**，
    不然会出现"后端说这个词能打、前端播不出来"（``verify_e2e.py`` 专门盯这一条）。
    """

    def __init__(self, path=DEFAULT_MOTION_INDEX):
        self.path = Path(path)
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.clips = payload["clips"] if isinstance(payload, dict) else payload
        self.by_word = {clip["word"]: clip for clip in self.clips}

    @property
    def words(self):
        return set(self.by_word)

    def lookup(self, words):
        hits, missing = [], []
        for word in words:
            clip = self.by_word.get(word)
            (hits if clip else missing).append(clip or word)
        return hits, missing

    def queue(self, words):
        """给前端的排队播放清单：词 + 片段 + 时长（body 窗口交给前端按 M2 的规则裁）。"""
        queue = []
        for word in words:
            clip = self.by_word.get(word)
            if not clip:
                continue
            queue.append({"word": word, "clip": clip["file"], "duration": clip["duration"]})
        return queue

    # ------------------------------------------------------------ M6 任务 6.3：指拼
    @staticmethod
    def clip_name(initial):
        """语言层给的"首字母" -> 动作片段名：字母 ``P`` -> ``FS_P``，数字 ``9`` -> ``FS_9``。

        名字得在**这里**翻译一次（语言层说 ``P``、动作库叫 ``FS_P``），别在两处各写一份。
        """
        text = str(initial or "")
        if len(text) != 1 or not text.isascii():
            return None
        if text.isalpha():
            return f"FS_{text.upper()}"
        if text.isdigit():
            return f"FS_{text}"
        return None

    def queue_plan(self, result):
        """gloss + 指拼 -> 动作队列：**指拼段按语言层给的位置插到词与词之间**。

        语言层的 ``fingerspell[].position`` 是"这个位置之前有几个词"，所以插入点是它说了算；
        前端只管照队列播（M4 定下的分工：打不打、打什么，后端说了算）。

        每个条目都带 ``gloss_index``：前端把语气标记（``non_manual`` 的下标挂在 gloss 上）
        顺到队列下标时要用它——插了指拼段之后两者不再一一对应。
        """
        gloss = list(result.get("gloss") or [])
        inserts = {}
        for item in result.get("fingerspell") or []:
            at = int(item.get("position") or 0)
            letters = []
            for initial in item.get("initials") or []:
                name = self.clip_name(initial)
                if name:
                    letters.append((name, initial, item.get("text")))
            if letters:
                inserts.setdefault(at, []).extend(letters)

        queue, missing, letters = [], [], []
        for at in sorted(set(inserts) | set(range(len(gloss) + 1))):
            for name, initial, source in inserts.get(at, []):
                clip = self.by_word.get(name)
                letters.append(initial)
                if not clip:
                    missing.append(name)
                    continue
                queue.append(
                    {
                        "word": name,
                        "clip": clip["file"],
                        "duration": clip["duration"],
                        "kind": "fingerspell",
                        "letter": initial,
                        "source_text": source,
                        "gloss_index": min(at, max(len(gloss) - 1, 0)),
                    }
                )
            if at < len(gloss):
                word = gloss[at]
                clip = self.by_word.get(word)
                if not clip:
                    missing.append(word)
                    continue
                queue.append(
                    {"word": word, "clip": clip["file"], "duration": clip["duration"],
                     "kind": "word", "gloss_index": at}
                )
        return {"queue": queue, "missing": missing, "letters": letters}

    @staticmethod
    def queue_marks(marks, queue):
        """语气标记的下标：从 gloss 下标顺到**队列**下标（插了指拼段之后要重算）。

        标记挂在 gloss 的第 ``index`` 个词上；队列里那个词的前面可能已经插了指拼段，
        所以取"队列里第一个 gloss_index >= index 的词条"，没有就退到队列里第一个词。
        """
        positions = {}
        for i, item in enumerate(queue):
            if item.get("kind") == "word":
                positions.setdefault(int(item.get("gloss_index", 0)), i)
        first_word = next((i for i, item in enumerate(queue) if item.get("kind") == "word"), 0)
        out = []
        for mark in marks or []:
            index = int(mark.get("index") or 0)
            seat = next((positions[g] for g in sorted(positions) if g >= index), first_word)
            out.append({"index": seat, "type": mark.get("type")})
        return out


# ---------------------------------------------------------------- 端到端会话

class Session:
    """一次演示会话：一句话一句话地处理，每一步都往外出消息。

    所有与外界交互都走 ``push_audio`` / ``finish`` 的返回值（JSON 可序列化的 dict 列表），
    所以同一个 Session 既能接 WebSocket，也能接自动化验收。
    """

    def __init__(self, engine=None, *, motion_index=None, gloss_engine="rules", llm=None,
                 confidence_threshold=DEFAULT_THRESHOLD, asr_timeout_ms=DEFAULT_TIMEOUT_MS,
                 render_budget_ms=BUDGET["render_ms"], prefetch=True, sample_rate=SAMPLE_RATE,
                 hotwords=None, clock=time.monotonic, matcher=None, voice_rms=0.005, cache=None):
        self.engine = engine
        self.library = motion_index if isinstance(motion_index, MotionLibrary) else MotionLibrary(
            motion_index or DEFAULT_MOTION_INDEX)
        self.gloss_engine = gloss_engine
        self.llm = llm
        self.confidence_threshold = confidence_threshold
        self.asr_timeout_ms = asr_timeout_ms
        self.render_budget_ms = render_budget_ms
        self.prefetch_enabled = prefetch
        self.sample_rate = sample_rate
        self.hotwords = hotwords
        self.clock = clock
        self.matcher = matcher or build_matcher()
        self.voice_rms = voice_rms
        # M5 任务 5.3：课前预生成的讲稿缓存。命中就跳过 gloss + 查表，直接播预先算好的方案。
        # 任何实现了 ``lookup(text) -> plan|None`` 的对象都行（见 pregen.CacheProvider）。
        self.cache = cache

        self.rows = []                 # 每一句的账（报告用）
        self.utterance = 0
        self.audio_ms = 0.0            # 这段音频已经喂进来多少毫秒
        self.voiced_ms = None          # 最后一次"有人在说话"的音频时间（能量门限）
        self.partial_text = ""
        self.partial_count = 0
        self.degraded = False
        self.timeout_fired = False
        self.prefetch_cache = {}
        self.started = False

    # ------------------------------------------------------------ 生命周期
    def start(self):
        if self.engine is None:
            raise RuntimeError("Session 需要一个 ASR 后端（engine=...）")
        self.engine.start(self.sample_rate, self.hotwords)
        self.started = True
        self._reset_utterance()
        return [{
            "type": "ready",
            "engine": self.engine.name,
            "hotword_count": len((self.hotwords or "").split()) if self.hotwords else 0,
            "hotwords": (self.hotwords or "").split(),
            "motion_words": len(self.library.words),
            "sample_rate": self.sample_rate,
            "frame_ms": FRAME_MS,
            "confidence_threshold": self.confidence_threshold,
            "asr_timeout_ms": self.asr_timeout_ms,
            "budget": dict(BUDGET, render_ms=self.render_budget_ms),
            "gloss_engine": self.gloss_engine,
            "placeholder": self.engine.name == "replay",
            "cache": (dict(self.cache.stats(), enabled=True) if self.cache else {"enabled": False}),
        }]

    def _reset_utterance(self):
        self.audio_ms = 0.0
        self.voiced_ms = None
        self.partial_text = ""
        self.partial_count = 0
        self.degraded = False
        self.timeout_fired = False

    def push_audio(self, pcm):
        """喂一帧麦克风音频，返回这一帧能出的所有消息（可能为空列表）。"""
        if not self.started:
            raise RuntimeError("先 start()")
        duration = ms_of(pcm, self.sample_rate)
        if rms(pcm) >= self.voice_rms:
            self.voiced_ms = self.audio_ms + duration
        self.audio_ms += duration

        messages = []
        for event in self.engine.push(pcm):
            messages += self._handle_event(event)
        messages += self._check_timeout()
        return messages

    def finish(self):
        """音频到此结束：flush 出最后一句，并给出整场的小结。"""
        if not self.started:
            return []
        messages = []
        for event in self.engine.finish():
            messages += self._handle_event(event)
        messages.append({
            "type": "end",
            "utterances": self.utterance,
            "rows": self.rows,
            "summary": self.summary(),
        })
        self.started = False
        return messages

    # ------------------------------------------------------------ 事件处理
    def _handle_event(self, event):
        if event["type"] == "partial":
            return self._on_partial(event)
        if event["type"] == "final":
            return self._on_final(event)
        return []

    def _on_partial(self, event):
        text = _clean(event.get("text", ""))
        if not text or text == self.partial_text:
            return []
        self.partial_text = text
        self.partial_count += 1
        messages = [{
            "type": "partial",
            "id": f"U{self.utterance + 1}",
            "text": text,
            "t_ms": event.get("t_ms"),
            "index": self.partial_count,
        }]
        if self.prefetch_enabled:
            messages.append(self._prefetch(text, event.get("t_ms")))
        return messages

    def _prefetch(self, text, at_ms):
        """中间结果一出就预取候选动作片段（任务 4.3 第二招）。

        预取**只走规则引擎**、绝不叫 LLM：中间结果每 600ms 就更新一次，
        拿它去调模型是烧钱又拖延迟。命中库外的词也照报（``miss``），
        前端拿它提前把"打不出来"的角标画出来。
        """
        if text in self.prefetch_cache:
            return self.prefetch_cache[text]          # 同一段中间结果不重复发
        started = self.clock()
        result = rules_translate(text, self.matcher)
        hits, missing = self.library.lookup(result["gloss"])
        message = {
            "type": "prefetch",
            "id": f"U{self.utterance + 1}",
            "text": text,
            "words": result["gloss"],
            "hits": [clip["word"] for clip in hits],
            "missing": list(missing),
            "at_ms": at_ms,
            "took_ms": round((self.clock() - started) * 1000, 3),
        }
        self.prefetch_cache[text] = message
        return message

    def _on_final(self, event):
        text = _clean(event.get("text", ""))
        id_ = f"U{self.utterance + 1}"

        # 0) M5 任务 5.3：讲稿内容先查**课前预生成缓存**。命中就把预先算好的
        #    gloss / 标记 / 动作队列直接拿来用，**跳过 1) 2) 两段**（这正是分项预算里的两段）。
        cached = self.cache.lookup(text) if self.cache else None
        if cached:
            result = {
                "input": text,
                "display": cached["display"],
                "gloss": cached["gloss"],
                "non_manual": cached.get("non_manual", []),
                "spatial": cached.get("spatial", {}),
                "fingerspell": cached.get("fingerspell", []),
                "not_in_library": cached.get("not_in_library", []),
                "dropped": [],
                "engine": "cache",
            }
            missing = list(cached.get("missing", []))
            pregen_queue = cached.get("queue") or []
            gloss_ms = 0.0
            lookup_ms = 0.0
        else:
            # 1) 语言层（M3）：中文 -> gloss。真跑真计时。
            started = self.clock()
            result = self._translate(text)
            gloss_ms = (self.clock() - started) * 1000

            # 2) 查表（M2 的 80 词动作库）
            started = self.clock()
            hits, missing = self.library.lookup(result["gloss"])
            lookup_ms = (self.clock() - started) * 1000
            pregen_queue = None

        # 3) 置信度与延迟
        confidence, source = self._confidence(event, result)
        asr_ms = self._asr_latency(event)
        latency = self._latency(asr_ms, gloss_ms, lookup_ms, cached=bool(cached))

        mode, reason = "sign", None
        if self.degraded:
            mode, reason = "subtitle_only", "asr_timeout"
        elif self.asr_timeout_ms is not None and asr_ms > self.asr_timeout_ms:
            # 风险预案："实时延迟压不下来" -> 这一句不走实时通道，只出字幕
            mode, reason = "subtitle_only", f"asr_slow({asr_ms:.0f}ms)"
        elif confidence is not None and confidence < self.confidence_threshold:
            mode, reason = "subtitle_only", f"low_confidence({confidence:.2f})"
        elif not result["gloss"]:
            mode, reason = "subtitle_only", "no_gloss"

        # M6 任务 6.3：队列里要带上**指拼段**（PPT -> FS_P FS_P FS_T）。
        # 命中课前缓存时不重算（缓存里已经是同一条 queue_plan 出来的队列）。
        plan = None if pregen_queue else self.library.queue_plan(result)
        queue = (pregen_queue or plan["queue"]) if mode == "sign" else []
        missing = list(dict.fromkeys(list(missing) + (plan["missing"] if plan else [])))

        message = {
            "type": "final",
            "id": id_,
            "text": text,
            "confidence": None if confidence is None else round(confidence, 4),
            "confidence_source": source,
            "mode": mode,
            "reason": reason,
            "gloss": result["gloss"],
            "display": result["display"],
            "non_manual": result["non_manual"],
            "spatial": result.get("spatial", {}),
            "fingerspell": result.get("fingerspell", []),
            "not_in_library": result.get("not_in_library", []),
            "dropped": result.get("dropped", []),
            "engine": result.get("engine", "rules"),
            "queue": queue,
            # 语气标记的下标挂在 gloss 上；队列里插了指拼段，所以要顺一遍（前端照着用）
            "queue_non_manual": self.library.queue_marks(result["non_manual"], queue),
            "missing": list(missing),
            "cached": bool(cached),
            "source": "cache" if cached else "realtime",
            "t_ms": event.get("t_ms"),
            "latency": latency,
        }
        self.utterance += 1
        self.rows.append({
            "id": id_,
            "text": text,
            "gloss": result["gloss"],
            "display": result["display"],
            "mode": mode,
            "reason": reason,
            "confidence": message["confidence"],
            "confidence_source": source,
            "not_in_library": result.get("not_in_library", []),
            "missing": list(missing),
            "partials": self.partial_count,
            "cached": bool(cached),
            "latency": latency,
        })
        self._reset_utterance()
        return [message, {"type": "latency", "id": id_, **latency}]

    def _translate(self, text):
        if self.gloss_engine == "llm":
            if self.llm is not None:
                return self.llm(text)
            from llm_gloss import translate as llm_translate

            return llm_translate(text, when="fallback")
        return rules_translate(text, self.matcher)

    def _confidence(self, event, result):
        """ASR 有置信度就用它，没有就用词表命中率当代理指标（见模块开头）。"""
        confidence = event.get("confidence")
        if isinstance(confidence, (int, float)):
            return float(confidence), "asr"
        hits = sum(len(word) for word in result["gloss"])
        misses = sum(len(word) for word in result.get("not_in_library", []))
        if hits + misses == 0:
            return None, "lexical"
        return hits / (hits + misses), "lexical"

    def _asr_latency(self, event):
        """ASR 那一段的耗时：说完话 -> final 出来。"""
        if isinstance(event.get("asr_ms"), (int, float)):
            return float(event["asr_ms"])
        end_ms = event.get("t_ms")
        if end_ms is None:
            end_ms = self.audio_ms
        if self.voiced_ms is not None:
            return max(0.0, end_ms - self.voiced_ms)
        # 整段都没有语音能量（纯静音/回放脚本），只能按整段音频时长计——报告里会标出来
        return float(end_ms)

    def _latency(self, asr_ms, gloss_ms, lookup_ms, cached=False):
        total = asr_ms + gloss_ms + lookup_ms + self.render_budget_ms
        notes = []
        if self.voiced_ms is None:
            notes.append("这段音频里没有能量（回放脚本/静音），ASR 延迟用的是事件自带的 asr_ms")
        if cached:
            # 命中课前缓存：gloss 与查表这两段是**真的没跑**（不是量不出来）
            notes.append("命中课前预生成缓存（M5 任务 5.3）：gloss + 查表两段按 0 计")
        elif gloss_ms < 1e-6 or lookup_ms < 1e-6:
            # Windows 上 time.monotonic 大约 15.6ms 一格；gloss/查表 快到量不出来时会显示 0，
            # 这**不是**"没跑"，后面报数的时候别把 0 当成"零延迟"宣传。
            notes.append("gloss/查表 小于计时器精度（Windows 上约 15.6ms 一格）：显示 0 = 小到量不出来")
        return {
            "asr_ms": round(asr_ms, 3),
            "gloss_ms": round(gloss_ms, 3),
            "lookup_ms": round(lookup_ms, 3),
            "render_ms": self.render_budget_ms,
            "total_ms": round(total, 3),
            "budget": dict(BUDGET, render_ms=self.render_budget_ms),
            "within_budget": bool(
                asr_ms <= BUDGET["asr_ms"] + 1e-9
                and gloss_ms <= BUDGET["gloss_ms"] + 1e-9
                and lookup_ms <= BUDGET["lookup_ms"] + 1e-9
                and total <= BUDGET["total_ms"] + 1e-9
            ),
            "notes": notes,
        }

    def _check_timeout(self):
        """一段话迟迟不出 final 就降级成字幕（任务 4.3 的第三招）。"""
        if self.timeout_fired or self.asr_timeout_ms is None:
            return []
        anchor = self.voiced_ms if self.voiced_ms is not None else 0.0
        if self.audio_ms - anchor < self.asr_timeout_ms:
            return []
        self.timeout_fired = True
        self.degraded = True
        return [{
            "type": "degraded",
            "id": f"U{self.utterance + 1}",
            "reason": "asr_timeout",
            "detail": f"说完话 {int(self.audio_ms - anchor)}ms 还没出 final（上限 {self.asr_timeout_ms}ms）",
            "text": self.partial_text,
            "mode": "subtitle_only",
        }]

    # ------------------------------------------------------------ 报告
    def summary(self):
        return {
            "utterances": len(self.rows),
            "signed": sum(1 for row in self.rows if row["mode"] == "sign"),
            "subtitle_only": sum(1 for row in self.rows if row["mode"] != "sign"),
            "cached": sum(1 for row in self.rows if row.get("cached")),
            "max_total_ms": max((row["latency"]["total_ms"] for row in self.rows), default=0.0),
            "all_within_budget": all(row["latency"]["within_budget"] for row in self.rows),
            "words_missing_from_library": sorted({w for row in self.rows for w in row["missing"]}),
            "cache": (self.cache.stats() if self.cache else {"enabled": False}),
        }


def _clean(text):
    """ASR 回话的规整：去掉多余空白，保留汉字/字母/数字（标点由语言层的 normalize 处理）。"""
    return " ".join(str(text or "").split()).strip()


# ---------------------------------------------------------------- 离线跑一遍演示

def build_replay_session(script_path=None, hotwords=True, **kwargs):
    """``asr_demo.json`` -> 一个可以直接喂静音帧的 Session（验收与演示都用它）。"""
    path = Path(script_path or HERE / "asr_demo.json")
    engine = ReplayAsr.from_file(path)
    return Session(engine, hotwords=build_hotwords() if hotwords else None, **kwargs)


def run_replay(session, log=None, max_frames=80):
    """按脚本喂音频帧，一直喂到每一句的 final 都出来为止。

    两条经验：

    * **不按"估算的帧数"喂**：脚本里的 ``tail_ms`` 不是 100ms 的整数倍时估算会漂移，
      漂久了后面几句的中间结果会被整块吃掉。改成"这句的 final 没出来就继续喂"。
    * **说话那一段喂有能量的音频**（``asr.tone``），说完才喂静音：
      会话的 ASR 超时是拿"最后一次有能量的时刻"当锚点的（``Session._check_timeout``），
      全静音喂进去会让锚点停在 0，一喂够 3 秒就被误判成"卡住了"。
    """
    messages = list(session.start())
    target_finals = 0

    def finals():
        return sum(1 for message in messages if message["type"] == "final")

    for utterance in session.engine.utterances:
        target_finals += 1
        asr = utterance["asr"]
        speech_ms = float(asr.get("speech_ms", 2000)) + float(asr.get("asr_latency_ms", 0))
        tone_frames = int(math.ceil(speech_ms / FRAME_MS))
        frames = 0
        while finals() < target_finals and frames < max_frames:
            pcm = asr_mod.tone(FRAME_MS) if frames < tone_frames else asr_mod.silence(FRAME_MS)
            messages += session.push_audio(pcm)
            frames += 1
    messages += session.finish()
    if log is not None:
        log.extend(messages)
    return messages


def main():
    ap = argparse.ArgumentParser(description="M4 端到端管线（ASR -> gloss -> 动作库）")
    ap.add_argument("--demo", action="store_true", help="用 asr_demo.json 离线跑一遍")
    ap.add_argument("--script", default=str(HERE / "asr_demo.json"))
    ap.add_argument("--no-hotwords", action="store_true", help="关掉热词（做对照）")
    ap.add_argument("--serve", action="store_true", help="起 WebSocket 服务（= server.py）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()

    if args.serve:
        from server import serve

        serve(host=args.host, port=args.port, script=args.script)
        return

    session = build_replay_session(args.script, hotwords=not args.no_hotwords)
    messages = run_replay(session)
    finals = [m for m in messages if m["type"] == "final"]
    print(f"[e2e] 后端 {session.engine.name} / 热词 {'开' if not args.no_hotwords else '关'}"
          f" / 动作库 {len(session.library.words)} 词")
    for message in finals:
        mark = "打" if message["mode"] == "sign" else "字幕"
        print(f"  {message['id']} [{mark}] {message['text']}")
        print(f"        gloss {message['display']}   "
              f"置信度 {message['confidence']}({message['confidence_source']})  "
              f"延迟 {message['latency']['total_ms']:.0f}ms  "
              f"{'库外 ' + ' '.join(message['missing']) if message['missing'] else ''}")
    summary = session.summary()
    print(f"[e2e] {summary['utterances']} 句：打了 {summary['signed']} 句 / "
          f"只字幕 {summary['subtitle_only']} 句 / 最大延迟 {summary['max_total_ms']:.0f}ms / "
          f"预算内 {'是' if summary['all_within_budget'] else '否'}")


if __name__ == "__main__":
    main()
