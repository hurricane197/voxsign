const ALIASES = {
  上午: '早上',
  请问: '请',
  咱们: '我们',
  课本: '书',
  为啥: '为什么',
  怎么样: '怎么',
  没听懂: '不懂',
  听不懂: '不懂',
  没懂: '不懂',
  不可以: '不能',
};

const DROPPABLE = new Set('的了 吗呢啊吧呀嘛着过是地得就都也还又再才而和跟与在把被给来 去用会很太非常特别真更最'.replace(/\s/g, '').split(''));

const CLASSROOM = new Set([
  '老师', '同学', '学生', '学校', '教室', '上课', '下课', '作业', '考试', '书', '讲', '黑板', '问题', '答案', '学习', '听', '说', '看', '写', '知道', '懂', '不懂',
]);

const SCIENCE = new Set([
  '函数', '方程', '导数', '积分', '矩阵', '向量', '概率', '集合', '数列', '定理', '电路', '电压', '电流', '电阻', '原子', '分子', '细胞', '重力', '加速度', '化学反应',
]);

export const DEMO_SENTENCES = [
  '老师今天上课讲什么',
  '今天讲函数和方程',
  '谢谢老师和同学',
];

export function tokenizeText(text, availableWords = []) {
  const source = String(text ?? '').trim();
  const known = new Set(availableWords);
  const dictionary = [...new Set([...availableWords.filter((word) => !word.startsWith('FS_')), ...Object.keys(ALIASES)])]
    .sort((a, b) => b.length - a.length);
  const tokens = [];
  let index = 0;

  while (index < source.length) {
    const char = source[index];
    if (/\s/.test(char)) {
      index += 1;
      continue;
    }
    if (/[，。！？；：、,.!?;:]/.test(char)) {
      index += 1;
      continue;
    }
    if (/[A-Za-z0-9]/.test(char)) {
      const match = source.slice(index).match(/^[A-Za-z0-9]+/);
      for (const letter of match[0].toUpperCase()) {
        const word = `FS_${letter}`;
        tokens.push({ word, label: letter, kind: known.has(word) ? 'fingerspell' : 'missing' });
      }
      index += match[0].length;
      continue;
    }

    const hit = dictionary.find((word) => source.startsWith(word, index));
    if (hit) {
      const normalized = ALIASES[hit] ?? hit;
      tokens.push({ word: normalized, label: normalized, kind: known.has(normalized) ? 'word' : 'missing' });
      index += hit.length;
      continue;
    }
    if (DROPPABLE.has(char)) {
      index += 1;
      continue;
    }
    tokens.push({ word: null, label: char, kind: 'missing' });
    index += 1;
  }
  return tokens;
}

export function groupLexicon(clips) {
  const groups = { 常用: [], 课堂: [], 学科: [], 指拼: [] };
  for (const clip of clips) {
    const word = clip.word;
    if (word.startsWith('FS_')) groups.指拼.push(clip);
    else if (SCIENCE.has(word)) groups.学科.push(clip);
    else if (CLASSROOM.has(word)) groups.课堂.push(clip);
    else groups.常用.push(clip);
  }
  return Object.entries(groups).filter(([, items]) => items.length);
}

export function formatTime(seconds) {
  const safe = Math.max(0, Number(seconds) || 0);
  const mins = Math.floor(safe / 60);
  const secs = Math.floor(safe % 60);
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

export function relativeTime(timestamp) {
  const diff = Math.max(0, Date.now() - timestamp);
  if (diff < 60_000) return '刚刚';
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`;
  return new Date(timestamp).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
}
