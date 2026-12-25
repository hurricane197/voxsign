import * as THREE from "three";

/**
 * 非手部通道（M2 任务 2.3）：手语的语法信息有一部分不在手上，而在脸上。
 *
 * 疑问靠抬眉、否定靠摇头、程度靠张口瞪眼——这些不加上，`老师 今天 上课 说 问题 我 不懂`
 * 和 `老师 今天 上课 说 问题 我 不懂 [疑问]` 在数字人身上长得一模一样，句子的语气就丢了。
 *
 * ## 通道映射表（按本模型实际可用的预设落地）
 *
 * TASKS.md 任务 2.3 给的是**意图**（抬眉 / 皱眉 / 张口），不是预设名：
 * 不同 VRM 模型的表情预设不一样（本模型 18 个：aa / angry / blink / happy / surprised …；
 * ARKit 风格的模型才有 browInnerUp / jawOpen / eyeWide）。所以每个意图给一组**候选名**，
 * 取模型上第一个存在的那个——换模型不用改代码，缺的通道会记进 `missing` 而不是静默失效。
 *
 * | 手语语法 | 意图 | 本模型的通道 |
 * |---|---|---|
 * | 疑问 | 抬眉 + 睁眼 + 头微前倾 | surprised + head pitch |
 * | 否定 | 摇头 + 皱眉 | angry + head yaw 左右摆 |
 * | 程度强 | 张口 + 瞪眼 | aa/oh（张口）+ surprised（睁眼） |
 *
 * ## 头部转动与骨骼朝向无关地写对
 *
 * "摇头"是世界坐标系里绕 Y 轴转，"点头"是绕 X 轴转。但骨骼的局部轴朝哪由模型决定，
 * 直接写 node.rotation.y 换个模型就可能变成"歪头"。所以这里把世界轴换算到**该骨骼静止时的
 * 父坐标系**：`L = (W_rest⁻¹ · Δ · W_rest) · L_rest`——和 motionPlayer 里片段旋转的落地方式是同一个套路。
 */

export const NON_MANUAL_MAP = {
  question: {
    label: "疑问",
    semantics: "抬眉 + 睁眼 + 头微前倾",
    channels: [{ kind: "抬眉/睁眼", names: ["surprised", "browInnerUp", "browOuterUp"], value: 0.65 }],
    head: { pitch: -9, yaw: 0, roll: 0, yawAmp: 0, yawHz: 0 },
  },
  negation: {
    label: "否定",
    semantics: "摇头 + 皱眉",
    channels: [{ kind: "皱眉", names: ["angry", "browDown"], value: 0.6 }],
    head: { pitch: -3, yaw: 0, roll: 0, yawAmp: 13, yawHz: 1.9 },
  },
  strong: {
    label: "程度强",
    semantics: "张口 + 瞪眼 + 头微后仰",
    channels: [
      { kind: "张口", names: ["aa", "jawOpen", "oh", "ou"], value: 0.75 },
      { kind: "瞪眼", names: ["surprised", "eyeWide"], value: 0.5 },
    ],
    head: { pitch: 5, yaw: 0, roll: 0, yawAmp: 0, yawHz: 0 },
  },
};

const RAMP = 0.12; // 表情淡入淡出（秒）：太硬会像抽搐，太软会压过词的边界

export class NonManualChannel {
  /**
   * @param {import('@pixiv/three-vrm').VRM} vrm 已加载完成的 VRM
   */
  constructor(vrm) {
    this.vrm = vrm;
    this.manager = vrm.expressionManager ?? null;
    this.available = this.manager ? Object.keys(this.manager.expressionMap ?? {}) : [];
    this.head = vrm.humanoid?.getNormalizedBoneNode?.("head") ?? null;
    if (this.head) {
      this.head.updateWorldMatrix(true, false);
      this.headRestLocal = this.head.quaternion.clone();
      this.headRestWorld = this.head.getWorldQuaternion(new THREE.Quaternion());
    }
    this.missing = [];
    this.resolved = this._resolve();
    this.spans = [];
    this._expressions = new Map();
    this._head = { yaw: 0, pitch: 0, roll: 0 };
  }

  /** 每个意图在本模型上实际选中的预设名（候选里第一个存在的） */
  _resolve() {
    const out = {};
    for (const [type, spec] of Object.entries(NON_MANUAL_MAP)) {
      out[type] = spec.channels.map((channel) => {
        const name = channel.names.find((candidate) => this.available.includes(candidate)) ?? null;
        if (!name) this.missing.push(`${spec.label}·${channel.kind}`);
        return { kind: channel.kind, name, value: channel.value };
      });
    }
    return out;
  }

  /**
   * 排一段非手部标记：`[{ type, start, end }]`（秒，时间线时间，由播放器的时间线换算而来）。
   */
  schedule(spans) {
    this.spans = (spans ?? []).filter((span) => NON_MANUAL_MAP[span.type] && span.end > span.start);
    return this.spans;
  }

  clear() {
    this.spans = [];
    this._apply(0, 0, 0, new Map());
  }

  /** 把非手部通道推进到时间 t（不依赖真实时间，验收可复现） */
  applyAt(t) {
    const values = new Map();
    let yaw = 0;
    let pitch = 0;
    let roll = 0;
    for (const span of this.spans) {
      const envelope = this._envelope(span, t);
      if (envelope <= 0) continue;
      for (const channel of this.resolved[span.type]) {
        if (!channel.name) continue;
        values.set(channel.name, Math.max(values.get(channel.name) ?? 0, channel.value * envelope));
      }
      const head = NON_MANUAL_MAP[span.type].head ?? {};
      const phase = Math.max(t - span.start, 0);
      const wobble = (head.yawAmp ?? 0) > 0 ? Math.sin(2 * Math.PI * (head.yawHz ?? 2) * phase) : 0;
      yaw += ((head.yaw ?? 0) + (head.yawAmp ?? 0) * wobble) * envelope;
      pitch += (head.pitch ?? 0) * envelope;
      roll += (head.roll ?? 0) * envelope;
    }
    this._apply(yaw, pitch, roll, values);
    return this.state();
  }

  _envelope(span, t) {
    if (t < span.start || t > span.end) return 0;
    const ramp = Math.min(RAMP, Math.max((span.end - span.start) / 3, 1e-3));
    return Math.min((t - span.start) / ramp, (span.end - t) / ramp, 1);
  }

  _apply(yawDeg, pitchDeg, rollDeg, values) {
    this._expressions = values;
    if (this.manager) {
      const known = new Set();
      for (const channels of Object.values(this.resolved)) {
        for (const channel of channels) if (channel.name) known.add(channel.name);
      }
      for (const name of known) this.manager.setValue(name, values.get(name) ?? 0);
    }
    this._head = { yaw: yawDeg, pitch: pitchDeg, roll: rollDeg };
    if (!this.head) return;
    const rest = this.headRestWorld;
    const delta = new THREE.Quaternion().setFromEuler(
      new THREE.Euler(THREE.MathUtils.degToRad(pitchDeg), THREE.MathUtils.degToRad(yawDeg), THREE.MathUtils.degToRad(rollDeg), "YXZ"),
    );
    // 世界坐标系里的转动 -> 骨骼父坐标系里：L = (W_rest⁻¹ · Δ · W_rest) · L_rest
    const local = rest.clone().invert().multiply(delta).multiply(rest);
    this.head.quaternion.copy(local).multiply(this.headRestLocal);
  }

  /** 验收读它：当前表情权重 + 头部三个角度 + 生效的标记 */
  state() {
    const expressions = {};
    for (const [name, value] of this._expressions) expressions[name] = Number(value.toFixed(4));
    return {
      expressions,
      head: {
        yaw: Number(this._head.yaw.toFixed(3)),
        pitch: Number(this._head.pitch.toFixed(3)),
        roll: Number(this._head.roll.toFixed(3)),
      },
      spans: this.spans.map((span) => ({ type: span.type, start: Number(span.start.toFixed(3)), end: Number(span.end.toFixed(3)) })),
      available: this.available,
      missing: this.missing,
    };
  }

  static describe() {
    return Object.entries(NON_MANUAL_MAP).map(([type, spec]) => ({
      type,
      label: spec.label,
      semantics: spec.semantics,
      channels: spec.channels.map((channel) => `${channel.kind}(${channel.names.join("/")})`).join(" + "),
      head: `${spec.head.pitch ?? 0}°俯仰 + ${spec.head.yawAmp ?? 0}°摇头`,
    }));
  }
}
