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
  sidebar.addEventListener('focusin', (event) => {
    if (event.target.matches('.sidebar a, .sidebar input, .sidebar select, .sidebar button')) {
      const reveal = () => {
        let visible = false;
        for (let attempt = 0; attempt < 3; attempt++) {
          const sidebarBox = sidebar.getBoundingClientRect();
          const targetBox = event.target.getBoundingClientRect();
          const visibleTop = Math.max(sidebarBox.top, 0);
          const visibleBottom = Math.min(sidebarBox.bottom, window.innerHeight);
          const targetCenter = (targetBox.top + targetBox.bottom) / 2;
          const sidebarCenter = (visibleTop + visibleBottom) / 2;
          visible = targetCenter >= visibleTop && targetCenter <= visibleBottom;
          if (visible) break;
          if (targetBox.top < visibleTop) sidebar.scrollTop -= visibleTop - targetBox.top;
          else if (targetBox.bottom > visibleBottom) sidebar.scrollTop += targetBox.bottom - visibleBottom;
          else if (targetCenter < sidebarCenter) sidebar.scrollTop -= sidebarCenter - targetCenter;
          else sidebar.scrollTop += targetCenter - sidebarCenter;
        }
        if (!visible) requestAnimationFrame(reveal);
      };
      reveal();
      requestAnimationFrame(reveal);
    }
  });
  return sidebar;
}