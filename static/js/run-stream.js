export async function consumeRunStream(response, { onEvent, onResult } = {}) {
  if (!response.ok || !response.body) throw new Error(`增量连接失败（HTTP ${response.status}）。`);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  const consume = (raw) => {
    for (const line of raw.split(/\r?\n/)) {
      if (!line.trim() || line.startsWith(':')) continue;
      const payload = line.startsWith('data:') ? line.slice(5).trim() : line;
      try {
        const value = JSON.parse(payload);
        if (value.type === 'result') onResult?.(value.result, value.events ?? []);
        else onEvent?.(value.event ?? value);
      } catch { /* wait for the rest of a partial JSON frame */ }
    }
  };
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value ?? new Uint8Array(), { stream: !done });
      const frames = buffer.split('\n\n');
      buffer = frames.pop() ?? '';
      frames.forEach(consume);
      if (done) break;
    }
    if (buffer.trim()) consume(buffer);
  } catch (error) {
    throw new Error('增量连接中断；本轮未自动重试。', { cause: error });
  }
}