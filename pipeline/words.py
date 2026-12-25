"""M2 任务 2.1 的词表：80 个手语词（60 常用词 + 20 学科术语）。

词表是**动作库的清单**，也是评测集的标注依据（M3 的词表匹配直接读它）。
来源：``《国家通用手语常用词表》`` 的高频词 + 课堂用学科术语（术语是项目的特色与答辩亮点）。

两个产物
--------
* ``WORDS``：机器可读的词表（build_clips.py 用它决定要建哪些动作）；
* ``TERM_CONVENTIONS``：20 个术语的**打法约定**——术语没有国家标准打法，得跟特教老师 /
  手语社同学约定（手指字母 + 描述性手势），把约定过程记成表。
  ``python words.py --markdown ../docs/学科术语手语打法约定表.md`` 生成这份表。
  **这份表本身就是项目成果**（TASKS.md 任务 2.1），答辩时要能拿得出来，并附约定人的签名。

用法::

    python words.py                                  # 打印词表概况
    python words.py --json words.json                # 导出机器可读词表
    python words.py --markdown ../docs/学科术语手语打法约定表.md
    python words.py --gloss 老师 今天 上课 说 问题   # 检查一句话里的词在不在库里
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

# ---------------------------------------------------------------- 60 个常用词
COMMON = [
    "你", "我", "他", "我们", "老师", "同学", "学生", "学校", "教室", "上课",
    "下课", "问题", "答案", "作业", "考试", "书", "讲", "黑板", "时间", "今天",
    "明天", "昨天", "现在", "早上", "下午", "知道", "懂", "不懂", "听", "说",
    "看", "写", "学习", "想", "要", "有", "没有", "好", "对", "错",
    "多", "少", "大", "小", "快", "慢", "开始", "结束", "帮助", "谢谢",
    "对不起", "再见", "请", "可以", "不能", "为什么", "什么", "哪里", "怎么", "一起",
]

# ---------------------------------------------------------------- 20 个学科术语
TERMS = [
    "定理", "函数", "方程", "导数", "积分",
    "矩阵", "向量", "概率", "集合", "数列",
    "电路", "电压", "电阻", "电流", "分子",
    "原子", "细胞", "重力", "加速度", "化学反应",
]

# 术语打法约定：手指字母（指拼）+ 描述性手势。定稿前要逐条与特教老师确认并签字。
TERM_CONVENTIONS = [
    ("定理", "D L", "左手掌心向上当“纸面”，右手食指在左掌上画一条线，再双手向两侧摊开表示“成立”"),
    ("函数", "H S", "左手摊平，右手从左手掌心向外画一条曲线，表示“输入对应到输出”"),
    ("方程", "F C", "双手掌心相对、中间留空，再各自向外一推表示等号两侧"),
    ("导数", "D S", "右手食指先向下点一下，再向右上方划出切线"),
    ("积分", "J F", "右手食指向下弯成钩，自左向右连续划过左手掌（表示“累积”）"),
    ("矩阵", "J Z", "双手指尖相对，先横向排开，再纵向排开，表示行列"),
    ("向量", "X L", "右手食指由一点出发直向前推，表示有方向的量"),
    ("概率", "G L", "右手五指张开在胸前晃两下，再伸出食指表示“可能有多少”"),
    ("集合", "J H", "双手从两侧向中间合拢成圈"),
    ("数列", "S L", "右手食指点三下、逐点向右上移动，表示一串有序的数"),
    ("电路", "D L", "双手食指相对连成一条折线，再在中间断开一下（表示开关）"),
    ("电压", "D Y", "左手当“表”，右手食指在左掌上方上下压两下"),
    ("电阻", "D Z", "右手食指与中指并拢，横向划过左掌并轻轻顶住（表示阻碍）"),
    ("电流", "D L", "右手食指沿左手掌向前推出一条连续直线"),
    ("分子", "F Z", "两手拇指食指捏成小圈，靠在一起"),
    ("原子", "Y Z", "两手拇指食指捏成小圈，一个静止、另一个绕它转圈"),
    ("细胞", "X B", "两手拇指食指捏成扁圆，再轻轻按一下表示“膜”"),
    ("重力", "Z L", "双手张开掌心向下，同时向下压"),
    ("加速度", "J S D", "右手食指向右推出，再快速抖两下表示“越来越快”"),
    ("化学反应", "H X", "两手食指尖相碰，再同时向上散开表示“生成新物质”"),
]

M1_WORDS = ["我", "你", "谢谢", "学习", "学校"]  # M1 的 5 个词（手写动作）


def word_bank():
    """80 个词，按分类标注；status=已录/待录，source=synthetic 表示当前是占位素材。"""
    bank = []
    for word in COMMON:
        bank.append(
            {
                "word": word,
                "category": "常用词",
                "standard": "《国家通用手语常用词表》",
                "recorded": word in M1_WORDS,
            }
        )
    for word in TERMS:
        bank.append(
            {
                "word": word,
                "category": "学科术语",
                "standard": "无国标打法，见《学科术语手语打法约定表》",
                "recorded": False,
            }
        )
    return bank


def gloss_check(tokens):
    """一句话里的词，哪些在库里、哪些不在（M3 的未登录词会走手指字母或 LLM）。"""
    known = {item["word"] for item in word_bank()}
    return {
        "in_library": [t for t in tokens if t in known],
        "missing": [t for t in tokens if t not in known],
    }


def conventions_markdown():
    lines = [
        "# 学科术语手语打法约定表",
        "",
        "M2 任务 2.1 的产物。国家通用手语词表没有覆盖课堂术语，这 20 个词由本项目与",
        "特教老师 / 手语社同学**逐条约定**：约定结果 = 「手指字母（指拼）」+「描述性手势」。",
        "",
        "**这张表本身就是项目成果**：答辩时它证明术语打法不是拍脑袋定的，而是有来源、可复核的。",
        "定稿前请约定人在末栏签字；改打法要留版本号，因为动作片段是照它录的。",
        "",
        "| # | 术语 | 手指字母 | 描述性手势 | 约定人 / 日期 |",
        "|---|---|---|---|---|",
    ]
    for i, (word, fingers, gesture) in enumerate(TERM_CONVENTIONS, 1):
        lines.append(f"| {i} | {word} | {fingers} | {gesture} | |")
    lines += [
        "",
        "## 约定流程（留档用）",
        "",
        "1. 先把上表按候选打法填一版（可由懂手语的老师改）。",
        "2. 与特教老师 / 手语社同学逐条过一遍：能不能懂、会不会与常用词撞形。",
        "3. 定稿后录演示视频，让 2 位不懂手语的同学看一遍——他们能猜出来才算过关。",
        "4. 打法一旦改动，对应的 `raw/<术语>.mp4` 必须重录，并重跑 `build_clips.py`。",
        "",
        "> 版本：v0.1（待与特教老师确认）。约定人签字栏空着是有意为之——没签字的约定不算数。",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 前端词库分组
# 词库页的语义分组（同一份 60 常用词 / 20 术语，按人找词的方式归类）。
# 与 COMMON / TERMS 一一对应：frontend_lexicon() 会校验分组不重不漏。
COMMON_GROUPS = [
    ("人物称谓", ["你", "我", "他", "我们", "老师", "同学", "学生"]),
    ("校园课堂", ["学校", "教室", "上课", "下课", "作业", "考试", "书", "黑板", "讲", "学习"]),
    ("时间", ["时间", "今天", "明天", "昨天", "现在", "早上", "下午"]),
    ("提问与思考", ["问题", "答案", "知道", "懂", "不懂", "想", "为什么", "什么", "哪里", "怎么"]),
    ("交流与礼貌", ["听", "说", "看", "写", "帮助", "谢谢", "对不起", "再见", "请", "可以", "不能"]),
    ("数量与程度", ["好", "对", "错", "多", "少", "大", "小", "快", "慢", "要", "有", "没有", "开始", "结束", "一起"]),
]
TERM_GROUPS = [
    ("数学", ["定理", "函数", "方程", "导数", "积分", "集合", "数列", "概率", "矩阵", "向量"]),
    ("物理", ["重力", "加速度", "电压", "电阻", "电流", "电路"]),
    ("化学与生物", ["分子", "原子", "化学反应", "细胞"]),
]


def frontend_lexicon():
    """前端词库页的数据：分组词表 + 术语打法约定 + 指拼说明。

    生成：``python words.py --frontend-json ../voxsign-web/public/motions/lexicon.json``。
    分组不重不漏（与 COMMON / TERMS 逐一比对），所以页面上的分组永远和动作库一致。
    """
    grouped = [w for _name, ws in COMMON_GROUPS for w in ws]
    if sorted(grouped) != sorted(COMMON):
        raise ValueError(f"常用词分组不齐：分组 {len(grouped)} 个 vs 词表 {len(COMMON)} 个")
    terms_grouped = [w for _name, ws in TERM_GROUPS for w in ws]
    if sorted(terms_grouped) != sorted(TERMS):
        raise ValueError(f"术语分组不齐：分组 {len(terms_grouped)} 个 vs 词表 {len(TERMS)} 个")
    conventions = {word: (fingers, gesture) for word, fingers, gesture in TERM_CONVENTIONS}
    return {
        "version": 1,
        "common": [
            {"group": name, "words": words}
            for name, words in COMMON_GROUPS
        ],
        "terms": [
            {
                "group": name,
                "words": [
                    {
                        "word": word,
                        "fingers": conventions[word][0],
                        "gesture": conventions[word][1],
                    }
                    for word in words
                ],
            }
            for name, words in TERM_GROUPS
        ],
        # 指拼通道：词库里没有的词/字母数字，靠 36 个指拼片段补位（fingerspell.py）
        "fingerspell": {
            "digits": [str(i) for i in range(10)],
            "letters": list("ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
        },
    }



def main():
    ap = argparse.ArgumentParser(description="M2 词表（80 词）与术语打法约定表")
    ap.add_argument("--json", help="导出机器可读词表")
    ap.add_argument("--markdown", help="导出《学科术语手语打法约定表》")
    ap.add_argument("--frontend-json", help="导出前端词库页（分组 + 术语打法 + 指拼）")
    ap.add_argument("--gloss", nargs="*", help="检查词是否在库（例：--gloss 老师 今天 上课）")
    args = ap.parse_args()

    bank = word_bank()
    if args.gloss is not None:
        result = gloss_check(args.gloss)
        print("在库:", " ".join(result["in_library"]) or "（无）")
        print("不在库:", " ".join(result["missing"]) or "（无）")
    if args.json:
        Path(args.json).write_text(json.dumps(bank, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[words] {len(bank)} 个词 -> {args.json}")
    if args.markdown:
        path = Path(args.markdown)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(conventions_markdown(), encoding="utf-8")
        print(f"[words] 术语打法约定表（{len(TERM_CONVENTIONS)} 条）-> {path}")
    if args.frontend_json:
        path = Path(args.frontend_json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(frontend_lexicon(), ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[words] 前端词库 -> {path}")
    if not (args.json or args.markdown or args.frontend_json or args.gloss is not None):
        common = sum(1 for item in bank if item["category"] == "常用词")
        terms = sum(1 for item in bank if item["category"] == "学科术语")
        print(f"[words] 共 {len(bank)} 个词：常用词 {common} + 学科术语 {terms}")
        print("[words] 已录（M1 的 5 个）:", " ".join(M1_WORDS))
        print("[words] 其余 75 个为待录/占位（占位素材由 build_clips.py --library 合成，不是手语）")
        print("[words] 生成约定表:", "python words.py --markdown ../docs/学科术语手语打法约定表.md")


if __name__ == "__main__":
    main()
