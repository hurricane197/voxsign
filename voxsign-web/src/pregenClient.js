import { apiGet, apiPost } from "./api.js";

/**
 * M5 任务 5.3：课前预生成通道（前端）。
 *
 * 页面只做两件事：把讲稿发过去、把缓存现状显示出来。
 * "怎么切句、算什么、存哪"全在后端（``pipeline/pregen.py``）——前端不许自己切句，
 * 否则"预生成时的键"和"课中查询时的键"就可能对不上，缓存看着有、实际一个都不命中。
 */

export class PregenClient {
  constructor({ base, panel, onNotice = () => {}, onCache = () => {} } = {}) {
    this.base = base;
    this.panel = panel ?? null;
    this.onNotice = onNotice;
    this.onCache = onCache;

    this.cacheData = null;
    this.lastResult = null;
    this.error = null;

    this.textEl = panel?.querySelector("#pregen-text") ?? null;
    this.statusEl = panel?.querySelector("#pregen-status") ?? null;
    this.resultEl = panel?.querySelector("#pregen-result") ?? null;
  }

  text() {
    return this.textEl?.value ?? "";
  }

  open() {
    if (this.panel) this.panel.hidden = false;
    this.refresh().catch((err) => this.reportError(err));
  }

  close() {
    if (this.panel) this.panel.hidden = true;
  }

  reportError(err) {
    this.error = err.message;
    if (this.resultEl) this.resultEl.textContent = `预生成通道报错：${err.message}`;
    this.onNotice(`课前预生成：${err.message}`);
  }

  async refresh() {
    this.cacheData = await apiGet(this.base, "/api/pregen/cache");
    this.error = null;
    this.renderCache();
    this.onCache(this.cacheData);
    return this.cacheData;
  }

  /** 把整段讲稿发过去预生成；返回「整节课手语方案」。 */
  async run(text = this.text()) {
    const result = await apiPost(this.base, "/api/pregen", { text });
    this.lastResult = result;
    await this.refresh();
    const counts = result.lesson?.counts ?? {};
    if (this.resultEl) {
      const lines = [
        `整节课：${counts.sentences} 句 / ${counts.words} 个词 / 约 ${(counts.total_duration_ms / 1000).toFixed(1)}s`,
        "时间轴：",
        ...(result.lesson?.timeline ?? []).map(
          (row) => `  +${(row.start_ms / 1000).toFixed(1)}s  ${row.text}  →  ${result.lesson.sentences.find((s) => s.key === row.key)?.display ?? ""}`,
        ),
      ];
      if (counts.missing_clip?.length) lines.push(`库里没有的词：${counts.missing_clip.join(" ")}`);
      this.resultEl.textContent = lines.join("\n");
    }
    this.onNotice(`已预生成 ${counts.sentences} 句，写入课前缓存`);
    return result;
  }

  renderCache() {
    if (!this.statusEl || !this.cacheData) return;
    this.statusEl.textContent =
      `课前缓存：${this.cacheData.entries} 句 / 约 ${(this.cacheData.total_duration_ms / 1000).toFixed(1)}s`;
  }

  state() {
    return {
      cache: this.cacheData ? { ...this.cacheData } : null,
      last: this.lastResult
        ? {
          sentences: this.lastResult.lesson?.counts?.sentences ?? 0,
          total_duration_ms: this.lastResult.lesson?.counts?.total_duration_ms ?? 0,
          keys: (this.lastResult.lesson?.sentences ?? []).map((s) => s.key),
        }
        : null,
      error: this.error,
    };
  }
}
