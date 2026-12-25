import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react';
import * as THREE from 'three';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js';
import { VRMLoaderPlugin, VRMUtils } from '@pixiv/three-vrm';

const ASSET_BASE = 'https://cdn.jsdelivr.net/gh/hurricane197/voxsign@main/voxsign-web/public';
const FALLBACK_ASSET_BASE = import.meta.env.BASE_URL.replace(/\/$/, '');
const MODEL_URL = `${ASSET_BASE}/models/avatar.vrm`;
const FALLBACK_MODEL_URL = `${FALLBACK_ASSET_BASE}/models/avatar.vrm`;
const FADE_SECONDS = 0.24;

async function fetchAsset(path) {
  try {
    const response = await fetch(`${ASSET_BASE}/${path}`);
    if (response.ok) return response;
  } catch {
    // CDN 不可用时使用随站点发布的同源资源。
  }
  const response = await fetch(`${FALLBACK_ASSET_BASE}/${path}`);
  if (!response.ok) throw new Error(`资源读取失败 ${response.status}`);
  return response;
}

function refineAvatarAppearance(vrm) {
  const materials = new Set();
  vrm.scene.traverse((object) => {
    if (!object.isMesh) return;
    const objectMaterials = Array.isArray(object.material) ? object.material : [object.material];
    objectMaterials.forEach((material) => materials.add(material));

    const isLongHair = objectMaterials.some((material) => material?.name === 'Hair_00_HAIR');
    if (!isLongHair) return;
    const geometry = object.geometry;
    const position = geometry.attributes.position;
    const sourceIndex = geometry.index?.array ?? Uint32Array.from({ length: position.count }, (_, index) => index);
    const keptIndices = [];
    for (let index = 0; index < sourceIndex.length; index += 3) {
      const a = sourceIndex[index];
      const b = sourceIndex[index + 1];
      const c = sourceIndex[index + 2];
      const centerY = (position.getY(a) + position.getY(b) + position.getY(c)) / 3;
      const centerZ = (position.getZ(a) + position.getZ(b) + position.getZ(c)) / 3;
      const isChestFrontHair = centerY < 1.355 && centerZ > 0.005;
      if (!isChestFrontHair) keptIndices.push(a, b, c);
    }
    geometry.setIndex(keptIndices);

    for (let index = 0; index < position.count; index += 1) {
      const y = position.getY(index);
      const z = position.getZ(index);
      if (y < 1.35 && z < -0.05) {
        const lowerWeight = THREE.MathUtils.clamp((1.35 - y) / 0.3, 0, 1);
        position.setZ(index, z - 0.05 * lowerWeight);
      }
    }
    position.needsUpdate = true;
    geometry.computeBoundingBox();
    geometry.computeBoundingSphere();
  });

  for (const material of materials) {
    if (!material) continue;
    const name = material.name ?? '';
    if (name.includes('SKIN')) {
      material.color?.set(name.startsWith('Face_') ? '#f6cdb4' : '#efbea1');
      material.shadeColor?.set('#b97864');
      material.shadingToonyFactor = 0.28;
      material.shadingShiftFactor = 0.08;
    } else if (name.startsWith('Tops_')) {
      material.color?.set('#6382aa');
      material.shadeColor?.set('#263c5d');
      material.shadingToonyFactor = 0.38;
    } else if (name.startsWith('Bottoms_')) {
      material.color?.set('#2d3c55');
      material.shadeColor?.set('#151e30');
      material.shadingToonyFactor = 0.42;
    } else if (name.startsWith('Shoes_')) {
      material.color?.set('#202b3b');
      material.shadeColor?.set('#101620');
    } else if (name.includes('HAIR')) {
      material.shadeColor?.set('#443233');
      material.shadingToonyFactor = 0.35;
    }
    if ('giEqualizationFactor' in material) material.giEqualizationFactor = 0.3;
    material.needsUpdate = true;
  }
}

const BONE_PARENTS = {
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

const clamp01 = (value) => Math.min(1, Math.max(0, value));
const smoothstep = (value) => {
  const x = clamp01(value);
  return x * x * (3 - 2 * x);
};

function encodedAsset(path) {
  return String(path).split('/').map(encodeURIComponent).join('/');
}

class VrmMotionEngine {
  constructor(vrm) {
    this.vrm = vrm;
    this.clips = new Map();
    this.missingBones = new Set();
    this._restDirs = null;
    this._parents = BONE_PARENTS;
    this._neutralLocal = null;
    this._baseCache = new Map();
    this.bones = this._captureBones();
  }

  _captureBones() {
    const bones = new Map();
    const nodeNames = new Map();
    this.vrm.scene.updateWorldMatrix(true, true);
    const humanBones = this.vrm.humanoid?.humanBones ?? {};
    for (const name of Object.keys(humanBones)) {
      const node = this.vrm.humanoid.getNormalizedBoneNode(name);
      if (!node) continue;
      node.updateWorldMatrix(true, false);
      bones.set(name, {
        node,
        restLocal: node.quaternion.clone(),
        restWorld: node.getWorldQuaternion(new THREE.Quaternion()),
        restPos: node.getWorldPosition(new THREE.Vector3()),
      });
      nodeNames.set(node, name);
    }
    this.children = new Map();
    for (const [name, info] of bones) {
      let node = info.node.parent;
      while (node) {
        if (nodeNames.has(node)) {
          const parentName = nodeNames.get(node);
          const current = this.children.get(parentName);
          if (!current || /Middle/.test(name)) this.children.set(parentName, name);
          break;
        }
        node = node.parent;
      }
    }
    this._restDirCache = new Map();
    return bones;
  }

  _restDirection(boneName) {
    if (this._restDirCache.has(boneName)) return this._restDirCache.get(boneName);
    const info = this.bones.get(boneName);
    if (!info) return null;
    const childName = this.children.get(boneName);
    let direction = null;
    if (childName) {
      const child = this.bones.get(childName);
      direction = child.restPos.clone().sub(info.restPos).normalize();
    } else {
      const parentName = this._parents[boneName];
      const parentDirection = parentName ? this._restDirection(parentName) : null;
      direction = parentDirection ? parentDirection.clone() : null;
    }
    this._restDirCache.set(boneName, direction);
    return direction;
  }

  _parentRestWorld(boneName) {
    const parent = this._parents[boneName];
    const info = parent ? this.bones.get(parent) : null;
    return info ? info.restWorld : new THREE.Quaternion();
  }

  _signingBase(side) {
    if (!this._baseCache.has(side)) {
      const swing = new THREE.Quaternion().setFromAxisAngle(
        new THREE.Vector3(1, 0, 0), -THREE.MathUtils.degToRad(6),
      );
      const spread = new THREE.Quaternion().setFromAxisAngle(
        new THREE.Vector3(0, 0, 1), THREE.MathUtils.degToRad(6) * (side === 'left' ? 1 : -1),
      );
      this._baseCache.set(side, swing.multiply(spread).normalize());
    }
    return this._baseCache.get(side);
  }

  _armBaseRoot(boneName) {
    if (boneName === 'leftUpperArm') return this._signingBase('left');
    if (boneName === 'rightUpperArm') return this._signingBase('right');
    return null;
  }

  _alignment(boneName, actorRestDir) {
    if (!actorRestDir) return null;
    const modelRest = this._restDirection(boneName);
    if (!modelRest) return null;
    const from = new THREE.Vector3().fromArray(actorRestDir).normalize();
    if (from.lengthSq() === 0) return null;
    return new THREE.Quaternion().setFromUnitVectors(from, modelRest.clone().normalize());
  }

  _chainAlign(boneName) {
    const parentName = this._parents[boneName];
    const parentAlign = this._alignment(parentName, this._restDirs?.[parentName]);
    const align = this._alignment(boneName, this._restDirs?.[boneName]);
    return { parentAlign, invAlign: align ? align.clone().invert() : null };
  }

  async ensureClip(entry) {
    if (this.clips.has(entry.word)) return this.clips.get(entry.word);
    const response = await fetchAsset(encodedAsset(entry.file));
    if (!response.ok) throw new Error(`动作读取失败 ${response.status}`);
    const data = await response.json();
    this._parents = data.parents ?? BONE_PARENTS;
    if (!this._restDirs) this._restDirs = data.rest_dirs ?? null;
    this._restDirCache = new Map();
    const times = data.frames.map((frame) => frame.t);
    const tracks = new Map();

    for (const bone of data.bones) {
      const info = this.bones.get(bone);
      if (!info) {
        this.missingBones.add(bone);
        continue;
      }
      const parentRest = this._parentRestWorld(bone);
      const invParent = parentRest.clone().invert();
      const { parentAlign, invAlign } = this._chainAlign(bone);
      const values = data.frames.map((frame) => {
        const delta = new THREE.Quaternion().fromArray(frame.bones[bone]);
        if (parentAlign) delta.premultiply(parentAlign);
        if (invAlign) delta.multiply(invAlign);
        const base = this._armBaseRoot(bone);
        if (base) delta.premultiply(base);
        return invParent.clone().multiply(delta).multiply(parentRest).multiply(info.restLocal);
      });
      tracks.set(bone, { times, values });
    }

    const motion = {
      entry,
      duration: Number(data.duration ?? times.at(-1) ?? 0),
      body: data.body ?? { in: 0, out: Number(data.duration ?? times.at(-1) ?? 0) },
      tracks,
    };
    this.clips.set(entry.word, motion);
    if (!this._neutralLocal) this._computeNeutral();
    return motion;
  }

  _computeNeutral() {
    const neutral = new Map();
    for (const [name, info] of this.bones) {
      const { parentAlign, invAlign } = this._chainAlign(name);
      const target = new THREE.Quaternion();
      if (parentAlign) target.multiply(parentAlign);
      if (invAlign) target.multiply(invAlign);
      const base = this._armBaseRoot(name);
      if (base) target.premultiply(base);
      const parentRest = this._parentRestWorld(name);
      neutral.set(name, parentRest.clone().invert()
        .multiply(target)
        .multiply(parentRest)
        .multiply(info.restLocal));
    }
    this._neutralLocal = neutral;
  }

  applyNeutral() {
    if (!this._neutralLocal) return;
    for (const [name, info] of this.bones) {
      const target = this._neutralLocal.get(name);
      if (target) info.node.quaternion.copy(target);
    }
  }

  makeSequence(entries, rate = 1) {
    const safeRate = Math.max(0.5, Math.min(1.6, Number(rate) || 1));
    const segments = entries.map((entry, index) => {
      const motion = this.clips.get(entry.word);
      const first = index === 0;
      const last = index === entries.length - 1;
      const inTime = first ? 0 : Math.max(0, Number(motion.body?.in ?? 0));
      const outTime = last
        ? motion.duration
        : Math.min(motion.duration, Number(motion.body?.out ?? motion.duration));
      return {
        entry,
        motion,
        inTime,
        outTime: Math.max(inTime + 0.02, outTime),
        rate: safeRate,
        start: 0,
        duration: 0,
        fadeIn: first ? 0 : FADE_SECONDS,
        fadeOut: last ? 0 : FADE_SECONDS,
      };
    });
    segments.forEach((segment, index) => {
      segment.duration = (segment.outTime - segment.inTime) / safeRate;
      if (index > 0) {
        const previous = segments[index - 1];
        segment.start = previous.start + Math.max(0.04, previous.duration - FADE_SECONDS);
      }
    });
    return {
      segments,
      words: entries.map((entry) => entry.word),
      total: segments.length ? segments.at(-1).start + segments.at(-1).duration : 0,
    };
  }

  _sample(track, time) {
    const { times, values } = track;
    if (!values.length) return new THREE.Quaternion();
    if (time <= times[0]) return values[0].clone();
    if (time >= times.at(-1)) return values.at(-1).clone();
    let low = 0;
    let high = times.length - 1;
    while (low <= high) {
      const middle = (low + high) >> 1;
      if (times[middle] < time) low = middle + 1;
      else high = middle - 1;
    }
    const next = Math.min(times.length - 1, Math.max(1, low));
    const previous = next - 1;
    const span = Math.max(1e-6, times[next] - times[previous]);
    const alpha = clamp01((time - times[previous]) / span);
    return values[previous].clone().slerp(values[next], alpha);
  }

  applySequence(sequence, time) {
    this.applyNeutral();
    if (!sequence?.segments.length || !this._neutralLocal) return 0;
    const blended = new Map();
    let activeIndex = 0;

    sequence.segments.forEach((segment, index) => {
      const end = segment.start + segment.duration;
      if (time >= segment.start) activeIndex = index;
      if (time < segment.start || time > end) return;
      let weight = 1;
      if (segment.fadeIn > 0) weight *= smoothstep((time - segment.start) / segment.fadeIn);
      if (segment.fadeOut > 0) weight *= smoothstep((end - time) / segment.fadeOut);
      if (weight <= 0) return;
      const localTime = Math.min(
        segment.outTime,
        Math.max(segment.inTime, segment.inTime + (time - segment.start) * segment.rate),
      );
      for (const [bone, track] of segment.motion.tracks) {
        const sample = this._sample(track, localTime);
        const current = blended.get(bone);
        if (!current) {
          blended.set(bone, { quaternion: sample, weight });
        } else {
          const total = current.weight + weight;
          current.quaternion.slerp(sample, clamp01(weight / Math.max(total, 1e-6)));
          current.weight = total;
        }
      }
    });

    for (const [bone, value] of blended) {
      const info = this.bones.get(bone);
      const neutral = this._neutralLocal.get(bone);
      if (!info || !neutral) continue;
      info.node.quaternion.copy(neutral).slerp(value.quaternion, clamp01(value.weight));
    }
    return activeIndex;
  }
}

function frameModel(sceneState, mode = 'upper') {
  const { vrm, camera, controls } = sceneState;
  if (!vrm) return;
  vrm.scene.updateWorldMatrix(true, true);
  const box = new THREE.Box3().setFromObject(vrm.scene);
  const height = Math.max(0.1, box.max.y - box.min.y);
  const boneY = (name) => {
    const node = vrm.humanoid?.getNormalizedBoneNode?.(name);
    return node ? node.getWorldPosition(new THREE.Vector3()).y : null;
  };
  const hips = boneY('hips');
  const chest = boneY('chest');
  let bottom = box.min.y;
  let top = box.max.y;
  let halfWidth = 0.6;
  if (mode === 'upper') {
    bottom = hips === null ? box.min.y + height * 0.42 : hips - height * 0.08;
    halfWidth = 0.58;
  } else if (mode === 'closeup') {
    bottom = chest === null ? box.min.y + height * 0.64 : chest - 0.16;
    top = Math.min(box.max.y, (boneY('head') ?? box.max.y) + 0.12);
    halfWidth = 0.4;
  }
  const centerY = (top + bottom) / 2;
  const halfAngle = THREE.MathUtils.degToRad(camera.fov / 2);
  const distanceVertical = ((top - bottom) * 1.12 / 2) / Math.tan(halfAngle);
  const distanceHorizontal = halfWidth / (Math.tan(halfAngle) * Math.max(camera.aspect, 0.25));
  const distance = Math.max(distanceVertical, distanceHorizontal);
  controls.target.set(0, centerY, 0);
  camera.position.set(0, centerY + (top - bottom) * 0.035, distance);
  camera.near = 0.05;
  camera.far = 50;
  camera.updateProjectionMatrix();
  controls.update();
}

const DigitalHuman = forwardRef(function DigitalHuman({
  onReady,
  onPlan,
  onTimeUpdate,
  onPlayingChange,
  onStatus,
  dynamicBackground = true,
}, ref) {
  const containerRef = useRef(null);
  const engineRef = useRef(null);
  const clipsRef = useRef([]);
  const sequenceRef = useRef(null);
  const timeRef = useRef(0);
  const playingRef = useRef(false);
  const readyRef = useRef(null);
  const sceneStateRef = useRef(null);
  const dynamicRef = useRef(dynamicBackground);
  const callbacksRef = useRef({ onReady, onPlan, onTimeUpdate, onPlayingChange, onStatus });
  const [loading, setLoading] = useState(true);
  const [progress, setProgress] = useState(0);
  const [error, setError] = useState('');

  callbacksRef.current = { onReady, onPlan, onTimeUpdate, onPlayingChange, onStatus };
  dynamicRef.current = dynamicBackground;

  useImperativeHandle(ref, () => ({
    async play(tokens, rate = 1) {
      await readyRef.current;
      const engine = engineRef.current;
      const entries = tokens
        .map((token) => clipsRef.current.find((clip) => clip.word === token.word))
        .filter(Boolean);
      if (!entries.length) throw new Error('没有可播放的手语词');
      await Promise.all(entries.map((entry) => engine.ensureClip(entry)));
      const sequence = engine.makeSequence(entries, rate);
      sequenceRef.current = sequence;
      timeRef.current = 0;
      playingRef.current = true;
      engine.applySequence(sequence, 0);
      callbacksRef.current.onPlan?.(sequence);
      callbacksRef.current.onTimeUpdate?.({ time: 0, activeIndex: 0 });
      callbacksRef.current.onPlayingChange?.(true);
      return sequence;
    },
    pause() {
      if (!playingRef.current) return;
      playingRef.current = false;
      callbacksRef.current.onPlayingChange?.(false);
    },
    resume() {
      if (!sequenceRef.current || timeRef.current >= sequenceRef.current.total) return;
      playingRef.current = true;
      callbacksRef.current.onPlayingChange?.(true);
    },
    stop() {
      playingRef.current = false;
      timeRef.current = 0;
      engineRef.current?.applyNeutral();
      callbacksRef.current.onTimeUpdate?.({ time: 0, activeIndex: 0 });
      callbacksRef.current.onPlayingChange?.(false);
    },
    seek(time) {
      const sequence = sequenceRef.current;
      if (!sequence || !engineRef.current) return;
      const next = Math.max(0, Math.min(sequence.total, Number(time) || 0));
      timeRef.current = next;
      const activeIndex = engineRef.current.applySequence(sequence, next);
      callbacksRef.current.onTimeUpdate?.({ time: next, activeIndex });
    },
    resetCamera() {
      if (sceneStateRef.current) frameModel(sceneStateRef.current, 'upper');
    },
    closeup() {
      if (sceneStateRef.current) frameModel(sceneStateRef.current, 'closeup');
    },
  }), []);

  useEffect(() => {
    const container = containerRef.current;
    let disposed = false;
    let animationFrame = 0;
    const scene = new THREE.Scene();
    const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, powerPreference: 'high-performance' });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 0.95;
    renderer.setClearColor(0x000000, 0);
    container.appendChild(renderer.domElement);

    const camera = new THREE.PerspectiveCamera(30, 1, 0.05, 50);
    camera.position.set(0, 1.3, 2);
    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enablePan = false;
    controls.enableDamping = true;
    controls.dampingFactor = 0.07;
    controls.minDistance = 0.7;
    controls.maxDistance = 5;
    controls.target.set(0, 1.25, 0);

    scene.add(new THREE.HemisphereLight(0xe5eeff, 0x3c2d2a, 1.1));
    const key = new THREE.DirectionalLight(0xfff1e8, 1.8);
    key.position.set(2, 3, 3);
    scene.add(key);
    const rim = new THREE.DirectionalLight(0x6ea8fe, 1.1);
    rim.position.set(-2, 1.8, -2);
    scene.add(rim);
    const fill = new THREE.DirectionalLight(0x9b8cff, 0.45);
    fill.position.set(2, 1, -1);
    scene.add(fill);

    const grid = new THREE.GridHelper(5, 20, 0x31527a, 0x1a2b43);
    grid.material.transparent = true;
    grid.material.opacity = 0.26;
    scene.add(grid);
    const ring = new THREE.Mesh(
      new THREE.RingGeometry(0.5, 0.51, 96),
      new THREE.MeshBasicMaterial({ color: 0x78a9ff, transparent: true, opacity: 0.35, side: THREE.DoubleSide }),
    );
    ring.rotation.x = -Math.PI / 2;
    ring.position.y = 0.006;
    scene.add(ring);

    const particleCount = 140;
    const particlePositions = new Float32Array(particleCount * 3);
    for (let index = 0; index < particleCount; index += 1) {
      particlePositions[index * 3] = (Math.random() - 0.5) * 5;
      particlePositions[index * 3 + 1] = Math.random() * 2.7;
      particlePositions[index * 3 + 2] = (Math.random() - 0.5) * 3 - 0.5;
    }
    const particleGeometry = new THREE.BufferGeometry();
    particleGeometry.setAttribute('position', new THREE.BufferAttribute(particlePositions, 3));
    const particles = new THREE.Points(
      particleGeometry,
      new THREE.PointsMaterial({ color: 0x8ab4f8, size: 0.012, transparent: true, opacity: 0.35 }),
    );
    scene.add(particles);

    const sceneState = { scene, renderer, camera, controls, vrm: null };
    sceneStateRef.current = sceneState;
    const resize = () => {
      const width = Math.max(1, container.clientWidth);
      const height = Math.max(1, container.clientHeight);
      renderer.setSize(width, height, false);
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
    };
    const observer = new ResizeObserver(resize);
    observer.observe(container);
    resize();

    const loader = new GLTFLoader();
    loader.register((parser) => new VRMLoaderPlugin(parser));
    const loadModel = () => new Promise((resolve, reject) => {
      loader.load(
        MODEL_URL,
        resolve,
        (event) => {
          if (event.total) setProgress(Math.min(96, Math.round((event.loaded / event.total) * 100)));
        },
        () => {
          loader.load(
            FALLBACK_MODEL_URL,
            resolve,
            (event) => {
              if (event.total) setProgress(Math.min(96, Math.round((event.loaded / event.total) * 100)));
            },
            reject,
          );
        },
      );
    });

    const ready = (async () => {
      callbacksRef.current.onStatus?.({ state: 'loading', label: '模型加载中' });
      const [indexResponse, gltf] = await Promise.all([
        fetchAsset('motions/index.json'),
        loadModel(),
      ]);
      if (!indexResponse.ok) throw new Error('动作索引读取失败');
      const index = await indexResponse.json();
      if (disposed) return;
      clipsRef.current = index.clips ?? [];
      const vrm = gltf.userData.vrm;
      if (!vrm) throw new Error('VRM 模型不可用');
      try {
        if (vrm.meta?.metaVersion !== '1') VRMUtils.rotateVRM0(vrm);
      } catch {
        // VRM 1.0 无需旋转。
      }
      refineAvatarAppearance(vrm);
      VRMUtils.removeUnnecessaryVertices(gltf.scene);
      scene.add(vrm.scene);
      sceneState.vrm = vrm;
      const engine = new VrmMotionEngine(vrm);
      engineRef.current = engine;
      const initial = clipsRef.current.find((clip) => clip.word === '老师') ?? clipsRef.current[0];
      if (initial) await engine.ensureClip(initial);
      engine.applyNeutral();
      vrm.update(0);
      frameModel(sceneState, 'upper');
      setProgress(100);
      setLoading(false);
      callbacksRef.current.onReady?.(clipsRef.current);
      callbacksRef.current.onStatus?.({ state: 'ready', label: '系统就绪' });
    })().catch((loadError) => {
      if (disposed) return;
      console.error(loadError);
      setLoading(false);
      setError('数字人加载失败');
      callbacksRef.current.onStatus?.({ state: 'error', label: '连接异常' });
    });
    readyRef.current = ready;

    const clock = new THREE.Clock();
    let lastUiUpdate = 0;
    const animate = () => {
      animationFrame = requestAnimationFrame(animate);
      const delta = Math.min(clock.getDelta(), 0.06);
      const sequence = sequenceRef.current;
      const engine = engineRef.current;
      if (sequence && engine && playingRef.current) {
        timeRef.current += delta;
        if (timeRef.current >= sequence.total) {
          timeRef.current = sequence.total;
          playingRef.current = false;
          callbacksRef.current.onPlayingChange?.(false);
        }
        const activeIndex = engine.applySequence(sequence, timeRef.current);
        const now = performance.now();
        if (now - lastUiUpdate > 50 || !playingRef.current) {
          callbacksRef.current.onTimeUpdate?.({ time: timeRef.current, activeIndex });
          lastUiUpdate = now;
        }
      }
      if (dynamicRef.current) {
        particles.rotation.y += delta * 0.025;
        ring.rotation.z += delta * 0.08;
      }
      controls.update();
      if (sceneState.vrm) sceneState.vrm.update(delta);
      renderer.render(scene, camera);
    };
    animate();

    return () => {
      disposed = true;
      cancelAnimationFrame(animationFrame);
      observer.disconnect();
      controls.dispose();
      scene.traverse((object) => {
        object.geometry?.dispose?.();
        if (Array.isArray(object.material)) object.material.forEach((material) => material.dispose?.());
        else object.material?.dispose?.();
      });
      renderer.dispose();
      if (renderer.domElement.parentNode === container) container.removeChild(renderer.domElement);
      sceneStateRef.current = null;
      engineRef.current = null;
    };
  }, []);

  return (
    <div className="digital-human-canvas">
      <div ref={containerRef} className="canvas-mount" aria-label="VoxSign 三维手语数字人" />
      {loading && (
        <div className="canvas-state" role="status">
          <span className="loading-orbit" />
          <strong>VRM</strong>
          <span>{progress}%</span>
        </div>
      )}
      {error && (
        <div className="canvas-state" role="alert">
          <strong>{error}</strong>
          <button type="button" onClick={() => window.location.reload()}>重新加载</button>
        </div>
      )}
    </div>
  );
});

export default DigitalHuman;
