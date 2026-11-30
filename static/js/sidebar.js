const fragment = new URL('../html/sidebar.html', import.meta.url);

export async function mountSidebar(slot) {
  const response = await fetch(fragment, { mode: 'same-origin', redirect: 'error' });
  if (!response.ok) throw new Error(`无法加载侧栏（HTTP ${response.status}）。`);

  const template = document.createElement('template');
  template.innerHTML = await response.text();
  const sidebar = template.content.firstElementChild;
  if (!sidebar?.matches('aside.sidebar')) throw new Error('侧栏片段格式无效。');

  for (const link of sidebar.querySelectorAll('.task-nav a, .sidebar-foot')) {
    const target = new URL(link.getAttribute('href'), fragment);
    if (target.pathname === location.pathname) link.setAttribute('aria-current', 'page');
  }
  slot.replaceWith(sidebar);
  // Native focus scrolling already reveals nested entries: the browser scrolls
  // the history list and then the sidebar only when the target is outside it.
  // Custom scroll math here used to fight the browser and hide #global-search
  // on short viewports, so the markup order now matches the Tab sequence.
  return sidebar;
}
