import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AudioLines,
  Captions,
  CaptionsOff,
  Check,
  ChevronRight,
  CircleStop,
  Clock3,
  Expand,
  Focus,
  GraduationCap,
  History,
  Library,
  LoaderCircle,
  Maximize2,
  Mic,
  Pause,
  Play,
  Plus,
  RotateCcw,
  Search,
  Settings2,
  Sparkles,
  Square,
  Trash2,
  Type,
  X,
} from 'lucide-react';
import { toast } from 'sonner';
import DigitalHuman from '@/components/DigitalHuman';
import ClassroomImport from '@/pages/ClassroomImport';
import { DEMO_SENTENCES, formatTime, groupLexicon, relativeTime, tokenizeText } from '@/lib/signLanguage';

const DEFAULT_TEXT = DEMO_SENTENCES[0];
const DEFAULT_TOKENS = ['老师', '今天', '上课', '讲', '什么'].map((word) => ({ word, label: word, kind: 'word' }));
const HISTORY_KEY = 'voxsign-demo-history';

function BrandMark() {
  return (
    <svg viewBox="0 0 40 40" aria-hidden="true">
      <path d="M8 10.5 17.2 29h5.6L32 10.5" fill="none" stroke="currentColor" strokeWidth="3.2" strokeLinecap="round" strokeLinejoin="round" />
      <path d="M13 8h14M20 5v6" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" />
      <circle cx="20" cy="20" r="3.2" fill="currentColor" />
    </svg>
  );
}

function IconButton({ label, children, className = '', ...props }) {
  return (
    <button type="button" className={`icon-button ${className}`} aria-label={label} title={label} {...props}>
      {children}
    </button>
  );
}

function SwitchRow({ label, checked, onChange }) {
  return (
    <div className="setting-row">
      <span>{label}</span>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label={label}
        className={`switch ${checked ? 'is-on' : ''}`}
        onClick={() => onChange(!checked)}
      >
        <span />
      </button>
    </div>
  );
}

function HistoryList({ items, onPlay, onDelete, emptyCompact = false }) {
  if (!items.length) return <div className={`empty-state ${emptyCompact ? 'compact' : ''}`}>暂无记录</div>;
  return (
    <div className="history-list">
      {items.map((item) => (
        <div className="history-item" key={item.id}>
          <button type="button" className="history-main" onClick={() => onPlay(item)}>
            <span>{item.text}</span>
            <small>{relativeTime(item.timestamp)}</small>
          </button>
          <IconButton label="删除记录" className="history-delete" onClick={() => onDelete(item.id)}>
            <X size={14} />
          </IconButton>
        </div>
      ))}
    </div>
  );
}

export default function Index() {
  const humanRef = useRef(null);
  const stageRef = useRef(null);
  const recognitionRef = useRef(null);
  const [inputMode, setInputMode] = useState('voice');
  const [text, setText] = useState(DEFAULT_TEXT);
  const [currentText, setCurrentText] = useState(DEFAULT_TEXT);
  const [tokens, setTokens] = useState(DEFAULT_TOKENS);
  const [clips, setClips] = useState([]);
  const [systemStatus, setSystemStatus] = useState({ state: 'loading', label: '模型加载中' });
  const [sequence, setSequence] = useState(null);
  const [duration, setDuration] = useState(0);
  const [currentTime, setCurrentTime] = useState(0);
  const [activeIndex, setActiveIndex] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [generating, setGenerating] = useState(false);
  const [rate, setRate] = useState(1);
  const [subtitles, setSubtitles] = useState(true);
  const [dynamicBackground, setDynamicBackground] = useState(true);
  const [drawer, setDrawer] = useState(null);
  const [view, setView] = useState('workspace');
  const [query, setQuery] = useState('');
  const [listening, setListening] = useState(false);
  const [history, setHistory] = useState(() => {
    try {
      return JSON.parse(localStorage.getItem(HISTORY_KEY) ?? '[]');
    } catch {
      return [];
    }
  });

  const words = useMemo(() => clips.map((clip) => clip.word), [clips]);
  const playableTokens = useMemo(() => tokens.filter((token) => token.word && token.kind !== 'missing'), [tokens]);
  const lexiconGroups = useMemo(() => {
    const normalized = query.trim().toLowerCase();
    const filtered = normalized
      ? clips.filter((clip) => clip.word.toLowerCase().includes(normalized))
      : clips;
    return groupLexicon(filtered);
  }, [clips, query]);

  useEffect(() => {
    localStorage.setItem(HISTORY_KEY, JSON.stringify(history.slice(0, 20)));
  }, [history]);

  useEffect(() => () => recognitionRef.current?.stop(), []);

  async function runTranslation(source = text, playbackRate = rate, saveHistory = true) {
    const cleanText = String(source ?? '').trim();
    if (!cleanText) {
      toast.error('请输入内容');
      return;
    }
    if (systemStatus.state !== 'ready') {
      toast.error('数字人尚未就绪');
      return;
    }
    const nextTokens = tokenizeText(cleanText, words);
    const validTokens = nextTokens.filter((token) => token.word && token.kind !== 'missing');
    if (!validTokens.length) {
      toast.error('未找到可播放的手语词');
      return;
    }
    setGenerating(true);
    setText(cleanText);
    setCurrentText(cleanText);
    setTokens(nextTokens);
    setRate(playbackRate);
    try {
      await humanRef.current?.play(validTokens, playbackRate);
      if (saveHistory) {
        setHistory((items) => [
          { id: `${Date.now()}`, text: cleanText, timestamp: Date.now(), rate: playbackRate },
          ...items.filter((item) => item.text !== cleanText),
        ].slice(0, 20));
      }
      if (nextTokens.some((token) => token.kind === 'missing')) toast.info('部分词语暂未收录');
    } catch (error) {
      console.error(error);
      toast.error(error.message || '生成失败');
    } finally {
      setGenerating(false);
    }
  }

  function handleMainPlayback() {
    if (!sequence || currentTime >= duration) {
      runTranslation(currentText);
    } else if (playing) {
      humanRef.current?.pause();
    } else {
      humanRef.current?.resume();
    }
  }

  function changeRate(nextRate) {
    setRate(nextRate);
    if (currentText && sequence) runTranslation(currentText, nextRate, false);
  }

  function seekToken(index) {
    if (!sequence?.segments?.[index]) return;
    humanRef.current?.seek(sequence.segments[index].start + 0.001);
  }

  async function previewWord(clip) {
    const token = {
      word: clip.word,
      label: clip.word.startsWith('FS_') ? clip.word.slice(3) : clip.word,
      kind: clip.word.startsWith('FS_') ? 'fingerspell' : 'word',
    };
    setCurrentText(token.label);
    setTokens([token]);
    setView('workspace');
    setDrawer(null);
    try {
      await humanRef.current?.play([token], rate);
    } catch (error) {
      toast.error(error.message || '播放失败');
    }
  }

  function addWord(clip) {
    const label = clip.word.startsWith('FS_') ? clip.word.slice(3) : clip.word;
    const next = `${text.trim()} ${label}`.trim();
    setText(next);
    setTokens(tokenizeText(next, words));
  }

  function playHistory(item) {
    setDrawer(null);
    setView('workspace');
    runTranslation(item.text, item.rate ?? 1);
  }

  function openWorkspace() {
    setDrawer(null);
    setView('workspace');
  }

  function generateLesson(lessonText) {
    setDrawer(null);
    setView('workspace');
    runTranslation(lessonText);
  }

  function startListening() {
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Recognition) {
      toast.error('当前浏览器不支持语音识别');
      return;
    }
    const recognition = new Recognition();
    recognition.lang = 'zh-CN';
    recognition.continuous = false;
    recognition.interimResults = true;
    recognition.onstart = () => setListening(true);
    recognition.onend = () => setListening(false);
    recognition.onerror = (event) => {
      setListening(false);
      toast.error(event.error === 'not-allowed' ? '麦克风权限未开启' : '语音识别失败');
    };
    recognition.onresult = (event) => {
      let transcript = '';
      let isFinal = false;
      for (let index = event.resultIndex; index < event.results.length; index += 1) {
        transcript += event.results[index][0].transcript;
        if (event.results[index].isFinal) isFinal = true;
      }
      setText(transcript);
      if (isFinal && transcript.trim()) runTranslation(transcript);
    };
    recognitionRef.current = recognition;
    try {
      recognition.start();
    } catch {
      toast.error('录音启动失败');
    }
  }

  function toggleListening() {
    if (listening) recognitionRef.current?.stop();
    else startListening();
  }

  function toggleFullscreen() {
    if (document.fullscreenElement) document.exitFullscreen?.();
    else stageRef.current?.requestFullscreen?.();
  }

  return (
    <div className={`vox-app ${dynamicBackground ? 'has-motion' : ''}`}>
      <div className="ambient ambient-one" />
      <div className="ambient ambient-two" />
      <header className="topbar">
        <button type="button" className="brand" onClick={openWorkspace} aria-label="VoxSign 首页">
          <span className="brand-mark"><BrandMark /></span>
          <span>VoxSign</span>
        </button>
        <nav className="main-nav" aria-label="主导航">
          <button type="button" className={view === 'workspace' && drawer !== 'lexicon' ? 'active' : ''} onClick={openWorkspace}>实时手语</button>
          <button type="button" className={view === 'classroom' ? 'active' : ''} onClick={() => { setDrawer(null); setView('classroom'); }}>课堂导入</button>
          <button type="button" className={drawer === 'lexicon' ? 'active' : ''} onClick={() => setDrawer('lexicon')}>手语词库</button>
        </nav>
        <div className="topbar-actions">
          <div className={`system-status ${systemStatus.state}`}>
            <span className="status-dot" />
            <span>{systemStatus.label}</span>
          </div>
          <IconButton label="课堂导入" className="mobile-lesson-button" onClick={() => { setDrawer(null); setView('classroom'); }}><GraduationCap size={18} /></IconButton>
          <IconButton label="最近记录" onClick={() => setDrawer('history')}><History size={18} /></IconButton>
          <IconButton label="设置" onClick={() => setDrawer('settings')}><Settings2 size={18} /></IconButton>
        </div>
      </header>

      <main className={`workspace ${view === 'classroom' ? 'workspace-hidden' : ''}`}>
        <aside className="panel input-panel">
          <div className="panel-heading">
            <div><AudioLines size={17} /><h2>语音输入</h2></div>
            <span className="panel-index">01</span>
          </div>
          <div className="segmented-control">
            <button type="button" className={inputMode === 'voice' ? 'active' : ''} onClick={() => setInputMode('voice')}>
              <Mic size={15} />语音
            </button>
            <button type="button" className={inputMode === 'text' ? 'active' : ''} onClick={() => setInputMode('text')}>
              <Type size={15} />文本
            </button>
          </div>

          {inputMode === 'voice' && (
            <div className={`voice-console ${listening ? 'is-listening' : ''}`}>
              <div className="waveform" aria-hidden="true">
                {Array.from({ length: 25 }, (_, index) => <span key={index} style={{ '--bar': index }} />)}
              </div>
              <button type="button" className="mic-button" onClick={toggleListening} aria-label={listening ? '停止录音' : '开始录音'}>
                {listening ? <Square size={23} fill="currentColor" /> : <Mic size={27} />}
              </button>
              <span className="recording-state">{listening ? '正在聆听' : '开始录音'}</span>
            </div>
          )}

          <div className="text-input-wrap">
            <textarea
              value={text}
              maxLength={200}
              onChange={(event) => setText(event.target.value)}
              placeholder="输入要翻译的内容"
              aria-label="识别文本"
            />
            <span>{text.length}/200</span>
          </div>

          <div className="quick-phrases">
            {DEMO_SENTENCES.map((sentence) => (
              <button type="button" key={sentence} onClick={() => setText(sentence)}>{sentence}</button>
            ))}
          </div>

          <button
            type="button"
            className="generate-button"
            disabled={generating || systemStatus.state !== 'ready'}
            onClick={() => runTranslation()}
          >
            {generating ? <LoaderCircle size={18} className="spin" /> : <Sparkles size={18} />}
            <span>{generating ? '生成中' : '生成手语'}</span>
            {!generating && <ChevronRight size={17} />}
          </button>
          <div className="input-meta">
            <span>ASR</span><span>GLOSS</span><span>VRM</span>
          </div>
        </aside>

        <section className="center-workspace">
          <div className="panel stage-panel" ref={stageRef}>
            <div className="panel-heading stage-heading">
              <div><Focus size={17} /><h2>数字人</h2></div>
              <div className="stage-actions">
                <IconButton label="手部特写" onClick={() => humanRef.current?.closeup()}><Maximize2 size={16} /></IconButton>
                <IconButton label="视角复位" onClick={() => humanRef.current?.resetCamera()}><RotateCcw size={16} /></IconButton>
                <IconButton label="全屏" onClick={toggleFullscreen}><Expand size={16} /></IconButton>
              </div>
            </div>
            <div className="stage-viewport">
              <div className="stage-grid" />
              <DigitalHuman
                ref={humanRef}
                dynamicBackground={dynamicBackground}
                onReady={(items) => {
                  setClips(items);
                  setTokens(tokenizeText(currentText, items.map((item) => item.word)));
                }}
                onStatus={setSystemStatus}
                onPlan={(plan) => {
                  setSequence(plan);
                  setDuration(plan.total);
                  setCurrentTime(0);
                  setActiveIndex(0);
                }}
                onTimeUpdate={({ time, activeIndex: index }) => {
                  setCurrentTime(time);
                  setActiveIndex(index);
                }}
                onPlayingChange={setPlaying}
              />
              <div className="stage-badges">
                <span>VRM 1.0</span>
                <span>{clips.length || 116} CLIPS</span>
              </div>
              {subtitles && currentText && (
                <div className="subtitle-bar">
                  <span>{currentText}</span>
                </div>
              )}
            </div>
            <div className="playback-bar">
              <div className="playback-buttons">
                <IconButton label="重播" onClick={() => runTranslation(currentText, rate, false)} disabled={!currentText || generating}><RotateCcw size={17} /></IconButton>
                <button type="button" className="play-button" onClick={handleMainPlayback} aria-label={playing ? '暂停' : '播放'} disabled={systemStatus.state !== 'ready' || generating}>
                  {playing ? <Pause size={19} fill="currentColor" /> : <Play size={19} fill="currentColor" />}
                </button>
                <IconButton label="停止" onClick={() => humanRef.current?.stop()}><CircleStop size={17} /></IconButton>
              </div>
              <span className="time-code">{formatTime(currentTime)}</span>
              <input
                className="timeline"
                type="range"
                min="0"
                max={Math.max(duration, 0.01)}
                step="0.01"
                value={Math.min(currentTime, duration || 0)}
                onChange={(event) => humanRef.current?.seek(Number(event.target.value))}
                aria-label="播放进度"
                style={{ '--progress': `${duration ? (currentTime / duration) * 100 : 0}%` }}
              />
              <span className="time-code muted">{formatTime(duration)}</span>
              <select value={rate} onChange={(event) => changeRate(Number(event.target.value))} aria-label="播放倍速">
                {[0.6, 0.8, 1, 1.25, 1.5].map((value) => <option key={value} value={value}>{value}×</option>)}
              </select>
              <IconButton label={subtitles ? '关闭字幕' : '开启字幕'} className={subtitles ? 'is-active' : ''} onClick={() => setSubtitles(!subtitles)}>
                {subtitles ? <Captions size={18} /> : <CaptionsOff size={18} />}
              </IconButton>
            </div>
          </div>

          <section className="panel gloss-panel">
            <div className="panel-heading">
              <div><Sparkles size={16} /><h2>Gloss 序列</h2></div>
              <span className="token-count">{playableTokens.length} TOKENS</span>
            </div>
            <div className="gloss-track">
              {tokens.map((token, index) => {
                const playableIndex = playableTokens.findIndex((item, itemIndex) => tokens.indexOf(item) === index && itemIndex >= 0);
                const isActive = playableIndex >= 0 && playableIndex === activeIndex && sequence;
                return (
                  <button
                    type="button"
                    key={`${token.label}-${index}`}
                    className={`gloss-token ${token.kind} ${isActive ? 'active' : ''}`}
                    disabled={!token.word || token.kind === 'missing'}
                    onClick={() => seekToken(playableIndex)}
                  >
                    <small>{String(index + 1).padStart(2, '0')}</small>
                    <span>{token.label}</span>
                    {token.kind === 'fingerspell' && <em>FS</em>}
                  </button>
                );
              })}
            </div>
          </section>
        </section>

        <aside className="panel history-panel">
          <div className="panel-heading">
            <div><Clock3 size={17} /><h2>最近记录</h2></div>
            {history.length > 0 && <IconButton label="清空记录" onClick={() => setHistory([])}><Trash2 size={15} /></IconButton>}
          </div>
          <HistoryList items={history} onPlay={playHistory} onDelete={(id) => setHistory((items) => items.filter((item) => item.id !== id))} />
          <div className="history-footer"><span>LOCAL</span><span>{history.length}/20</span></div>
        </aside>
      </main>

      {view === 'classroom' && <ClassroomImport onGenerate={generateLesson} onBack={openWorkspace} />}

      {drawer && (
        <div className="drawer-layer" role="presentation">
          <button type="button" className="drawer-backdrop" aria-label="关闭抽屉" onClick={() => setDrawer(null)} />
          <aside className="drawer" role="dialog" aria-modal="true" aria-label={drawer === 'lexicon' ? '手语词库' : drawer === 'history' ? '最近记录' : '设置'}>
            <div className="drawer-header">
              <div>
                {drawer === 'lexicon' ? <Library size={19} /> : drawer === 'history' ? <History size={19} /> : <Settings2 size={19} />}
                <h2>{drawer === 'lexicon' ? '手语词库' : drawer === 'history' ? '最近记录' : '设置'}</h2>
              </div>
              <IconButton label="关闭" onClick={() => setDrawer(null)}><X size={19} /></IconButton>
            </div>

            {drawer === 'lexicon' && (
              <>
                <div className="search-box">
                  <Search size={17} />
                  <input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索" aria-label="搜索手语词库" />
                  {query && <IconButton label="清除搜索" onClick={() => setQuery('')}><X size={14} /></IconButton>}
                </div>
                <div className="lexicon-scroll">
                  {lexiconGroups.map(([group, items]) => (
                    <section className="lexicon-group" key={group}>
                      <h3>{group}<span>{items.length}</span></h3>
                      <div className="lexicon-grid">
                        {items.map((clip) => (
                          <div className="lexicon-item" key={clip.word}>
                            <button type="button" className="word-preview" onClick={() => previewWord(clip)}>
                              {clip.word.startsWith('FS_') ? clip.word.slice(3) : clip.word}
                            </button>
                            <IconButton label={`添加 ${clip.word}`} onClick={() => addWord(clip)}><Plus size={13} /></IconButton>
                          </div>
                        ))}
                      </div>
                    </section>
                  ))}
                  {!lexiconGroups.length && <div className="empty-state">无结果</div>}
                </div>
              </>
            )}

            {drawer === 'history' && (
              <div className="drawer-history">
                <HistoryList items={history} onPlay={playHistory} onDelete={(id) => setHistory((items) => items.filter((item) => item.id !== id))} />
              </div>
            )}

            {drawer === 'settings' && (
              <div className="settings-list">
                <SwitchRow label="字幕" checked={subtitles} onChange={setSubtitles} />
                <SwitchRow label="动态背景" checked={dynamicBackground} onChange={setDynamicBackground} />
                <div className="setting-row static">
                  <span>动作片段</span><strong>{clips.length || '—'}</strong>
                </div>
                <div className="setting-row static">
                  <span>渲染引擎</span><strong>Three.js</strong>
                </div>
                <div className="setting-row static">
                  <span>连接状态</span><strong className={systemStatus.state === 'ready' ? 'success-text' : ''}>{systemStatus.label}</strong>
                </div>
                {systemStatus.state === 'ready' && <div className="settings-check"><Check size={16} />VRM</div>}
              </div>
            )}
          </aside>
        </div>
      )}
    </div>
  );
}
