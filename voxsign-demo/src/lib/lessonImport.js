const MAX_FILE_SIZE = 20 * 1024 * 1024;

export const LESSON_FILE_ACCEPT = '.txt,.md,.markdown,.csv,.docx,.pptx,.pdf';

function cleanLessonText(value) {
  return String(value ?? '')
    .replace(/\r\n?/g, '\n')
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, '')
    .split('\n')
    .map((line) => line.trim())
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

function splitLongText(text, maxLength) {
  const chunks = [];
  for (let index = 0; index < text.length; index += maxLength) {
    chunks.push(text.slice(index, index + maxLength));
  }
  return chunks;
}

export function splitLesson(text, maxLength = 160) {
  const paragraphs = cleanLessonText(text).split(/\n+/).filter(Boolean);
  const segments = [];
  let current = '';

  for (const paragraph of paragraphs) {
    const sentences = paragraph.match(/[^。！？!?；;]+[。！？!?；;]?/g) ?? [paragraph];
    for (const sentence of sentences) {
      const cleanSentence = sentence.trim();
      if (!cleanSentence) continue;
      if (cleanSentence.length > maxLength) {
        if (current) {
          segments.push(current);
          current = '';
        }
        segments.push(...splitLongText(cleanSentence, maxLength));
        continue;
      }
      const candidate = `${current}${cleanSentence}`;
      if (current && candidate.length > maxLength) {
        segments.push(current);
        current = cleanSentence;
      } else {
        current = candidate;
      }
    }
    if (current) {
      segments.push(current);
      current = '';
    }
  }
  return segments;
}

async function extractDocx(file) {
  const mammoth = await import('mammoth');
  const arrayBuffer = await file.arrayBuffer();
  const result = await mammoth.extractRawText({ arrayBuffer });
  return result.value;
}

async function extractPptx(file) {
  const { default: JSZip } = await import('jszip');
  const zip = await JSZip.loadAsync(await file.arrayBuffer());
  const slideNames = Object.keys(zip.files)
    .filter((name) => /^ppt\/slides\/slide\d+\.xml$/.test(name))
    .sort((a, b) => Number(a.match(/slide(\d+)/)?.[1]) - Number(b.match(/slide(\d+)/)?.[1]));
  const parser = new DOMParser();
  const slides = [];
  for (const name of slideNames) {
    const xml = await zip.file(name)?.async('string');
    if (!xml) continue;
    const document = parser.parseFromString(xml, 'application/xml');
    const text = [...document.getElementsByTagName('a:t')]
      .map((node) => node.textContent.trim())
      .filter(Boolean)
      .join(' ');
    if (text) slides.push(text);
  }
  if (!slides.length) throw new Error('PPTX 中未找到可读取的文字');
  return slides.join('\n\n');
}

async function extractPdf(file) {
  const pdfjs = await import('pdfjs-dist');
  const { default: workerUrl } = await import('pdfjs-dist/build/pdf.worker.min.mjs?url');
  pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;
  const document = await pdfjs.getDocument({ data: new Uint8Array(await file.arrayBuffer()) }).promise;
  const pages = [];
  for (let pageNumber = 1; pageNumber <= document.numPages; pageNumber += 1) {
    const page = await document.getPage(pageNumber);
    const content = await page.getTextContent();
    const text = content.items.map((item) => `${item.str}${item.hasEOL ? '\n' : ' '}`).join('').trim();
    if (text) pages.push(text);
  }
  if (!pages.length) throw new Error('PDF 中未找到可读取的文字');
  return pages.join('\n\n');
}

export async function extractLessonText(file) {
  if (!file) throw new Error('请选择课堂文件');
  if (file.size > MAX_FILE_SIZE) throw new Error('文件不能超过 20 MB');
  const extension = file.name.split('.').pop()?.toLowerCase();
  let text;
  if (['txt', 'md', 'markdown', 'csv'].includes(extension)) text = await file.text();
  else if (extension === 'docx') text = await extractDocx(file);
  else if (extension === 'pptx') text = await extractPptx(file);
  else if (extension === 'pdf') text = await extractPdf(file);
  else throw new Error('支持 TXT、Markdown、CSV、DOCX、PPTX、PDF');
  const cleanText = cleanLessonText(text);
  if (!cleanText) throw new Error('文件中未找到可读取的文字');
  return cleanText;
}

export function formatFileSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
