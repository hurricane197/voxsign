/**
 * M4 任务 4.2：网页侧的语音客户端——麦克风 → PCM → WebSocket(后端) → 消息回调。
 *
 * 只干运输这一件事：采集、重采样、切帧、收发。判断（置信度、降级、预取）全在后端
 * （`pipeline/e2e.py`），网页拿到什么就做什么，不自己猜。这么做是为了让"打不打"
 * 这件事只有一个地方说了算，演示现场不会出现"网页觉得能打、后端觉得不能打"。
 *
 * ## 两个采样率的坑
 *
 * 1. **FunASR 只吃 16kHz**。麦克风通常是 44.1/48kHz，必须在前端转。
 *    先试 `new AudioContext({ sampleRate: 16000 })`（Chrome/Edge 会替我们把流重采样），
 *    拿不到 16k 才退回自己的线性插值重采样——别一上来就写重采样器，
 *    自己那套永远比浏览器的内建重采样差。
 * 2. **一帧 100ms**（1600 个样点）。太小则 WS 帧数量爆炸，太大则延迟上不去；
 *    100ms 正好是"听得出来在动"和"不浪费"的折中，也是后端脚本里的帧长。
 *
 * ## 没有麦克风也能联调：`useScript()`
 *
 * 验收和"没带麦的演示机"走这条路：按脚本角色生成音频帧发过去，
 * 后端（VOXSIGN_ASR=replay）按同一份脚本回话。接口与真麦克风完全一样，
 * 所以界面代码一行都不用改——这是本仓库一贯的做法（占位动作、假 LLM backend 同理）。
 */

const TARGET_RATE = 16000;
const FRAME_MS = 100;
export const DEFAULT_WS_URL = 'ws://127.0.0.1:8000/ws/session';

// AudioWorklet 的源码用 Blob 内联：少一个静态文件，也避免打包器把 worklet 当普通模块处理
const WORKLET_SOURCE = `
class VoxSignCapture extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.frameSamples = options.processorOptions.frameSamples;
    this.buffer = new Float32Array(this.frameSamples);
    this.filled = 0;
  }
  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (channel) {
      for (let i = 0; i < channel.length; i += 1) {
        this.buffer[this.filled] = channel[i];
        this.filled += 1;
        if (this.filled === this.frameSamples) {
          this.port.postMessage(this.buffer.slice(0));
          this.filled = 0;
        }
      }
    }
    return true;
  }
}
registerProcessor('voxsign-capture', VoxSignCapture);
`;

/** 线性插值重采样（只有浏览器不给 16k AudioContext 时才用） */
class LinearResampler {
  constructor(inputRate, outputRate) {
    this.ratio = inputRate / outputRate;
    this.pos = 0;
    this.tail = new Float32Array(0);
  }

  process(input) {
    const data = new Float32Array(this.tail.length + input.length);
    data.set(this.tail, 0);
    data.set(input, this.tail.length);
    const out = [];
    let pos = this.pos;
    while (pos + 1 < data.length) {
      const index = Math.floor(pos);
      const frac = pos - index;
      out.push(data[index] * (1 - frac) + data[index + 1] * frac);
      pos += this.ratio;
    }
    const consumed = Math.floor(pos);
    this.tail = data.slice(Math.max(0, Math.min(consumed, data.length)));
    this.pos = pos - consumed;
    return Float32Array.from(out);
  }
}

function floatToPcm16(samples) {
  const view = new DataView(new ArrayBuffer(samples.length * 2));
  for (let i = 0; i < samples.length; i += 1) {
    const value = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(i * 2, Math.round(value * 32767), true);
  }
  return view.buffer;
}

/** 一段冒充"有人在说话"的低幅正弦（脚本模式生成帧用，与 pipeline/asr.py 的 tone 对齐） */
export function toneFrame(ms = FRAME_MS, freq = 220, amplitude = 0.25) {
  const count = Math.round((TARGET_RATE * ms) / 1000);
  const samples = new Float32Array(count);
  for (let i = 0; i < count; i += 1) samples[i] = amplitude * Math.sin((2 * Math.PI * freq * i) / TARGET_RATE);
  return floatToPcm16(samples);
}

export function silenceFrame(ms = FRAME_MS) {
  return new ArrayBuffer(Math.round((TARGET_RATE * ms) / 1000) * 2);
}

export class AsrClient {
  constructor({ url = DEFAULT_WS_URL, onEvent = () => {}, onStatus = () => {} } = {}) {
    this.url = url;
    this.onEvent = onEvent;
    this.onStatus = onStatus;
    this.ws = null;
    this.stream = null;
    this.ctx = null;
    this.node = null;
    this.resampler = null;
    this.readyInfo = null;
    this.framesSent = 0;
    this.sessionScript = null;   // 这条连接建会话时交给后端的回放脚本（null = 用后端自带的那条）
  }

  /** 连上后端并握手；resolve 时后端已经回过 ready（此时才知道它用的是真模型还是回放） */
  connect(options = {}) {
    if (this.ws) return Promise.resolve(this.readyInfo);
    const script = options.script ?? null;
    return new Promise((resolve, reject) => {
      let settled = false;
      const ws = new WebSocket(this.url);
      ws.binaryType = 'arraybuffer';
      this.ws = ws;
      ws.onopen = () => {
        this.onStatus({ connected: true, url: this.url });
        const hello = { type: 'hello', engine: 'auto' };
        if (script) hello.script = script;      // 回放引擎的"文字"在后端，脚本得交给它
        ws.send(JSON.stringify(hello));
      };
      ws.onmessage = (event) => {
        let message;
        try {
          message = JSON.parse(event.data);
        } catch (err) {
          return;
        }
        if (message.type === 'ready') {
          this.readyInfo = message;
          this.sessionScript = script;
          this.onStatus({ ready: true, engine: message.engine, placeholder: Boolean(message.placeholder) });
          if (!settled) {
            settled = true;
            resolve(message);
          }
        } else if (message.type === 'error' && !settled) {
          settled = true;
          reject(new Error(message.detail));
        }
        this.onEvent(message);
      };
      ws.onerror = () => {
        this.onStatus({ connected: false, url: this.url });
        if (!settled) {
          settled = true;
          reject(new Error(`连不上后端 ${this.url}（先跑 pipeline/server.py）`));
        }
      };
      ws.onclose = () => {
        if (this.ws === ws) this.ws = null;   // 只认自己这条：换脚本重连时别把新连接顶掉
        this.onStatus({ connected: false, url: this.url });
      };
    });
  }

  /** 开麦：采集 → 16k 单声道 → 100ms 一帧推给后端 */
  async startMic() {
    if (!this.ws) await this.connect();
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    try {
      this.ctx = new AudioContext({ sampleRate: TARGET_RATE });
    } catch (err) {
      this.ctx = new AudioContext();
    }
    const actualRate = this.ctx.sampleRate;
    this.resampler = Math.abs(actualRate - TARGET_RATE) < 1 ? null : new LinearResampler(actualRate, TARGET_RATE);
    const frameSamples = Math.max(1, Math.round((TARGET_RATE * FRAME_MS) / 1000));

    const moduleUrl = URL.createObjectURL(new Blob([WORKLET_SOURCE], { type: 'application/javascript' }));
    await this.ctx.audioWorklet.addModule(moduleUrl);
    URL.revokeObjectURL(moduleUrl);

    const source = this.ctx.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(this.ctx, 'voxsign-capture', { processorOptions: { frameSamples } });
    this.node.port.onmessage = (event) => {
      const samples = this.resampler ? this.resampler.process(event.data) : event.data;
      this.sendPcm(floatToPcm16(samples));
    };
    source.connect(this.node);
    // worklet 必须有下游才会被拉动；用 0 增益接到输出，既不回放也不静默掉处理
    const mute = this.ctx.createGain();
    mute.gain.value = 0;
    this.node.connect(mute);
    mute.connect(this.ctx.destination);
    this.onStatus({ mic: true, sampleRate: actualRate, resampled: Boolean(this.resampler) });
  }

  stopMic() {
    this.node?.port?.close?.();
    this.node?.disconnect?.();
    this.stream?.getTracks?.().forEach((track) => track.stop());
    this.ctx?.close?.();
    this.node = null;
    this.stream = null;
    this.ctx = null;
    this.resampler = null;
    this.onStatus({ mic: false });
  }

  sendPcm(buffer) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return false;
    this.ws.send(buffer);
    this.framesSent += 1;
    return true;
  }

  sendControl(payload) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return false;
    this.ws.send(JSON.stringify(payload));
    return true;
  }

  /**
   * 脚本模式：按演示脚本生成音频帧（说话那段用 tone，句尾用静音），最后发 end。
   * 后端按同一份脚本回 partial / final / latency。
   */
  async useScript(utterances, { paceMs = 0 } = {}) {
    await this.ensureSession(utterances);
    const frames = [];
    for (const utterance of utterances) {
      const asr = utterance.asr || {};
      const speech = Math.ceil(((asr.speech_ms || 2000) + (asr.asr_latency_ms || 0)) / FRAME_MS);
      const tail = Math.ceil((asr.tail_ms || 0) / FRAME_MS);
      for (let i = 0; i < speech; i += 1) frames.push(toneFrame(FRAME_MS));
      for (let i = 0; i < tail; i += 1) frames.push(silenceFrame(FRAME_MS));
    }
    for (const frame of frames) {
      this.sendPcm(frame);
      if (paceMs > 0) await new Promise((resolve) => setTimeout(resolve, paceMs));
    }
    this.sendControl({ type: 'end' });
    return frames.length;
  }

  /**
   * 保证这一场用的是「这条脚本」。后端一句一会话（hello 建会话、end 收尾），
   * 换脚本就得换一条连接——否则音频按新脚本放，文字还是旧脚本的，说的和写的对不上。
   */
  async ensureSession(script) {
    if (this.ws && this.sessionScript === script) return this.readyInfo;
    if (this.ws) this.close();
    return this.connect({ script });
  }

  endUtterance() {
    return this.sendControl({ type: 'end' });
  }

  close() {
    this.stopMic();
    const ws = this.ws;
    this.ws = null;            // 先摘引用再关，旧连接的 onclose 才碰不到新连接
    try {
      ws?.close();
    } catch (err) {
      /* 已经断了 */
    }
    this.sessionScript = null;
  }
}
