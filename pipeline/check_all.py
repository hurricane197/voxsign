"""一条命令跑完管线的自检（管线侧，M1 + M2 + M3 + M4）。

    python check_all.py

依次做十四件事：

1. 合成 M1 的 5 个占位动作 -> 关键点；
2. 跑重定向，生成 Web 端片段 + index.json；
3. 自检片段（结构 / 保真 / 语义 / 区分度）——M1 的 5 个词；
4. 按 words.py 的 80 词表生成整套占位动作（M2 任务 2.1），重建 index.json；
5. 对 80 词库再自检一遍，报告写到 ``reports/library-report.json``；
6. 用一小段假视频跑 extract.py，确认 MediaPipe 那一段的管线通、质检闸门会拦人。
7. 语言层（M3）自检：词表一致性 / AC 对拍 / Web display 往返 / 手指字母 / LLM 兜底与回退；
8. 语言层回归：30 句固定演示句的 gloss 正确率必须 >= 0.85，另报 12 句"现场自由说"。
9. 语音层（M4 任务 4.1）自检：热词表 / 真后端收到的参数 / 流式中间结果单调 / 热词救回多少术语 /
   缺 funasr 与采样率不匹配时的报错 / PCM 工具；
10. 端到端（M4 任务 4.2 / 4.3）自检：10 句正确率（开热词 vs 关热词）/ 低置信度只上字幕 / 中间结果预取 /
    超时与"ASR 太慢"的降级 / 延迟预算 / 前后端同一张动作库表 / 真 WebSocket 往返。
    （最后一项要 fastapi + uvicorn + websockets，没装就自动跳过并留一条说明，不会让整条自检挂掉。）
11. 产品化（M5 任务 5.2 / 5.3 / 5.4）自检：术语后台的读写与《约定表》重写 / 片段上传的校验 /
    课前预生成与缓存 / **课中命中缓存**（与实时通道对照）/ 3 分钟演示脚本的五个台阶。
12. 指拼动作（M6 任务 6.3）：生成 36 段 ``FS_*`` 并重建 index.json；
13. 手势自检（M5 追加 + M6 修正）：速度 / 抖动 / 保持段 / 手型判对率；
14. 指拼自检（M6 任务 6.3）：结构 / 同组区分度 / queue 里真的出现 ``FS_*``。

M3 这两步是**纯标准库**（不需要 mediapipe），单独跑也行::

    python verify_gloss.py && python eval_gloss.py

M4 这两步同样不碰 mediapipe，单独跑也行::

    python verify_asr.py && python verify_e2e.py

M5 这一步也需要 fastapi（要读 ``server.api_demo_script`` 那条路），单独跑::

    python verify_m5.py

浏览器侧还有四道独立的验收（要求片段真的驱动了数字人）::

    cd ../voxsign-web && node verify-m1.mjs
    cd ../voxsign-web && node verify-m2.mjs
    cd ../voxsign-web && node verify-m4.mjs   # M4：字幕流 / 排队播放 / 延迟面板（要 fastapi）
    cd ../voxsign-web && node verify-m5.mjs   # M5：双通道界面 / 术语后台 / 课前缓存 / 演示排练
"""

from __future__ import annotations

import subprocess
import sys
import os
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
PY = sys.executable
# 让子进程按 UTF-8 输出，父进程才能稳定解码（否则中途会因 GBK/UTF-8 混用报 UnicodeDecodeError）
ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}


def run(title, args, expect_code=0):
    print(f"\n=== {title} ===> {' '.join(str(a) for a in args)}")
    proc = subprocess.run([PY, *[str(a) for a in args]], cwd=HERE, capture_output=True, env=ENV)
    stdout = (proc.stdout or b"").decode("utf-8", "replace")
    stderr = (proc.stderr or b"").decode("utf-8", "replace")
    tail = stdout.strip().splitlines()[-6:]
    for line in tail:
        print("   ", line)
    if proc.returncode != expect_code:
        print(stderr.strip()[-1500:])
        raise SystemExit(f"{title} 失败，退出码 {proc.returncode}（期望 {expect_code}）")
    return proc


def make_dummy_video(path):
    """造一段"没有人"的视频，只用来验证 extract.py 的管线与质检闸门。"""
    import cv2

    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 30.0, (320, 240))
    for i in range(24):
        frame = np.zeros((240, 320, 3), dtype=np.uint8)
        cv2.rectangle(frame, (20 + i * 8, 80), (60 + i * 8, 160), (60, 160, 220), -1)
        writer.write(frame)
    writer.release()


def main():
    run("1/14 合成占位动作（M1 的 5 个词）", ["synth_signs.py", "--out", "keypoints"])
    run("2/14 重定向并生成片段", ["build_clips.py", "--synth", "--keypoints", "keypoints"])
    run("3/14 片段自检（M1 的 5 个词）", ["verify_clips.py", "--keypoints", "keypoints"])
    run("4/14 生成 80 词占位库（M2 任务 2.1）", ["build_clips.py", "--library", "--keypoints", "keypoints"])
    run("5/14 片段自检（80 词库）", ["verify_clips.py", "--keypoints", "keypoints", "--report", "reports/library-report.json"])

    tmp = HERE / "tmp-smoke"
    tmp.mkdir(exist_ok=True)
    video = tmp / "no-person.mp4"
    make_dummy_video(video)
    print("\n=== 6/14 extract.py 冒烟测试（会故意触发质检不通过）===")
    proc = subprocess.run(
        [PY, "extract.py", str(video), "--out", str(tmp)],
        cwd=HERE,
        capture_output=True,
        env=ENV,
    )
    stdout = (proc.stdout or b"").decode("utf-8", "replace")
    stderr = (proc.stderr or b"").decode("utf-8", "replace")
    print("   ", stdout.strip().replace("\n", "\n    "))
    if proc.returncode != 2:
        print(stderr.strip()[-1500:])
        raise SystemExit(f"extract.py 期望因手部检出率过低返回 2，实际 {proc.returncode}")
    kp = tmp / "no-person.kp.json"
    if not kp.exists():
        raise SystemExit("extract.py 没有产出关键点 JSON")
    print("   QC 闸门生效（返回码 2）且关键点 JSON 已产出 ->", kp.name)

    run("7/14 语言层自检（M3 任务 3.1/3.2）", ["verify_gloss.py"])
    run("8/14 语言层回归测试（M3 任务 3.3，30 句 >= 0.85）", ["eval_gloss.py"])
    run("9/14 语音层自检（M4 任务 4.1）", ["verify_asr.py"])
    run("10/14 端到端自检（M4 任务 4.2/4.3）", ["verify_e2e.py"])
    run("11/14 产品化自检（M5 任务 5.2/5.3/5.4：术语后台 / 课前预生成 / 演示脚本）", ["verify_m5.py"])
    run("12/14 指拼动作（M6 任务 6.3：生成 36 段 FS_* 并重建索引）", ["fingerspell.py", "--index"])
    run("13/14 手势自检（M5 追加 + M6 修正：速度 / 抖动 / 保持段 / 手型判对率）", ["verify_gestures.py"])
    run("14/14 指拼自检（M6 任务 6.3：结构 / 同组区分度 / queue 里真的出现 FS_*）", ["verify_fingerspell.py"])

    print("\n管线侧自检全部通过。浏览器侧请再跑:")
    print("  cd ../voxsign-web && node verify-m1.mjs   # M1：5 个词真的驱动了数字人")
    print("  cd ../voxsign-web && node verify-m2.mjs   # M2：80 词库 + 拼接引擎 + 非手部通道")
    print("  cd ../voxsign-web && node verify-m4.mjs   # M4：字幕流 + 排队播放 + 延迟面板")
    print("  cd ../voxsign-web && node verify-m5.mjs   # M5：双通道界面 + 术语后台 + 课前缓存 + 演示排练")
    print("  cd ../voxsign-web && node verify-arms.mjs # M6：手臂 / 骨链（静止方向 / 动作方向 / 手在画面里）")
    print("  cd ../voxsign-web && node verify-m6.mjs   # M6：指拼（真后端 /api/say）+ 整节课视频产物")


if __name__ == "__main__":
    main()
