export function bindChatInput(input, form) {
  let composing = false;
  input.addEventListener('compositionstart', () => { composing = true; });
  input.addEventListener('compositionend', () => { composing = false; });
  input.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing || composing) return;
    event.preventDefault();
    if (!input.readOnly && !form.querySelector('[type="submit"]')?.disabled) form.requestSubmit();
  });
  return { isComposing: () => composing };
}