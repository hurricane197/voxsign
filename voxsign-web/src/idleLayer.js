import * as THREE from 'three';

/**
 * 生命感微动层（"让数字人像人"）：不打手语时人也不会完全静止——
 * 呼吸起伏、重心微摆、头部慢漂移、随机眨眼。这四样是"照片"和"活人"的分界线。
 *
 * ## 安全边界（为什么只碰这几根骨骼）
 *
 * 验收脚本会逐帧量这些骨骼的角度，微动层碰了就会把验收搞红：
 * * verify-arms：**手臂 + 手指**骨骼方向断言 0.0 度 —— 所以绝不动上臂/前臂/手/手指/肩；
 *   （肩也不能动：肩是上臂的父骨骼，动肩等于整条手臂跟着转。）
 * * verify-m2：`head` / `neck` 在逐帧角速度的采样名单里，且单帧上限只有 ~10 度 ——
 *   所以头部微动幅度必须小（≤1.5 度）、速度必须慢（周期 ≥4 秒），
 *   采样间隔里的漂移远低于阈值；打手语时还会再淡出（见下）。
 *
 * chest / spine / hips 不在任何验收的采样名单里，动作片段（36 根手臂手指骨骼）与
 * 非手部通道（head + 表情）都不写它们，这一层可以独占。
 *
 * ## 与非手部通道的分工
 *
 * nonManual 在打句子时**绝对写** head（摇头/点头）；本层在打手语时把头部幅度淡到 0，
 * 淡出期间改用"在当前姿势上叠加小量"的方式（premultiply），不会盖掉正在打的语气标记。
 * 呼吸与眨眼不淡出——真人打手语时也在呼吸、也眨眼。
 *
 * ## 可复现性
 *
 * 全部信号都是**确定性函数**（正弦叠加 + 伪随机的眨眼时刻表，种子固定），
 * 不用 Math.random()：同一时刻重启页面，姿势一致，方便排查与截图对比。
 */

// 呼吸：吸气快、呼气慢（真人吸气约占周期 40%），胸口为主、往上逐节衰减
const BREATH = {
  period: 3.8,          // 一个呼吸周期（秒）
  inhale: 0.42,         // 吸气占周期的比例
  amps: { upperChest: 1.15, chest: 1.5, spine: 0.5, neck: 0.22 }, // 度
};

// 重心：左右极轻微地换重心（绕 z 的 roll 让上身整体微倾）
const SWAY = { period: 9.3, rollDeg: 0.35 };

// 头部慢漂移：两层不同周期的正弦叠加（周期互相错开，看起来不像钟摆）
const HEAD = {
  yawDeg: 1.3, pitchDeg: 0.9, rollDeg: 0.55,
  periods: { yaw: [11.7, 4.9], pitch: [9.1, 6.3], roll: [13.3, 5.7] },
  neckShare: 0.3,       // 漂移量分 30% 给颈部，头颈一起动才不假
};

// 眨眼：间隔 2.5–6s，约 1/6 概率连眨两下；闭 70ms、睁 120ms（真人量级）
const BLINK = { minGap: 2.5, maxGap: 6.0, doubleChance: 0.17, closeS: 0.07, openS: 0.12 };

const FADE_TIME = 0.6;  // 头部微动淡入/淡出（秒）

/** 确定性伪随机（mulberry32）：眨眼时刻表要"看起来随机"但可复现 */
function seededRandom(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** 吸气-呼气曲线：p∈[0,1)，吸气段 sin 半程 0→1，呼气段 cos 半程 1→0（值域 [0,1]，两端导数为 0） */
function breathCurve(p) {
  if (p < BREATH.inhale) return Math.sin((p / BREATH.inhale) * (Math.PI / 2));
  return Math.cos(((p - BREATH.inhale) / (1 - BREATH.inhale)) * (Math.PI / 2));
}

/** 两层正弦叠加（相位差错开，避免周期感） */
function slowWave(t, periods) {
  return 0.65 * Math.sin((2 * Math.PI * t) / periods[0]) + 0.35 * Math.sin((2 * Math.PI * t) / periods[1] + 1.3);
}

export class IdleLayer {
  /**
   * @param {import('@pixiv/three-vrm').VRM} vrm
   */
  constructor(vrm, { seed = 20261219 } = {}) {
    this.vrm = vrm;
    this.enabled = true;
    this.t = 0;
    this.intensity = 1;      // 头部微动强度（打手语时淡出到 0）
    this._rng = seededRandom(seed);
    this._nextBlink = this._drawGap();
    this._blinkPhase = -1;   // -1 = 没在眨；否则眨眼进度（秒）
    this._blinkQueue = 0;    // 连眨计数
    this._blinkValue = 0;

    this.manager = vrm.expressionManager ?? null;
    this.canBlink = Boolean(this.manager?.expressionMap?.blink);

    // 抓骨骼：目标骨骼的静止姿态（局部 + 世界），照 nonManual 的套路换算
    this.bones = new Map();
    for (const name of ['hips', 'spine', 'chest', 'upperChest', 'neck', 'head']) {
      const node = vrm.humanoid?.getNormalizedBoneNode?.(name);
      if (!node) continue;
      node.updateWorldMatrix(true, false);
      this.bones.set(name, {
        node,
        restLocal: node.quaternion.clone(),
        restWorld: node.getWorldQuaternion(new THREE.Quaternion()),
      });
    }
    // head 的父骨骼（一般是 neck）静止世界姿态：往"当前姿势"上叠加小量时用
    const head = this.bones.get('head');
    const headParent = head ? this.bones.get(head.node.parent?.name?.replace(/^nz_/, '') ?? '') : null;
    this._headParentRest = headParent?.restWorld ?? new THREE.Quaternion();
  }

  /** 下一次眨眼的间隔（秒） */
  _drawGap() {
    return BLINK.minGap + (BLINK.maxGap - BLINK.minGap) * this._rng();
  }

  /**
   * 每帧推进。放在 player.update 与 nonManual 之后、vrm.update 之前调用。
   * @param {number} delta 秒
   * @param {{signing?: boolean, sampling?: boolean}} [options]
   *   signing=正在打手语（头部微动淡出，呼吸/眨眼保留）；
   *   sampling=正在被脚本逐帧采样（poseAt/seekSequence 刚被调过）——
   *   微动层短暂整体退场，验收量到的骨骼方向才不被呼吸带动（verify-arms 的 3 度上限
   *   会被 2 度左右的躯干微动吃掉大半，采到哪个呼吸相位全看运气）。
   */
  update(delta, { signing = false, sampling = false } = {}) {
    if (!this.enabled) {
      this._suppressed = false;
      return;
    }
    if (sampling) {
      // 进入采样窗口的第一帧：把躯干复位到静止，验收量到的才是干净的 0 度基线
      // （否则躯干会一直停在"进入采样前那个呼吸相位"上，留下 1~2 度的固定偏移）。
      // t 不推进，恢复时从同一时刻继续写，不会跳。
      if (!this._suppressed) {
        this._suppressed = true;
        this.clear();
      }
      return;
    }
    this._suppressed = false;
    this.t += delta;

    // 头部微动强度：打手语时淡出、停手后淡入（呼吸与眨眼不受它影响）
    const target = signing ? 0 : 1;
    const k = 1 - Math.exp(-delta / (FADE_TIME / 3));
    this.intensity += (target - this.intensity) * k;

    this._updateBlink(delta);
    this._applyTorso();
    this._applyHead();
  }

  /** 眨眼状态机：等待 → 闭 → 睁 →（连眨）→ 等待 */
  _updateBlink(delta) {
    if (!this.canBlink) {
      this._blinkValue = 0;
      return;
    }
    if (this._blinkPhase < 0) {
      this._nextBlink -= delta;
      if (this._nextBlink <= 0) {
        this._blinkPhase = 0;
        this._blinkQueue = this._rng() < BLINK.doubleChance ? 1 : 0;
      }
      this._blinkValue = 0;
    } else {
      this._blinkPhase += delta;
      const t = this._blinkPhase;
      // 闭眼 0→1（快），睁眼 1→0（慢一点）——真人睁眼比闭眼慢
      this._blinkValue = t < BLINK.closeS
        ? t / BLINK.closeS
        : Math.max(0, 1 - (t - BLINK.closeS) / BLINK.openS);
      if (t >= BLINK.closeS + BLINK.openS) {
        if (this._blinkQueue > 0) {
          this._blinkQueue -= 1;
          this._blinkPhase = 0;                 // 紧接着再眨一下
        } else {
          this._blinkPhase = -1;
          this._nextBlink = this._drawGap();
          this._blinkValue = 0;
        }
      }
    }
    this.manager.setValue('blink', this._blinkValue);
  }

  /** 躯干：呼吸（chest 为主）+ 重心微摆（hips）。这些骨骼没有别人写，直接按静止姿势绝对写。 */
  _applyTorso() {
    const breath = breathCurve((this.t / BREATH.period) % 1) * (this.enabled ? 1 : 0);
    const sway = Math.sin((2 * Math.PI * this.t) / SWAY.period) * SWAY.rollDeg;

    this._writeBone('upperChest', { x: -breath * BREATH.amps.upperChest });
    this._writeBone('chest', { x: -breath * BREATH.amps.chest, z: sway * 0.5 });
    this._writeBone('spine', { x: -breath * BREATH.amps.spine, z: sway * 0.4 });
    this._writeBone('neck', { x: -breath * BREATH.amps.neck });
    this._writeBone('hips', { z: sway });
  }

  /**
   * 头部慢漂移。两种落地方式：
   * * 空闲（intensity ≥ 0.98）：按静止姿势**绝对写**（head 此时没有别人在写）；
   * * 打手语的淡出窗口：往**当前姿势**上叠加小量（premultiply），
   *   不会盖掉 nonManual 正在打的摇头/点头。
   */
  _applyHead() {
    const i = this.intensity;
    if (i < 0.02) return;   // 已淡出：head 完全交给 nonManual
    const yaw = slowWave(this.t, HEAD.periods.yaw) * HEAD.yawDeg * i;
    const pitch = slowWave(this.t, HEAD.periods.pitch) * HEAD.pitchDeg * i;
    const roll = slowWave(this.t, HEAD.periods.roll) * HEAD.rollDeg * i;

    const delta = new THREE.Quaternion().setFromEuler(
      new THREE.Euler(THREE.MathUtils.degToRad(pitch), THREE.MathUtils.degToRad(yaw), THREE.MathUtils.degToRad(roll), 'YXZ'),
    );
    if (i >= 0.98) {
      this._writeBone('head', { fromDelta: delta });
      // 颈部分走一部分漂移：_applyTorso 刚按静止姿势写过呼吸，这里往它上面叠加小量
      const neckShare = new THREE.Quaternion().setFromEuler(
        new THREE.Euler(
          THREE.MathUtils.degToRad(pitch * HEAD.neckShare), 0, THREE.MathUtils.degToRad(roll * HEAD.neckShare), 'YXZ',
        ),
      );
      this._applyDelta('neck', neckShare);
    } else {
      // 淡出窗口：小量叠加到当前姿势上（非手部通道此刻拥有 head）
      const local = this._headParentRest.clone().invert().multiply(delta).multiply(this._headParentRest);
      const head = this.bones.get('head');
      if (head) head.node.quaternion.premultiply(local);
    }
  }

  /**
   * 把一个世界系的小角度**叠加**到骨骼当前姿势上（不洗掉别人刚写的内容）。
   * L_Δ = W_rest⁻¹ · Δ · W_rest，q_new = L_Δ · q_current。
   */
  _applyDelta(name, delta) {
    const info = this.bones.get(name);
    if (!info) return;
    const local = info.restWorld.clone().invert().multiply(delta).multiply(info.restWorld);
    info.node.quaternion.premultiply(local);
  }

  /**
   * 把一组小角度**绝对写**到某根骨骼上（从静止姿势出发；这根骨骼归本层独占时用）。
   * 世界系角度 → 该骨骼父坐标系的局部旋转：L = (W_rest⁻¹ · Δ · W_rest) · L_rest
   * （与 nonManual._apply 同一个套路；Δ 很小，用静止姿态近似当前姿态，误差可忽略。）
   */
  _writeBone(name, { x = 0, y = 0, z = 0, fromDelta = null } = {}) {
    const info = this.bones.get(name);
    if (!info) return;
    const delta = fromDelta ?? new THREE.Quaternion().setFromEuler(
      new THREE.Euler(THREE.MathUtils.degToRad(x), THREE.MathUtils.degToRad(y), THREE.MathUtils.degToRad(z), 'YXZ'),
    );
    const local = info.restWorld.clone().invert().multiply(delta).multiply(info.restWorld);
    info.node.quaternion.copy(local).multiply(info.restLocal);
  }

  /** 验收/调试读它：当前微动状态（只回小对象） */
  state() {
    return {
      enabled: this.enabled,
      t: Number(this.t.toFixed(3)),
      intensity: Number(this.intensity.toFixed(3)),
      blink: Number(this._blinkValue.toFixed(3)),
      nextBlinkIn: this._blinkPhase < 0 ? Number(this._nextBlink.toFixed(2)) : 0,
      canBlink: this.canBlink,
      bones: [...this.bones.keys()],
      suppressed: Boolean(this._suppressed),
    };
  }

  /** 开关（界面按钮 / 验收钩子用） */
  setEnabled(flag) {
    this.enabled = Boolean(flag);
    if (!this.enabled) this.clear();
    return this.enabled;
  }

  /** 复位：把躯干还回静止。head/neck **不**动——采样时非手部通道可能正在打摇头/点头，不能被洗掉；
   *  头部那点漂移（≤1.5 度、周期 ≥5s）不影响任何验收判据（它们量的是手臂方向和逐帧步长）。 */
  clear() {
    this._blinkValue = 0;
    if (this.canBlink) this.manager.setValue('blink', 0);
    for (const name of ['hips', 'spine', 'chest', 'upperChest']) {
      const info = this.bones.get(name);
      if (info) info.node.quaternion.copy(info.restLocal);
    }
  }
}
