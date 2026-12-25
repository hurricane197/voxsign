import { apiGet } from "./api.js";

/**
 * M5 任务 5.4：3 分钟演示脚本的排练器。
 *
 * 脚本本身在 ``pipeline/demo_script.json``，由后端 ``/api/demo-script`` 发下来，
 * 而且 ``display`` 是后端用 M3 语言层**现算**的——脚本里不存一份可能过期的 gloss，
 * 所以"脚本"和"系统"不会各说各话。
 *
 * 五个步骤（TASKS.md 5.4 原文）：自我介绍 → 一句带术语的专业课内容 →
 * 疑问句的表情差异 → 「看不懂」反馈标记 → 打开词表后台改一个词并立刻生效。
 *
 * 每一步都**有判据**（``expect`` 对应的检查），跑完给出逐步的通过/失败——
 * 验收口径就是"这套脚本能连着跑 3 遍不翻车"，所以这里不靠肉眼，靠断言。
 */

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export class DemoRunner {
  constructor({ base, panel, ctx, onNotice = () => {} } = {}) {
    this.base = base;
    this.panel = panel ?? null;
    this.ctx = ctx;
    this.onNotice = onNotice;

    this.data = null;
    this.runs = [];
    this.error = null;

    this.stepsEl = panel?.querySelector("#demo-steps") ?? null;
    this.resultEl = panel?.querySelector("#demo-result") ?? null;
    this.statusEl = panel?.querySelector("#demo-status") ?? null;
  }

  open() {
    if (this.panel) this.panel.hidden = false;
    this.ensureScript().catch((err) => this.reportError(err));
  }

  close() {
    if (this.panel) this.panel.hidden = true;
  }

  reportError(err) {
    this.error = err.message;
    if (this.resultEl) this.resultEl.textContent = `演示排练报错：${err.message}`;
    this.onNotice(`演示排练：${err.message}`);
  }

  async ensureScript() {
    if (!this.data) this.data = await apiGet(this.base, "/api/demo-script");
    this.renderSteps();
    return this.data;
  }

  renderSteps(marks = {}) {
    if (!this.stepsEl || !this.data) return;
    this.stepsEl.textContent = "";
    for (const step of this.data.steps) {
      const li = document.createElement("li");
      li.dataset.id = step.id;
      const mark = marks[step.id];
      if (mark) li.dataset.ok = mark.ok ? "1" : "0";
      li.textContent = `${step.title} —— ${mark ? (mark.ok ? "✓ " : "✗ ") + mark.detail : step.narration}`;
      this.stepsEl.append(li);
    }
  }

  /** 播一句并采样它的非手部标记。``fast`` 时不真的等动画播完（验收用，省时间）。 */
  async playAndSample(text, fast) {
    const plan = this.ctx.playGloss(text);
    if (!plan) return { plan: null, marks: [], active: null };
    const spans = this.ctx.nonManualState().spans;
    const marks = spans.map((span) => span.type);
    const sampleAt = spans.length ? (spans[0].start + spans[0].end) / 2 : plan.total * 0.4;
    const active = this.ctx.seek(sampleAt).nonManual;
    if (!fast) await wait(Math.min(plan.total, 4) * 1000 + 120);
    return { plan, marks, active };
  }

  async runStep(step, { fast }) {
    switch (step.kind) {
      case "speak": {
        const { plan } = await this.playAndSample(step.display, fast);
        if (!plan) return { ok: false, detail: "这一串词一个都不在动作库里" };
        const missing = plan.missing ?? [];
        const ok = plan.words.length > 0 && missing.length === 0;
        return {
          ok,
          detail: `${plan.words.length} 个词 / ${plan.total.toFixed(1)}s${missing.length ? ` / 库外 ${missing.join(" ")}` : ""}`,
        };
      }
      case "question": {
        const q = await this.playAndSample(step.display, fast);
        const c = await this.playAndSample(step.contrast_display, fast);
        const expressions = Object.entries(q.active?.expressions ?? {});
        const qOk = q.marks.includes("question") && expressions.some(([, value]) => value > 0);
        const cOk = c.marks.length === 0 && Object.keys(c.active?.expressions ?? {}).every((name) => (c.active.expressions[name] ?? 0) === 0);
        return {
          ok: qOk && cOk,
          detail: `疑问标记 ${q.marks.join("+") || "无"}（表情 ${expressions.map(([n, v]) => `${n}=${v}`).join(", ") || "无"}）`
            + ` / 陈述标记 ${c.marks.join("+") || "无"}`,
        };
      }
      case "feedback": {
        // 「看不懂」是挂在字幕上的：先真的说一句（左边打手语、右边挂一条字幕），再标那一条。
        // 不能只 playGloss 就去标——那样标到的是上一步残留的字幕；而且标记是个开关，
        // 连跑第二遍会把上一遍的标记取消掉（ok 变 false），演示排练就永远连不上三绿。
        const plan = this.ctx.speak(step.display);
        if (!plan) return { ok: false, detail: "这一串词一个都不在动作库里" };
        if (!fast) await wait(Math.min(plan.total, 4) * 1000 + 120);
        const entry = this.ctx.feedback();
        return { ok: Boolean(entry), detail: `已标「看不懂」：${entry?.text ?? "（没记上）"}` };
      }
      case "admin": {
        const result = await this.ctx.admin.setTerm(step.word, step.fingers, step.gesture);
        const term = result?.term ?? {};
        const ok = term.source === "override" && term.fingers === step.fingers;
        return { ok, detail: `「${step.word}」→ ${term.fingers}（来源 ${term.source}）` };
      }
      default:
        return { ok: false, detail: `不认识的步骤类型 ${step.kind}` };
    }
  }

  /**
   * 跑一遍完整脚本。``fast=true`` 不真的等动画播完（自动验收用）。
   * 返回 { passed, steps:[{id,title,ok,detail}], durationMs }。
   */
  async run({ fast = false } = {}) {
    await this.ensureScript();
    const started = performance.now();
    const marks = {};
    const results = [];
    for (const step of this.data.steps) {
      let result;
      try {
        result = await this.runStep(step, { fast });
      } catch (err) {
        result = { ok: false, detail: `抛异常：${err.message}` };
      }
      marks[step.id] = result;
      results.push({ id: step.id, title: step.title, kind: step.kind, ...result });
      this.renderSteps(marks);
      this.ctx.notice?.(`演示排练 ${step.id}：${result.ok ? "通过" : "失败"} —— ${result.detail}`);
    }
    const run = { passed: results.every((row) => row.ok), steps: results, durationMs: Math.round(performance.now() - started) };
    this.runs.push(run);
    this.renderLast(run);
    return run;
  }

  renderLast(run) {
    if (this.statusEl) this.statusEl.textContent = `已跑 ${this.runs.length} 遍（本遍 ${run.passed ? "通过" : "失败"} / ${run.durationMs}ms）`;
    if (this.resultEl) {
      const lines = run.steps.map((row) => `${row.ok ? "✓" : "✗"} ${row.id} ${row.title} —— ${row.detail}`);
      lines.push(`本遍${run.passed ? "通过" : "有不通过项"}；累计跑过 ${this.runs.length} 遍，`
        + `连绿 ${this.consecutivePasses()} 遍`);
      this.resultEl.textContent = lines.join("\n");
    }
    this.onNotice(`演示排练${run.passed ? "通过" : "失败"}（第 ${this.runs.length} 遍）`);
  }

  consecutivePasses() {
    let count = 0;
    for (let i = this.runs.length - 1; i >= 0; i -= 1) {
      if (!this.runs[i].passed) break;
      count += 1;
    }
    return count;
  }

  summary() {
    return {
      name: this.data?.name ?? null,
      target_seconds: this.data?.target_seconds ?? null,
      steps: (this.data?.steps ?? []).map((step) => ({
        id: step.id, title: step.title, kind: step.kind,
        display: step.display ?? null, missing: step.missing ?? null,
      })),
    };
  }

  state() {
    return {
      loaded: Boolean(this.data),
      name: this.data?.name ?? null,
      runs: this.runs.map((run) => ({ passed: run.passed, durationMs: run.durationMs, steps: run.steps })),
      consecutive: this.consecutivePasses(),
      error: this.error,
    };
  }
}
