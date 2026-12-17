// One rounded select interaction for every real Web page.
//
// The native <select> stays the single form control: it keeps its id, label,
// options, disabled state, focus and change event.  This module only adds a
// rounded chevron around it and replaces the platform popup with a rounded
// listbox, so the popup can be positioned inside a narrow viewport and can be
// dismissed with Escape or an outside click.
const VIEWPORT_MARGIN = 10;
const MENU_GAP = 6;
const MENU_MAX_HEIGHT = 320;

const instances = new WeakMap();
let activeInstance = null;
let menuSequence = 0;
let pageObserved = false;

const optionNodes = (menu) => [...menu.querySelectorAll('[role="option"]')];

function labelText(select) {
  const labeled = select.getAttribute('aria-label')?.trim();
  if (labeled) return labeled;
  const label = select.labels?.[0];
  if (!label) return '';
  // The label may wrap the select, so drop the control (and its option text)
  // before using the remaining text as the listbox name.
  const clone = label.cloneNode(true);
  for (const nested of clone.querySelectorAll('select')) nested.remove();
  return (clone.textContent ?? '').replace(/\s+/g, ' ').trim();
}

const optionText = (option) => (option.label || option.textContent || '').replace(/\s+/g, ' ').trim();
const wrap = (value, length) => ((value % length) + length) % length;

function isEnabled(node) { return !!node && !node.hidden && node.getAttribute('aria-disabled') !== 'true'; }

// A disabled <optgroup> disables every child, even though the child option's
// own `disabled` property stays false.  Both rendering and commits must agree
// on this single definition so the custom listbox never selects a group child
// the platform picker would refuse.
function optionDisabled(option) {
  return Boolean(option?.disabled || option?.closest('optgroup')?.disabled);
}

function firstEnabled(menu) {
  const nodes = optionNodes(menu);
  const index = nodes.findIndex(isEnabled);
  return index >= 0 ? index : -1;
}

function stepEnabled(menu, from, step) {
  const nodes = optionNodes(menu);
  if (!nodes.length) return -1;
  for (let offset = 1; offset <= nodes.length; offset++) {
    const index = wrap(from + step * offset, nodes.length);
    if (isEnabled(nodes[index])) return index;
  }
  return nodes[from] && isEnabled(nodes[from]) ? from : -1;
}

function setActive(instance, index) {
  const nodes = optionNodes(instance.menu);
  instance.activeIndex = index;
  for (const [position, node] of nodes.entries()) node.dataset.active = String(position === index);
  const active = nodes[index];
  if (active) {
    instance.select.setAttribute('aria-activedescendant', active.id);
    instance.search?.setAttribute('aria-activedescendant', active.id);
    active.scrollIntoView?.({ block: 'nearest' });
  } else {
    instance.search?.removeAttribute('aria-activedescendant');
    instance.select.removeAttribute('aria-activedescendant');
  }
}

function close(instance, { focus = false } = {}) {
  if (!instance) return;
  instance.menu.hidden = true;
  instance.menu.removeAttribute('style');
  instance.wrapper.dataset.open = 'false';
  instance.select.setAttribute('aria-expanded', 'false');
  instance.select.removeAttribute('aria-activedescendant');
  instance.open = false;
  // A closed menu ends the current typeahead session.  Without this reset an
  // Escape (or Tab, outside click, another select, or a commit) would leave the
  // canceled letters buffered, so an immediately reopened menu would join a new
  // letter to the old query instead of searching it.  Multiple letters typed
  // while the menu stays open still accumulate.
  instance.typed = '';
  instance.typedAt = 0;
  if (activeInstance === instance) activeInstance = null;
  if (focus) instance.select.focus({ preventScroll: true });
}

function addSessionSearch(instance, nodes) {
  const { menu } = instance;
  const bar = document.createElement('div');
  bar.className = 'session-search-bar';
  const input = document.createElement('input');
  input.type = 'search';
  input.placeholder = '搜索工作区或会话';
  input.setAttribute('aria-label', input.placeholder);
  input.setAttribute('aria-controls', menu.id);
  input.autocomplete = 'off';
  instance.search = input;
  const empty = document.createElement('div');
  empty.className = 'select-no-results';
  empty.setAttribute('role', 'status');
  empty.textContent = '没有匹配的会话';
  empty.hidden = true;
  input.oninput = () => {
    const terms = input.value.trim().toLowerCase().split(/\s+/);
    for (const node of nodes) node.hidden = !terms.every(term => node.textContent.toLowerCase().includes(term));
    const index = firstEnabled(menu);
    empty.hidden = index !== -1;
    menu.scrollTop = 0;
    setActive(instance, index);
  };
  input.onkeydown = event => {
    if (event.isComposing) return;
    if (event.key === 'Tab') return close(instance, { focus: true });
    if (event.key === 'Enter') {
      event.preventDefault();
      if (instance.activeIndex >= 0) commit(instance, instance.activeIndex);
    } else if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
      event.preventDefault();
      setActive(instance, stepEnabled(menu, instance.activeIndex, event.key === 'ArrowUp' ? -1 : 1));
    }
  };
  bar.append(input);
  menu.prepend(bar);
  menu.append(empty);
}

function renderMenu(instance) {
  const { select, menu } = instance;
  const selected = select.selectedIndex;
  const nodes = [...select.options].map((option, index) => {
    const node = document.createElement('div');
    node.className = 'select-option';
    node.id = `${menu.id}-option-${index}`;
    node.setAttribute('role', 'option');
    node.setAttribute('aria-selected', String(index === selected));
    if (optionDisabled(option)) node.setAttribute('aria-disabled', 'true');
    node.dataset.index = String(index);
    node.textContent = optionText(option);
    return node;
  });
  menu.replaceChildren(...nodes);
  if (select.dataset.sessionSearch) addSessionSearch(instance, nodes);
  const name = labelText(select);
  if (name) menu.setAttribute('aria-label', name);
  else menu.removeAttribute('aria-label');
  const initial = selected >= 0 && isEnabled(nodes[selected]) ? selected : firstEnabled(menu);
  setActive(instance, initial);
}

function position(instance) {
  const { select, menu } = instance;
  if (menu.hidden) return;
  const trigger = select.getBoundingClientRect();
  const viewportWidth = document.documentElement.clientWidth || window.innerWidth;
  const viewportHeight = document.documentElement.clientHeight || window.innerHeight;
  const maxWidth = Math.max(1, viewportWidth - VIEWPORT_MARGIN * 2);
  menu.style.visibility = 'hidden';
  menu.style.left = `${VIEWPORT_MARGIN}px`;
  menu.style.top = `${VIEWPORT_MARGIN}px`;
  menu.style.inlineSize = 'max-content';
  menu.style.maxInlineSize = `${maxWidth}px`;
  // Measure unwrapped text independently of the trigger, selected mark and scrollbar.
  const range = document.createRange();
  let longest = 0;
  for (const option of optionNodes(menu)) {
    range.selectNodeContents(option);
    longest = Math.max(longest, range.getBoundingClientRect().width);
  }
  const width = Math.min(Math.max(instance.search ? 320 : 220, trigger.width, Math.ceil(longest) + 86, menu.scrollWidth + 20), maxWidth);
  menu.style.inlineSize = `${Math.round(width)}px`;
  const height = Math.min(menu.getBoundingClientRect().height, MENU_MAX_HEIGHT);
  let left = trigger.left;
  if (left + width > viewportWidth - VIEWPORT_MARGIN) left = viewportWidth - VIEWPORT_MARGIN - width;
  left = Math.max(VIEWPORT_MARGIN, left);
  let top = trigger.bottom + MENU_GAP;
  const spaceBelow = viewportHeight - trigger.bottom - MENU_GAP - VIEWPORT_MARGIN;
  const spaceAbove = trigger.top - MENU_GAP - VIEWPORT_MARGIN;
  if (height > spaceBelow && spaceAbove > spaceBelow) top = trigger.top - MENU_GAP - height;
  top = Math.max(VIEWPORT_MARGIN, top);
  const available = viewportHeight - top - VIEWPORT_MARGIN;
  menu.style.maxBlockSize = `${Math.max(96, Math.min(MENU_MAX_HEIGHT, available))}px`;
  menu.style.left = `${Math.round(left)}px`;
  menu.style.top = `${Math.round(top)}px`;
  menu.style.visibility = '';
}

function open(instance, { startAt = 'selected' } = {}) {
  if (!instance || instance.open || instance.select.disabled) return;
  if (!instance.select.options.length) return;
  if (activeInstance) close(activeInstance);
  renderMenu(instance);
  instance.menu.hidden = false;
  instance.open = true;
  instance.wrapper.dataset.open = 'true';
  instance.select.setAttribute('aria-expanded', 'true');
  activeInstance = instance;
  instance.select.focus({ preventScroll: true });
  if (startAt === 'last') setActive(instance, stepEnabled(instance.menu, firstEnabled(instance.menu), -1));
  else if (startAt === 'first') setActive(instance, firstEnabled(instance.menu));
  position(instance);
  if (instance.search) {
    instance.search.focus({ preventScroll: true });
    setActive(instance, instance.activeIndex);
  }
}

function commit(instance, index) {
  const option = instance.select.options[index];
  // Re-read the live control state: a menu rendered before a disabled change
  // must not commit an option that is now unavailable.
  if (!option || optionDisabled(option) || instance.select.disabled) return;
  const changed = instance.select.selectedIndex !== index;
  instance.select.selectedIndex = index;
  if (changed) {
    instance.select.dispatchEvent(new Event('input', { bubbles: true }));
    instance.select.dispatchEvent(new Event('change', { bubbles: true }));
  }
  close(instance, { focus: true });
}

function typeaheadIndex(menu, query) {
  const nodes = optionNodes(menu);
  const needle = query.toLocaleLowerCase();
  if (!needle) return -1;
  const start = Math.max(0, nodes.findIndex((node) => node.dataset.active === 'true'));
  for (let offset = 0; offset < nodes.length; offset++) {
    const index = (start + offset) % nodes.length;
    if (isEnabled(nodes[index]) && nodes[index].textContent.toLocaleLowerCase().startsWith(needle)) return index;
  }
  return -1;
}

function destroy(select) {
  const instance = instances.get(select);
  if (!instance || select.isConnected) return;
  instances.delete(select);
  instance.observer.disconnect();
  instance.menu.remove();
  if (activeInstance === instance) activeInstance = null;
}

function enhance(select) {
  if (instances.has(select) || select.multiple || (select.size ?? 0) > 1) return;
  const instance = { select, wrapper: null, menu: null, activeIndex: -1, open: false, typed: '', typedAt: 0 };
  const wrapper = document.createElement('span');
  wrapper.className = 'select-control';
  wrapper.dataset.selectControl = 'true';
  select.before(wrapper);
  wrapper.append(select);
  const menu = document.createElement('div');
  menu.className = 'select-menu';
  menu.id = `${select.id || `select-${++menuSequence}`}-listbox`;
  menu.hidden = true;
  menu.setAttribute('role', 'listbox');
  document.body.append(menu);
  select.dataset.selectEnhanced = 'true';
  select.setAttribute('aria-haspopup', 'listbox');
  select.setAttribute('aria-expanded', 'false');
  select.setAttribute('aria-controls', menu.id);
  instance.wrapper = wrapper;
  instance.menu = menu;

  // Keep the platform picker from opening; the click below draws the shared
  // rounded listbox instead.  mousedown is canceled so Chrome never paints its
  // native popup over the custom one.
  select.addEventListener('mousedown', (event) => {
    if (event.button === 0) event.preventDefault();
  });
  select.addEventListener('click', (event) => {
    event.preventDefault();
    if (select.disabled) return;
    if (instance.open) close(instance);
    else open(instance);
  });
  select.addEventListener('keydown', (event) => {
    if (select.disabled) return;
    const key = event.key;
    if (key === 'Escape') {
      if (instance.open) {
        event.preventDefault();
        event.stopPropagation();
        close(instance);
      }
      return;
    }
    if (key === 'Tab') {
      if (instance.open) close(instance);
      return;
    }
    if (key === 'ArrowDown' || key === 'ArrowUp') {
      event.preventDefault();
      if (!instance.open) open(instance, { startAt: key === 'ArrowUp' ? 'last' : 'selected' });
      else setActive(instance, stepEnabled(instance.menu, instance.activeIndex, key === 'ArrowDown' ? 1 : -1));
      return;
    }
    if (key === 'Home' || key === 'End') {
      if (!instance.open) return;
      event.preventDefault();
      setActive(instance, key === 'Home' ? firstEnabled(instance.menu)
        : stepEnabled(instance.menu, firstEnabled(instance.menu), -1));
      return;
    }
    if (key === 'Enter' || key === ' ' || key === 'Spacebar') {
      event.preventDefault();
      if (!instance.open) open(instance);
      else if (instance.activeIndex >= 0) commit(instance, instance.activeIndex);
      return;
    }
    if (key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
      // Native selects commit on bare letter keys.  Here the custom menu owns
      // typeahead: suppress the native default so Escape can still cancel and
      // only Enter or a click may change the value.
      event.preventDefault();
      const now = Date.now();
      instance.typed = now - instance.typedAt > 500 ? key : instance.typed + key;
      instance.typedAt = now;
      if (!instance.open) open(instance);
      const index = typeaheadIndex(instance.menu, instance.typed);
      if (index >= 0) setActive(instance, index);
    }
  });

  // The popup lives at document level so a wrapping <label> cannot forward its
  // clicks back to the select (or inherit the label's hidden state).
  menu.addEventListener('mousedown', (event) => { if (event.target !== instance.search) event.preventDefault(); });
  menu.addEventListener('mousemove', (event) => {
    const node = event.target.closest?.('.select-option');
    if (node && isEnabled(node)) setActive(instance, Number(node.dataset.index));
  });
  menu.addEventListener('click', (event) => {
    if (event.target === instance.search) return;
    event.preventDefault();
    event.stopPropagation();
    const node = event.target.closest?.('.select-option');
    if (node) commit(instance, Number(node.dataset.index));
  });

  select.addEventListener('change', () => {
    if (instance.open) renderMenu(instance);
  });

  instance.observer = new MutationObserver(() => {
    if (!select.isConnected) {
      destroy(select);
      return;
    }
    if (select.disabled || !select.options.length) {
      if (instance.open) close(instance);
      return;
    }
    if (instance.open) renderMenu(instance);
  });
  instance.observer.observe(select, {
    childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ['disabled'],
  });
  instances.set(select, instance);
}

function enhanceWithin(root) {
  if (!root) return;
  if (root.matches?.('select')) enhance(root);
  for (const select of root.querySelectorAll?.('select') ?? []) enhance(select);
}

function observePage() {
  if (pageObserved) return;
  pageObserved = true;
  new MutationObserver((records) => {
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (node.nodeType === 1) enhanceWithin(node);
      }
      for (const node of record.removedNodes) {
        if (node.nodeType !== 1) continue;
        if (node.matches('select')) destroy(node);
        for (const select of node.querySelectorAll?.('select') ?? []) destroy(select);
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
  document.addEventListener('pointerdown', (event) => {
    if (!activeInstance) return;
    if (event.target === activeInstance.select || activeInstance.menu.contains(event.target)) return;
    close(activeInstance);
  }, true);
  // Pointer events cover real usage; the click capture also covers programmatic
  // activation of an outside element (for example a test or an assistive tool).
  document.addEventListener('click', (event) => {
    if (!activeInstance) return;
    if (event.target === activeInstance.select || activeInstance.menu.contains(event.target)) return;
    close(activeInstance);
  }, true);
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || !activeInstance || event.target === activeInstance.select) return;
    if (event.isComposing) return;
    event.preventDefault();
    close(activeInstance, { focus: true });
  }, true);
  window.addEventListener('resize', () => { if (activeInstance) position(activeInstance); });
  window.addEventListener('scroll', event => { if (activeInstance && event.target !== activeInstance.menu) position(activeInstance); }, true);
}

// Progressive enhancement: call once per real Web page, after parsing.  The
// document observer then catches selects created later (for example the
// dynamically mounted provider form).
export function mountSelectControls(root = document) {
  observePage();
  enhanceWithin(root);
}
