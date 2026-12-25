import { useEffect, useMemo, useRef, useState } from 'react';
import {
  BookOpen,
  Check,
  ChevronRight,
  FileText,
  FileUp,
  LoaderCircle,
  Presentation,
  Sparkles,
  Trash2,
  UploadCloud,
} from 'lucide-react';
import { toast } from 'sonner';
import { extractLessonText, formatFileSize, LESSON_FILE_ACCEPT, splitLesson } from '@/lib/lessonImport';

const LESSON_EXAMPLES = [
  {
    title: '数学课堂',
    content: '老师今天上课讲函数和方程。同学请看黑板，这个问题怎么回答？知道答案的同学请说。\n\n今天讲函数。我们先看问题，再写答案。不懂的地方请提问。',
  },
  {
    title: '科学课堂',
    content: '今天讲原子和分子。老师做实验，同学看变化。不懂的地方请提问。\n\n请同学看黑板。原子和分子有什么不同？我们知道，物质由很小的粒子组成。',
  },
  {
    title: '课堂导入',
    content: '老师今天上课讲什么？同学请打开书。我们一起学习，谢谢老师和同学。\n\n上节课我们学习了什么？今天先看一个问题，再请同学回答。',
  },
];

export default function ClassroomImport({ onGenerate, onBack }) {
  const fileInputRef = useRef(null);
  const [title, setTitle] = useState('未命名课堂');
  const [content, setContent] = useState('');
  const [fileMeta, setFileMeta] = useState(null);
  const [parsing, setParsing] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [selectedIndex, setSelectedIndex] = useState(0);
  const segments = useMemo(() => splitLesson(content), [content]);
  const selected = segments[selectedIndex] ?? segments[0];

  useEffect(() => {
    if (selectedIndex >= segments.length) setSelectedIndex(0);
  }, [segments.length, selectedIndex]);

  async function importFile(file) {
    if (!file) return;
    setParsing(true);
    try {
      const text = await extractLessonText(file);
      setTitle(file.name.replace(/\.[^.]+$/, '') || '未命名课堂');
      setContent(text);
      setFileMeta({ name: file.name, size: file.size });
      setSelectedIndex(0);
      toast.success(`已解析 ${splitLesson(text).length} 个课堂片段`);
    } catch (error) {
      console.error(error);
      toast.error(error.message || '课堂文件解析失败');
    } finally {
      setParsing(false);
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  }

  function loadExample(example) {
    setTitle(example.title);
    setContent(example.content);
    setFileMeta(null);
    setSelectedIndex(0);
  }

  function clearLesson() {
    setTitle('未命名课堂');
    setContent('');
    setFileMeta(null);
    setSelectedIndex(0);
  }

  return (
    <main className="lesson-page">
      <div className="lesson-toolbar">
        <div className="lesson-title">
          <span><BookOpen size={20} /></span>
          <div><small>LESSON</small><h1>课堂导入</h1></div>
        </div>
        <div className="lesson-steps" aria-label="课堂导入步骤">
          <span className="active">01 导入</span><ChevronRight size={13} />
          <span className={content ? 'active' : ''}>02 分段</span><ChevronRight size={13} />
          <span className={selected ? 'active' : ''}>03 生成</span>
        </div>
        <button type="button" className="lesson-back" onClick={onBack}>实时手语<ChevronRight size={15} /></button>
      </div>

      <div className="lesson-grid">
        <aside className="panel lesson-source-panel">
          <div className="panel-heading">
            <div><FileUp size={17} /><h2>课件导入</h2></div>
            <span className="panel-index">01</span>
          </div>
          <input
            ref={fileInputRef}
            className="lesson-file-input"
            type="file"
            accept={LESSON_FILE_ACCEPT}
            onChange={(event) => importFile(event.target.files?.[0])}
            aria-label="选择课堂文件"
          />
          <button
            type="button"
            className={`lesson-dropzone ${dragging ? 'dragging' : ''} ${parsing ? 'parsing' : ''}`}
            onClick={() => fileInputRef.current?.click()}
            onDragOver={(event) => { event.preventDefault(); setDragging(true); }}
            onDragLeave={() => setDragging(false)}
            onDrop={(event) => {
              event.preventDefault();
              setDragging(false);
              importFile(event.dataTransfer.files?.[0]);
            }}
            disabled={parsing}
          >
            {parsing ? <LoaderCircle className="spin" size={30} /> : <span className="lesson-upload-icon"><UploadCloud size={24} /></span>}
            <strong>{parsing ? '正在解析' : '导入课堂文件'}</strong>
            <p>TXT · Markdown · CSV · DOCX · PPTX · PDF<br /><span>本地解析 · 最大 20 MB</span></p>
          </button>

          {fileMeta && (
            <div className="lesson-file-meta">
              <span><FileText size={17} /></span>
              <div><strong>{fileMeta.name}</strong><small>{formatFileSize(fileMeta.size)}</small></div>
              <Check size={16} />
            </div>
          )}

          <div className="lesson-examples">
            <h3>示例课堂</h3>
            <div>
              {LESSON_EXAMPLES.map((example) => (
                <button type="button" key={example.title} onClick={() => loadExample(example)}>
                  <Presentation size={14} />
                  <span>{example.title}</span>
                </button>
              ))}
            </div>
          </div>
        </aside>

        <section className="panel lesson-editor-panel">
          <div className="panel-heading">
            <div><FileText size={17} /><h2>课堂编辑</h2></div>
            <span className="panel-index">{content.length} 字</span>
          </div>
          <input
            className="lesson-name-input"
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            maxLength={60}
            aria-label="课堂名称"
            placeholder="课堂名称"
          />
          <textarea
            className="lesson-content-input"
            value={content}
            onChange={(event) => { setContent(event.target.value); setFileMeta(null); setSelectedIndex(0); }}
            placeholder="输入或粘贴课堂内容"
            aria-label="课堂内容"
          />
          <div className="lesson-editor-footer">
            <span>{segments.length} 个片段</span>
            {(content || fileMeta) && (
              <button type="button" onClick={clearLesson}><Trash2 size={14} />清空</button>
            )}
          </div>
        </section>

        <aside className="panel lesson-outline-panel">
          <div className="panel-heading">
            <div><Sparkles size={17} /><h2>课堂分段</h2></div>
            <span className="panel-index">03</span>
          </div>
          <div className="lesson-segments">
            {segments.map((segment, index) => (
              <button
                type="button"
                key={`${index}-${segment.slice(0, 12)}`}
                className={`lesson-segment ${index === selectedIndex ? 'active' : ''}`}
                onClick={() => setSelectedIndex(index)}
                aria-pressed={index === selectedIndex}
              >
                <span className="lesson-segment-index">{String(index + 1).padStart(2, '0')}</span>
                <p>{segment}</p>
              </button>
            ))}
            {!segments.length && (
              <div className="lesson-empty">
                <BookOpen size={30} />
                <span>等待课堂内容</span>
              </div>
            )}
          </div>
          <div className="lesson-selection">
            <span>当前片段 · {selected ? `${selectedIndex + 1} / ${segments.length}` : '—'}</span>
            <p>{selected || '选择课堂片段'}</p>
            <button
              type="button"
              className="generate-button lesson-generate"
              disabled={!selected || parsing}
              onClick={() => onGenerate(selected)}
            >
              <Sparkles size={17} />
              <span>生成此段手语</span>
              <ChevronRight size={17} />
            </button>
          </div>
        </aside>
      </div>
    </main>
  );
}
