const SAFE_PROTOCOLS = new Set(['http:', 'https:', 'mailto:']);

function safeHref(value) {
  const trimmed = value.trim();
  if (!trimmed) return null;
  try {
    const protocol = new URL(trimmed, 'https://example.invalid/').protocol;
    return SAFE_PROTOCOLS.has(protocol) ? trimmed : null;
  } catch {
    return null;
  }
}

function inline(document, value) {
  const fragment = document.createDocumentFragment();
  const pattern = /!\[([^\]]*)\]\(([^)\s]+)(?:\s+["']([^"']*)["'])?\)|\[([^\]]+)\]\(([^)\s]+)\)|(`[^`\n]+`)|\*\*([^*\n]+)\*\*|__([^_\n]+)__|\*([^*\n]+)\*|_([^_\n]+)_/g;
  let position = 0;
  for (const match of value.matchAll(pattern)) {
    const text = match[0];
    const index = match.index;
    if (index > position) fragment.append(document.createTextNode(value.slice(position, index)));
    if (match[1] !== undefined) {
      const href = safeHref(match[2]);
      if (href) {
        const image = document.createElement('img');
        image.setAttribute('src', href);
        image.setAttribute('alt', match[1]);
        if (match[3]) image.setAttribute('title', match[3]);
        fragment.append(image);
      } else fragment.append(document.createTextNode(text));
    } else if (match[4] !== undefined) {
      const href = safeHref(match[5]);
      if (href) {
        const link = document.createElement('a');
        link.setAttribute('href', href);
        link.append(inline(document, match[4]));
        fragment.append(link);
      } else fragment.append(document.createTextNode(text));
    } else if (match[6] !== undefined) {
      const code = document.createElement('code');
      code.textContent = match[6].slice(1, -1);
      fragment.append(code);
    } else {
      const tag = match[7] !== undefined || match[8] !== undefined ? 'strong' : 'em';
      const content = match[7] ?? match[8] ?? match[9] ?? match[10];
      const element = document.createElement(tag);
      element.append(inline(document, content));
      fragment.append(element);
    }
    position = index + text.length;
  }
  if (position < value.length) fragment.append(document.createTextNode(value.slice(position)));
  return fragment;
}

export function renderMarkdown(text, document) {
  if (!document || typeof document.createDocumentFragment !== 'function') {
    throw new TypeError('renderMarkdown requires a Document');
  }
  const source = String(text ?? '').replace(/\r\n?/g, '\n');
  const fragment = document.createDocumentFragment();
  const lines = source.split('\n');
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (/^\s*$/.test(line)) { index += 1; continue; }
    const fence = line.match(/^\s*```(?:\s*[^`]*)?\s*$/);
    if (fence) {
      const codeLines = [];
      index += 1;
      while (index < lines.length && !/^\s*```\s*$/.test(lines[index])) codeLines.push(lines[index++]);
      if (index < lines.length) index += 1;
      const pre = document.createElement('pre');
      const code = document.createElement('code');
      code.textContent = codeLines.join('\n');
      pre.append(code); fragment.append(pre); continue;
    }
    const heading = line.match(/^\s*(#{1,6})\s+(.+?)\s*#*\s*$/);
    if (heading) {
      const element = document.createElement(`h${heading[1].length}`);
      element.append(inline(document, heading[2])); fragment.append(element); index += 1; continue;
    }
    const list = line.match(/^\s*([-*+] |\d+[.] )(.+)$/);
    if (list) {
      const ordered = /^\d/.test(list[1]);
      const element = document.createElement(ordered ? 'ol' : 'ul');
      while (index < lines.length) {
        const item = lines[index].match(/^\s*([-*+] |\d+[.] )(.+)$/);
        if (!item || /^\d/.test(item[1]) !== ordered) break;
        const li = document.createElement('li'); li.append(inline(document, item[2])); element.append(li); index += 1;
      }
      fragment.append(element); continue;
    }
    if (/^\s*> ?/.test(line)) {
      const quote = document.createElement('blockquote');
      while (index < lines.length && /^\s*> ?/.test(lines[index])) {
        const paragraph = document.createElement('p'); paragraph.append(inline(document, lines[index].replace(/^\s*> ?/, ''))); quote.append(paragraph); index += 1;
      }
      fragment.append(quote); continue;
    }
    const paragraphLines = [line]; index += 1;
    while (index < lines.length && !/^\s*$/.test(lines[index]) && !/^(\s*#{1,6}\s|\s*```|\s*[-*+] |\s*\d+[.] |\s*> ?)/.test(lines[index])) paragraphLines.push(lines[index++]);
    const paragraph = document.createElement('p'); paragraph.append(inline(document, paragraphLines.join('\n'))); fragment.append(paragraph);
  }
  return fragment;
}