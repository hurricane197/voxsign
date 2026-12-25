import { apiGet, apiPost } from "./api.js";

/**
 * M5 任务 5.2：术语词表管理后台（前端）。
 *
 * TASKS.md 原话：「这个后台就是"系统"和"demo"的分界线」。老师在这里做三件事，
 * 都不用改代码、不用重启：**改打法 / 上传替换动作片段 / 一键重建词表索引**。
 *
 * 这里只管界面与请求，规则全在后端（``pipeline/lexicon_admin.py``）：
 * 网页改不了"哪些词能改"（只有 20 个术语）、也绕不过片段校验——
 * 前端能做主的只有"显示什么、把改了什么发出去"。
 */

export class LexiconAdmin {
  constructor({ base, panel, onNotice = () => {}, onChange = () => {} } = {}) {
    this.base = base;
    this.panel = panel ?? null;
    this.onNotice = onNotice;
    this.onChange = onChange;

    this.data = null;
    this.doc = null;
    this.lastResult = null;
    this.error = null;

    this.summaryEl = panel?.querySelector("#admin-summary") ?? null;
    this.resultEl = panel?.querySelector("#admin-result") ?? null;
    this.bodyEl = panel?.querySelector("#admin-table tbody") ?? null;
    this.docEl = panel?.querySelector("#admin-doc") ?? null;
  }

  open() {
    if (this.panel) this.panel.hidden = false;
    this.load().catch((err) => this.reportError(err));
  }

  close() {
    if (this.panel) this.panel.hidden = true;
  }

  reportError(err) {
    this.error = err.message;
    if (this.resultEl) this.resultEl.textContent = `后台报错：${err.message}`;
    this.onNotice(`术语后台：${err.message}`);
  }

  async load() {
    this.data = await apiGet(this.base, "/api/lexicon");
    this.doc = await this.loadDoc();
    this.error = null;
    this.render();
    return this.data;
  }

  /** 《约定表》正文：后台里直接看得到"改完立刻生效"（不是"改完还得重启"）。 */
  async loadDoc() {
    const payload = await apiGet(this.base, "/api/lexicon/doc");
    if (this.docEl) this.docEl.textContent = payload.markdown || "（约定表文件还不存在，保存一条术语就会生成）";
    return payload;
  }

  async setTerm(word, fingers, gesture) {
    const result = await apiPost(this.base, "/api/lexicon/term", { word, fingers, gesture });
    this.lastResult = result;
    await this.load();
    this.onChange("term", result);
    return result;
  }

  async resetTerm(word) {
    const result = await apiPost(this.base, "/api/lexicon/reset", { word });
    this.lastResult = result;
    await this.load();
    this.onChange("reset", result);
    return result;
  }

  async rebuild() {
    const result = await apiPost(this.base, "/api/lexicon/rebuild", {});
    this.lastResult = result;
    await this.load();
    this.onChange("index", result);
    return result;
  }

  async replaceMotion(word, clip) {
    const info = await apiPost(this.base, `/api/motions/${encodeURIComponent(word)}`, clip);
    this.lastResult = info;
    await this.load();
    this.onChange("motion", info);
    return info;
  }

  render() {
    if (!this.bodyEl || !this.data) return;
    const { counts } = this.data;
    if (this.summaryEl) {
      this.summaryEl.textContent =
        `术语 ${counts.terms} 条 / 被改过 ${counts.overrides} 条 / 有片段 ${counts.in_library} 条`
        + (counts.missing_clip.length ? ` / 缺片段：${counts.missing_clip.join(" ")}` : "");
    }
    this.bodyEl.textContent = "";
    for (const term of this.data.terms) {
      this.bodyEl.append(this.renderRow(term));
    }
  }

  renderRow(term) {
    const tr = document.createElement("tr");
    tr.dataset.word = term.word;
    tr.dataset.source = term.source;

    const name = document.createElement("td");
    const strong = document.createElement("b");
    strong.textContent = term.word;
    name.append(strong);

    const cells = {};
    const valueCells = [];
    for (const [role, value] of [["fingers", term.fingers], ["gesture", term.gesture]]) {
      const td = document.createElement("td");
      const input = document.createElement("input");
      input.type = "text";
      input.value = value;
      input.dataset.role = role;
      input.setAttribute("aria-label", `${term.word}-${role}`);
      td.append(input);
      cells[role] = input;
      valueCells.push(td);
    }
    tr.append(name, ...valueCells);

    const source = document.createElement("td");
    source.textContent = term.source === "override" ? `后台改（${term.updated_at ?? "—"}）` : "words.py 默认";
    const clip = document.createElement("td");
    clip.textContent = term.clip ? `${term.clip.duration}s / ${term.clip.frames} 帧` : "（无）";

    const actions = document.createElement("td");
    const save = document.createElement("button");
    save.textContent = "保存";
    save.dataset.action = "save";
    save.onclick = () => this.setTerm(term.word, cells.fingers.value, cells.gesture.value)
      .then(() => this.onNotice(`已保存「${term.word}」的打法`))
      .catch((err) => this.reportError(err));

    const reset = document.createElement("button");
    reset.textContent = "恢复默认";
    reset.dataset.action = "reset";
    reset.onclick = () => this.resetTerm(term.word)
      .then(() => this.onNotice(`「${term.word}」已回到默认打法`))
      .catch((err) => this.reportError(err));

    const file = document.createElement("input");
    file.type = "file";
    file.accept = ".json,application/json";
    file.hidden = true;
    file.onchange = async () => {
      const picked = file.files?.[0];
      if (!picked) return;
      try {
        const parsed = JSON.parse(await picked.text());
        const info = await this.replaceMotion(term.word, parsed);
        this.onNotice(`「${term.word}」片段已${info.replaced ? "替换" : "新增"}（${info.duration}s）`);
      } catch (err) {
        this.reportError(err);
      } finally {
        file.value = "";
      }
    };
    const upload = document.createElement("button");
    upload.textContent = "上传片段";
    upload.dataset.action = "upload";
    upload.onclick = () => file.click();

    actions.append(save, reset, upload, file);
    tr.append(source, clip, actions);
    return tr;
  }

  state() {
    return {
      loaded: Boolean(this.data),
      counts: this.data?.counts ?? null,
      doc: this.data?.doc ?? null,
      terms: (this.data?.terms ?? []).map((term) => ({
        word: term.word,
        fingers: term.fingers,
        gesture: term.gesture,
        source: term.source,
        in_library: term.in_library,
        duration: term.clip?.duration ?? null,
      })),
      last: this.lastResult ?? null,
      error: this.error,
      doc: this.doc ? { path: this.doc.path, exists: this.doc.exists, chars: this.doc.markdown.length } : null,
    };
  }
}
