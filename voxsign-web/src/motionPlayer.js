import * as THREE from 'three';

/**
 * 手语动作播放器（M1 任务 1.4）
 *
 * 输入是 pipeline 产出的片段文件，格式见 pipeline/retarget.py：
 *
 *   { "space": "three-delta-local", "fps": 30, "duration": 1.4,
 *     "parents": { "leftIndexProximal": "leftHand", ... },
 *     "frames": [ { "t": 0.0, "bones": { "leftIndexProximal": [x, y, z, w] } } ] }
 *
 * 片段里的四元数是**相对静止姿态的局部差值**（已经在 three.js 坐标系里），
 * 所以要落到模型上，还得按模型自己的静止姿态做一次共轭：
 *
 *   L_new = W_parent_rest⁻¹ · (A_parent · D_local · A_bone⁻¹) · W_parent_rest · L_rest
 *
 * A 是"演员静止方向 → 模型静止方向"的对齐旋转（见 _chainAlign）。前后夹的这一对 A 不能省：
 * 数字人的偏差是沿骨链**相乘**的，只夹后面那一个，等于每根骨骼都把父骨骼的对齐再叠一遍，
 * 整条手臂会被越拧越歪。
 *
 * 静止姿态直接从**模型加载完成时的骨骼**读（此时还没有任何动画），
 * 所以换模型不用改任何代码，也不用手工标 T-pose。
 *
 * 播放走 three.js 的 AnimationMixer + QuaternionKeyframeTrack：
 * 每个词的片段是独立的 AnimationClip，切换时用 crossFadeTo 相交淡化——
 * M2 的拼接引擎直接在这上面接。
 */

// 片段文件里没带 parents 时的兜底（与 pipeline/retarget.py 的 FINGERS 表一致）
export const BONE_PARENTS = {
  leftUpperArm: 'leftShoulder',
  leftLowerArm: 'leftUpperArm',
  leftHand: 'leftLowerArm',
  rightUpperArm: 'rightShoulder',
  rightLowerArm: 'rightUpperArm',
  rightHand: 'rightLowerArm',
};

const FINGERS = {
  Thumb: ['ThumbMetacarpal', 'ThumbProximal', 'ThumbDistal'],
  Index: ['IndexProximal', 'IndexIntermediate', 'IndexDistal'],
  Middle: ['MiddleProximal', 'MiddleIntermediate', 'MiddleDistal'],
  Ring: ['RingProximal', 'RingIntermediate', 'RingDistal'],
  Little: ['LittleProximal', 'LittleIntermediate', 'LittleDistal'],
};

for (const prefix of ['left', 'right']) {
  for (const chain of Object.values(FINGERS)) {
    let parent = `${prefix}Hand`;
    for (const name of chain) {
      BONE_PARENTS[`${prefix}${name}`] = parent;
      parent = `${prefix}${name}`;
    }
  }
}

/**
 * 手语"准备位"：静止时两条胳膊**略微前摆 + 外展**。
 *
 * 为什么需要它（M6 现场问题：不做动作时看不见手）：
 *   数据里演员的静止姿势是"手臂贴身体自然下垂"，而**这个模型的外套（Body_4）与短裤（Body_2）
 *   比手的落点还宽** ——
 *   垂着的手（x = ±0.104）整个落在衣服里面，渲染出来就是手被衣服吞掉。这不是动作数据的问题
 *   （每个手型的相对形状与数据完全一致），是**基准姿势**的问题：真人打手语时手本来就在身前，
 *   不会贴着身体垂着。
 *
 * 做法：给两条上臂一个固定的世界系旋转 E，它在 _buildClip 里乘在**世界偏差**的外面
 * （G_b = E · F_b · A_b^-1）、在 applyNeutralPose 里乘在静止姿势上 —— 整条手臂刚体地转过去，
 * **每个手型的相对形状一点没变**，只是整套动作都搬到了身前。两处用同一个 E，所以静止与动作
 * 不会一个样一个不一样。
 *
 * 注意：**只有链根（上臂）能乘 E**，手臂上每根骨骼都乘等于把 E 反复叠进每一节（实测手指错 60 多度）。
 * 所以下面分成两个函数：_armBaseFor（验收用，整条链的期望方向都要乘）与 _armBaseRoot（播放端用）。
 *
 * 角度是看着模型定的（用 verify-arms.mjs 的静止画面坐标 + 截图核对）：外展要让手落在衣服轮廓外面，
 * 前摆要让手落在外套前面。改这两个数之后 node verify-arms.mjs 与 node verify-m6.mjs 都要重跑
 * （两条验收都把 E 算进期望方向；verify-arms 的第 5 条判据直接量"手有没有被衣服挡住"）。
 */
export const SIGNING_BASE = {
  swingDeg: 6,      // 向前（+z，朝观众）摆
  spreadDeg: 6,     // 向外展（让手离开身体与衣服的轮廓）
  bones: ['leftUpperArm', 'rightUpperArm'],
};

/**
 * 词间"手语区保持"窗口（自然感）：真人打手语是**一句话只抬一次手**——
 * 手抬进胸前手语区，词与词之间停在空中直接过渡，整句打完才放下。
 * 而占位素材每个词都是"抬起 → 打 → 放下"，按 body 窗口直接拼起来就是
 * 一句 8 个词起落 8 次，是"机器人感"剩下的大头。
 *
 * 做法（_holdWindow + buildSequence）：
 * * 起手切点 enterDeg——离静止超过这个角度，手就算进了手语区；
 *   中间词直接从这儿开始，跳过"从静止重新抬起"；
 * * 收势切点 outRatio×峰值——保持段的结束、回位的开始；
 *   非末词在这儿收，回位动作交给与下一词的交叉淡化（淡化期间前一词的
 *   local 时间还在往前走，正好是"边回收边接下一词"）；
 * * 末词保留完整回位，整句播完手放回身侧；首词从静止起手（in = 0）。
 * 动作太小的词（峰值不足 minPeakDeg）不保持，沿用旧的整段拼接。
 */
export const HOLD_WINDOW = {
  enterDeg: 25,    // 起手切点：离静止超过它 = 手已进入手语区
  minPeakDeg: 35,  // 峰值小于它的动作不值得保持抬手（小动作，回静止拼接反而更稳）
  outRatio: 0.85,  // 收势切点：最后一次到达峰值的这个比例处
  minBody: 0.35,   // 保持窗口比这还短就放弃（拼接主体不能太碎，M2 判据要求 >0.3s）
  seamFade: 0.3,   // 手语区→手语区接缝的过渡时长（远姿态过渡，见 buildSequence）
};

/**
 * 韵律重采样（借 Sign Stitching 的 sequence resampling 思路，改成不依赖训练数据的确定性规则版）。
 *
 * 匀速播放是"机械感"的另一来源：真人一句话里每个手语词的时长都略有出入，句末的词还会拖长。
 * 这里给每个词一个时长系数：
 * - wordJitter：按词哈希在 ±wordJitter 内取一个固定系数（同一个词每次都一样，可复现、可验收）；
 * - finalLengthen：句末的词放慢的比例（句末延长是手语里很普遍的韵律现象）。
 * 语速滑杆（rate）仍是整体倍率，两者相乘。
 */
export const PROSODY = { wordJitter: 0.07, finalLengthen: 0.12 };

/**
 * 滤波匹配（Sign Stitching 的 filter matching）。
 *
 * 单个片段在管线里已经做过限速和平滑，但**拼接之后**的序列（尤其是接缝的混合区）
 * 会带出原片段里没有的快速抖动。做法：先从各片段自己量出"自然动作的频带上限"
 * （累计能量达到 energy 的频率，取各片段的中位数），再按这个上限对整句输出做时间维低通——
 * 只削掉超出自然频带的成分，不动片段本身想表达的动作。
 */
export const FILTER_MATCH = { energy: 0.95, minHz: 2, maxHz: 8, maxSigma: 0.045, taps: 5 };

/** 词 → [0, 1) 的稳定哈希（同一个词在任何机器上都是同一个值）。 */
function hash01(word) {
  let h = 2166136261 >>> 0;
  for (let i = 0; i < word.length; i += 1) {
    h ^= word.charCodeAt(i);
    h = Math.imul(h, 16777619) >>> 0;
  }
  return (h % 100000) / 100000;
}

export class MotionPlayer {
  /**
   * @param {import('@pixiv/three-vrm').VRM} vrm 已加载完成的 VRM
   * @param {{crossFade?: number, urlBase?: string}} [options]
   */
  constructor(vrm, { crossFade = 0.2, urlBase = '/motions' } = {}) {
    this.vrm = vrm;
    this.crossFade = crossFade;
    this.urlBase = urlBase;
    this.index = null;
    this.actions = new Map(); // word -> THREE.AnimationAction
    this.current = null;
    this.missingBones = new Set();
    this.crop = new Map();     // word -> { in, out, end }：片段里的动作主体窗口（M2 拼接用）
    this.profiles = new Map(); // word -> { times, dev }：每帧相对静止的最大偏差（词间保持窗口用）
    this._holdCache = null;    // word -> { in, out } | null
    this.sequence = null;      // 当前拼接时间线（M2 任务 2.2）
    this.sequenceTime = 0;
    this.sequencePlaying = false;
    this.rate = 1;             // 语速系数

    this.mixer = new THREE.AnimationMixer(vrm.scene);

    this.bones = this._captureBones();
  }

  /**
   * 记录每根骨骼的静止姿态。
   *
   * 注意这里把骨骼节点改名成 `nz_xxx`：three-vrm 里"归一化骨骼"和"原始骨骼"常常同名，
   * AnimationMixer 按名字绑定会撞车。改名只影响按名字查找，不影响 humanoid 内部的映射
   * （three-vrm 是用对象引用把归一化骨骼的姿态拷到原始骨骼上的）。
   */
  _captureBones() {
    const bones = new Map();
    this.vrm.scene.updateWorldMatrix(true, true);
    const humanBones = this.vrm.humanoid?.humanBones ?? {};
    for (const name of Object.keys(humanBones)) {
      const node = this.vrm.humanoid.getNormalizedBoneNode(name);
      if (!node) continue;
      node.name = `nz_${name}`;
      node.updateWorldMatrix(true, false);
      bones.set(name, {
        node,
        restLocal: node.quaternion.clone(),
        restWorld: node.getWorldQuaternion(new THREE.Quaternion()),
        restPos: node.getWorldPosition(new THREE.Vector3()),
      });
    }
    // 子骨骼表：用来推"这根骨骼静止时指向哪"。手有 5 个指根孩子，取中指（掌心方向）。
    this.children = new Map();
    for (const [name, info] of bones) {
      let node = info.node.parent;
      while (node) {
        const parentName = node.name.startsWith('nz_') ? node.name.slice(3) : null;
        if (parentName && bones.has(parentName)) {
          const current = this.children.get(parentName);
          if (!current || /Middle/.test(name)) this.children.set(parentName, name);
          break;
        }
        node = node.parent;
      }
    }
    return bones;
  }

  /** 模型上这根骨骼静止时指向哪：有子骨骼就用子骨骼的位置，末端（指尖）沿用父骨骼的方向。 */
  _restDirection(boneName) {
    if (this._restDirCache?.has(boneName)) return this._restDirCache.get(boneName);
    const info = this.bones.get(boneName);
    if (!info) return null;
    const childName = this.children.get(boneName);
    let dir = null;
    if (childName) {
      const child = this.bones.get(childName);
      dir = child.restPos.clone().sub(info.restPos).normalize();
    } else {
      const parentName = (this._parents ?? BONE_PARENTS)[boneName];
      const parentDir = parentName ? this._restDirection(parentName) : null;
      dir = parentDir ? parentDir.clone() : null;
    }
    this._restDirCache.set(boneName, dir);
    return dir;
  }

  async load() {
    const index = await this._fetchJson(`${this.urlBase}/index.json`);
    this.index = index;
    const clips = [];
    for (const entry of index.clips) {
      const data = await this._fetchJson(this._urlFor(entry));
      const clip = this._buildClip(entry, data);
      if (!clip) continue;
      const action = this.mixer.clipAction(clip);
      action.setLoop(THREE.LoopOnce, 1);
      action.clampWhenFinished = true;
      this.actions.set(entry.word, action);
      // 动作主体窗口：拼接时只播这一段，前后静止的 pad 留给交叉淡化（见 buildSequence）
      this.crop.set(entry.word, {
        in: Math.max(0, Number(data.body?.in ?? 0)),
        out: Math.min(Number(data.body?.out ?? clip.duration), clip.duration),
        end: clip.duration,
      });
      this.profiles.set(entry.word, this._devProfile(data));
      clips.push({ ...entry, tracks: clip.tracks.length, missingBones: [...this.missingBones] });
      this.missingBones.clear();
    }
    // 加载完先把身体摆成"自然站立"——模型的静止姿势是 T-pose，不摆一下，
    // 数字人一上来就张着两条胳膊站着（演示时第一眼就露怯）。
    this.applyNeutralPose();
    this.loaded = clips;
    return clips;
  }

  _urlFor(entry) {
    // index.json 里的 file 是站点根相对路径；站点可能挂在子路径下，按 Vite 的 base 解析。
    const file = String(entry.file ?? `motions/${entry.word}.json`).replace(/^\//, '');
    return `${import.meta.env.BASE_URL}${file}`;
  }

  async _fetchJson(url) {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`${url} 读取失败：HTTP ${res.status}`);
    return res.json();
  }

  _parentRestWorld(boneName) {
    const parent = (this._parents ?? BONE_PARENTS)[boneName];
    const info = parent ? this.bones.get(parent) : null;
    return info ? info.restWorld : new THREE.Quaternion();
  }

  /** 手语准备位（SIGNING_BASE）里某一边的世界系旋转 E；左右只差外展的符号。 */
  _signingBase(side) {
    if (!this._baseCache) this._baseCache = new Map();
    if (!this._baseCache.has(side)) {
      const swing = new THREE.Quaternion().setFromAxisAngle(
        new THREE.Vector3(1, 0, 0), -THREE.MathUtils.degToRad(SIGNING_BASE.swingDeg),
      );
      const spread = new THREE.Quaternion().setFromAxisAngle(
        new THREE.Vector3(0, 0, 1),
        THREE.MathUtils.degToRad(SIGNING_BASE.spreadDeg) * (side === 'left' ? 1 : -1),
      );
      this._baseCache.set(side, swing.multiply(spread).normalize());
    }
    return this._baseCache.get(side);
  }

  /**
   * 这根骨骼的**期望方向**要不要乘 E：整条手臂（上臂及其所有子骨骼）是一个刚体，
   * 所以手臂上每一根骨骼的方向都被同一个 E 转过去。验收用这个（见 armBase()）。
   */
  _armBaseFor(boneName) {
    const parents = this._parents ?? BONE_PARENTS;
    for (const side of ['left', 'right']) {
      let name = boneName;
      while (name) {
        if (name === `${side}UpperArm`) return this._signingBase(side);
        name = parents[name];
      }
    }
    return null;
  }

  /**
   * 播放端真正要下手的只有**上臂**：E 是"整条手臂刚体地转"，而局部旋转描述的是"相对父骨骼"的
   * 变化 —— 对整条链每根骨骼都乘 E 等于把 E 反复叠进每一节（实测手指会错 60 多度，
   * `verify-arms.mjs` 直接红）。只在链根上下一次，子骨骼自然跟着转。
   */
  _armBaseRoot(boneName) {
    for (const side of ['left', 'right']) {
      if (boneName === `${side}UpperArm`) return this._signingBase(side);
    }
    return null;
  }

  /** 验收用：骨骼 -> 准备位旋转（世界系四元数数组）。期望方向要乘上它才是"该指的方向"。 */
  armBase() {
    const out = {};
    for (const name of this.bones.keys()) {
      const base = this._armBaseFor(name);
      if (base) out[name] = base.toArray();
    }
    return out;
  }

  _buildClip(entry, data) {
    this._parents = data.parents ?? BONE_PARENTS;
    this._restDirCache = new Map();
    if (!this._restDirs) this._restDirs = data.rest_dirs ?? null;   // 任意一段的静止方向都行（同一套录制规范）
    const times = data.frames.map((frame) => frame.t);
    const tracks = [];
    const scratch = new THREE.Quaternion();

    for (const bone of data.bones) {
      const info = this.bones.get(bone);
      if (!info) {
        this.missingBones.add(bone);
        continue;
      }
      const parentRest = this._parentRestWorld(bone);
      const invParent = parentRest.clone().invert();
      // 静止姿势对齐：录像里人自然站着（手臂下垂），数字人自己的静止姿势却是 T-pose。
      // 片段里的 D_local 是**局部**差值，要前后夹上骨架对齐才等于数字人该有的世界偏差，
      // 公式与推导见 _chainAlign（X = A_parent · D_local · A_bone⁻¹）。
      const { parentAlign, invAlign } = this._chainAlign(bone);
      const values = new Float32Array(data.frames.length * 4);
      data.frames.forEach((frame, i) => {
        const delta = scratch.fromArray(frame.bones[bone]);
        if (parentAlign) delta.premultiply(parentAlign);
        if (invAlign) delta.multiply(invAlign);
        // 手语准备位（SIGNING_BASE）：只在上臂（链根）上下一次，整条手臂刚体地挪到身前。
        const base = this._armBaseRoot(bone);
        if (base) delta.premultiply(base);
        const local = invParent.clone().multiply(delta).multiply(parentRest).multiply(info.restLocal);
        local.toArray(values, i * 4);
      });
      tracks.push(new THREE.QuaternionKeyframeTrack(`nz_${bone}.quaternion`, times, values));
    }

    if (tracks.length === 0) return null;
    return new THREE.AnimationClip(entry.word, data.duration, tracks);
  }

  /**
   * 摆成"自然站立"（录像里的静止姿势：手臂下垂）。
   *
   * 模型自己的静止姿势是 T-pose（双臂平举），每个片段的第 0 帧才是"演员静止"。
   * 这里用**和 _buildClip 完全相同的算式**、把 D 取成单位四元数跑一遍，
   * 于是加载出来的第一眼就是"人站着"，而不是"人在做广播体操"。
   */
  applyNeutralPose() {
    if (!this._restDirs) return false;
    this._restDirCache = new Map();
    const identity = new THREE.Quaternion();
    for (const [name, info] of this.bones) {
      // D = I 时的 X，即 A_parent · A_bone⁻¹（见 _chainAlign）
      const { parentAlign, invAlign } = this._chainAlign(name);
      const target = identity.clone();
      if (parentAlign) target.multiply(parentAlign);
      if (invAlign) target.multiply(invAlign);
      const base = this._armBaseRoot(name);
      if (base) target.premultiply(base);
      const parentRest = this._parentRestWorld(name);
      const local = parentRest.clone().invert()
        .multiply(target)
        .multiply(parentRest)
        .multiply(info.restLocal);
      info.node.quaternion.copy(local);
    }
    this.vrm.update(0);
    return true;
  }

  _alignment(boneName, actorRestDir) {
    if (!actorRestDir) return null;
    const modelRest = this._restDirection(boneName);
    if (!modelRest) return null;
    const from = new THREE.Vector3().fromArray(actorRestDir).normalize();
    if (from.lengthSq() === 0) return null;
    return new THREE.Quaternion().setFromUnitVectors(from, modelRest.clone().normalize());
  }

  /**
   * 骨架对齐夹到局部差值两边：X_local = A_parent · D_local · A_bone⁻¹。
   *
   * 为什么必须带上 A_parent：
   *   1. 片段里的 D_local[b] = F_parent⁻¹ · F_b（F = 演员的世界偏差，见 retarget.py 的 local_deltas）；
   *   2. 数字人的世界偏差是**沿骨链相乘**的：G_b = G_parent · X_local——
   *      父子骨骼的局部旋转天生这么叠，避不开；
   *   3. 我们要的是 G_b = F_b · A_b⁻¹：这样 G_b·r_m = F_b·A_b⁻¹·r_m = F_b·r_a = 演员当前方向，
   *      数字人的每根骨骼就正好指到演员指的方向（D = I 时 G = A⁻¹，即"摆成演员的静止姿势"）。
   * 由 G_parent = F_parent · A_parent⁻¹ 反解出 X_local = G_parent⁻¹ · G_b，即上面的式子。
   *
   * 少了 A_parent 会怎样（M6 实测）：父骨骼的对齐被每根子骨骼重复施加一次，误差沿手臂累加——
   * 上臂 86°、前臂 86+95=181°（指针 -x，横穿身体）、手 281°，静止时手被拧到身体中轴 x≈-0.09
   * （应该 ≈+0.11，垂在身侧），于是"不做动作时看不到手臂、做动作时手势畸形"。
   */
  _chainAlign(boneName) {
    const parentName = (this._parents ?? BONE_PARENTS)[boneName];
    const parentAlign = this._alignment(parentName, this._restDirs?.[parentName]);
    const align = this._alignment(boneName, this._restDirs?.[boneName]);
    return { parentAlign, invAlign: align ? align.clone().invert() : null };
  }

  /** 单词列表（用于界面） */
  get words() {
    return (this.index?.clips ?? []).map((clip) => clip.word);
  }

  get isPlaying() {
    return this.sequencePlaying || Boolean(this.current?.isRunning());
  }

  play(word, { crossFade = this.crossFade } = {}) {
    const action = this.actions.get(word);
    if (!action) return null;
    this._clearSequence();
    return this._start(action, crossFade);
  }

  /**
   * 每帧"离静止姿势有多远"：所有骨骼相对第 0 帧（静止帧）的最大旋转差（度）。
   * 与 pipeline retarget.body_window 量的是同一个东西——那边用它裁静止首尾，
   * 这边用它把"回位 / 再抬起"从拼接主体里切出去（见 HOLD_WINDOW）。
   */
  _devProfile(data) {
    const times = data.frames.map((frame) => frame.t);
    const rest = data.frames[0].bones;
    const angle = (a, b) => {
      const dot = Math.abs(a[0] * b[0] + a[1] * b[1] + a[2] * b[2] + a[3] * b[3]);
      return (2 * Math.acos(Math.min(1, dot)) * 180) / Math.PI;
    };
    const sides = { left: 0, right: 0 };
    for (const bone of data.bones) {
      const side = bone.startsWith('left') ? 'left' : bone.startsWith('right') ? 'right' : null;
      let peak = 0;
      for (const frame of data.frames) {
        if (!frame.bones[bone] || !rest[bone]) continue;
        peak = Math.max(peak, angle(frame.bones[bone], rest[bone]));
      }
      if (side) sides[side] = Math.max(sides[side], peak);
    }
    const dev = data.frames.map((frame) => {
      let worst = 0;
      for (const bone of data.bones) {
        const a = frame.bones[bone];
        const b = rest[bone];
        if (!a || !b) continue;
        worst = Math.max(worst, angle(a, b));
      }
      return worst;
    });
    return { times, dev, sides };
  }

  /** "手语区保持"窗口：{ in, out } 或 null（动作太小，不值得保持）。 */
  _holdWindow(word) {
    if (!this._holdCache) this._holdCache = new Map();
    if (this._holdCache.has(word)) return this._holdCache.get(word);
    const profile = this.profiles.get(word);
    let hold = null;
    if (profile) {
      const { times, dev } = profile;
      const peak = Math.max(...dev);
      if (peak >= HOLD_WINDOW.minPeakDeg) {
        // 收势切点：最后一次到达 outRatio×峰值——保持段结束、回位开始处
        // （"最后一次"很重要：多音节词的动作本身就会起落好几次）
        let outIdx = -1;
        for (let i = 0; i < dev.length; i += 1) {
          if (dev[i] >= peak * HOLD_WINDOW.outRatio) outIdx = i;
        }
        const inIdx = dev.findIndex((d) => d >= HOLD_WINDOW.enterDeg);
        if (inIdx >= 0 && outIdx > inIdx && times[outIdx] - times[inIdx] >= HOLD_WINDOW.minBody) {
          hold = { in: times[inIdx], out: times[outIdx] };
        }
      }
    }
    this._holdCache.set(word, hold);
    return hold;
  }

  /**
   * 拼接时间线（M2 任务 2.2 的"片段裁剪 + 时长归一化 + 过渡融合"，自然感改版）。
   *
   * 1) **片段裁剪**：每个词只播 `body` 窗口（重定向时算好的"真的在动"的起止），静止的 pad 不播；
   * 2) **手语区保持**：真人一句话只抬一次手——首词从静止起手但收势切在保持段末
   *    （回位交给过渡），中间词起手切在"手已进入手语区"处、收势同样切在保持段末，
   *    末词保留完整回位（整句播完手放回身侧）。见 HOLD_WINDOW；
   * 3) **时长归一化**：墙上时间 = 片段时长 / rate（rate 是语速系数，界面滑杆控制）；
   * 4) **过渡融合**：相邻片段首尾重叠交叉淡化（smoothstep 权重）。手语区→手语区的
   *    接缝两侧姿势可能差上百度，0.2s 会冲到 900°/s、远超真人极限（400–600°/s，
   *    见 pipeline/motion_filter.py 的速度依据），所以这类接缝拉长到 seamFade。
   *
   * 返回的是**纯数据**：实时播放与自动验收（seekSequence）共用同一份计划，
   * 验收才能可复现——M1 的 poseAt 就是这个思路，这里把它推广到整句话。
   */
  buildSequence(words, { rate = this.rate, crossFade = this.crossFade, hold = true, filter = true } = {}) {
    const r = Math.max(Number(rate) || 1, 0.05);
    const useHold = hold !== false;
    const segments = [];
    const missing = [];
    const found = [];
    for (const word of words) {
      if (this.actions.has(word)) found.push(word);
      else missing.push(word);
    }
    const lastIdx = found.length - 1;
    found.forEach((word, i) => {
      const action = this.actions.get(word);
      const clipDuration = action.getClip().duration;
      const crop = this.crop.get(word) ?? { in: 0, out: clipDuration, end: clipDuration };
      // 第一个词从静止帧起手（in = 0）：第一帧就是静止姿势，手自然抬起；
      // 后面的词从"手已进入手语区"处起手（hold 不可用时退回 body 起点）。
      const holdWin = useHold && found.length > 1 ? this._holdWindow(word) : null;
      const first = i === 0;
      const last = i === lastIdx;
      let inT;
      let outT;
      if (!holdWin) {
        inT = first ? 0 : crop.in;
        outT = crop.out;
      } else {
        inT = first ? 0 : holdWin.in;
        outT = last ? crop.out : Math.min(holdWin.out, crop.out);
      }
      outT = Math.max(outT, inT + 0.02);
      segments.push({
        word,
        action,
        in: inT,
        out: outT,
        end: clipDuration,
        enterMid: Boolean(holdWin) && !first,   // 起手在手语区（验收判"词间手没放下"用）
        cutReturn: Boolean(holdWin) && !last,   // 收势切走了回位（验收判"手保持抬起"用）
        // 韵律：每个词自己的播放速率（见 PROSODY）。时长 = 片段时长 / speed。
        speed: r * (1 + (hash01(word) * 2 - 1) * PROSODY.wordJitter) * (last ? 1 / (1 + PROSODY.finalLengthen) : 1),
        start: 0,
        fadeIn: 0,
        fadeOut: 0,
      });
    });
    for (const seg of segments) {
      seg.bodyLen = (seg.out - seg.in) / seg.speed;
      seg.tailLen = (seg.end - seg.out) / seg.speed;
    }
    segments.forEach((seg, i) => {
      if (i === 0) return;
      const prev = segments[i - 1];
      // 手语区→手语区 = 远姿态过渡，按 seamFade 拉长（速度不超过真人极限）；
      // 回静止的接缝（小动作兜底）沿用 crossFade。上限仍取两侧动作主体的一半，
      // 短片段不会被过渡整段吞掉。
      const base = prev.cutReturn && seg.enterMid
        ? Math.max(crossFade, HOLD_WINDOW.seamFade)
        : crossFade;
      const fade = Math.max(0.02, Math.min(base, seg.bodyLen * 0.5, prev.bodyLen * 0.5));
      seg.fadeIn = fade;
      prev.fadeOut = fade;
      seg.start = prev.start + prev.bodyLen - fade;
    });
    const lastSeg = segments[segments.length - 1];
    const total = lastSeg ? lastSeg.start + lastSeg.bodyLen + lastSeg.tailLen : 0;
    return { segments, rate: r, crossFade, hold: useHold, filter: filter !== false, missing, total, words: segments.map((s) => s.word) };
  }

  /**
   * 预取（M4 任务 4.3 第二招）：ASR 中间结果一出，先把候选词的拼接计划算出来。
   * 片段本身在 load() 时就全下好了（80 个词都在内存里），所以这里的"预取"是
   * **把时间线先搭好**：真播时省掉首次 buildSequence 和首帧构建的开销。
   * 返回**小对象**（验收要把结果传回 Playwright，动画对象过不去）。
   */
  prefetch(words) {
    const started = performance.now();
    const plan = this.buildSequence(words, {});
    this.prefetched = {
      words: plan.words,
      missing: plan.missing,
      segments: plan.segments.length,
      total: plan.total,
      tookMs: performance.now() - started,
    };
    return this.prefetched;
  }

  /** 播放一串词：把时间线的每个片段都挂上 mixer，之后由 update() 按自己的时钟驱动 */
  playSequence(words, { rate = this.rate, crossFade = this.crossFade, hold = true, filter = true } = {}) {
    const plan = this.buildSequence(words, { rate, crossFade, hold, filter });
    if (plan.segments.length === 0) return null;
    this._clearSequence();
    this.current = null;
    for (const seg of plan.segments) {
      const action = seg.action;
      action.reset();
      action.setLoop(THREE.LoopOnce, 1);
      action.clampWhenFinished = true;
      action.play();
      action.paused = true;      // 时间由时间线写，不由 mixer 自己走（可复现 + 零漂移）
      action.setEffectiveWeight(0);
      action.time = seg.in;
    }
    this.sequence = plan;
    this.sequenceTime = 0;
    this.sequencePlaying = true;
    this._evaluateSequence();
    return plan;
  }

  /** 时间线推进到 t：以暂停动作 + 手写权重的方式求值（不依赖 rAF，也不会累积漂移）。
   *  拼接序列默认再过一道滤波匹配（见 FILTER_MATCH）；filter=false 时直接输出原始混合结果，
   *  两路都是纯函数（同一个 t 永远得到同一个姿势），自动验收两种都能复现。 */
  _evaluateSequence() {
    const t = this.sequenceTime;
    const taps = this.sequence.filter === false ? null : this._filterTaps();
    if (!taps) {
      this._restoreClean();
      this._mixAt(t);
      this._rememberClean();
      return;
    }
    this._restoreClean();
    const nodes = this._filterNodes();
    const total = this.sequence.total;
    const acc = nodes.map(() => null);
    let weightSum = 0;
    for (const tap of taps) {
      this._mixAt(Math.min(Math.max(t + tap.offset, 0), total));
      weightSum += tap.weight;
      const k = tap.weight / weightSum;
      nodes.forEach((node, i) => {
        if (!acc[i]) acc[i] = node.quaternion.clone();
        else acc[i].slerp(node.quaternion, k);
      });
    }
    nodes.forEach((node, i) => node.quaternion.copy(acc[i]));
    this._rememberClean();
  }

  /**
   * 本层上次写出的姿势（叠加强度之外的"干净姿势"）。
   *
   * 为什么需要：mixer 对轨道数值没变的骨骼**不会再写回**（实测 three r186：只用右手打的词里，
   * 左上臂整段不变，被别的层改过之后 mixer 不会把它还原）。之后叠加的层（身体语言）靠
   * "上一帧叠了什么、这一帧先撤销"工作，前提正是每帧有人把骨骼重写一遍——前提不成立时
   * 它会每帧在上一次的结果上继续叠，非主动手被一路转到头顶、再转到背后。
   * 所以每次求值前先把骨骼还原成本层上次写出的姿势，求值后记下新的。
   */
  _restoreClean() {
    for (const { node, quat } of this._cleanPose?.values() ?? []) node.quaternion.copy(quat);
  }

  _rememberClean() {
    if (!this._cleanPose) this._cleanPose = new Map();
    for (const node of this._filterNodes()) {
      const entry = this._cleanPose.get(node);
      if (entry) entry.quat.copy(node.quaternion);
      else this._cleanPose.set(node, { node, quat: node.quaternion.clone() });
    }
  }

  /** 把所有在场片段的 mixer 写到时刻 tt（不加滤波）。动作权重与时刻的汇总规则见下方注释。
   *  滤波匹配要连续求值好几个时刻，所以 mixer 的更新放在这里，调用方不要再 update 一次
   *  （那会用最后一个采样时刻的动作权重把滤波结果整段盖掉）。 */
  _mixAt(t) {
    // 为什么要按 action 汇总、而不是一段一段地写：同一个词在一句话里可能出现两次
    // （`PPT` 就是 `FS_P FS_P FS_T`），而 three 的 mixer 按 clip+root 缓存 action ——
    // 这两段共用**同一个** AnimationAction。逐段写的话，后一段"还没轮到"的 0 权重和 0 时刻
    // 会把前一段正在播的状态整段盖掉：实测第一个 P 停在静止姿势上，看着像没打出来。
    // 汇总规则：权重相加（同一时刻两段本来就是一升一降），时刻取权重最大的那一段。
    const byAction = new Map();
    this.sequence.segments.forEach((seg, index) => {
      const weight = this._weightAt(index, t);
      seg.action.paused = true;
      const local = Math.min(Math.max(seg.in + (t - seg.start) * seg.speed, 0), seg.end);
      const entry = byAction.get(seg.action) ?? { action: seg.action, weight: 0, local, best: -1 };
      entry.weight += weight;
      if (weight > entry.best) {
        entry.best = weight;
        entry.local = local;
      }
      byAction.set(seg.action, entry);
    });
    for (const entry of byAction.values()) {
      entry.action.setEffectiveWeight(Math.min(entry.weight, 1));
      if (entry.weight > 1e-4) entry.action.time = entry.local;
    }
    this.mixer.update(0);
  }

  /** 滤波匹配量到的自然频带上限（{ cutoffHz, samples } 或 null）。 */
  motionBand() {
    return this._motionBand();
  }

  /**
   * 自然动作的频带上限（Hz）：各片段"离静止姿势的偏差"曲线的功率谱里，
   * 累计能量达到 FILTER_MATCH.energy 的频率，取所有片段的中位数。
   * 用偏差曲线而不是逐骨骼频谱：它就是"动作包络"，所有骨骼的快速成分都会反映在它上面。
   */
  _motionBand() {
    if (this._band) return this._band;
    const edges = [];
    for (const { times, dev } of this.profiles.values()) {
      const n = times.length;
      if (n < 16) continue;
      const fps = (n - 1) / Math.max(times[n - 1] - times[0], 1e-6);
      const mean = dev.reduce((a, b) => a + b, 0) / n;
      const x = dev.map((d) => d - mean);
      const N = Math.min(512, 2 ** Math.ceil(Math.log2(n)));
      const re = new Float64Array(N / 2 + 1);
      const im = new Float64Array(N / 2 + 1);
      for (let k = 1; k <= N / 2; k += 1) {
        for (let j = 0; j < n; j += 1) {
          const phase = (2 * Math.PI * k * j) / N;
          re[k] += x[j] * Math.cos(phase);
          im[k] -= x[j] * Math.sin(phase);
        }
      }
      const power = Array.from(re, (_, k) => re[k] * re[k] + im[k] * im[k]);
      let sum = 0;
      for (let k = 1; k < power.length; k += 1) sum += power[k];
      if (sum <= 1e-9) continue;
      let run = 0;
      for (let k = 1; k < power.length; k += 1) {
        run += power[k];
        if (run >= sum * FILTER_MATCH.energy) { edges.push((k * fps) / N); break; }
      }
    }
    if (edges.length === 0) {
      this._band = null;
      return null;
    }
    edges.sort((a, b) => a - b);
    const cutoffHz = Math.min(FILTER_MATCH.maxHz, Math.max(FILTER_MATCH.minHz, edges[edges.length >> 1]));
    this._band = { cutoffHz, samples: edges.length };
    return this._band;
  }

  /** 滤波匹配的卷积核：高斯低通的 5 点采样（二项式权重），间距由频带上限决定。 */
  _filterTaps() {
    if (this._taps !== undefined) return this._taps;
    const band = this._motionBand();
    if (!band) {
      this._taps = null;
      return null;
    }
    const sigma = Math.min(FILTER_MATCH.maxSigma, 1 / (2 * Math.PI * band.cutoffHz));
    const step = sigma * Math.SQRT2;   // 二项式 5 点核的标准差 ≈ 0.707 × 间距
    const kernel = [1, 4, 6, 4, 1];
    this._taps = kernel.map((w, i) => ({ offset: (i - 2) * step, weight: w / 16 }));
    return this._taps;
  }

  /** 被任何片段驱动过的骨骼节点（滤波只改这些，别的骨骼不碰）。 */
  _filterNodes() {
    if (this._filterNodeList) return this._filterNodeList;
    const names = new Set();
    for (const action of this.actions.values()) {
      for (const track of action.getClip().tracks) {
        const bone = track.name.replace(/^nz_/, '').replace(/\.quaternion$/, '');
        if (this.bones.has(bone)) names.add(bone);
      }
    }
    this._filterNodeList = [...names].map((bone) => this.bones.get(bone).node);
    return this._filterNodeList;
  }

  /**
   * 段间过渡的权重曲线：smoothstep（缓入缓出），不是线性。
   *
   * 线性 ramp 在过渡区两端有速度跳变（权重斜率从 0 突变到 1/fade），
   * 混出来的姿态在"开始过渡"和"结束过渡"的瞬间会顿一下，是"机械启停感"的来源之一。
   * smoothstep 两端斜率为 0，过渡开始/结束时刻的速度是连续的。
   * s(0)=0、s(1)=1 保持不变，所以"两段权重和恒为 1"的验收判据（verify-m2）不受影响。
   */
  _rampAt(seg, t) {
    if (seg.fadeIn <= 1e-3) return t >= seg.start - 1e-9 ? 1 : 0;
    const x = Math.min(Math.max((t - seg.start) / seg.fadeIn, 0), 1);
    return x * x * (3 - 2 * x);
  }

  /** 片段 i 在 t 时刻的权重：淡入 ×（下一段淡入的补）——两段之和恒为 1，混合不会塌到静止姿势 */
  _weightAt(index, t) {
    const seg = this.sequence.segments[index];
    const ramp = this._rampAt(seg, t);
    if (ramp <= 0) return 0;
    const next = this.sequence.segments[index + 1];
    return next ? ramp * (1 - this._rampAt(next, t)) : ramp;
  }

  /** 把时间线停在指定时刻；自动验收与进度条拖动都用它（不依赖真实时间） */
  seekSequence(time) {
    if (!this.sequence) return null;
    this.sequenceTime = Math.min(Math.max(Number(time) || 0, 0), this.sequence.total);
    this.sequencePlaying = false;
    this.sampledAt = performance.now();   // 微动层靠它知道"正在被脚本采样"，短暂退场
    this._evaluateSequence();
    this.vrm.update(0);
    return this.sequenceState();
  }

  sequenceState() {
    if (!this.sequence) return null;
    const t = this.sequenceTime;
    return {
      words: this.sequence.words,
      missing: this.sequence.missing,
      rate: this.sequence.rate,
      crossFade: this.sequence.crossFade,
      total: this.sequence.total,
      time: t,
      playing: this.sequencePlaying,
      segments: this.sequence.segments.map((seg, index) => ({
        word: seg.word,
        start: seg.start,
        in: seg.in,
        out: seg.out,
        end: seg.end,
        body: seg.bodyLen,
        tail: seg.tailLen,
        fadeIn: seg.fadeIn,
        fadeOut: seg.fadeOut,
        enterMid: seg.enterMid,
        cutReturn: seg.cutReturn,
        speed: seg.speed,
        local: Math.min(Math.max(seg.in + (t - seg.start) * seg.speed, 0), seg.end),
        weight: this._weightAt(index, t),
      })),
    };
  }

  _start(action, crossFade) {
    action.reset();
    action.setEffectiveTimeScale(1);
    action.setEffectiveWeight(1);
    if (this.current && this.current !== action) {
      // 上一段已经停在结尾（LoopOnce）时 isRunning() 为 false，此时淡入没有意义，直接切
      if (crossFade > 0.001 && this.current.isRunning()) {
        action.crossFadeFrom(this.current, crossFade, true);
      } else {
        this.current.stop();
      }
    }
    action.play();
    this.current = action;
    return action;
  }

  stop() {
    this._clearSequence();
    this.current?.stop();
    this.current = null;
  }

  _clearSequence() {
    this.sequencePlaying = false;
    this.sequenceTime = 0;
    for (const seg of this.sequence?.segments ?? []) seg.action.stop();
    this.sequence = null;
    this._cleanPose = null;
  }

  /**
   * 把某个词**停在指定时刻**（不依赖真实时间）。
   *
   * 自动验收必须可复现：如果靠 sleep 去采样"动作刚开始的样子"，
   * 页面一卡顿就会采到动作中间，测出来的数字完全是噪声。
   * 这里直接把动作暂停在 action.time = t，再让 mixer 以 delta=0 求值一次。
   *
   * @returns {number|null} 实际停住的时刻
   */
  poseAt(word, time) {
    const action = this.actions.get(word);
    if (!action) return null;
    this.stop();
    action.reset();
    action.setLoop(THREE.LoopOnce, 1);
    action.clampWhenFinished = true;
    action.play();
    // 先把权重顶回 1：跑过一句话之后（_evaluateSequence 把非当前段的权重写成 0），
    // 同一个 action 的权重可能还停在 0 上，那样这次 poseAt 就等于什么都没摆。
    action.setEffectiveWeight(1);
    const duration = action.getClip().duration;
    action.time = Math.max(0, Math.min(time, duration));
    action.paused = true;
    this.sampledAt = performance.now();   // 微动层靠它知道"正在被脚本采样"，短暂退场
    this.mixer.update(0);
    this.vrm.update(0); // 顺手把归一化骨骼的姿态拷到原始骨骼上，采样时不用等下一帧
    this.current = action;
    return action.time;
  }

  update(delta) {
    if (this.sequencePlaying && this.sequence) {
      this.sequenceTime = Math.min(this.sequenceTime + delta, this.sequence.total);
      this._evaluateSequence();
      if (this.sequenceTime >= this.sequence.total - 1e-6) {
        this.sequencePlaying = false;
        // 收尾：权重归零（最后一个片段已经回到静止姿势），姿势停在静止态
        for (const seg of this.sequence.segments) seg.action.setEffectiveWeight(0);
        this.mixer.update(0);
      }
      return;
    }
    this.mixer.update(delta);
  }

  /** 调试用：当前姿势快照（归一化骨骼 + 原始骨骼各取一份，验证姿态真的传下去了） */
  snapshot(names = []) {
    const out = {};
    for (const name of names) {
      const info = this.bones.get(name);
      if (!info) continue;
      const raw = this.vrm.humanoid.getRawBoneNode?.(name);
      out[name] = {
        local: info.node.quaternion.toArray(),
        world: info.node.getWorldQuaternion(new THREE.Quaternion()).toArray(),
        raw: raw ? raw.quaternion.toArray() : null,
      };
    }
    return out;
  }
}
