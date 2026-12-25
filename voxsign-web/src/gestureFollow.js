import * as THREE from 'three';

/**
 * 手势带动的"身体语言"层（自然感）：真人打手语时**全身都在参与**——
 * 手往前伸，肩会跟着送出去；手举高，那一侧的肩会抬起来、躯干微微朝那边转；
 * 两只手都在前面时上身会略前倾；不用的那只手也不会像棍子一样垂着，
 * 而是弯着肘停在手语区下方"待命"。
 *
 * 片段数据只有手臂和手指 36 根骨骼，这些都没有——所以手举到脸旁肩却纹丝不动、
 * 躯干笔直，是"假人感"最重的来源之一。这一层在 mixer 写完手臂之后，**按两只手
 * 当前的实际位置**反推躯干 / 肩 / 颈该有的小角度，再叠加回去：
 *
 *   * 躯干朝主动手一侧转（≤4°）、向更高的那只手侧弯（≤2.5°）、手在前面时前倾（≤3°）；
 *   * 主动手一侧的肩上抬（≤6°）、前送（≤5°）；
 *   * 不主动的那只手臂在句子播放期间进入"待命位"（肘弯 ~75°、手指放松半屈），
 *     句子结束后 0.35s 内放回。
 *
 * 所有角度都经过低通（比手慢半拍），幅度按手的位移饱和，手在静止位置时全为 0——
 * 所以它对"静止姿势"的验收是透明的（verify-arms 要求静止偏差 0°）。
 *
 * 叠加方式：对每根碰过的骨骼记下"叠之前"的局部旋转，下一帧先把上一帧的叠加撤销、
 * 再按新值叠。这样 mixer（每帧重写手臂）和 idleLayer（绝对写躯干）谁写了都不冲突，
 * 也不会一帧帧累积下去。采样钩子（stampSample）调 reset() 即可得到干净姿势。
 */

export const FOLLOW = {
  reachRef: 0.32,     // 手相对静止位置位移这么多（米）视为"完全到位"，角度按比例饱和
  yawDeg: 4.0,        // 胸：朝主动手一侧转
  rollDeg: 2.5,       // 胸：向更高的那只手侧弯
  pitchDeg: 3.0,      // 胸：手在前面上身前倾
  neckShare: 0.35,    // 颈部分走躯干角度的一部分（头交给 nonManual / idle，这里不碰）
  shoulderLiftDeg: 6.0,
  shoulderFwdDeg: 5.0,
  smooth: 7,          // 低通速率（1/s）
  readyFade: 0.35,    // 非主动手进入 / 离开待命位的时间（秒）
  // 待命位：世界系角度。肘弯把小臂转到身前（与 SIGNING_BASE 同一个转向），手指朝前时向下半屈
  ready: { upperArm: -8, lowerArm: -75, hand: 12, finger: [20, 40, 25] },
  activeDeg: 25,      // 一侧手臂的片段偏差峰值超过它，才算这只手在这个词里是主动的
};

const TORSO = ['chest', 'upperChest', 'neck'];
const SHOULDERS = ['leftShoulder', 'rightShoulder'];
const FINGERS = ['Index', 'Middle', 'Ring', 'Little'].flatMap((f) => ['Proximal', 'Intermediate', 'Distal'].map((j) => `${f}${j}`));

const _q = new THREE.Quaternion();
const _v = new THREE.Vector3();

export class GestureFollow {
  /**
   * @param {import('@pixiv/three-vrm').VRM} vrm
   * @param {import('./motionPlayer.js').MotionPlayer} player 用它读当前片段的"主动手"和采样状态
   */
  constructor(vrm, player) {
    this.vrm = vrm;
    this.player = player;
    this.humanoid = vrm.humanoid;
    this.applied = new Map();   // bone -> { node, before, after }
    this.rest = {};             // 手相对肩的静止位移（按侧）
    this.smoothed = { yaw: 0, pitch: 0, roll: 0, liftL: 0, liftR: 0, fwdL: 0, fwdR: 0 };
    this.ready = { left: 0, right: 0 };
    this.stateValue = { yaw: 0, pitch: 0, roll: 0, ready: 'none' };
    for (const side of ['left', 'right']) {
      const hand = this._node(`${side}Hand`);
      const shoulder = this._node(`${side}UpperArm`);
      if (!hand || !shoulder) continue;
      hand.getWorldPosition(_v);
      const h = _v.clone();
      shoulder.getWorldPosition(_v);
      this.rest[side] = h.sub(_v.clone());
    }
  }

  _node(name) {
    return this.humanoid?.getNormalizedBoneNode?.(name) ?? null;
  }

  /** 把一个世界系小角度叠到某根骨骼**当前**的局部旋转上（记住叠之前的值，供下一帧撤销） */
  _premultiply(name, delta, weight) {
    const node = this._node(name);
    const prev = this.applied.get(name);
    // 上一帧之后没人重写过这根骨骼 → 先撤销；有人重写过（mixer / idle）→ 以新值为基准
    if (prev) {
      if (node && node.quaternion.equals(prev.after)) node.quaternion.copy(prev.before);
      this.applied.delete(name);
    }
    if (!node || weight <= 1e-4) return;
    const entry = { node, before: node.quaternion.clone(), after: null };
    node.updateWorldMatrix(true, false);
    // 换算到局部要按**父骨骼**的世界旋转共轭：P⁻¹·Δ·P 叠上去，世界偏差才正好是 Δ。
    // （按骨骼自己的世界旋转共轭是错的：Δ 是绕世界轴的旋转，被骨骼相对父骨骼的转角一搅，
    //   "绕 X 向前转 75°"在小臂上会变成向侧后方摆——非主动手待命位曾因此横在身侧。）
    const parentWorld = node.parent ? node.parent.getWorldQuaternion(_q) : _q.identity();
    const local = parentWorld.clone().invert().multiply(delta).multiply(parentWorld);
    if (weight < 0.9999) {
      const full = local.clone();
      local.identity().slerp(full, weight);
    }
    node.quaternion.premultiply(local);
    entry.after = node.quaternion.clone();
    this.applied.set(name, entry);
  }

  /** 撤销全部叠加，回到别人写好的姿势（采样钩子用） */
  reset() {
    for (const entry of this.applied.values()) {
      if (entry.node.quaternion.equals(entry.after)) entry.node.quaternion.copy(entry.before);
    }
    this.applied.clear();
  }

  /** 两只手相对静止位置的位移 → (前伸, 抬高) 并饱和到 0–1 */
  _reach() {
    const out = {};
    for (const side of ['left', 'right']) {
      const hand = this._node(`${side}Hand`);
      const shoulder = this._node(`${side}UpperArm`);
      const rest = this.rest[side];
      if (!hand || !shoulder || !rest) {
        out[side] = { fwd: 0, up: 0 };
        continue;
      }
      hand.getWorldPosition(_v);
      const d = _v.clone();
      shoulder.getWorldPosition(_v);
      d.sub(_v).sub(rest);
      out[side] = {
        fwd: Math.min(Math.max(d.z, 0) / FOLLOW.reachRef, 1),
        up: Math.min(Math.max(d.y, 0) / FOLLOW.reachRef, 1),
      };
    }
    return out;
  }

  /** 当前权重最大的片段里，哪只手是主动的（按片段自己的偏差峰值分侧统计） */
  _activeSides(force = false) {
    const seq = this.player?.sequence;
    if (!seq) return null;
    if (!force && !this.player.sequencePlaying) return null;
    let best = null;
    for (const seg of seq.segments) {
      const w = this.player._weightAt(seq.segments.indexOf(seg), this.player.sequenceTime);
      if (!best || w > best.w) best = { seg, w };
    }
    if (!best || best.w < 0.5) return null;
    const sides = this.player.profiles.get(best.seg.word)?.sides;
    if (!sides) return null;
    const active = ['left', 'right'].filter((s) => sides[s] >= FOLLOW.activeDeg);
    return active.length === 1 ? active[0] : 'both';
  }

  update(delta, { force = false } = {}) {
    const now = performance.now();
    if (force) {
      this.lastManualAt = now;          // 逐帧导出：手动步进，不受采样压制
    } else if (now - (this.player?.sampledAt ?? 0) < 800) {
      // 正在被脚本逐帧采样：退场，验收量到的是干净的片段姿势
      // （手动步进刚写过的那几帧不要碰，否则导出会把伴随动作擦掉）
      if (this.applied.size && now - (this.lastManualAt ?? 0) > 500) this.reset();
      return this.stateValue;
    }
    const dt = Math.min(Math.max(Number(delta) || 0, 0), 0.1);
    const a = 1 - Math.exp(-FOLLOW.smooth * dt);
    const reach = this._reach();
    const L = reach.left;
    const R = reach.right;
    const s = this.smoothed;
    s.yaw += (FOLLOW.yawDeg * (R.fwd - L.fwd) - s.yaw) * a;
    s.pitch += (FOLLOW.pitchDeg * (R.fwd + L.fwd) * 0.5 - s.pitch) * a;
    s.roll += (FOLLOW.rollDeg * (R.up - L.up) - s.roll) * a;
    s.liftR += (FOLLOW.shoulderLiftDeg * R.up - s.liftR) * a;
    s.liftL += (FOLLOW.shoulderLiftDeg * L.up - s.liftL) * a;
    s.fwdR += (FOLLOW.shoulderFwdDeg * R.fwd - s.fwdR) * a;
    s.fwdL += (FOLLOW.shoulderFwdDeg * L.fwd - s.fwdL) * a;

    const deg = THREE.MathUtils.degToRad;
    const yaw = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 1, 0), deg(s.yaw));
    const roll = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 0, 1), deg(s.roll));
    const pitch = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(1, 0, 0), deg(s.pitch));
    const torso = yaw.multiply(roll).multiply(pitch);
    for (const name of TORSO) this._premultiply(name, torso, name === 'neck' ? FOLLOW.neckShare : 1);
    const x = new THREE.Vector3(1, 0, 0);
    const y = new THREE.Vector3(0, 1, 0);
    const z = new THREE.Vector3(0, 0, 1);
    // 右肩在 x<0 一侧：绕 z 转 −角是抬、绕 y 转 +角是前送；左侧符号相反
    this._premultiply('rightShoulder', new THREE.Quaternion().setFromAxisAngle(z, -deg(s.liftR)).multiply(new THREE.Quaternion().setFromAxisAngle(y, deg(s.fwdR))), 1);
    this._premultiply('leftShoulder', new THREE.Quaternion().setFromAxisAngle(z, deg(s.liftL)).multiply(new THREE.Quaternion().setFromAxisAngle(y, -deg(s.fwdL))), 1);

    // 非主动手待命位
    const active = this._activeSides(force);
    for (const side of ['left', 'right']) {
      const target = active && active !== 'both' && active !== side ? 1 : 0;
      this.ready[side] += (target - this.ready[side]) * Math.min(1, dt / FOLLOW.readyFade);
      const w = this.ready[side];
      if (w < 1e-3) {
        for (const bone of ['UpperArm', 'LowerArm', 'Hand', ...FINGERS]) this._premultiply(`${side}${bone}`, new THREE.Quaternion(), 0);
        continue;
      }
      this._premultiply(`${side}UpperArm`, new THREE.Quaternion().setFromAxisAngle(x, deg(FOLLOW.ready.upperArm)), w);
      this._premultiply(`${side}LowerArm`, new THREE.Quaternion().setFromAxisAngle(x, deg(FOLLOW.ready.lowerArm)), w);
      this._premultiply(`${side}Hand`, new THREE.Quaternion().setFromAxisAngle(x, deg(FOLLOW.ready.hand)), w);
      FINGERS.forEach((bone, i) => {
        this._premultiply(`${side}${bone}`, new THREE.Quaternion().setFromAxisAngle(x, deg(FOLLOW.ready.finger[i % 3])), w);
      });
    }
    this.stateValue = {
      yaw: Number(s.yaw.toFixed(2)),
      pitch: Number(s.pitch.toFixed(2)),
      roll: Number(s.roll.toFixed(2)),
      ready: this.ready.left > 0.5 ? 'left' : this.ready.right > 0.5 ? 'right' : 'none',
    };
    return this.stateValue;
  }

  state() {
    return { ...this.stateValue, readyWeight: { left: Number(this.ready.left.toFixed(2)), right: Number(this.ready.right.toFixed(2)) } };
  }
}
