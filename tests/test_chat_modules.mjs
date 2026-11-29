import assert from 'node:assert/strict';
import test from 'node:test';
import { renderMarkdown } from '../static/js/markdown.js';
import { bindChatInput } from '../static/js/chat-input.js';

class FakeNode {
  constructor(type, name = '', value = '') {
    this.nodeType = type;
    this.nodeName = name;
    this.value = value;
    this.children = [];
    this.attributes = new Map();
  }

  append(...nodes) {
    for (const node of nodes) {
      if (node.nodeType === 11) this.children.push(...node.children);
      else this.children.push(node);
    }
  }

  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.get(name) ?? null; }

  get textContent() {
    return this.nodeType === 3 ? this.value : this.children.map((child) => child.textContent).join('');
  }

  set textContent(value) {
    this.children = [new FakeNode(3, '#text', String(value))];
  }
}

const document = {
  createDocumentFragment: () => new FakeNode(11, '#document-fragment'),
  createElement: (name) => new FakeNode(1, name.toUpperCase()),
  createTextNode: (value) => new FakeNode(3, '#text', String(value)),
};

function elementNames(fragment) {
  return fragment.children.filter((node) => node.nodeType === 1).map((node) => node.nodeName.toLowerCase());
}

test('renderMarkdown returns DOM nodes for common block and inline Markdown', () => {
  const fragment = renderMarkdown('# Title\n\n- **bold**\n- [link](https://example.com)\n\n```js\nconst x = 1;\n```', document);

  assert.equal(fragment.nodeType, 11);
  assert.deepEqual(elementNames(fragment), ['h1', 'ul', 'pre']);
  assert.equal(fragment.children[0].textContent, 'Title');
  const list = fragment.children[1];
  assert.equal(list.children[0].children[0].nodeName, 'STRONG');
  assert.equal(list.children[0].textContent, 'bold');
  assert.equal(list.children[1].children[0].nodeName, 'A');
  assert.equal(list.children[1].children[0].getAttribute('href'), 'https://example.com');
  assert.equal(fragment.children[2].children[0].textContent, 'const x = 1;');
});

test('renderMarkdown treats raw HTML as text and rejects unsafe link protocols', () => {
  const source = '<script>alert(1)</script> ![remote](https://example.invalid/pixel) ![relative](//cdn.example.invalid/pixel) ![local](/pixel) [bad](javascript:alert) [also-bad](data:text/html,x) [good](mailto:user@example.com)';
  const fragment = renderMarkdown(source, document);

  assert.deepEqual(elementNames(fragment), ['p']);
  assert.equal(fragment.children[0].children.some((node) => node.nodeName === 'SCRIPT'), false);
  assert.match(fragment.children[0].textContent, /<script>alert\(1\)<\/script>/);
  assert.equal(fragment.children[0].children.filter((node) => node.nodeName === 'A').length, 1);
  assert.equal(fragment.children[0].children.some((node) => node.nodeName === 'IMG'), false);
  assert.match(fragment.children[0].textContent, /!\[remote\]\(https:\/\/example\.invalid\/pixel\)/);
  assert.match(fragment.children[0].textContent, /!\[relative\]\(\/\/cdn\.example\.invalid\/pixel\)/);
  assert.match(fragment.children[0].textContent, /!\[local\]\(\/pixel\)/);
  assert.equal(fragment.children[0].children.find((node) => node.nodeName === 'A').getAttribute('href'), 'mailto:user@example.com');
  assert.match(fragment.children[0].textContent, /\[bad\]\(javascript:alert\)/);
});

test('renderMarkdown normalizes line endings, preserves code text, and validates its document argument', () => {
  const fragment = renderMarkdown('one\r\ntwo\rthree', document);
  assert.equal(fragment.children[0].textContent, 'one\ntwo\nthree');
  assert.throws(() => renderMarkdown('text'), /requires a Document/);
});

class FakeEventTarget {
  constructor() { this.listeners = new Map(); }
  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) ?? [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }
  removeEventListener(type, listener) {
    this.listeners.set(type, (this.listeners.get(type) ?? []).filter((item) => item !== listener));
  }
  emit(type, event = {}) {
    for (const listener of this.listeners.get(type) ?? []) listener(event);
  }
}

test('bindChatInput submits Enter, preserves Shift+Enter, and ignores composition', () => {
  const input = new FakeEventTarget();
  const form = { requestSubmit: () => { form.submits += 1; }, submits: 0 };
  const unbind = bindChatInput(input, form);
  const enter = { key: 'Enter', shiftKey: false, isComposing: false, prevented: false, preventDefault() { this.prevented = true; } };

  input.emit('keydown', enter);
  assert.equal(form.submits, 1);
  assert.equal(enter.prevented, true);

  const newline = { key: 'Enter', shiftKey: true, preventDefault() { this.prevented = true; } };
  input.emit('keydown', newline);
  assert.equal(form.submits, 1);
  assert.equal(newline.prevented, undefined);

  input.emit('compositionstart');
  input.emit('keydown', { ...enter, prevented: false });
  assert.equal(form.submits, 1);
  input.emit('compositionend');
  input.emit('keydown', { ...enter, prevented: false });
  assert.equal(form.submits, 2);

  unbind();
  input.emit('keydown', enter);
  assert.equal(form.submits, 2);
});

test('bindChatInput ignores non-Enter keys and event-level composing state', () => {
  const input = new FakeEventTarget();
  const form = { requestSubmit: () => { form.submits += 1; }, submits: 0 };
  bindChatInput(input, form);
  input.emit('keydown', { key: 'a', isComposing: false, preventDefault() { throw new Error('must not prevent'); } });
  input.emit('keydown', { key: 'Enter', isComposing: true, preventDefault() { throw new Error('must not prevent'); } });
  input.emit('compositionstart');
  input.emit('compositionend');
  input.emit('keydown', { key: 'Enter', keyCode: 229, isComposing: false, preventDefault() { throw new Error('must not prevent'); } });
  assert.equal(form.submits, 0);
  input.emit('keydown', { key: 'Enter', keyCode: 13, isComposing: false, prevented: false, preventDefault() { this.prevented = true; } });
  assert.equal(form.submits, 1);
  assert.throws(() => bindChatInput(null, form), /requires an input and form/);
});