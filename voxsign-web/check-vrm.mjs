import fs from 'node:fs';
const buf = fs.readFileSync('public/models/avatar.vrm');
if (buf.readUInt32LE(0) !== 0x46546C67) throw new Error('不是 GLB/VRM 文件');
let off = 12, json = null;
while (off < buf.length) {
  const len = buf.readUInt32LE(off), type = buf.readUInt32LE(off + 4);
  if (type === 0x4E4F534A) { json = JSON.parse(buf.subarray(off + 8, off + 8 + len).toString('utf8')); break; }
  off += 8 + len + ((4 - (len % 4)) % 4);
}
const ext = json.extensions ?? {};
const spec = ext.VRMC_vrm ? 'VRM 1.0' : (ext.VRM ? 'VRM 0.x' : '未知');
const hb = ext.VRMC_vrm?.humanoid?.humanBones ?? ext.VRM?.humanoid?.humanBones ?? {};
const bones = Object.keys(hb);
console.log('规范:', spec, '| 版本:', ext.VRMC_vrm?.specVersion ?? '-');
console.log('humanoid 骨骼总数:', bones.length);
const fingers = bones.filter(b => /Thumb|Index|Middle|Ring|Little/i.test(b));
console.log('手指骨骼数:', fingers.length);
console.log('手指:', fingers.join(', '));
console.log('躯干/四肢:', bones.filter(b => !/Thumb|Index|Middle|Ring|Little/i.test(b)).join(', '));
console.log('表情(expressions):', Object.keys(ext.VRMC_vrm?.expressions?.preset ?? {}).join(', '));
console.log('网格数:', (json.meshes ?? []).length, '| 节点数:', (json.nodes ?? []).length);
