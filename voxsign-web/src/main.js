import * as THREE from 'three';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js';
import { VRMLoaderPlugin, VRMUtils } from '@pixiv/three-vrm';
import { MotionPlayer } from './motionPlayer.js';
import { BlindTest } from './blindTest.js';
import { NonManualChannel, NON_MANUAL_MAP } from './nonManual.js';
import { IdleLayer } from './idleLayer.js';
import { GestureFollow } from './gestureFollow.js';
import { AsrClient, DEFAULT_WS_URL } from './asrClient.js';
import { LexiconAdmin } from './lexiconAdmin.js';
import { PregenClient } from './pregenClient.js';
import { DemoRunner } from './demoRunner.js';
import { httpBaseOf as apiBaseOf } from './api.js';

// 站点可能挂在子路径下（如 GitHub Pages 的 /<仓库>/），模型与动作片段都按 Vite 的 base 解析。
const BASE = import.meta.env.BASE_URL;
const MODEL_URL = `${BASE}models/avatar.vrm`;
const stageEl = document.getElementById('stage');
const statusEl = document.getElementById('status');
const clipInfoEl = document.getElementById('clip-info');
const badgeEl = document.getElementById('source-badge');
const hintEl = document.getElementById('hint');
const wordRowEl = document.getElementById('word-row');
const blindPanelEl = document.getElementById('blind-panel');
const glossInputEl = document.getElementById('gloss-input');
const rateEl = document.getElementById('rate');
const rateLabelEl = document.getElementById('rate-label');
const sequenceInfoEl = document.getElementById('sequence-info');
const subtitleEl = document.getElementById('asr-subtitles');
const asrStateEl = document.getElementById('asr-state');
const latencyEl = document.getElementById('asr-latency');
const setStatus = (text, color) => {
  statusEl.textContent = text;
  if (color) statusEl.style.color = color;
};

const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
renderer.setSize(stageEl.clientWidth || innerWidth, stageEl.clientHeight || innerHeight);
renderer.outputColorSpace = THREE.SRGBColorSpace;
stageEl.append(renderer.domElement);

// ---------------------------------------------------------------- 取景（M5）
// 手语的信息全在手和脸：默认框上半身，演示用「手部特写」。
// 关键：取景必须按**动画里的手**去框，不能按模型的静止包围盒——这个模型的静止姿势是
// T-pose（双臂平举），按它算出来的距离远得离谱（实测同一屏里 2.8m vs 5.4m），
// 手在画面里只剩几十个像素，指纹根本看不清。所以这里先把当前时间线从头到尾扫一遍，
// 收集头/前臂/手/指尖的世界位置，再框这个盒子。
let framingMode = 'upper';
const FRAMING_BONES = [
  'head', 'neck', 'chest',
  'leftLowerArm', 'rightLowerArm', 'leftHand', 'rightHand',
  ...['ThumbDistal', 'IndexDistal', 'MiddleDistal', 'RingDistal', 'LittleDistal']
    .flatMap((finger) => [`left${finger}`, `right${finger}`]),
];
const FRAMING_SAMPLES = 48;
const FRAMING_MODES = ['upper', 'closeup', 'full'];
const FRAMING_LABELS = { upper: '上半身', closeup: '手部特写', full: '全身' };

function boneWorldY(name) {
  const node = vrm?.humanoid?.getNormalizedBoneNode?.(name);
  if (!node) return null;
  return node.getWorldPosition(new THREE.Vector3()).y;
}

function readFramingPoints() {
  vrm.scene.updateWorldMatrix(true, true);
  const out = [];
  for (const name of FRAMING_BONES) {
    const node = vrm.humanoid?.getNormalizedBoneNode?.(name);
    if (node) out.push(node.getWorldPosition(new THREE.Vector3()));
  }
  return out;
}

/** 整条时间线扫一遍，收集"手到过的地方"；没有序列时就量当前这一帧。 */
function collectFramingPoints() {
  if (!player?.sequence || !(player.sequence.total > 0.05)) return readFramingPoints();
  const saved = { time: player.sequenceTime, playing: player.sequencePlaying };
  const points = [];
  for (let i = 0; i < FRAMING_SAMPLES; i += 1) {
    player.seekSequence((player.sequence.total * i) / (FRAMING_SAMPLES - 1));
    points.push(...readFramingPoints());
  }
  player.seekSequence(saved.time);
  player.sequencePlaying = saved.playing;
  return points;
}

function applyFraming(mode = framingMode) {
  if (!vrm) return null;
  framingMode = FRAMING_MODES.includes(mode) ? mode : 'upper';
  vrm.scene.updateWorldMatrix(true, true);
  const box = new THREE.Box3().setFromObject(vrm.scene);
  const fullBottom = box.min.y;
  const fullTop = box.max.y;
  const height = fullTop - fullBottom;

  const points = collectFramingPoints();
  const reachX = points.length ? Math.max(...points.map((p) => Math.abs(p.x))) : 0.45;
  // 手垂在身侧时比胯还低，取景框只按胯裁就会把手指切在画面外——"不做动作看不到手"有一半是这里。
  // 下边界取"胯以下"和"所有采样点以下"里更低的那一个，手语的手任何时候都在框里。
  const lowest = points.length ? Math.min(...points.map((p) => p.y)) : null;
  const hips = boneWorldY('hips');
  const chest = boneWorldY('chest');
  const head = boneWorldY('head');

  let bottom = fullBottom;
  let top = fullTop;
  let halfWidth = 0.55;
  if (framingMode === 'upper') {
    bottom = hips === null ? fullBottom + height * 0.45 : hips - height * 0.04;
    if (lowest !== null) bottom = Math.min(bottom, lowest - 0.08);
    // 上边界用模型的真实顶部：`head` 骨骼是颈根（往上还有小半个头），按它裁会把头顶的头发切掉。
    top = fullTop;
    // 横向按"手能伸到哪"留余量：手语的手在胸前左右移动，比身体宽
    halfWidth = Math.max(reachX + 0.10, 0.42);
  } else if (framingMode === 'closeup') {
    // 手部特写：只框胸口到头这一段，手占画面的一大块
    const chestY = chest === null ? fullBottom + height * 0.72 : chest;
    bottom = chestY - 0.16;
    top = (head === null ? fullTop : head) + 0.10;
    halfWidth = Math.max(reachX + 0.06, 0.30);
  }

  const fitHeight = (top - bottom) * 1.06;                 // 上下留 6% 余量
  const centerY = (top + bottom) / 2;
  const halfAngle = (camera.fov * Math.PI) / 180 / 2;
  const distV = (fitHeight / 2) / Math.tan(halfAngle);
  // 横向单独算一次：手语的取景经常是"竖着够、横着不够"，取大的那个距离
  const distH = halfWidth / (Math.tan(halfAngle) * Math.max(camera.aspect, 0.2));
  const dist = Math.max(distV, distH);

  controls.target.set(0, centerY, 0);
  camera.position.set(0, centerY + (top - bottom) * 0.04, dist);
  camera.updateProjectionMatrix();
  controls.update();
  return {
    mode: framingMode,
    bottom: Number(bottom.toFixed(3)),
    top: Number(top.toFixed(3)),
    centerY: Number(centerY.toFixed(3)),
    distance: Number(dist.toFixed(3)),
    height: Number(height.toFixed(3)),
    reachX: Number(reachX.toFixed(3)),
    halfWidth: Number(halfWidth.toFixed(3)),
    visible: Boolean(stageEl.clientHeight),
  };
}

const scene = new THREE.Scene();
scene.background = new THREE.Color(0x1b1d22);

const camera = new THREE.PerspectiveCamera(
  30,
  (stageEl.clientWidth || innerWidth) / (stageEl.clientHeight || innerHeight),
  0.1,
  50,
);
camera.position.set(0, 1.35, 1.6);

const controls = new OrbitControls(camera, renderer.domElement);
controls.target.set(0, 1.3, 0);
controls.update();

const key = new THREE.DirectionalLight(0xffffff, 1.6);
key.position.set(1.5, 2.5, 2);
scene.add(key);

const rim = new THREE.DirectionalLight(0x88bbff, 0.8);
rim.position.set(-2, 1.5, -1.5);
scene.add(rim);

scene.add(new THREE.AmbientLight(0xffffff, 0.7));

// 参考网格：方便确认模型有没有被裁掉、站在什么高度
const grid = new THREE.GridHelper(4, 8, 0x445566, 0x333d47);
scene.add(grid);

let vrm = null;
let player = null;
let blindTest = null;
let nonManual = null;
let nonManualActive = false;
let idleLayer = null;   // 生命感微动层（呼吸 / 眨眼 / 头部漂移 / 重心微摆）
let gestureFollow = null; // 身体语言层：肩 / 躯干跟着手动，非主动手待命

// ---------------------------------------------------------------- M4：语音通道
// 状态都放在模块级：渲染循环（loop）也要用它们，而 setupMotion 是异步的
let asrClient = null;
let asrReady = null;                 // 后端 ready 消息（engine / placeholder / 阈值）
let asrInfo = null;                  // 状态栏文案
let drainPlaybackQueue = () => {};   // 排队播放的实现，setupMotion 里装填
const playbackQueue = [];            // 后端回一句就排一句（任务 4.2 的最后一段）
const playedLog = [];                // 真的播出去过的句子（验收要数）
const subtitleLog = [];              // 字幕流（含"只字幕"的）
let lastLatency = null;

// ---------------------------------------------------------------- M5：产品化
let recordManual = () => {};         // 「打这句话」也进字幕流，setupMotion 里装填（任务 5.1）
const manualLog = [];                // 手动打的句子（重播、「看不懂」都读它）
const feedbackLog = [];              // 「看不懂」反馈（任务 5.4 第 4 步）
let prefetchState = { count: 0, words: [], hits: [], missing: [], frames: 0 };

const loader = new GLTFLoader();
loader.register((parser) => new VRMLoaderPlugin(parser));

loader.load(
  MODEL_URL,
  (gltf) => {
    vrm = gltf.userData.vrm;

    // VRM 0.x 模型朝向相反，three-vrm 提供了修正工具
    try {
      if (vrm.meta?.metaVersion !== '1') VRMUtils.rotateVRM0(vrm);
    } catch (err) {
      console.warn('rotateVRM0 跳过：', err);
    }

    VRMUtils.removeUnnecessaryVertices(gltf.scene);
    scene.add(vrm.scene);

    // M5：默认**上半身取景**——手语的信息全在手和脸，全身取景会让手只占几十个像素。
    // 注意这一句是在模型还在 T-pose、动作库还没加载时跑的（见下面 setupMotion 之后的那次重算）：
    // 这里先给一个能看的取景，等姿势与布局都落定再按真正的姿势算一遍。
    const framing = applyFraming('upper');
    const height = framing.height;

    const bones = vrm.humanoid ? Object.keys(vrm.humanoid.humanBones ?? {}) : [];
    const fingerBones = bones.filter((b) => /Thumb|Index|Middle|Ring|Little/.test(b));
    setStatus(
      `模型已加载（身高 ${height.toFixed(2)}m / 骨骼 ${bones.length} 个 / 手指 ${fingerBones.length} 个）`,
      fingerBones.length > 0 ? '#8ef0a0' : '#ffcc66'
    );
    if (fingerBones.length === 0) {
      console.warn('该模型没有手指骨骼，M1 阶段请更换模型。');
    }
    setupMotion()
      .then(() => {
        // 动作库加载完 = 静止姿势已经摆好、布局也已经落定，这时重算一次取景才是"用户真正看到的"那一份。
        // （不重算的话，距离是按 T-pose 的双臂平举算出来的，取景对不对取决于 applyFraming 被调到的时间。）
        applyFraming(framingMode);
      })
      .catch((err) => {
        hintEl.textContent = `动作管线初始化失败：${err.message}`;
        console.error(err);
      });
  },
  (evt) => {
    if (evt.total) {
      setStatus(`加载模型中… ${Math.round((evt.loaded / evt.total) * 100)}%`);
    }
  },
  (err) => {
    setStatus('模型加载失败，检查 public/models/avatar.vrm 是否存在', '#ff7a7a');
    console.error(err);
  }
);

let lastFrame = performance.now();
// 自动验收（demo-hand.mjs）要逐帧定格采样：采样期间把 rAF 驱动的 mixer 冻住，
// 否则"设置时间 -> 读骨骼"之间动画又往前走了一截，量出来的速度是假的。
let loopPaused = false;

function loop() {
  requestAnimationFrame(loop);
  const now = performance.now();
  const delta = Math.min((now - lastFrame) / 1000, 0.1);
  lastFrame = now;
  if (loopPaused) {
    renderer.render(scene, camera);
    return;
  }
  if (player) player.update(delta); // 先让 mixer 写归一化骨骼
  // 非手部通道（M2 任务 2.3）跟着拼接时间线走：和动作共用同一个时钟，表情不会和手错位
  if (nonManual) {
    const playing = Boolean(player?.sequencePlaying);
    if (playing) {
      nonManual.applyAt(player.sequenceTime);
      nonManualActive = true;
    } else if (nonManualActive) {
      nonManual.clear();
      nonManualActive = false;
    }
  }
  // 生命感微动层（呼吸 / 眨眼 / 头部漂移 / 重心微摆）：在动作与非手部通道之后叠加。
  // 打手语时头部微动自动淡出（呼吸与眨眼保留）；loopPaused 时循环提前 return，同样安全。
  if (idleLayer) idleLayer.update(delta, { signing: Boolean(player?.isPlaying) });
  // 身体语言：在手臂与微动层之后叠加（它读的是两只手此刻的真实位置）
  if (gestureFollow) gestureFollow.update(delta);
  if (vrm) vrm.update(delta);
  // M4：后端回来的句子排队播放（一句在打时不打断，打完了接下一句）
  drainPlaybackQueue();
  renderer.render(scene, camera);
}
loop();

// ---------------------------------------------------------------- M1：动作播放

// M5 手势演示：11 个"手型是写死的、节奏经过限速"的词，用来证明手势本身是对的
const HAND_DEMO_WORDS = ['我', '你', '谢谢', '学习', '学校', '老师', '学生', '不懂', '问题', '再见', '好'];
// 采样骨骼：两只手的所有指骨 + 前臂，够覆盖"是不是在抽"这件事
const HAND_SAMPLE_BONES = [
  'leftUpperArm', 'leftLowerArm', 'leftHand',
  'rightUpperArm', 'rightLowerArm', 'rightHand',
  ...['ThumbMetacarpal', 'ThumbProximal', 'ThumbDistal',
    'IndexProximal', 'IndexIntermediate', 'IndexDistal',
    'MiddleProximal', 'MiddleIntermediate', 'MiddleDistal',
    'RingProximal', 'RingIntermediate', 'RingDistal',
    'LittleProximal', 'LittleIntermediate', 'LittleDistal'].flatMap((bone) => [`left${bone}`, `right${bone}`]),
];
let handDemoPlan = null;
// 「手势演示」的提示文案要写进底部的 sequence-info，而那个 DOM 是在 setupMotion 里抓的，
// 所以这里留一个钩子，由 setupMotion 装上（模块级的 runHandDemo 直接用不了它的局部函数）。
let sequenceInfoHooks = { set: null, clear: null };

function runHandDemo({ words = HAND_DEMO_WORDS, rate = 1.15, crossFade = 0.22 } = {}) {
  if (!player) return null;
  const plan = player.playSequence(words, { rate, crossFade });
  if (!plan) return null;
  handDemoPlan = { words: plan.words, total: plan.total, rate, crossFade };
  sequenceInfoHooks.set?.(`手势演示 ${plan.words.length} 个词 / ${plan.total.toFixed(1)}s（语速 ${rate}×）`);
  return handDemoPlan;
}

async function setupMotion() {
  player = new MotionPlayer(vrm, { crossFade: 0.2, urlBase: `${BASE}motions` });
  const clips = await player.load();
  if (clips.length === 0) {
    hintEl.textContent = '没有动作片段：先跑 pipeline/build_clips.py';
    return;
  }

  const total = clips.reduce((sum, c) => sum + (c.duration ?? 0), 0);
  const bones = Math.max(...clips.map((c) => c.bones ?? 0));
  clipInfoEl.textContent = `动作片段：${clips.length} 个词 / 共 ${total.toFixed(1)}s / 每段 ${bones} 根骨骼`;

  // M5：术语点查读的术语表（后台打开/保存后刷新）
  let adminData = null;
  let lastPlayed = null;              // 「重播」按钮播的就是它
  const termQueryEl = document.getElementById('term-query');
  const termResultEl = document.getElementById('term-result');

  const synthetic = clips.filter((c) => String(c.source).startsWith('synthetic'));
  if (synthetic.length > 0) {
    badgeEl.hidden = false;
    badgeEl.textContent = `占位素材 ${synthetic.length}/${clips.length}（非真手语，仅验证管线）`;
  }

  // 词库页：分组渲染（词库 / 术语 / 指拼），数据来自 pipeline 的 words.py --frontend-json。
  // 点击词块立刻播放；「＋」把词追加进下面的输入框（组句）。
  // lexicon.json 读取失败时回退为旧的平铺列表——词库照样能用，只是没分组。
  const buttons = new Map();
  const makeChip = (word, { label, fs = false } = {}) => {
    const chip = document.createElement('button');
    chip.className = `chip${fs ? ' fs' : ''}`;
    chip.textContent = label ?? word;
    chip.title = fs ? `手指字母 ${label ?? word}` : `${word}（${durations.get(word)?.toFixed(1) ?? '—'}s）`;
    chip.onclick = () => {
      nonManual?.clear();
      player.play(word);
      markActive(word);
    };
    const add = document.createElement('span');
    add.className = 'add';
    add.textContent = '＋';
    add.title = '加入句子';
    add.onclick = (event) => {
      event.stopPropagation();
      const text = fs ? `FS:${label ?? word}` : word;
      glossInputEl.value = `${glossInputEl.value.trim()} ${text}`.trim();
      glossInputEl.focus();
    };
    chip.append(add);
    buttons.set(word, chip);
    return chip;
  };

  let lexicon = null;
  try {
    lexicon = await (await fetch(`${BASE}motions/lexicon.json`)).json();
  } catch {
    lexicon = null; // 词库 JSON 缺失：走平铺回退
  }
  const durations = new Map(clips.map((c) => [c.word, c.duration]));

  if (lexicon) {
    const groupsEl = document.getElementById('lexicon-groups');
    const known = new Set(player.words);
    for (const group of lexicon.common ?? []) {
      const words = group.words.filter((w) => known.has(w));
      if (!words.length) continue;
      const section = document.createElement('div');
      section.className = 'word-group';
      const head = document.createElement('h3');
      head.innerHTML = `${group.group}<span class="count">${words.length}</span>`;
      const chips = document.createElement('div');
      chips.className = 'chips';
      for (const word of words) chips.append(makeChip(word));
      section.append(head, chips);
      groupsEl.append(section);
    }
    // 术语：卡片（手指字母 + 描述性手势）——术语的打法约定本身就是项目成果，展示出来
    const cardsEl = document.getElementById('term-cards');
    for (const group of lexicon.terms ?? []) {
      const head = document.createElement('h3');
      head.innerHTML = `${group.group}<span class="count">${group.words.length}</span>`;
      cardsEl.append(head);
      for (const term of group.words) {
        const card = document.createElement('div');
        card.className = 'term-card';
        card.title = '点击播放这个术语';
        const word = document.createElement('span');
        word.className = 'term-word';
        word.textContent = term.word;
        const body = document.createElement('span');
        body.className = 'term-body';
        const fingers = document.createElement('span');
        fingers.className = 'fingers';
        fingers.textContent = term.fingers;
        const gesture = document.createElement('div');
        gesture.className = 'gesture';
        gesture.textContent = term.gesture;
        body.append(fingers, gesture);
        const glyph = document.createElement('span');
        glyph.className = 'play-glyph';
        glyph.textContent = '▶';
        card.append(word, body, glyph);
        card.onclick = () => {
          nonManual?.clear();
          player.play(term.word);
          markActive(term.word);
        };
        buttons.set(term.word, card);
        cardsEl.append(card);
      }
    }
    // 手指字母 / 数字（FS_*）：库里没有的词，靠指拼补位
    const fsGroup = document.getElementById('fingerspell-group');
    const fsChips = document.getElementById('fingerspell-chips');
    const fsWords = player.words.filter((w) => /^FS_/.test(w));
    if (fsWords.length > 0) {
      fsGroup.hidden = false;
      fsGroup.querySelector('.count').textContent = String(fsWords.length);
      for (const word of fsWords) {
        fsChips.append(makeChip(word, { label: word.slice(3), fs: true }));
      }
    }
  } else {
    for (const clip of clips) {
      const button = document.createElement('button');
      button.textContent = `${clip.word}（${clip.duration?.toFixed(1)}s）`;
      button.onclick = () => {
        nonManual?.clear();
        player.play(clip.word);
        markActive(clip.word);
      };
      buttons.set(clip.word, button);
      wordRowEl.append(button);
    }
    wordRowEl.hidden = false;
  }

  sequenceInfoHooks = {
    set: (text) => setSequenceInfo(text),
    clear: () => setSequenceInfo(''),
  };

  function markActive(word) {
    for (const [name, button] of buttons) {
      button.classList.toggle('primary', name === word);
    }
  }

  document.getElementById('btn-all').onclick = () => {
    // 80 个词连放要好几分钟，默认放前 10 个，够看"拼接是不是顺"
    playGloss(player.words.slice(0, 10).join(' '));
  };
  document.getElementById('btn-stop').onclick = () => {
    nonManual?.clear();
    player.stop();
    markActive(null);
    setSequenceInfo('');
  };
  const handButton = document.getElementById('btn-hand');
  if (handButton) {
    handButton.onclick = () => {
      nonManual?.clear();
      runHandDemo();
    };
  }
  const framingButton = document.getElementById('btn-framing');
  if (framingButton) {
    framingButton.onclick = () => {
      const next = FRAMING_MODES[(FRAMING_MODES.indexOf(framingMode) + 1) % FRAMING_MODES.length];
      applyFraming(next);
      framingButton.textContent = `取景：${FRAMING_LABELS[next]}`;
    };
  }

  // 「自然微动」开关：关掉时姿态还回静止（对比演示 / 验收时用）
  const idleButton = document.getElementById('btn-idle');
  if (idleButton) {
    idleButton.textContent = '自然微动：开';
    idleButton.classList.add('primary');
    idleButton.onclick = () => {
      const flag = idleLayer.setEnabled(!idleLayer.enabled);
      idleButton.textContent = `自然微动：${flag ? '开' : '关'}`;
      idleButton.classList.toggle('primary', flag);
    };
  }

  blindTest = new BlindTest({
    player,
    panel: blindPanelEl,
    onPlay: (word) => player.play(word, { crossFade: 0 }),
  });
  document.getElementById('btn-blind').onclick = () => {
    player.stop();
    // M6 任务 6.1：默认抽 20 题（动作库有 116 个片段，全测一遍演示现场做不完）
    const rounds = Number(document.getElementById('blind-rounds')?.value);
    blindTest.start(Number.isFinite(rounds) && rounds > 0 ? rounds : undefined);
  };

  // ------------------------------------------------ M2：句子输入 / 语速 / 非手部通道
  nonManual = new NonManualChannel(vrm);
  // 生命感微动层：微动只碰 chest/spine/hips/neck/head（动作片段与非手部通道不覆盖的骨骼），
  // 打手语时头部漂移淡出，不会盖掉摇头/点头语气标记。
  idleLayer = new IdleLayer(vrm);
  gestureFollow = new GestureFollow(vrm, player);
  const markerAlias = {
    疑问: 'question', question: 'question',
    否定: 'negation', negation: 'negation',
    程度: 'strong', 程度强: 'strong', strong: 'strong',
  };

  const currentRate = () => Number(rateEl.value) || 1;
  const setSequenceInfo = (text) => {
    sequenceInfoEl.textContent = text;
  };

  /** "老师 今天 上课 说 问题 我 不懂 [疑问]" -> { words, marks } */
  function parseGloss(text) {
    const tokens = String(text ?? '').replace(/[,，、]/g, ' ').split(/\s+/).filter(Boolean);
    const words = [];
    const marks = [];
    const unknown = [];
    for (const token of tokens) {
      const marker = token.match(/^[\[【](.+?)[\]】]$/);
      if (marker) {
        const type = markerAlias[marker[1]];
        if (type) marks.push({ from: words.length, type });
        else unknown.push(marker[1]);
        continue;
      }
      words.push(token);
    }
    return { words, marks, unknown };
  }

  /**
   * 语气标记是**覆盖式**的：手语的非手部标记本来就横跨一段词组，
   * 所以 [疑问] 写在句子中间，意思是从那个词一直管到句尾。
   */
  function marksToSpans(marks, plan) {
    const last = plan.segments.length - 1;
    const tail = plan.segments[last];
    const end = tail.start + tail.bodyLen + tail.tailLen;
    return marks.map((mark) => ({
      type: mark.type,
      start: plan.segments[Math.max(0, Math.min(mark.from, last))].start,
      end,
    }));
  }

  function playGloss(text) {
    const { words, marks, unknown } = parseGloss(text);
    if (words.length === 0) {
      setSequenceInfo('先输入几个词，用空格分开（例：老师 今天 上课 说 问题 我 不懂 [疑问]）');
      return null;
    }
    const plan = player.playSequence(words, { rate: currentRate() });
    if (!plan) {
      setSequenceInfo('这一串词一个都不在动作库里');
      return null;
    }
    const spans = marksToSpans(marks, plan);
    nonManual.schedule(spans);
    nonManual.applyAt(0);
    markActive(null);
    const parts = [
      `${plan.words.length} 个词`,
      `${plan.total.toFixed(1)}s`,
      `语速 ${plan.rate.toFixed(2)}×`,
      `过渡 ${plan.crossFade.toFixed(2)}s`,
    ];
    if (spans.length) parts.push(`语气 ${spans.map((s) => NON_MANUAL_MAP[s.type].label).join('+')}`);
    if (plan.missing.length) parts.push(`库里没有：${plan.missing.join(' ')}（已跳过）`);
    if (unknown.length) parts.push(`认不出的标记：${unknown.join(' ')}`);
    setSequenceInfo(parts.join(' / '));
    lastPlayed = text;
    return plan;
  }

  // 不预填示例句：输入框的占位文案已给出例子；预填会让「＋」拼的词接在一整句后面。
  glossInputEl.value = '';
  /** 「打这句话」：左边动手语、右边挂字幕——两个通道对同一句话，任务 5.1 的"双通道"。 */
  const runManual = (text = glossInputEl.value) => {
    const plan = playGloss(text);
    if (plan) recordManual(text, plan);
    return plan;
  };
  document.getElementById('btn-gloss').onclick = () => runManual();
  glossInputEl.onkeydown = (event) => {
    if (event.key === 'Enter') runManual();
  };
  const replayButton = document.getElementById('btn-replay');
  if (replayButton) {
    replayButton.onclick = () => {
      const text = lastPlayed ?? glossInputEl.value;
      if (!playGloss(text)) setSequenceInfo('还没有可重播的句子');
    };
  }
  for (const [id, type] of [['btn-question', 'question'], ['btn-negation', 'negation'], ['btn-strong', 'strong']]) {
    const button = document.getElementById(id);
    if (!button) continue;
    button.onclick = () => {
      const parsed = parseGloss(glossInputEl.value);
      const words = parsed.words.length ? parsed.words : ['老师', '今天', '上课', '说', '问题', '我', '不懂'];
      const plan = player.playSequence(words, { rate: currentRate() });
      if (!plan) return;
      // 语气从倒数第 3 个词开始，覆盖到句尾——疑问/否定是句末语气，不是全局情绪
      nonManual.schedule(marksToSpans([{ from: Math.max(words.length - 3, 0), type }], plan));
      nonManual.applyAt(0);
      setSequenceInfo(`${NON_MANUAL_MAP[type].label}：${NON_MANUAL_MAP[type].semantics}`);
    };
  }
  rateEl.oninput = () => {
    rateLabelEl.textContent = `${currentRate().toFixed(2)}×`;
  };
  rateEl.oninput();

  // ------------------------------------------------ M4：语音通道（ASR → gloss → 排队播放）
  // 分工：后端说了算（打不打、打什么），网页只负责挂字幕、排队、显示延迟。
  // 网页不自己判断"能不能打"——出现"网页觉得能打、后端觉得不能打"这种分歧时，
  // 现场是没法解释的。
  const wsUrl = new URLSearchParams(location.search).get('ws') || DEFAULT_WS_URL;
  const httpBaseOf = (url) => url.replace(/^ws/, 'http').replace(/\/ws\/session\/?$/, '');

  const setAsrState = (text, color) => {
    asrInfo = { ...(asrInfo ?? {}), state: text };
    if (!asrStateEl) return;
    asrStateEl.textContent = text;
    if (color) asrStateEl.style.color = color;
  };

  const asrFootnote = (message) => {
    const parts = [message.mode === 'sign' ? '打手语' : `只字幕（${message.reason ?? '降级'}）`];
    if (message.not_in_library?.length) parts.push(`打不出来：${message.not_in_library.join(' ')}`);
    if (message.missing?.length) parts.push(`库里没有：${message.missing.join(' ')}`);
    return parts.join(' / ');
  };

  /** 「看不懂」反馈（任务 5.4 第 4 步）：在字幕上点一下，把这一句标下来，课后照它补录。 */
  const markUnclear = (message, item, button) => {
    const index = feedbackLog.findIndex((row) => row.id === message.id);
    if (index >= 0) {
      feedbackLog.splice(index, 1);
      item.dataset.flag = '0';
      if (button) button.textContent = '看不懂';
      setAsrState(`已取消「看不懂」标记：${message.text}`);
      return null;
    }
    const row = {
      id: message.id,
      text: message.text,
      display: message.display ?? null,
      gloss: message.gloss ?? [],
      words: (message.gloss ?? []).length,
      at: new Date().toISOString(),
    };
    feedbackLog.push(row);
    item.dataset.flag = '1';
    if (button) button.textContent = '已标记';
    setAsrState(`已标「看不懂」（${feedbackLog.length} 条）：${message.text}`, '#ffd08a');
    return row;
  };

  /** 「这一句看不懂」按钮：标最近一条字幕（语音来的和手打的都算）。 */
  const recordFeedback = (text) => {
    const item = subtitleEl?.lastElementChild ?? null;
    if (!item) {
      setAsrState('现在还没有字幕可以标记');
      return null;
    }
    const message = subtitleLog[subtitleLog.length - 1]
      ?? { id: item.dataset.id, text: text ?? '', mode: item.dataset.mode };
    return markUnclear(message, item, item.querySelector('button[data-action="flag"]'));
  };

  const renderSubtitle = (message) => {
    if (!subtitleEl) return;
    const item = document.createElement('li');
    item.dataset.id = message.id;
    item.dataset.mode = message.mode;
    if (message.source) item.dataset.source = message.source;
    if (message.cached) item.dataset.cached = '1';
    const head = document.createElement('div');
    head.className = 'sub-head';
    const tags = [];
    if (message.cached) tags.push('缓存');
    if (message.source === 'manual') tags.push('手打');
    head.textContent = `${message.id} · ${message.text}${tags.length ? ` · ${tags.join('/')}` : ''}`;
    const body = document.createElement('div');
    body.className = 'sub-body';
    body.textContent = message.mode === 'sign'
      ? (message.display || (message.gloss ?? []).join(' '))
      : `（置信度 ${message.confidence ?? '—'}，只上字幕不打手语）`;
    const foot = document.createElement('div');
    foot.className = 'sub-foot';
    const note = document.createElement('span');
    note.textContent = asrFootnote(message);
    const flag = document.createElement('button');
    flag.className = 'flag-btn';
    flag.dataset.action = 'flag';
    flag.textContent = '看不懂';
    flag.onclick = () => markUnclear(message, item, flag);
    foot.append(note, flag);
    item.append(head, body, foot);
    subtitleEl.append(item);
    subtitleEl.scrollTop = subtitleEl.scrollHeight;
    return item;
  };

  // 「打这句话」也进右栏字幕流（任务 5.1 双通道：手动与语音共用一条字幕）。
  let manualSeq = 0;
  recordManual = (text, plan) => {
    manualSeq += 1;
    const id = `M${manualSeq}`;
    const parsed = parseGloss(text);
    const message = {
      type: 'final', id, text, mode: 'sign', reason: null, source: 'manual', cached: false,
      display: parsed.words.join(' '),
      gloss: parsed.words,
      non_manual: parsed.marks,
      missing: plan?.missing ?? [],
    };
    subtitleLog.push(message);
    manualLog.push(message);
    renderSubtitle(message);
    return message;
  };

  /** 术语点查（任务 5.1 底部）：这个词在不在动作库、有没有约定打法。 */
  const lookupTerm = async (word) => {
    const text = String(word ?? '').trim();
    if (!text) return null;
    await ensureAdminData();          // 术语打法在后端；拿不到也不影响"动作库有没有"这一半
    const inLibrary = player.words.includes(text);
    const clip = (player.loaded ?? []).find((entry) => entry.word === text) ?? null;
    const term = adminData?.terms?.find((row) => row.word === text) ?? null;
    const result = {
      word: text,
      in_library: inLibrary,
      duration: clip?.duration ?? null,
      has_term: Boolean(term),
      fingers: term?.fingers ?? null,
      gesture: term?.gesture ?? null,
    };
    const parts = [
      inLibrary ? `动作库有（${clip?.duration?.toFixed(1) ?? '?'}s）` : '动作库没有',
      term ? `术语打法：${term.fingers} · ${term.gesture}` : '不是约定的 20 个术语',
    ];
    termResultEl.textContent = parts.join(' ／ ');
    return result;
  };

  const renderLatency = (latency) => {
    if (!latencyEl) return;
    const flag = latency.within_budget ? '' : ' ⚠ 超预算';
    latencyEl.textContent = `延迟 ${latency.asr_ms.toFixed(0)} + ${latency.gloss_ms.toFixed(1)}`
      + ` + ${latency.lookup_ms.toFixed(2)} + ${latency.render_ms.toFixed(0)}`
      + ` = ${latency.total_ms.toFixed(0)}ms（ASR/gloss/查表/渲染）${flag}`;
  };

  function enqueueSentence(message) {
    playbackQueue.push({
      id: message.id,
      display: message.display,
      words: message.gloss,
      // M6 任务 6.3：后端给的**动作队列**（含指拼段，形如 FS_P）。有它就不再按 display 现解析——
      // 打什么由后端说了算，网页只负责排队、播放、挂字幕（M4 定下的分工）。
      clips: message.queue?.length ? message.queue.map((item) => item.word) : null,
      marks: message.queue_non_manual ?? null,
    });
  }

  /** 播一句：优先照后端的动作队列播（含指拼段），没有队列时才退回按 display 现解析。 */
  function playSentence(item) {
    if (!item.clips?.length) return playGloss(item.display);
    const plan = player.playSequence(item.clips, { rate: currentRate() });
    if (!plan) return null;
    const spans = marksToSpans(
      (item.marks ?? []).map((mark) => ({ from: mark.index, type: mark.type })),
      plan
    );
    nonManual.schedule(spans);
    nonManual.applyAt(0);
    markActive(null);
    const parts = [`${plan.words.length} 个动作`, `${plan.total.toFixed(1)}s`, `语速 ${plan.rate.toFixed(2)}×`];
    if (plan.missing.length) parts.push(`库里没有：${plan.missing.join(' ')}（已跳过）`);
    if (item.clips.some((word) => word.startsWith('FS_'))) parts.push('含指拼');
    setSequenceInfo(parts.join(' / '));
    lastPlayed = item.display;
    return plan;
  }

  // 排队播放：一句没打完就等着（手语不能插播，插播等于把一句话撕成两半）
  drainPlaybackQueue = () => {
    if (!playbackQueue.length || player.sequencePlaying || !player.loaded?.length) return;
    const item = playbackQueue.shift();
    const plan = playSentence(item);
    if (plan) playedLog.push({ id: item.id, display: item.display, words: item.words, total: plan.total });
  };

  /** 验收用：不等真实播放时间，把队列一次播完（seek 到句尾） */
  const flushQueue = () => {
    let count = 0;
    while (playbackQueue.length) {
      const item = playbackQueue.shift();
      const plan = playSentence(item);
      if (!plan) continue;
      player.seekSequence(plan.total);
      playedLog.push({ id: item.id, display: item.display, words: item.words, total: plan.total, flushed: true });
      count += 1;
    }
    return count;
  };

  function handleAsrEvent(message) {
    switch (message.type) {
      case 'ready':
        asrReady = message;
        setAsrState(
          `已连接：${message.engine}${message.placeholder ? '（占位识别）' : ''}`
          + ` / 热词 ${message.hotword_count} 个 / 动作库 ${message.motion_words} 词`
          + ` / 置信度门槛 ${message.confidence_threshold}`,
          message.placeholder ? '#ffcc66' : '#8ef0a0'
        );
        break;
      case 'partial':
        setAsrState(`识别中：${message.text}`, '#9fc6e8');
        break;
      case 'prefetch':
        prefetchState = {
          count: prefetchState.count + 1,
          words: message.words,
          hits: message.hits,
          missing: message.missing,
          tookMs: message.took_ms,
        };
        player.prefetch?.(message.hits);
        break;
      case 'final': {
        const { latency, ...rest } = message;
        subtitleLog.push(rest);
        renderSubtitle(message);
        if (message.mode === 'sign') enqueueSentence(message);
        else setAsrState(`只上字幕：${message.reason}`, '#ff9a9a');
        break;
      }
      case 'latency':
        lastLatency = message;
        renderLatency(message);
        break;
      case 'degraded':
        setAsrState(`降级：${message.reason}（这一段只出字幕）`, '#ff9a9a');
        break;
      case 'end':
        setAsrState(`这一段结束：${message.utterances} 句`
          + `（打了 ${message.summary.signed} / 只字幕 ${message.summary.subtitle_only}）`);
        break;
      case 'error':
        setAsrState(`后端报错：${message.detail}`, '#ff7a7a');
        break;
      default:
        break;
    }
    asrInfo = { ...(asrInfo ?? {}), last: message.type };
    return message;
  }

  async function connectAsr(url = wsUrl) {
    if (asrClient && asrClient.url === url && asrClient.ws) return asrClient.readyInfo;
    if (asrClient) {
      asrClient.close();
      asrClient = null;
    }
    setAsrState(`连接 ${url} …`);
    asrClient = new AsrClient({
      url,
      onEvent: handleAsrEvent,
      onStatus: (status) => {
        if (status.mic === true) setAsrState(`麦克风已开（${status.sampleRate}Hz${status.resampled ? ' → 重采样到 16k' : ''}）`);
        if (status.mic === false) setAsrState('麦克风已关');
      },
    });
    try {
      await asrClient.connect();
    } catch (err) {
      asrClient = null;
      setAsrState(`连不上后端：${err.message}`, '#ff7a7a');
      throw err;
    }
    return asrClient.readyInfo;
  }

  async function loadAsrScript() {
    const response = await fetch(`${httpBaseOf(asrClient.url)}/api/script`);
    if (!response.ok) throw new Error(`/api/script 返回 ${response.status}`);
    return (await response.json()).utterances;
  }

  const micButton = document.getElementById('btn-mic');
  if (micButton) {
    micButton.onclick = async () => {
      try {
        if (asrClient?.ctx) {
          asrClient.stopMic();
          micButton.classList.remove('primary');
          return;
        }
        await connectAsr();
        await asrClient.startMic();
        micButton.classList.add('primary');
      } catch (err) {
        setAsrState(`开麦失败：${err.message}`, '#ff7a7a');
      }
    };
  }

  const scriptButton = document.getElementById('btn-asr-script');
  if (scriptButton) {
    scriptButton.onclick = async () => {
      try {
        await connectAsr();
        const utterances = await loadAsrScript();
        setAsrState(`离线回放 ${utterances.length} 句…`, '#9fc6e8');
        await asrClient.useScript(utterances, { paceMs: 40 });
      } catch (err) {
        setAsrState(`离线回放失败：${err.message}`, '#ff7a7a');
      }
    };
  }

  // ------------------------------------------------ M5：产品化（任务 5.1 / 5.2 / 5.3 / 5.4）
  // 这三块（术语后台 / 课前预生成 / 演示排练）都是**薄前端**：规则在后端，
  // 网页只负责显示与转发，所以"后台里学到的东西"和"演示时系统真正用的东西"是同一份。
  const apiBase = apiBaseOf(wsUrl);
  const notice = (text, color = '#9fc6e8') => setAsrState(text, color);

  const admin = new LexiconAdmin({
    base: apiBase,
    panel: document.getElementById('admin-panel'),
    onNotice: (text) => notice(text),
    onChange: () => {
      adminData = admin.data;
    },
  });
  const pregen = new PregenClient({
    base: apiBase,
    panel: document.getElementById('pregen-panel'),
    onNotice: (text) => notice(text),
  });
  const demo = new DemoRunner({
    base: apiBase,
    panel: document.getElementById('demo-panel'),
    ctx: {
      playGloss: (text) => playGloss(text),
      nonManualState: () => nonManual.state(),
      seek: (time) => {
        player.seekSequence(time);
        nonManual.applyAt(time);
        return { nonManual: nonManual.state(), sequence: player.sequenceState() };
      },
      feedback: (text) => recordFeedback(text),
      // 演示第 4 步要标的是"这一句"，所以得先说一句、让它落进右栏字幕流，再标它。
      speak: (text) => runManual(text),
      admin,
      notice: (text) => notice(text),
    },
    onNotice: (text) => notice(text),
  });

  // 术语表**按需**拉：第一次真要用（点查 / 后台）的时候才打后端。
  // 早先是在加载时就预取一次，结果"没起后端"的场景（M1/M2 的界面验收）会白报一条
  // ERR_CONNECTION_REFUSED ——  可选预取失败不该弄脏控制台，也不该把验收搞红。
  let adminLoading = null;
  const ensureAdminData = async () => {
    if (adminData) return adminData;
    if (!adminLoading) {
      adminLoading = admin.load()
        .then((data) => { adminData = data; return data; })
        .catch(() => { adminLoading = null; return null; });   // 失败不留缓存，下次再试
    }
    return adminLoading;
  };

  const openAdmin = async () => {
    admin.panel.hidden = false;
    try {
      adminData = await admin.load();
    } catch (err) {
      admin.reportError(err);
    }
  };
  document.getElementById('btn-admin').onclick = () => openAdmin();
  document.getElementById('admin-close').onclick = () => admin.close();
  document.getElementById('admin-rebuild').onclick = () => admin.rebuild()
    .then((result) => notice(`索引已重建：${result.index.clips} 个片段 / 术语 ${result.index.terms} 条`
      + (result.index.missing_clip.length ? ` / 缺片段 ${result.index.missing_clip.join(' ')}` : '')))
    .catch((err) => admin.reportError(err));

  document.getElementById('btn-pregen').onclick = () => pregen.open();
  document.getElementById('pregen-close').onclick = () => pregen.close();
  document.getElementById('pregen-refresh').onclick = () => pregen.refresh().catch((err) => pregen.reportError(err));
  document.getElementById('pregen-run').onclick = () => pregen.run().catch((err) => pregen.reportError(err));

  document.getElementById('btn-demo').onclick = () => demo.open();
  document.getElementById('demo-close').onclick = () => demo.close();
  document.getElementById('demo-run').onclick = () => demo.run({ fast: false }).catch((err) => demo.reportError(err));

  if (termQueryEl) {
    const runQuery = () => lookupTerm(termQueryEl.value);
    document.getElementById('btn-term').onclick = runQuery;
    termQueryEl.onkeydown = (event) => {
      if (event.key === 'Enter') runQuery();
    };
  }

  const feedbackButton = document.getElementById('btn-feedback');
  if (feedbackButton) feedbackButton.onclick = () => recordFeedback(lastPlayed ?? '');

  // 自动化验收用的钩子（verify-m1.mjs / verify-m2.mjs 读它）
  // 「采样印迹」：验收脚本读姿势制前先调它——把微动层复位到静止并刷新世界矩阵。
  // 为什么必须同步做：verify-arms 的注入脚本直接读 node.matrixWorld，若只打时间戳等下一帧 rAF
  // 去复位，读到的仍是"上一次呼吸相位"的矩阵。同步复位 + updateWorldMatrix 后，
  // 无论从哪个口子读（snapshot / __arms.posOf / 射线遮挡），都是同一份静止基线。
  const stampSample = () => {
    if (player) player.sampledAt = performance.now();
    if (!idleLayer) return;
    idleLayer.clear();
    gestureFollow?.reset();
    vrm.update(0);
    vrm.scene.updateWorldMatrix(true, true);
  };

  window.__voxsign = {
    get player() {
      return player;
    },
    get blindTest() {
      return blindTest;
    },
    state: () => ({
      ready: Boolean(player?.loaded?.length),
      words: player?.words ?? [],
      clips: (player?.loaded ?? []).map((c) => ({
        word: c.word,
        duration: c.duration,
        tracks: c.tracks,
        bones: c.bones,
        source: c.source,
      })),
      playing: Boolean(player?.isPlaying),
      current: player?.current?.getClip?.().name ?? null,
    }),
    // 注意：这些钩子的返回值必须是小对象/原子值。
    // 直接返回 AnimationAction 会让 Playwright 去序列化整个动画对象图（实测卡住 1.5 秒），
    // 播放时间就会莫名其妙地"走得比真实时间慢"。
    play: (word) => {
      player.play(word, { crossFade: 0 });
      return word;
    },
    poseAt: (word, time) => {
      const t = player.poseAt(word, time);
      stampSample();
      return t;
    },
    // M2：拼接时间线。返回的必须是小对象——把 AnimationAction 还给 Playwright 会卡住序列化。
    plan: (words, options) => {
      const plan = player.buildSequence(words, options ?? {});
      return {
        words: plan.words,
        missing: plan.missing,
        rate: plan.rate,
        crossFade: plan.crossFade,
        hold: plan.hold,
        filter: plan.filter,
        filterBand: plan.filter ? player.motionBand() : null,
        total: plan.total,
        segments: plan.segments.map((seg) => ({
          word: seg.word, start: seg.start, in: seg.in, out: seg.out, end: seg.end,
          body: seg.bodyLen, tail: seg.tailLen, fadeIn: seg.fadeIn, fadeOut: seg.fadeOut,
          enterMid: seg.enterMid, cutReturn: seg.cutReturn, speed: seg.speed,
        })),
      };
    },
    sequence: (words, options) => {
      const plan = player.playSequence(words, options ?? {});
      return plan ? { words: plan.words, total: plan.total, missing: plan.missing } : null;
    },
    sequenceState: () => {
      stampSample();
      return player.sequenceState();
    },
    seekSequence: (time) => {
      player.seekSequence(time);
      nonManual.applyAt(time);
      stampSample();
      return { sequence: player.sequenceState(), nonManual: nonManual.state() };
    },
    // M6 任务 6.3：文本直打——走后端 /api/say（gloss + 指拼 -> 动作队列），网页照队列播。
    // 与语音通道同一个后端：PPT 这种串在两边都会变成 FS_P FS_P FS_T。
    say: async (text) => {
      const res = await fetch(`${apiBase}/api/say`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: text ?? glossInputEl.value }),
      });
      if (!res.ok) throw new Error(`/api/say ${res.status}`);
      const payload = await res.json();
      const item = {
        id: `SAY-${subtitleLog.length + 1}`,
        display: payload.display,
        words: payload.gloss,
        clips: payload.queue.map((entry) => entry.word),
        marks: payload.queue_non_manual ?? [],
      };
      const plan = item.clips.length ? playSentence(item) : null;
      subtitleLog.push({
        id: item.id,
        text: payload.text,
        gloss: payload.gloss,
        display: payload.display,
        mode: item.clips.length ? 'sign' : 'subtitle_only',
        reason: item.clips.length ? null : 'no_clip',
        confidence: null,
        confidence_source: 'text',
        not_in_library: payload.not_in_library,
        missing: payload.missing,
        source: 'text',
        cached: false,
        fingerspell: payload.fingerspell,
      });
      return {
        display: payload.display,
        gloss: payload.gloss,
        fingerspell: payload.fingerspell,
        queue: item.clips,
        missing: payload.missing,
        total: plan?.total ?? 0,
      };
    },
    gloss: (text, options) => {
      const parsed = parseGloss(text);
      const plan = player.playSequence(parsed.words, options ?? { rate: currentRate() });
      if (!plan) return null;
      const spans = marksToSpans(parsed.marks, plan);
      nonManual.schedule(spans);
      nonManual.applyAt(0);
      return { words: plan.words, total: plan.total, missing: plan.missing, spans, rate: plan.rate };
    },
    nonManual: () => nonManual.state(),
    nonManualMap: () => NonManualChannel.describe(),
    // M4：语音通道（verify-m4.mjs 读它）。返回值必须是小对象/原子值——
    // 把前端对象（WebSocket / AudioContext）还给 Playwright 会卡在序列化上（M1 踩过）。
    asr: {
      event: (message) => handleAsrEvent(message),
      connect: (url) => connectAsr(url ?? wsUrl).then(() => Boolean(asrClient)),
      script: async (utterances) => {
        await connectAsr();
        const rows = utterances ?? await loadAsrScript();
        return asrClient.useScript(rows, { paceMs: 0 });
      },
      flush: () => flushQueue(),
      state: () => ({
        ready: asrReady,
        connected: Boolean(asrClient?.ws),
        url: asrClient?.url ?? null,
        frames: asrClient?.framesSent ?? 0,
        mic: Boolean(asrClient?.ctx),
        hotwords: asrReady?.hotwords ?? [],
        info: asrInfo,
      }),
      subtitles: () => subtitleLog.map((item) => ({
        id: item.id,
        text: item.text,
        gloss: item.gloss,
        display: item.display,
        mode: item.mode,
        reason: item.reason,
        confidence: item.confidence,
        confidence_source: item.confidence_source,
        not_in_library: item.not_in_library,
        missing: item.missing,
        source: item.source,
        cached: item.cached,
      })),
      queued: () => playbackQueue.map((item) => item.display),
      played: () => playedLog,
      prefetch: () => ({ ...prefetchState, prefetched: player.prefetched ?? null }),
      latency: () => lastLatency,
      dom: () => ({
        subtitles: subtitleEl ? subtitleEl.children.length : 0,
        subtitleOnly: subtitleEl ? subtitleEl.querySelectorAll('li[data-mode="subtitle_only"]').length : 0,
        state: asrStateEl?.textContent ?? '',
        latency: latencyEl?.textContent ?? '',
      }),
    },
    expressionDemo: (type) => {
      const words = parseGloss(glossInputEl.value).words.length
        ? parseGloss(glossInputEl.value).words
        : ['老师', '今天', '上课', '说', '问题', '我', '不懂'];
      const plan = player.playSequence(words, { rate: currentRate() });
      if (!plan) return null;
      nonManual.schedule(marksToSpans([{ from: Math.max(words.length - 3, 0), type }], plan));
      nonManual.applyAt(0);
      return { words: plan.words, total: plan.total, type };
    },
    // 生命感微动层（验收/调试读它）
    idle: {
      state: () => idleLayer?.state() ?? null,
      set: (flag) => idleLayer?.setEnabled(Boolean(flag)),
      // 采样辅助：把微动层的内部时钟推进 delta 秒（不依赖真实时间，验收可复现）
      step: (delta, signing) => idleLayer?.update(delta, { signing: Boolean(signing) }) ?? null,
    },
    // 身体语言层（验收 / 调试）
    follow: {
      state: () => gestureFollow?.state() ?? null,
      reset: () => gestureFollow?.reset(),
      // 逐帧导出用：手动推进伴随层，再把归一化骨骼拷到原始骨骼
      step: (delta) => { const s = gestureFollow?.update(delta, { force: true }); vrm?.update(0); return s ?? null; },
    },
    // settle(步长)：步长为 0 只刷新姿态；给步长才会推进弹簧骨骼（袖口、头发、衣摆）——
    // 离屏导出视频时必须给步长，否则袖口被钉在原地，手臂一动就被拉成翘起的尖角。
    settle: (delta = 0) => vrm?.update(delta),
    snapshot: (names) => {
      stampSample();
      return player.snapshot(names);
    },
    // M6 任务 6.4：整节课视频导出用——把一句话挂进**真正的字幕流**（视频里的字幕就是页面上的那条）。
    showSubtitle: (payload) => {
      subtitleLog.push(payload);
      renderSubtitle(payload);
      return subtitleLog.length;
    },
    // M5 手势修复：取景与"手势演示"（demo-hand.mjs 直接用这两个口子）
    framing: (mode) => applyFraming(mode),
    // 手语准备位（M6：静止时手臂略前摆 + 外展，手要在衣服外面）：验收把它算进期望方向。
    armBase: () => {
      stampSample();
      return player.armBase();
    },
    // 手有没有真的露出来（M6：用户说"看不见手"）：从相机往每根手部骨骼打一条射线，
    // 最近命中点比骨骼本身近一截就是被衣服/头发挡住了。只回数字和网格名——
    // 把 three 对象交给 Playwright 会去序列化整个场景图（M1 踩过）。
    occlusion: (names) => {
      stampSample();
      if (!vrm) return null;
      vrm.scene.updateWorldMatrix(true, true);
      const raycaster = new THREE.Raycaster();
      const out = {};
      for (const name of names) {
        const node = player.bones.get(name)?.node;
        if (!node) continue;
        const point = node.getWorldPosition(new THREE.Vector3());
        const direction = point.clone().sub(camera.position);
        const boneDistance = direction.length();
        raycaster.set(camera.position, direction.normalize());
        raycaster.far = boneDistance + 0.5;
        const hits = raycaster.intersectObject(vrm.scene, true).filter((hit) => hit.object.visible !== false);
        const nearest = hits.length ? hits[0] : null;
        out[name] = {
          bone_distance: Number(boneDistance.toFixed(3)),
          nearest: nearest ? Number(nearest.distance.toFixed(3)) : null,
          nearest_mesh: nearest ? nearest.object.name : null,
          occluded: Boolean(nearest) && nearest.distance < boneDistance - 0.06,
        };
      }
      return out;
    },
    framingMode: () => framingMode,
    // 取景读数（verify-arms.mjs 用它判断"手是不是真的在画面里"）：
    // 只回小对象——把 camera 直接交给 Playwright，它会去序列化整个场景图（M1 踩过）。
    view: () => {
      stampSample();
      return {
      mode: framingMode,
      position: camera.position.toArray().map((value) => Number(value.toFixed(3))),
      target: controls.target.toArray().map((value) => Number(value.toFixed(3))),
      fov: camera.fov,
      aspect: Number(camera.aspect.toFixed(3)),
      canvas: [renderer.domElement.clientWidth, renderer.domElement.clientHeight],
      stage: [stageEl.clientWidth, stageEl.clientHeight],
      };
    },
    pauseLoop: (flag) => {
      loopPaused = Boolean(flag);
      return loopPaused;
    },
    hand: {
      words: () => HAND_DEMO_WORDS.slice(),
      bones: () => HAND_SAMPLE_BONES.slice(),
      demo: (options) => runHandDemo(options ?? {}),
      plan: () => handDemoPlan,
      sample: (time) => {
        stampSample();
        player.seekSequence(time);
        return { time, bones: player.snapshot(HAND_SAMPLE_BONES) };
      },
      state: () => ({
        words: handDemoPlan?.words ?? [],
        total: handDemoPlan?.total ?? 0,
        time: player.sequenceTime,
        playing: player.sequencePlaying,
      }),
    },
    // M5：产品化三块（术语后台 / 课前预生成 / 演示排练）+ 双通道界面（verify-m5.mjs 读它）
    m5: {
      apiBase: () => apiBase,
      admin: () => admin.state(),
      adminOpen: async () => {
        await openAdmin();
        return admin.state();
      },
      adminSet: (word, fingers, gesture) => admin.setTerm(word, fingers, gesture).then(() => admin.state()),
      adminReset: (word) => admin.resetTerm(word).then(() => admin.state()),
      adminRebuild: () => admin.rebuild().then((result) => result.index),
      adminDoc: () => admin.loadDoc().then((doc) => ({ path: doc.path, exists: doc.exists, markdown: doc.markdown })),
      uploadMotion: (word, clip) => admin.replaceMotion(word, clip),
      terms: () => admin.data?.terms ?? [],
      lookup: (word) => lookupTerm(word),
      pregen: () => pregen.state(),
      pregenOpen: () => {
        pregen.open();
        return pregen.state();
      },
      pregenRun: (text) => pregen.run(text).then(() => pregen.state()),
      demo: () => demo.state(),
      demoOpen: async () => {
        demo.open();
        await demo.ensureScript();     // 脚本是 HTTP 拉下来的：不 await 的话这里拿到的是空 steps
        return demo.summary();
      },
      demoRun: (options) => demo.run(options ?? {}),
      manual: (text) => {
        const plan = runManual(text);
        return plan ? { text, words: plan.words, total: plan.total, missing: plan.missing } : null;
      },
      replay: () => {
        const text = lastPlayed ?? glossInputEl.value;
        const plan = playGloss(text);
        return plan ? { text, total: plan.total } : null;
      },
      feedback: (text) => recordFeedback(text),
      feedbackLog: () => feedbackLog.map((row) => ({ id: row.id, text: row.text, words: row.words })),
      manualLog: () => manualLog.map((row) => ({ id: row.id, text: row.text, display: row.display })),
      clearSubtitles: () => {
        if (subtitleEl) subtitleEl.textContent = '';
        subtitleLog.length = 0;
        manualLog.length = 0;
        feedbackLog.length = 0;
        return true;
      },
      sequenceInfo: () => sequenceInfoEl.textContent,
      // 任务 5.1 的"左数字人右字幕"不能只靠肉眼：这里给出两块的实际矩形
      layout: () => {
        const stage = stageEl.getBoundingClientRect();
        const panel = document.getElementById('asr-panel')?.getBoundingClientRect() ?? null;
        const canvas = renderer.domElement.getBoundingClientRect();
        return {
          stage: { x: Math.round(stage.x), y: Math.round(stage.y), w: Math.round(stage.width), h: Math.round(stage.height) },
          panel: panel ? { x: Math.round(panel.x), y: Math.round(panel.y), w: Math.round(panel.width), h: Math.round(panel.height) } : null,
          canvas: { w: Math.round(canvas.width), h: Math.round(canvas.height) },
          canvasInStage: stageEl.contains(renderer.domElement),
          stageLeftOfPanel: Boolean(panel) && stage.x < panel.x,
        };
      },
    },
  };
}

// 画布尺寸必须跟着舞台走，不能只在窗口 resize 时同步一次：
// 加载动作库之后底部工具条会长高（词条行、提示行都是这时候填进去的），舞台随之变矮，
// 但窗口没有 resize 事件 —— 画布就保持旧高度，下面那一截（正好是垂在身侧的手）被工具条盖住，
// 用户看到的就是"手不见了"。这里用 ResizeObserver 盯着 #stage，尺寸一变就同步画布并重新取景。
let stageSize = [0, 0];
function fitStage() {
  const width = stageEl.clientWidth || innerWidth;
  const height = stageEl.clientHeight || innerHeight;
  if (width === stageSize[0] && height === stageSize[1]) return;
  stageSize = [width, height];
  camera.aspect = width / height;
  camera.updateProjectionMatrix();
  renderer.setSize(width, height);
  applyFraming(framingMode);
}

addEventListener('resize', fitStage);
if (typeof ResizeObserver === 'function') new ResizeObserver(fitStage).observe(stageEl);
