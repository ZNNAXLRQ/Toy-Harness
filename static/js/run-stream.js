export async function consumeRunStream(response, { onEvent, onResult } = {}) {
  if (!response.ok || !response.body) throw new Error(`增量连接失败（HTTP ${response.status}）。`);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let terminal = false;
  const interrupted = (cause) => new Error('增量连接中断；本轮未自动重试。', { cause });
  const parseFrame = (raw) => {
    for (const line of raw.split(/\r?\n/)) {
      if (!line.trim() || line.startsWith(':')) continue;
      const payload = line.startsWith('data:') ? line.slice(5).trim() : line;
      let value;
      try { value = JSON.parse(payload); }
      catch (error) { throw interrupted(error); }
      if (value.type === 'result') {
        terminal = true;
        onResult?.(value.result, value.events ?? []);
      } else if (value.type === 'error') {
        terminal = true;
        throw new Error(value.error === 'provider_unavailable'
          ? '服务端模型未能初始化，请检查服务端配置。'
          : 'Web 服务内部错误。');
      } else onEvent?.(value.event ?? value);
    }
  };
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value ?? new Uint8Array(), { stream: !done });
      const frames = buffer.split('\n\n');
      buffer = frames.pop() ?? '';
      frames.forEach(parseFrame);
      if (done) break;
    }
    if (buffer.trim()) parseFrame(buffer);
    if (!terminal) throw interrupted(new Error('stream ended without a terminal frame'));
  } catch (error) {
    if (error.message === '服务端模型未能初始化，请检查服务端配置。' || error.message === 'Web 服务内部错误。') throw error;
    if (error.message === '增量连接中断；本轮未自动重试。') throw error;
    throw interrupted(error);
  } finally {
    reader.releaseLock();
  }
}