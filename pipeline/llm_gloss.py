"""M3 任务 3.2 的 LLM 兜底：规则引擎搞不定的句子交给模型，输出仍然必须是那份 JSON。

规则引擎（``gloss.py``）覆盖"演示句 + 词表内的短句"，但现场自由说的时候一定会冒出
未登录词（数学、图书馆、勾股定理）。这些句子交给模型做**语序调整**，模型只负责排序和
标语气，不许发明新词——词表外的词必须走手指字母。

## 三条不能被绕过的事

1. **输出必须过 schema**：键齐、类型对，而且 ``gloss`` 里的词**必须来自 M2 的 80 词库**。
   出现词表外的词就判这次调用失败——动作库里没有的动作，写进 gloss 只会让数字人卡住。
2. **失败一律退回规则引擎**：没配 key、网络炸、超时、返回不是 JSON、返回 JSON 但不合规，
   全部退回 ``gloss.translate()``，并把原因写进 ``fallback``。演示现场断网不能哑掉。
3. **默认只在遇到未登录词时才叫模型**（``when="fallback"``）：省 token、省延迟，
   而且"什么时候该叫模型"这件事本身是可复现的。

## 配置

    VOXSIGN_LLM_BASE   默认 https://api.openai.com/v1（任何 OpenAI 兼容接口都行）
    VOXSIGN_LLM_KEY    或 OPENAI_API_KEY
    VOXSIGN_LLM_MODEL  默认 gpt-4o-mini

用法::

    python llm_gloss.py "老师用PPT讲定理"              # 打印结果（没 key 就退回规则引擎）
    python llm_gloss.py --print-prompt "任意一句"      # 只看 prompt（审 prompt 用，不花钱）
    python llm_gloss.py --when always "现场自由说的句子"
"""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.error
import urllib.request

from gloss_lexicon import lexicon_set, lexicon_words
from gloss import MARK_LABEL, to_display, translate as rules_translate

DEFAULT_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
REQUIRED_KEYS = ("gloss", "non_manual", "spatial", "fingerspell")
MARKS_REVERSE = {label: code for code, label in MARK_LABEL.items()}

# TASKS.md 任务 3.2 的四条规则，一字不改（改 prompt 要连着改回归集的期望值）。
RULES = """你是汉语到手语 gloss 的转换器。规则：
1. 删除“的、了、吗、呢、啊”等虚词
2. 调整为“主题—评论”结构，时间词前置
3. 疑问/否定/程度用手语词或标记表达
4. 只输出 JSON，不要解释"""

SCHEMA_DOC = """输出 JSON 只有四个键：
{"gloss": ["词", "..."],
 "non_manual": [{"index": 4, "type": "question | negation | strong"}],
 "spatial": {"老师": "左上"},
 "fingerspell": [{"text": "PPT", "initials": ["P", "P", "T"], "kind": "letter", "position": 1}]}
约定：
- gloss 里的词**必须来自下面的词表**；人名、缩写、数字走 fingerspell（position 是它在 gloss 里的插入位置）。
- non_manual 的 index 是标记覆盖区间的起点词，区间一直覆盖到句尾：疑问从疑问词起算、
  是非问（吗/呢）从倒数第二个词起算、否定从否定词起算、程度从被修饰的形容词起算。
- 句子里有两个人物词时，按"先提到的靠近自己左侧"给 spatial 填 左上 / 右上。"""

EXAMPLES = """输入：老师昨天讲的这个定理我没听懂
输出：{"gloss":["老师","昨天","讲","定理","我","不懂"],
       "non_manual":[{"index":4,"type":"negation"}],
       "spatial":{"老师":"左上"},
       "fingerspell":[]}

输入：你知道函数吗？
输出：{"gloss":["你","知道","函数"],"non_manual":[{"index":1,"type":"question"}],
       "spatial":{},"fingerspell":[]}

输入：老师用PPT讲定理。
输出：{"gloss":["老师","讲","定理"],"non_manual":[],"spatial":{"老师":"左上"},
       "fingerspell":[{"text":"PPT","initials":["P","P","T"],"kind":"letter","position":1}]}

输入：今天的作业很多。
输出：{"gloss":["今天","作业","多"],"non_manual":[{"index":2,"type":"strong"}],
       "spatial":{},"fingerspell":[]}"""


class LlmError(Exception):
    """LLM 这条路走不通（配置缺失 / 网络 / 不合规）。看到它就退回规则引擎。"""


def build_prompt(text):
    return "\n".join([
        RULES,
        "",
        "可用词表（gloss 只能用这些词）：",
        " ".join(lexicon_words()),
        "",
        SCHEMA_DOC,
        "",
        EXAMPLES,
        "",
        f"输入：{text}",
        "输出：",
    ])


def extract_json(text):
    """从模型的回话里截出第一个**配平**的 ``{...}``（前后有解释文字也不怕）。"""
    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        start = text.find("{", start + 1)
    raise LlmError("回话里没有 JSON 对象")


def validate(obj):
    """schema 校验：不合格就抛 LlmError（**不"凑合用"**，否则坏结果会一路走到数字人身上）。"""
    if not isinstance(obj, dict):
        raise LlmError("顶层不是对象")
    missing = [key for key in REQUIRED_KEYS if key not in obj]
    if missing:
        raise LlmError(f"缺键 {missing}")

    gloss = obj["gloss"]
    if not isinstance(gloss, list) or not all(isinstance(w, str) and w for w in gloss):
        raise LlmError("gloss 不是非空字符串数组")
    outside = [w for w in gloss if w not in lexicon_set()]
    if outside:
        raise LlmError(f"gloss 出现词表外的词 {outside}（打不出来的词要走 fingerspell）")

    marks = obj["non_manual"]
    if not isinstance(marks, list):
        raise LlmError("non_manual 不是数组")
    for mark in marks:
        if not isinstance(mark, dict):
            raise LlmError("non_manual 里有非对象")
        code = MARKS_REVERSE.get(mark.get("type"), mark.get("type"))
        if code not in MARK_LABEL:
            raise LlmError(f"non_manual.type 不认识：{mark.get('type')}")
        if not isinstance(mark.get("index"), int) or not 0 <= mark["index"] < max(len(gloss), 1):
            raise LlmError(f"non_manual.index 越界：{mark.get('index')}")
        mark["type"] = code

    if not isinstance(obj["spatial"], dict):
        raise LlmError("spatial 不是对象")
    if not isinstance(obj["fingerspell"], list):
        raise LlmError("fingerspell 不是数组")
    for item in obj["fingerspell"]:
        if not isinstance(item, dict) or not item.get("text"):
            raise LlmError("fingerspell 里有缺 text 的条目")
        if not isinstance(item.get("initials"), list) or not item["initials"]:
            raise LlmError(f"fingerspell.initials 为空：{item}")
        item.setdefault("kind", "name")
        item.setdefault("position", 0)
    return obj


def parse_response(text):
    """回话 -> dict：剥 ``` 围栏、截平衡的 ``{}``、json.loads、过 schema。"""
    body = text.strip()
    fence = re.match(r"^```[a-zA-Z]*\s*(.*?)```\s*$", body, re.S)
    if fence:
        body = fence.group(1).strip()
    try:
        obj = json.loads(extract_json(body))
    except json.JSONDecodeError as exc:
        raise LlmError(f"不是合法 JSON：{exc}") from exc
    return validate(obj)


def call_llm(prompt, model=None, base=None, key=None, timeout=20.0):
    """一次 chat/completions 调用。只用标准库（urllib），不引第三方 SDK。"""
    key = key or os.environ.get("VOXSIGN_LLM_KEY") or os.environ.get("OPENAI_API_KEY")
    if not key:
        raise LlmError("未配置 VOXSIGN_LLM_KEY / OPENAI_API_KEY")
    base = (base or os.environ.get("VOXSIGN_LLM_BASE") or DEFAULT_BASE).rstrip("/")
    model = model or os.environ.get("VOXSIGN_LLM_MODEL") or DEFAULT_MODEL
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise LlmError(f"HTTP {exc.code}：{exc.read()[:200].decode('utf-8', 'replace')}") from exc
    except Exception as exc:                       # 超时 / DNS / 断网
        raise LlmError(f"{type(exc).__name__}: {exc}") from exc
    try:
        return payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LlmError(f"回话结构不认识：{str(payload)[:200]}") from exc


def translate(text, when="fallback", model=None, base=None, key=None, timeout=20.0):
    """``when``: ``rules`` 只用规则引擎 / ``fallback`` 遇到未登录词才叫模型 / ``always`` 总叫模型。"""
    rules = rules_translate(text)
    if when == "rules":
        return rules
    if when == "fallback" and not rules["not_in_library"]:
        return rules

    prompt = build_prompt(text)
    try:
        result = parse_response(call_llm(prompt, model=model, base=base, key=key, timeout=timeout))
    except Exception as exc:                       # 故意接住所有异常：这条路必须能退回
        rules["engine"] = "rules"
        rules["fallback"] = f"{type(exc).__name__}: {exc}"
        return rules

    merged = dict(result)
    merged["input"] = text
    merged["engine"] = "llm"
    merged["dropped"] = rules["dropped"]
    merged["not_in_library"] = [w for w in result["gloss"] if w not in lexicon_set()]
    merged["display"] = to_display(result["gloss"], result["non_manual"])
    return merged


def main():
    ap = argparse.ArgumentParser(description="M3 语言层的 LLM 兜底")
    ap.add_argument("text", nargs="*", help="中文句子")
    ap.add_argument("--when", choices=["rules", "fallback", "always"], default="fallback")
    ap.add_argument("--model", help="覆盖 VOXSIGN_LLM_MODEL")
    ap.add_argument("--base", help="覆盖 VOXSIGN_LLM_BASE")
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--print-prompt", action="store_true", help="只打印 prompt，不调用")
    ap.add_argument("--compact", action="store_true")
    args = ap.parse_args()

    sentences = args.text or ["老师昨天讲的这个定理我没听懂"]
    if args.print_prompt:
        for sentence in sentences:
            print(build_prompt(sentence))
        return
    for sentence in sentences:
        result = translate(sentence, when=args.when, model=args.model, base=args.base, timeout=args.timeout)
        print(json.dumps(result, ensure_ascii=False, indent=None if args.compact else 2))


if __name__ == "__main__":
    main()
