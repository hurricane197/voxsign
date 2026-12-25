# VoxSign · 动作管线（M1 单动作 + M2 动作库与拼接 + M3 语言层 + M4 语音接入）

把一段手语录像变成数字人能播的骨骼旋转片段。这是 TASKS.md 里 M1 的任务 1.2 / 1.3，
M2 的任务 2.1 在它上面加了三件事：**80 词词表与术语打法约定**（`words.py`）、
**整套占位动作库**（`build_clips.py --library`）、**逐词质检流水线**（`--raw` 时自动打回重录）。
产物直接喂给 `../voxsign-web/`（任务 1.4 与 2.2）。

M3 在这条管线前面接了一段**语言层**（`gloss_lexicon.py` / `gloss.py` / `llm_gloss.py`）：
中文句子 -> gloss 序列。它和动作管线**不共享运行时**：M3 纯标准库，系统 python 就能跑，
不用装 mediapipe 那一套。

M4 又在最前面接了一段**语音层**（`asr.py` / `e2e.py` / `server.py`）：音频 -> 文本 -> gloss -> 查表 -> 排队。
它同样不依赖动作管线；默认的**离线回放后端**只用标准库，所以"没有麦克风、没装 funasr"的机器
也能把整条链路跑通并验收（真模型是装好即用，前端一行都不用改）。

```
pipeline/
  voxsign_math.py    四元数 / 坐标系换算（全管线共用，踩过的坑都写在注释里）
  synth_signs.py     占位动作生成器：没有真人素材时也能把链路跑通（**不是手语**）
  words.py           M2 词表：80 词（60 常用词 + 20 学科术语）+ 术语打法约定表
  extract.py         真人录像 -> MediaPipe 关键点 + 手部检出率质检
  retarget.py        关键点 -> 每根骨骼的旋转片段（本项目技术含量最高的一步）
  build_clips.py     一条命令串起"素材 -> 关键点 -> 质检 -> 片段 -> Web 端词典"
  verify_clips.py    片段自检：结构 / 保真 / 语义 / 区分度
  check_all.py       一条命令跑完上面全部（含 80 词库、extract 冒烟测试、M3 语言层自检与回归）
  gloss_lexicon.py   M3 词表与匹配：AC 自动机 + 最大正向匹配 + 小表（虚词 / 别名 / 姓氏 / 数字）
  gloss.py           M3 语言层主流程：中文句子 -> gloss JSON（规则引擎，离线可复现）
  llm_gloss.py       M3 LLM 兜底：固定 prompt + 严格 schema 校验 + 失败一定退回规则引擎
  verify_gloss.py    M3 语言层自检：词表一致 / AC 对拍 / Web display 往返 / 手指字母 / LLM 回退
  eval_gloss.py      M3 回归测试：30 句固定演示句 + 12 句现场自由说，算 gloss 正确率
  eval_set.json      M3 回归测试集（中文 -> 标准 gloss 对照、期望的未登录词与手指字母）
  asr.py             M4 任务 4.1：FunASR 热词 + 非流式/流式两个后端 + 离线回放后端（纯标准库）
  e2e.py             M4 任务 4.2/4.3：端到端会话（ASR -> gloss -> 查表 -> 排队）+ 延迟预算与降级规则
  server.py          M4 任务 4.2：FastAPI + WebSocket 服务（/ws/session、/health、/api/script）
  asr_demo.json      M4 现场演示 10 句（模拟转写 + 期望 gloss，端到端验收与网页演示共用这份稿子）
  verify_asr.py      M4 任务 4.1 自检：热词 / 两种模式 / 流式单调 / 报错路径 / PCM 工具
  verify_e2e.py      M4 任务 4.2/4.3 自检：正确率 / 降级 / 预取 / 延迟预算 / 真 WebSocket 往返
  hanzi_initials.json M3 声母表（汉字 -> 拼音首字母，离线生成，重新生成的命令见模块 docstring）
  keypoints/         中间产物（*.kp.json 关键点、*.truth.json 合成真值）
  review/            逐词质检明细（build_clips.py --raw 产出，打回重录的也留档）
  reports/           自检报告 JSON
  raw/               真人录像（见 raw/README.md 的录制规范）
```

## 快速开始

```powershell
# 1) 装一个独立虚拟环境（只给 MediaPipe 用，别装全局——原因见 requirements.txt）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2) 一条命令自检（合成占位动作 -> 片段 -> 自检 -> extract 冒烟测试 -> M3 语言层自检与回归）
.\.venv\Scripts\python.exe check_all.py

# 3) 浏览器侧验收
cd ..\voxsign-web ; node verify-m1.mjs
cd ..\voxsign-web ; node verify-m2.mjs
cd ..\voxsign-web ; npm run verify:m4     # M4：语音通道（自己起 vite + 自己起 python 后端）

# 4) 语言层（M3）：纯标准库，用哪个 python 都行
python verify_gloss.py ; python eval_gloss.py

# 5) 语音层（M4）：回放后端（不需要麦克风/模型）；第 2 条要 fastapi + uvicorn
python verify_asr.py ; python verify_e2e.py

# 6) 现场用：起后端，然后打开网页按「离线回放 10 句」或「开麦说一句」
python server.py --asr replay          # 装上 funasr 之后 --asr auto 就是真模型
```

## 两条素材入口

| 入口 | 命令 | 用途 |
|---|---|---|
| 真人录像 | `python build_clips.py --raw raw` | 正式素材。文件名即词名，见 `raw/README.md` |
| 合成占位 | `python build_clips.py --synth` | 没有素材时验证链路。5 个形状差异明显的假手势，**不是手语** |
| 80 词占位库 | `python build_clips.py --library` | M2：按 `words.py` 的 80 词表生成整套占位动作（前 5 个仍是手写动作） |

三种入口输出的片段格式完全一样，所以**素材到位后 Web 端一行都不用改**。

## M2 任务 2.1：80 词表与术语打法约定

```powershell
.\.venv\Scripts\python.exe words.py                    # 词表概况（80 词）与 gloss 检查
.\.venv\Scripts\python.exe words.py --markdown ..\docs\学科术语手语打法约定表.md
```

* 词表 = 60 个课堂高频常用词 + 20 个学科术语（术语是项目的特色，也是答辩亮点）；
* 术语没有国标打法，得跟特教老师/手语社同学**逐条约定**，约定过程记进约定表——
  **那张表本身就是项目成果**，改打法要升版本号并重录（片段是照它录的）；
* 质检闸门：`--raw` 时每个词都算手部检出率，低于 `--min-coverage`（默认 90%）
  **不产出片段、直接判"打回重录"**，汇总写到 `reports/library-qc.json`，逐词明细在 `review/<词>.json`。

## M2 任务 2.2：拼接需要的两样东西

拼接引擎在 Web 端（`../voxsign-web/src/motionPlayer.js` 的 `buildSequence`），
管线这边只需要保证片段里带两样信息：

1. **`body`：动作主体窗口。** `{"in": 0.07, "out": 1.23}`（秒），拼接时只播这一段，
   前面那点静止 pad 和"缓慢回位"的收势落进交叉淡化区，两段之间才不会"顿一下"。
2. **`rest_dirs`：真人静止时的骨骼朝向。** 播放端靠它做一次 T-pose 对齐（M1 就在用）。

```json
"body": { "in": 0.0667, "out": 1.4 }
```

**为什么裁切不看"逐帧角速度"**：动作的起手/收势是缓入缓出的，前几帧几乎不动，
角速度阈值会把这段真动作误判成静止帧切掉，片段就从"动作半途"开始——
实测剪出来的第一帧离静止姿势差 33 度，接缝处自然一顶一顶的。
现在改用**离静止姿势的偏离量**（`body_window()`），静止段偏离恒为 0，缓入段单调涨上去。

## M3 任务 3.1–3.3：中文 -> gloss（语言层）

```powershell
python gloss.py "老师昨天讲的这个定理我没听懂"   # 规则引擎，打印 JSON
python gloss.py "老师用PPT讲定理" --llm          # 走 LLM 兜底（没配 key 会自动退回规则引擎）
python llm_gloss.py --print-prompt "任意一句"    # 只看 prompt，不花钱
python verify_gloss.py ; python eval_gloss.py    # 自检 + 回归测试
```

**一句话 -> gloss 走这五步**（坑都写在 `gloss.py` / `gloss_lexicon.py` 的 docstring 里）：

| 步 | 做什么 | 例子 |
|---|---|---|
| 归一化 | 全角转半角、标点当空格、同义归一化到词表内 | `上午`->`早上`、`没听懂`->`不懂` |
| 匹配 | 词表 + 别名合成**一个** AC 自动机，最大正向匹配（leftmost-longest） | `我们一起` 不切成 `我`+`们` |
| 未登录 | 可删成分丢掉；拉丁/数字串、姓氏单字、`小/老 + 字` 走手指字母；其余记进 `not_in_library` | `老师用PPT讲定理` -> 指拼 `PPT` |
| 语序 | 主语保留句首，时间词提到主语之后、其余成分之前 | `我昨天没有写作业` -> `我 昨天 没有 写 作业` |
| 语气 | 疑问 / 否定 / 程度 -> `non_manual`，index 是**覆盖区间的起点词** | `太…了` 触发 `strong`，落在被修饰的形容词上 |

**两条不能破的底线**（也是自检查得最狠的两条）：

1. **gloss 里的词必须能打出动作**：别名只能归到 80 词表内；模型返回词表外的词一律判失败。
2. **词表外的词不许静默丢**：全部进 `not_in_library`，由 M4 交给 LLM 或术语表。回归集里那
   12 句"现场自由说"就是专门盯这一条的。

**输出 JSON** 固定四个键（与 TASKS.md 3.2 一致），另外多三个回归用的字段——`display` 是 Web 端
gloss 输入框直接能吃的格式，`not_in_library` 是未登录词，`dropped` 是删掉的虚词：

```json
{"gloss": ["老师", "昨天", "讲", "定理", "我", "不懂"],
 "non_manual": [{"index": 5, "type": "negation"}],
 "spatial": {"老师": "左上", "我": "右上"},
 "fingerspell": [],
 "not_in_library": [], "dropped": ["的", "这个"],
 "display": "老师 昨天 讲 定理 我 [否定] 不懂", "engine": "rules"}
```

这个 `display` 与 Web 端 `src/main.js` 的 `parseGloss` 是**同一种语法**（`[疑问]` 写在它要覆盖的
起始词前面），`verify_gloss.py` 里有一份等价实现专门做往返校验——免得语言层说的和网页读到的不是一回事。

**手指字母**用离线生成的声母表 `hanzi_initials.json`（汉字 -> 拼音首字母），所以 M3 不需要 pypinyin；
表里没有的字会进 `unknown_chars`，不是静默给个错答案。

**已知缺口**（写下来，免得后面有人以为它能干）：

- 词表外的词里**含**词表词时，最大正向匹配会把词表词切出来：`图书馆` -> `书` + 未登录 `图`/`馆`。
  整词改写要靠 LLM 那条路（它看整句）。
- 复句（`谢谢老师，我明天来`）的语序规则没做：时间词会提到整句最前，越过了第一个分句。
- 两字以上的人名（`张三`）不猜，进 `not_in_library`；`spatial` 只按"先提到的人占自己左侧"填，
  **待特教老师确认**。

## 文件格式

关键点（`keypoints/<词>.kp.json`，extract.py 与 synth_signs.py 同构）：

```json
{ "word": "谢谢", "source": "video:raw/谢谢.mp4", "fps": 30.0, "size": [1280, 720],
  "frames": [ { "pose": [[x,y,z]|null] x 33, "lh": [...] x 21, "rh": [...] x 21 } ] }
```

x, y 按画面宽/高归一化，z 与 x 同尺度，缺失填 null（**不要填 0**，0 是合法坐标）。

片段（`../voxsign-web/public/motions/<词>.json`）：

```json
{ "word": "谢谢", "space": "three-delta-local", "fps": 30, "duration": 1.63,
  "parents": { "leftIndexProximal": "leftHand", "...": "..." },
  "rest_dirs": { "leftIndexProximal": [x, y, z] },
  "frames": [ { "t": 0.0, "bones": { "leftIndexProximal": [x, y, z, w] } } ] }
```

space = `three-delta-local`：四元数是**相对静止姿态的局部差值**，坐标系是 three.js（x 右 / y 上 / z 朝观察者）。
rest_dirs 是真人静止时每根骨骼的朝向：数字人是 T-pose，和录像里的自然站姿不一样，
播放端要用它做一次"静止姿势对齐"（见 `../voxsign-web/src/motionPlayer.js`）。

## 实现要点（这几条都是踩过坑才写对的）

1. **坐标系换算只对"点"做一次。** 在 `landmarks_metric()` 里把 (x, y, z) 变成
   (x·aspect, -y, -z·aspect)；由点算出的方向、由方向算出的旋转，就天然在 three.js 坐标系里。
   如果对点做一次、对旋转又共轭一次，等于把轴翻两次——静止时看不出来，一动就整体偏 180 度。
   M1 的保真自检就是这么抓出来的：误差从 0 度变成 100 多度，而且静止帧偏偏是准的。
2. **别用"静止方向 → 当前方向"的全局最小旋转。** 手指握拳时那个夹角会逼近 180 度，
   正反方向无法区分，结果逐帧翻转（实测跳变 100 度/帧，手指抽搐）。
   改成自根向下递推的**父坐标系增量旋转**：夹角上限就是关节自身的弯曲量，永远不会撞上 180 度。
3. **aspect 必须补。** MediaPipe 的 x 按画面宽归一化、y 按画面高归一化；16:9 下不补，
   竖直方向的方向向量会被压掉近一半。
4. **平滑是"去抖动"和"保真"的取舍。** 合成素材干净，默认关掉（开着反而滞后 20–30 度）；
   真人录像有逐帧抖动，用 3 帧窗口压一下。
5. **质检写在流程里，不靠人眼抽查。** 手部检出率低于 90% 直接判"打回重录"（返回码 2）。
6. **静止参考取录像开头那 0.5 秒静帧**，所以"差值旋转为零"就等于"数字人保持自己的静止姿势"，
   不需要手工标定 T-pose；录像首尾的静帧同时也是自动裁切动作主体的依据。
7. **裁切与拼接都按"离静止姿势多远"来判，不按角速度**（见上：缓入缓出的动作会被角速度
   阈值切掉开头）。这条是 M2 扩库到 80 词之后才暴露的。
8. **区分度按"峰值姿势"比，不按"平均姿势"比。** 手语里同一位置、不同运动是常态，
   一上一下两个动作的平均姿势几乎重合（实测 8.9 度），但峰值姿势差 27 度——
   拿平均姿势当门槛，80 词的库会被误判成"动作长得一样"。

## 自检报告（证据）

| 文件 | 内容 |
|---|---|
| `reports/clip-report.json` | M1 的 5 个片段：帧数/时长/最大动作量/保真误差/语义秩相关/两两区分度 |
| `reports/library-report.json` | M2 的 80 词库：同上 + 峰值姿势与 `body` 窗口的合法性（`check_all.py` 的第 5 步） |
| `reports/library-qc.json` | 真人素材的逐词质检汇总（通过/打回重录） |
| `reports/robust-report.json` | 加上关键点抖动（0.0004）和 5% 手部整帧漏检后的同项指标 |
| `reports/gloss-report.json` | M3 自检：词表一致性 / AC 对拍（242 条）/ Web display 往返 / 手指字母 / LLM 回退 / prompt |
| `reports/m3-report.json`（存档 `../docs/m3-gloss-report.json`） | M3 回归：30 句固定演示句的逐句 gloss 正确率 + 12 句自由说的未登录词定位 |
| `reports/asr-report.json`（存档 `../docs/m4-asr-report.json`） | M4 ASR 自检：热词表 / 真后端传参 / 流式单调 / 热词救回 8 个术语 / 报错路径 / PCM 工具 |
| `reports/e2e-report.json`（存档 `../docs/m4-e2e-report.json`） | M4 端到端自检：10 句逐句表（开/关热词）/ 只字幕降级 / 预取覆盖 / 超时降级 / 延迟预算（含慢 3.5s 的降级）/ 真 WebSocket 往返 |

默认判定口径：保真平均角误差 <5 度、p90 <12 度（80 词库实测 ≤0.12 度）；
两两**峰值姿势**差异 >15 度（80 词库实测最小 26.5 度）。
抖动+漏检压力测试下保真仍在 2.3 度以内，说明补齐漏帧和平滑这两步是有效的。

## M1 还没做完的部分

**真人盲测。** 自动化只能证明"动作确实发生了、5 个动作互不相同、结束回到静止姿势"，
证明不了"动作像不像那个词"——那必须让完全不懂手语的人来猜（界面上的"盲测模式"）。
现在的 5 个片段是**合成占位素材**，所以盲测要在换上真人录像后重做：

```powershell
# 录好 raw/*.mp4 之后
python build_clips.py --raw raw
cd ..\voxsign-web ; node verify-m1.mjs    # 结构/驱动是否正常
# 然后当面找人做盲测，导出 JSON 存到 voxsign-web/docs/
```

## M2 还没做完的部分

**真人素材。** M2 的动作库、拼接引擎、非手部通道都已经能跑、也有自动化验收，
但库里 80 个词目前全是**合成占位动作**（不是手语），原因只有一个：还没有真人录像。
素材到位后的顺序是：

1. 按 `raw/README.md` 的规范录词（一次 20 个，录完立刻跑 `build_clips.py --raw raw`，
   让质检闸门把漏检的挑出来）；
2. 日常跑 `python check_all.py` + `node verify-m1.mjs` + `node verify-m2.mjs`，
   确认换素材没有把结构/保真/拼接弄坏；
3. 找不懂手语的同学做盲测（`voxsign-web` 界面的"盲测模式"），导出 JSON 存 `docs/`。

## M3 还没做完的部分

**LLM 那条路还没接过真 key。** 默认路径是规则引擎（离线、可复现，固定演示句 30/30）；
`llm_gloss.py` 的调用、schema 校验、失败回退都用假 backend 验过（`verify_gloss.py` 的
"LLM 兜底与回退"），但**没有用真模型跑过**。现场演示前要么配 `VOXSIGN_LLM_KEY` 跑一次
`python eval_gloss.py --engine llm`，要么明确只讲固定句。

**指拼动作片段还没有。** `fingerspell` 只产出字母 / 数字序列；数字人要真的拼出来，
还得给 26 个字母和数字补动作片段（和 M5 的术语词表后台一起做）。

**语序规则只覆盖"固定演示句 + 短句"。** 现场的复句、从句、复杂时间关系应该走 LLM 兜底
（`python gloss.py --llm`），规则引擎负责快速、可复现的那一半。

## M4 还没做完的部分

**1) 真模型没跑过。** 本机没装 funasr，`verify_asr.py` 里"真后端送热词"那一项是用**假 funasr 模块**
验的（断言 `generate()` 运行时收到的 `hotword` / `chunk_size` / 左右看窗口），链路是通的，
但**没听过真模型吐出来的中文**。演示前必做：

```powershell
pip install funasr                       # 首次运行会联网下 paraformer-zh / paraformer-zh-streaming
python asr.py --wav raw/某句.wav          # 先跑非流式的整句，确认识别与热词都对
python asr.py --wav raw/某句.wav --mode offline
python server.py --asr funasr            # 起步：--asr auto 装了 funasr 就自动走真模型
```

**2) 真麦克风没试过。** `asr_demo.json` 里的转写是**模拟**的（按 Paraformer 的已知错误模式写死），
10 句端到端 9/10 这个数字是用它跑出来的。真录音到位后，把 `asr.final` 换成真转写再跑
`python verify_e2e.py` —— **判据（8/10）不变，数字会变**。

**3) 指拼（手指字母）还没有动作片段。** `fingerspell` 只产出字母序列（PPT、人名走这条），
数字人还打不出来——26 个字母 + 10 个数字的片段要和 M5 的术语词表后台一起补。

**4) 置信度是"代理指标"。** FunASR 的 paraformer 不返回逐句置信度，M4 用**词表命中字数比**代理
（详见 `../docs/M4-语音接入与端到端口径.md`）。换模型（带 score 输出）之后应当换成真分数，
并把 `confidence_source` 从 `lexical` 变回 `asr`——这个字段已经在消息里留好了。
