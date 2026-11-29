const safeUrl = (value) => {
  try {
    const url = new URL(value, location.href);
    return ['http:', 'https:', 'mailto:'].includes(url.protocol) ? url.href : null;
  } catch { return null; }
};

const inline = (text) => {
  const fragment = document.createDocumentFragment();
  const pattern = /(`[^`\n]+`|\*\*[^*\n]+\*\*|(?<![\p{L}\p{N}_])__[^_\n]+__(?![\p{L}\p{N}_])|\*[^*\n]+\*|(?<![\p{L}\p{N}_])_[^_\n]+_(?![\p{L}\p{N}_])|\[([^\]\n]+)\]\(([^)\n]+)\))/gu;
  let cursor = 0;
  for (const match of text.matchAll(pattern)) {
    fragment.append(text.slice(cursor, match.index));
    const token = match[0];
    if (token.startsWith('`')) fragment.append(el('code', {}, token.slice(1, -1)));
    else if (token.startsWith('**') || token.startsWith('__')) fragment.append(el('strong', {}, token.slice(2, -2)));
    else if (token.startsWith('*') || token.startsWith('_')) fragment.append(el('em', {}, token.slice(1, -1)));
    else {
      const href = safeUrl(match[3]);
      fragment.append(href ? el('a', { href, target: '_blank', rel: 'noreferrer noopener' }, match[2]) : match[2]);
    }
    cursor = match.index + token.length;
  }
  fragment.append(text.slice(cursor));
  return fragment;
};

const el = (tag, attrs = {}, ...children) => {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  node.append(...children.flat());
  return node;
};

export function renderMarkdown(value) {
  const root = el('div', { class: 'markdown' });
  const lines = String(value ?? '').replace(/\r\n?/g, '\n').split('\n');
  let paragraph = [], list = null, fence = null;
  const flushParagraph = () => { if (paragraph.length) { root.append(el('p', {}, inline(paragraph.join(' ')))); paragraph = []; } };
  const flushList = () => { if (list) { root.append(list); list = null; } };
  for (const line of lines) {
    if (line.startsWith('```')) {
      if (fence) { root.append(el('pre', {}, el('code', {}, fence.join('\n')))); fence = null; }
      else { flushParagraph(); flushList(); fence = []; }
    } else if (fence) fence.push(line);
    else if (/^\s*$/.test(line)) { flushParagraph(); flushList(); }
    else {
      const heading = line.match(/^(#{1,3})\s+(.+)$/);
      const item = line.match(/^\s*[-*+]\s+(.+)$/);
      if (heading) { flushParagraph(); flushList(); root.append(el(`h${heading[1].length}`, {}, inline(heading[2]))); }
      else if (item) { flushParagraph(); list ??= el('ul', {}); list.append(el('li', {}, inline(item[1]))); }
      else { flushList(); paragraph.push(line.trim()); }
    }
  }
  if (fence) root.append(el('pre', {}, el('code', {}, fence.join('\n'))));
  flushParagraph(); flushList();
  return root;
}