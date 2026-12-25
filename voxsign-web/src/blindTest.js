/**
 * M1 的验收工具：盲测。
 *
 * TASKS.md 里 M1 的验收标准是"找一个完全不懂手语、也没参与开发的同学，
 * 不给任何提示，看他能不能猜出这 5 个词里的大部分"。这个小工具就是把这件事
 * 变得可执行、可留痕：
 *
 *  - 题目顺序随机打乱，**过程中不给对错反馈**（避免被测者被暗示）；
 *  - 每题可以重播，因为手语动作看一遍容易漏；
 *  - 结束后给出猜对数，并能导出 JSON，直接当验收材料塞进报告。
 *
 * 判读口径（TASKS.md 任务 1.4）：
 *  4–5 个 → 路线成立，可以扩库；2–3 个 → 先查重定向；0–1 个 → 触发降级预案。
 */

export class BlindTest {
  /**
   * @param {{player: import('./motionPlayer.js').MotionPlayer, panel: HTMLElement, onPlay: (word: string) => void}} options
   */
  constructor({ player, panel, onPlay }) {
    this.player = player;
    this.panel = panel;
    this.onPlay = onPlay;
    this.rounds = [];
    this.index = -1;
    this.records = [];
    this.active = false;
    this._render();
  }

  get words() {
    return this.player.words;
  }

  /**
   * 开始一轮盲测。
   * @param {number} [count] 抽多少题（默认全部词）。M6 任务 6.1 的复测只要 20 个高频词——
   *   动作库现在有 116 个片段（80 词 + 36 指拼），全测一遍既没必要也测不完。
   */
  start(count) {
    this.active = true;
    const limit = Number(count) > 0 ? Math.min(Number(count), this.words.length) : this.words.length;
    this.rounds = shuffle([...this.words]).slice(0, limit);
    this.index = -1;
    this.records = [];
    this.panel.hidden = false;
    this.next();
  }

  stop() {
    this.active = false;
    this.panel.hidden = true;
    this.panel.innerHTML = '';
  }

  next() {
    if (this.index + 1 >= this.rounds.length) {
      this.finish();
      return;
    }
    this.index += 1;
    this._render();
    this.onPlay(this.rounds[this.index]);
  }

  replay() {
    if (this.index >= 0 && this.index < this.rounds.length) this.onPlay(this.rounds[this.index]);
  }

  answer(word) {
    if (!this.active) return;
    const truth = this.rounds[this.index];
    this.records.push({ round: this.index + 1, truth, guess: word, correct: truth === word });
    this.next();
  }

  get correctCount() {
    return this.records.filter((r) => r.correct).length;
  }

  /** 按 TASKS.md 的口径给结论 */
  get verdict() {
    const n = this.correctCount;
    if (this.records.length === 0) return '—';
    if (n >= 4) return '通过：路线成立，可以扩库';
    if (n >= 2) return '先别扩库：回去查重定向（很可能是指节旋转方向或坐标系）';
    return '触发降级预案（见 TASKS.md 第 6 节）';
  }

  finish() {
    this._render();
  }

  export() {
    const payload = {
      tool: 'VoxSign M1 盲测',
      kind: 'word',
      generated_at: new Date().toISOString(),
      clips: this.player.loaded?.map((c) => ({ word: c.word, source: c.source, duration: c.duration })) ?? [],
      rounds: this.rounds.length,
      correct: this.correctCount,
      total: this.records.length,
      verdict: this.verdict,
      records: this.records,
    };
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const stamp = new Date().toISOString().slice(0, 16).replace(/[:T]/g, '-');
    const a = document.createElement('a');
    a.href = url;
    a.download = `盲测结果-${stamp}.json`;
    a.click();
    URL.revokeObjectURL(url);
    return payload;
  }

  _render() {
    const done = this.records.length === this.rounds.length && this.rounds.length > 0;
    if (done) {
      const rows = this.records
        .map((r) => `<li>第 ${r.round} 题：答「${r.guess}」，实际「${r.truth}」${r.correct ? ' ✅' : ' ❌'}</li>`)
        .join('');
      this.panel.innerHTML = `
        <div class="row"><b>盲测结束：猜对 <span class="score">${this.correctCount}/${this.records.length}</span></b>
          <span class="hint">${this.verdict}</span></div>
        <ul style="margin:6px 0 8px 18px;padding:0">${rows}</ul>
        <div class="row">
          <button id="blind-export">导出结果 JSON</button>
          <button id="blind-again">再测一次</button>
          <button id="blind-exit">退出盲测</button>
        </div>`;
      this.panel.querySelector('#blind-export').onclick = () => this.export();
      this.panel.querySelector('#blind-again').onclick = () => this.start();
      this.panel.querySelector('#blind-exit').onclick = () => this.stop();
      return;
    }

    const total = this.rounds.length || this.words.length;
    const answers = this.words
      .map((w) => `<button class="answer" data-word="${w}">${w}</button>`)
      .join('');
    this.panel.innerHTML = `
      <div class="row"><b>盲测中：第 ${Math.max(this.index + 1, 1)}/${total} 题</b>
        <span class="hint">不给对错反馈，猜完再统计</span></div>
      <div class="row">
        <button id="blind-replay" class="primary">重播这个动作</button>
        <span class="hint">它表示哪个词？</span>
        ${answers}
        <button id="blind-exit">退出</button>
      </div>`;
    this.panel.querySelector('#blind-replay').onclick = () => this.replay();
    this.panel.querySelector('#blind-exit').onclick = () => this.stop();
    for (const button of this.panel.querySelectorAll('button.answer')) {
      button.onclick = () => this.answer(button.dataset.word);
    }
  }
}

function shuffle(list) {
  for (let i = list.length - 1; i > 0; i -= 1) {
    const j = Math.floor(Math.random() * (i + 1));
    [list[i], list[j]] = [list[j], list[i]];
  }
  return list;
}
