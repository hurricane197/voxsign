"""M4 任务 4.1：把语音识别接进来（FunASR Paraformer + 学科术语热词）。

输入是麦克风的 PCM，输出是**文本 + 置信度**。这一层只干这件事，翻译（M3）和播放（M1/M2）
都不在这里——分层的理由见 ``e2e.py`` 的说明。

## 两个模型、两种模式（按 TASKS.md 任务 4.1 的顺序来）

* **非流式（``OfflineFunAsr``）**：``paraformer-zh``，一整句丢进去。先跑通它确认准确度，
  因为它的调试成本最低——音频不全也能看出"热词到底有没有生效"。
* **流式（``StreamingFunAsr``）**：``paraformer-zh-streaming`` + 600ms 分块 + cache
  （``chunk_size=[0,10,5]``、``encoder_chunk_look_back=4``、``decoder_chunk_look_back=1``）。
  中间结果一出就能给前端**预取候选动作片段**（任务 4.3 的第二招），所以它是演示用的那条路。

## 热词（这个项目的生死线之一）

课程术语（矩阵、电阻、化学反应……）在通用语料里几乎不出现，不给热词必然识别错。
``build_hotwords()`` 从 ``words.py`` 的 20 个学科术语生成热词串，直接送进 ``AutoModel.generate(hotword=...)``。
热词**不是**提示词式的"小技巧"：它把术语的拼音序列写进解码图，属于解码约束，改不了答案也压不了延迟。

## 后端接口（拉取式，不阻塞）

三种后端共用一套 ``start/push/finish``：

    start(sample_rate, hotwords)     开始一段话
    push(pcm_bytes) -> [event]       喂一块音频，返回这次能出的结果（可能为空）
    finish() -> [event]              这段音频结束，flush 出 final

事件只有两种::

    {"type": "partial", "text": "老师今天", "confidence": None, "t_ms": 1800}
    {"type": "final",   "text": "老师今天上课讲什么", "confidence": 0.94, "t_ms": 2400}

拉取式（而不是 ``yield`` 的推送式）是刻意的：WebSocket 服务端要"收到一帧就立刻回一帧"，
中间不能有阻塞等待，单线程里用生成器容易写成一坨。``ReplayAsr`` 用同一套接口做离线回放，
**没有麦克风、没装 funasr 也能把整条链路跑通并验收**——这是本仓库既有的做法
（M2 用合成占位动作、M3 用假 LLM backend）。

用法::

    python asr.py --hotwords                       # 看热词串（发给 FunASR 的那一行）
    python asr.py --replay asr_demo.json           # 离线回放，看逐句的 partial/final
    python asr.py --wav raw/我.mp4                 # 真模型跑一段音频（需要 funasr）
"""

from __future__ import annotations

import argparse
import array
import json
import math
import os
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

SAMPLE_RATE = 16000          # FunASR 与 Web 端约定的采样率（单声道 16bit）
FRAME_MS = 100               # Web 端每帧 100ms：够小（延迟）、够大（WS 帧不炸）
STREAM_CHUNK_MS = 600        # paraformer-zh-streaming 的官方分块（60ms × [0,10,5]）
DEFAULT_THRESHOLD = 0.6      # 低于它就"只上字幕不打手语"（任务 4.3 第一招）
DEFAULT_TIMEOUT_MS = 3000    # 超过它降级（TASKS.md 风险预案："实时延迟压不下来"）


class AsrUnavailable(RuntimeError):
    """这一路后端跑不了（没装 funasr / 没模型 / 没音频）。看到它就换后后端，别让演示哑掉。"""


# ---------------------------------------------------------------- 热词

def hotword_terms(extra=None):
    """热词来源：M2 词表里的 20 个学科术语（可按需追加人名、课程名）。"""
    from words import TERMS

    terms = list(TERMS)
    for word in extra or []:
        if word not in terms:
            terms.append(word)
    return terms


def build_hotwords(extra=None):
    """FunASR 的热词参数：**空格分隔**的一行（术语本身含空格会被切坏，词表里没有这种词）。

    权重不写进去：``paraformer`` 的 ``hotword`` 是等权的解码偏置，写权重是另一套接口
    （``hotword_max_len`` / 自定义 bias），M4 先用等权——有数字为证：见 ``verify_asr.py``
    第 4 项的"开热词 / 关热词"对照。
    """
    return " ".join(hotword_terms(extra))


# ---------------------------------------------------------------- PCM 小工具

def float32_to_pcm16(samples):
    """[-1, 1] 浮点 -> 16bit 小端字节串（Web 端 AudioWorklet 与 FunASR 之间的通用格式）。

    缩放用 32767 而不是 32768，且**收发两端用同一个系数**：混用两个系数会凭空多出
    1 个 LSB 的误差（0.999 会变成 0.99896），振幅小的时候这点误差就够把能量门限骗过去。
    """
    clipped = array.array("h", (int(round(max(-1.0, min(1.0, s)) * 32767)) for s in samples))
    return clipped.tobytes()


def pcm16_to_float32(pcm):
    """16bit 小端字节串 -> [-1, 1] 浮点列表（FunASR 的 ``input`` 要浮点）。"""
    if len(pcm) % 2:
        pcm = pcm[:-1]
    values = array.array("h")
    values.frombytes(bytes(pcm))
    return [v / 32767.0 for v in values]


def silence(ms, sample_rate=SAMPLE_RATE):
    """一段静音 PCM（音频帧的占位：验收时用假音频驱动，不需要麦克风）。"""
    return b"\x00\x00" * int(sample_rate * ms / 1000)


def tone(ms, freq=220.0, amplitude=0.25, sample_rate=SAMPLE_RATE):
    """一段低幅正弦，冒充"有人在说话"的能量（验收用）。

    为什么要能量而不是全静音：会话靠"最后一帧有能量的时间"算 ASR 超时
    （见 ``e2e.Session._check_timeout``）。全用静音喂，超时门槛就没有锚点，
    一喂够 3 秒就误判成"卡住了"。220Hz/0.25 够过门限，又不至于像真语音那样难造。
    """
    count = int(sample_rate * ms / 1000)
    return float32_to_pcm16(
        amplitude * math.sin(2 * math.pi * freq * i / sample_rate) for i in range(count)
    )


def frame_bytes(ms=FRAME_MS, sample_rate=SAMPLE_RATE):
    return int(sample_rate * ms / 1000) * 2


def iter_frames(pcm, size=None):
    """把一段 PCM 切成定长帧；最后一帧不足长也照给（服务端不会因为尾帧短就丢音频）。"""
    size = size or frame_bytes()
    for start in range(0, len(pcm), size):
        yield pcm[start:start + size]


def rms(pcm):
    """均方根能量：用来判断"这一帧里到底有没有人在说话"（静音帧不必送模型）。"""
    values = pcm16_to_float32(pcm)
    if not values:
        return 0.0
    return math.sqrt(sum(v * v for v in values) / len(values))


def ms_of(pcm, sample_rate=SAMPLE_RATE):
    """这段 PCM 是多少毫秒。"""
    return len(pcm) / 2 / sample_rate * 1000.0


# ---------------------------------------------------------------- 真后端：FunASR

class _FunAsrBase:
    """两个真后端共用的加载与热词传递逻辑（``funasr`` 是重依赖，所以懒加载）。"""

    name = "funasr"
    offline = False

    def __init__(self, model=None, device="cpu", revision=None, extra_hotwords=None):
        self.model_name = model
        self.device = device
        self.revision = revision
        self.extra_hotwords = list(extra_hotwords or [])
        self._model = None
        self._hotwords = None

    def _ensure(self):
        if self._model is not None:
            return self._model
        try:
            from funasr import AutoModel            # noqa: PLC0415  （重依赖，按需导入）
        except Exception as exc:                    # ImportError / torch 缺 CUDA 库……
            raise AsrUnavailable(
                "没装 funasr（M4 任务 4.1 的第一步）：\n"
                "    pip install funasr\n"
                "另外要能拉到模型权重（首次运行会联网下载 paraformer-zh）。\n"
                "想先不装就跑通链路：VOXSIGN_ASR=replay（离线回放，见 --replay）。\n"
                f"原始错误：{type(exc).__name__}: {exc}"
            ) from exc
        kwargs = {"model": self.model_name, "device": self.device, "disable_update": True}
        if self.revision:
            kwargs["revision"] = self.revision
        self._model = AutoModel(**kwargs)
        return self._model

    def start(self, sample_rate=SAMPLE_RATE, hotwords=None):
        if sample_rate != SAMPLE_RATE:
            # FunASR 的 paraformer 是 16k 训练的；别的采样率必须在前端重采样，
            # 这里只报错不"顺手猜"——猜错的音频听不出来，但识别率会莫名其妙地掉。
            raise AsrUnavailable(f"FunASR 需要 {SAMPLE_RATE}Hz，收到 {sample_rate}Hz（请在前端重采样）")
        self._ensure()
        self._hotwords = hotwords if hotwords is not None else build_hotwords(self.extra_hotwords)
        self._t0 = time.monotonic()
        self._done = False

    def _elapsed(self):
        return int((time.monotonic() - self._t0) * 1000)

    def _event(self, text, confidence, kind):
        return {"type": kind, "text": text, "confidence": confidence, "t_ms": self._elapsed()}

    def transcribe(self, pcm, sample_rate=SAMPLE_RATE, hotwords=None):
        """一整句（非流式）。TASKS.md 任务 4.1 的第一件事就是用这条路确认准确度。"""
        events = []
        self.start(sample_rate, hotwords)
        events += self.push(pcm)
        events += self.finish()
        finals = [e for e in events if e["type"] == "final"]
        if not finals:
            raise AsrUnavailable("这段音频没有出 final（可能是静音或太短）")
        return finals[-1]


class OfflineFunAsr(_FunAsrBase):
    """``paraformer-zh``：整句识别。调试成本最低，先用它确认热词有效。"""

    name = "funasr:paraformer-zh"
    offline = True

    def __init__(self, model="paraformer-zh", **kwargs):
        super().__init__(model=model, **kwargs)
        self._pcm = []

    def start(self, sample_rate=SAMPLE_RATE, hotwords=None):
        super().start(sample_rate, hotwords)
        self._pcm = []

    def push(self, pcm):
        self._pcm.append(bytes(pcm))       # 整句模式先攒着，push 阶段不出中间结果
        return []

    def finish(self):
        if self._done:
            return []
        self._done = True
        pcm = b"".join(self._pcm)
        if len(pcm) < SAMPLE_RATE:         # 不到 0.5s 的音频直接判"没有语音"
            raise AsrUnavailable("音频不足 0.5 秒")
        result = self._ensure().generate(
            input=pcm16_to_float32(pcm),
            hotword=self._hotwords or None,     # ← 热词就是这一行
            batch_size_s=300,
        )
        text = _first_text(result)
        return [self._event(text, _first_confidence(result), "final")]


class StreamingFunAsr(_FunAsrBase):
    """``paraformer-zh-streaming``：600ms 分块出中间结果，演示走这条。

    ``chunk_size`` 的第二个数才是"一次解码多少帧"，第三个是右看窗口；
    一次丢整段进去（``[0, 60, 5]`` 那种）会退化成非流式，中间结果就没了。
    """

    name = "funasr:paraformer-zh-streaming"
    offline = False

    def __init__(self, model="paraformer-zh-streaming", chunk_size=(0, 10, 5),
                 encoder_chunk_look_back=4, decoder_chunk_look_back=1, **kwargs):
        super().__init__(model=model, **kwargs)
        self.chunk_size = list(chunk_size)
        self.encoder_chunk_look_back = encoder_chunk_look_back
        self.decoder_chunk_look_back = decoder_chunk_look_back
        self._buffer = b""
        self._cache = {}
        self._chunk_bytes = int(SAMPLE_RATE * (self.chunk_size[1] * 60) / 1000) * 2

    def start(self, sample_rate=SAMPLE_RATE, hotwords=None):
        super().start(sample_rate, hotwords)
        self._buffer = b""
        self._cache = {}

    def _decode(self, pcm, is_final):
        result = self._ensure().generate(
            input=pcm16_to_float32(pcm),
            cache=self._cache,
            is_final=is_final,
            chunk_size=self.chunk_size,
            encoder_chunk_look_back=self.encoder_chunk_look_back,
            decoder_chunk_look_back=self.decoder_chunk_look_back,
            hotword=self._hotwords or None,     # ← 热词同样在每一块上生效
        )
        return _first_text(result), _first_confidence(result)

    def push(self, pcm):
        self._buffer += bytes(pcm)
        events = []
        while len(self._buffer) >= self._chunk_bytes:
            chunk, self._buffer = self._buffer[:self._chunk_bytes], self._buffer[self._chunk_bytes:]
            text, confidence = self._decode(chunk, is_final=False)
            if text:
                events.append(self._event(text, confidence, "partial"))
        return events

    def finish(self):
        if self._done:
            return []
        self._done = True
        text, confidence = self._decode(self._buffer or silence(60), is_final=True)
        self._buffer = b""
        return [self._event(text, confidence, "final")]


def _first_text(result):
    if not result:
        return ""
    item = result[0] if isinstance(result, list) else result
    if isinstance(item, dict):
        return str(item.get("text") or "").strip()
    return str(item).strip()


def _first_confidence(result):
    """FunASR 的 paraformer 回包里不一定有分数；没有就返回 None（交给上层用代理指标）。"""
    if not result:
        return None
    item = result[0] if isinstance(result, list) else result
    if isinstance(item, dict):
        for key in ("confidence", "score", "ctc_score"):
            value = item.get(key)
            if isinstance(value, (int, float)):
                return float(value)
    return None


# ---------------------------------------------------------------- 离线回放后端

class ReplayAsr:
    """按脚本回放"一次现场演示"：不需要麦克风、不需要 funasr，接口与真后端完全相同。

    脚本一条记录 = 一句话，形状见 ``asr_demo.json``::

        {"id": "D01", "zh": "老师今天上课讲什么？",
         "expected_gloss": [...], "expected_marks": [...],
         "asr": {"final": "老师今天上课讲什么", "confidence": 0.94,
                 "no_hotword_final": "...",           # 关掉热词时听到的东西（对照用）
                 "partials": [{"at_ms": 600, "text": "老师"}, ...],
                 "final_ms": 2400, "tail_ms": 400}}

    两个刻意的设计：

    1. **``no_hotword_final``**：脚本里就写明"关掉热词会听成什么"（矩阵→举证、电阻→店主……），
       于是"热词救回了几句"这件事是**算出来的**，不是嘴上说的（``verify_asr.py`` 第 4 项）。
    2. **中间结果是 final 的前缀**：真流式的中间结果只会越吐越长，不会往回缩；
       回放也照这个来，验收才能顺手查"中间结果有没有倒退"。
    """

    name = "replay"
    offline = False

    def __init__(self, script):
        if isinstance(script, (str, Path)):          # 允许直接给脚本路径
            script = json.loads(Path(script).read_text(encoding="utf-8"))
        self.utterances = list(script.get("utterances", script) if isinstance(script, dict) else script)
        self.hotwords = None
        self._t0 = 0.0
        self._index = -1
        self._t_ms = 0.0
        self._fired = set()
        self._gap_ms = 0.0
        self._finalized = False
        self._done = False
        self.log = []

    @classmethod
    def from_file(cls, path):
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    # ------------------------------------------------------------ 接口
    def start(self, sample_rate=SAMPLE_RATE, hotwords=None):
        if sample_rate != SAMPLE_RATE:
            raise AsrUnavailable(f"回放按 {SAMPLE_RATE}Hz 的脚本走，收到 {sample_rate}Hz")
        self.hotwords = hotwords
        self._t0 = time.monotonic()
        self._index = -1
        self._t_ms = 0.0
        self._fired = set()
        self._done = False
        self._next_utterance()

    def _next_utterance(self):
        self._index += 1
        self._t_ms = 0.0
        self._fired = set()
        self._gap_ms = 0.0
        self._finalized = False
        self._done = self.current is None

    @property
    def current(self):
        if 0 <= self._index < len(self.utterances):
            return self.utterances[self._index]
        return None

    def _final_text(self, utterance, hotwords_enabled):
        asr = utterance.get("asr", {})
        if hotwords_enabled:
            return asr.get("final", "")
        return asr.get("no_hotword_final", asr.get("final", ""))

    def _record(self, kind, utterance):
        self.log.append({
            "id": utterance.get("id"),
            "zh": utterance.get("zh"),
            "type": kind,
            "text": self._final_text(utterance, bool(self.hotwords)) if kind == "final" else "",
            "hotwords": bool(self.hotwords),
        })

    def push(self, pcm):
        """推进 ``ms_of(pcm)`` 毫秒的"演示时间"，中间结果按脚本的 ``at_ms`` 触发。

        时间轴按**每句各自从 0 起**，两句之间插一段 ``tail_ms`` 的间隔。
        这样脚本里的 ``speech_ms`` / ``asr_latency_ms`` 就是"这句话说了多久、说完多久出 final"，
        一句话读得懂；验收喂帧也不用算全局偏移——早先按全局累加写，几百毫秒的漂移
        会把后面几句的中间结果整个吃掉（D04 就是这么丢的 final）。
        """
        events = []
        remaining = ms_of(pcm)
        while remaining > 1e-9 and not self._done:
            if self._gap_ms > 0:                      # 两句之间的静音
                used = min(remaining, self._gap_ms)
                self._gap_ms -= used
                remaining -= used
                if self._gap_ms <= 1e-9:
                    self._next_utterance()
                continue
            utterance = self.current
            if utterance is None:
                self._done = True
                break
            asr = utterance.get("asr", {})
            final_ms = float(asr.get("final_ms")
                             or (float(asr.get("speech_ms", 2000)) + float(asr.get("asr_latency_ms", 0))))
            target = min(final_ms, self._t_ms + remaining)
            for item in asr.get("partials", []):
                key = (self._index, item.get("at_ms"))
                at_ms = float(item.get("at_ms", 0))
                if key in self._fired or at_ms >= final_ms:
                    continue
                if self._t_ms < at_ms <= target:
                    self._fired.add(key)
                    events.append({
                        "type": "partial",
                        "text": item.get("text", ""),
                        "confidence": None,
                        "t_ms": int(at_ms),
                        "utterance": utterance.get("id"),
                    })
            remaining -= target - self._t_ms
            self._t_ms = target
            if self._t_ms >= final_ms - 1e-9:
                events.append({
                    "type": "final",
                    "text": self._final_text(utterance, bool(self.hotwords)),
                    "confidence": asr.get("confidence"),
                    "asr_ms": asr.get("asr_latency_ms"),
                    "t_ms": int(final_ms),
                    "utterance": utterance.get("id"),
                })
                self._record("final", utterance)
                self._finalized = True
                self._gap_ms = float(asr.get("tail_ms", 0))
                if self._gap_ms <= 1e-9:
                    self._next_utterance()
        return events

    def finish(self):
        """音频结束还没 flush 的话，把当前这句当 final 收尾（真流式也是这么做的）。"""
        if self._done or self._finalized:
            # 已经出过 final 的句子不再重复收尾：音频刚好停在"两句之间"时，
            # 重复收尾会让同一句话被当成两句（现场表现为"最后一句凭空打了两遍"）。
            self._done = True
            return []
        events = []
        utterance = self.current
        if utterance is not None:
            events.append({
                "type": "final",
                "text": self._final_text(utterance, bool(self.hotwords)),
                "confidence": utterance.get("asr", {}).get("confidence"),
                "asr_ms": utterance.get("asr", {}).get("asr_latency_ms"),
                "t_ms": int(self._t_ms),
                "utterance": utterance.get("id"),
                "flushed": True,
            })
            self._record("final", utterance)
        self._done = True
        return events


# ---------------------------------------------------------------- 后端选择

def engine_from_env(mode=None, script=None, **kwargs):
    """``VOXSIGN_ASR`` 决定用哪个后端；``auto``（默认）在没装 funasr 时自动退回回放。

    退回是为了**演示不会哑掉**：界面上会挂一个"占位识别"的角标（和"占位素材"角标一个道理），
    装上 funasr 之后同一个命令自动走真模型，前端一行都不用改。
    """
    mode = (mode or os.environ.get("VOXSIGN_ASR") or "auto").lower()
    if mode == "replay":
        if script is None:
            raise AsrUnavailable("VOXSIGN_ASR=replay 需要给一份脚本（见 asr_demo.json）")
        engine = ReplayAsr(script if isinstance(script, dict) else {"utterances": script})
        return engine
    if mode in ("offline", "funasr-offline"):
        return OfflineFunAsr(**kwargs)
    if mode in ("stream", "streaming", "funasr"):
        return StreamingFunAsr(**kwargs)
    if mode == "auto":
        try:
            import funasr                          # noqa: F401, PLC0415
        except Exception:
            if script is not None:
                return ReplayAsr(script if isinstance(script, dict) else {"utterances": script})
            raise AsrUnavailable(
                "没有可用的 ASR 后端：没装 funasr，也没给回放脚本（VOXSIGN_ASR=replay + --script）"
            )
        return StreamingFunAsr(**kwargs)
    raise AsrUnavailable(f"不认识的 VOXSIGN_ASR={mode}（可选 funasr / replay / auto）")


# ---------------------------------------------------------------- CLI

def _demo_replay(script_path, hotwords):
    engine = ReplayAsr.from_file(script_path)
    engine.start(SAMPLE_RATE, build_hotwords() if hotwords else None)
    print(f"[asr] 回放 {script_path}（热词{'开' if hotwords else '关'}：{engine.hotwords or '—'}）")
    for utterance in engine.utterances:
        frames = int((utterance["asr"].get("final_ms", 2000) + utterance["asr"].get("tail_ms", 0)) / FRAME_MS) + 1
        for _ in range(frames):
            for event in engine.push(silence(FRAME_MS)):
                print(f"    [{event['type']:<7}] {event['t_ms']:>5}ms  {event['text']}")
    for event in engine.finish():
        print(f"    [{event['type']:<7}] {event['t_ms']:>5}ms  {event['text']}")


def main():
    ap = argparse.ArgumentParser(description="M4 任务 4.1：ASR 接入（FunASR + 术语热词）")
    ap.add_argument("--hotwords", action="store_true", help="打印热词串与术语清单")
    ap.add_argument("--replay", metavar="脚本", help="离线回放一份 asr_demo.json")
    ap.add_argument("--no-hotwords", action="store_true", help="回放时关掉热词（做对照）")
    ap.add_argument("--wav", metavar="音频", help="跑真模型识别一段音频（需要 funasr）")
    ap.add_argument("--mode", choices=["streaming", "offline"], default="streaming")
    args = ap.parse_args()

    if args.hotwords or not (args.replay or args.wav):
        terms = hotword_terms()
        print(f"[asr] 热词 {len(terms)} 个：{' '.join(terms)}")
        print(f"[asr] 送给 FunASR 的 hotword 参数：{build_hotwords()}")
    if args.replay:
        _demo_replay(args.replay, not args.no_hotwords)
    if args.wav:
        engine = StreamingFunAsr() if args.mode == "streaming" else OfflineFunAsr()
        pcm = _read_wav_pcm(args.wav)
        result = engine.transcribe(pcm)
        print(f"[asr] {args.wav} -> {result['text']}（{result['t_ms']}ms，置信度 {result['confidence']}）")


def _read_wav_pcm(path):
    """读一段 16k 单声道 16bit 的 wav（或 mp4/m4a 先用 ffmpeg 转 wav）。"""
    import wave

    with wave.open(str(path), "rb") as handle:
        if handle.getframerate() != SAMPLE_RATE or handle.getnchannels() != 1:
            raise AsrUnavailable(
                f"请先转成 {SAMPLE_RATE}Hz 单声道：ffmpeg -i {path} -ar 16000 -ac 1 out.wav"
            )
        return handle.readframes(handle.getnframes())


if __name__ == "__main__":
    main()
