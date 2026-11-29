export async function consumeRunStream(response, { onEvent, onResult } = {}) {
  if (!response.ok || !response.body) throw new Error(`增量连接失败（HTTP ${response.status}）。`);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let terminal = false;
  let eventRunId;
  let resultValue;
  let resultEvents;
  const interrupted = (cause) => new Error('增量连接中断；本轮未自动重试。', { cause });
  const object = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
  const validEvent = (event) => object(event) && typeof event.run_id === 'string' &&
    Number.isInteger(event.seq) && typeof event.kind === 'string';
  const validResult = (result, events) => object(result) && typeof result.run_id === 'string' &&
    typeof result.success === 'boolean' && typeof result.response === 'string' && Array.isArray(events) &&
    events.every((event) => validEvent(event) && event.run_id === result.run_id) &&
    (eventRunId === undefined || eventRunId === result.run_id);
  const parseFrame = (raw) => {
    for (const line of raw.split(/\r?\n/)) {
      if (!line.trim() || line.startsWith(':')) continue;
      const payload = line.startsWith('data:') ? line.slice(5).trim() : line;
      let value;
      try { value = JSON.parse(payload); }
      catch (error) { throw interrupted(error); }
      if (terminal) throw interrupted(new Error('invalid frame after terminal frame'));
      if (value.type === 'result') {
        if (!validResult(value.result, value.events)) throw interrupted(new Error('invalid result frame'));
        terminal = true;
        resultValue = value.result;
        resultEvents = value.events;
      } else if (value.type === 'error') {
        if (typeof value.error !== 'string') throw interrupted(new Error('invalid error frame'));
        terminal = true;
        throw new Error(value.error === 'provider_unavailable'
          ? '服务端模型未能初始化，请检查服务端配置。'
          : 'Web 服务内部错误。');
      } else if (value.type === 'event' || value.event !== undefined) {
        const event = value.event ?? value;
        if (terminal || !validEvent(event) || (eventRunId !== undefined && event.run_id !== eventRunId)) {
          throw interrupted(new Error('invalid event frame'));
        }
        eventRunId = event.run_id;
        onEvent?.(event);
      } else throw interrupted(new Error('unknown stream frame'));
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
    onResult?.(resultValue, resultEvents);
  } catch (error) {
    if (error.message === '服务端模型未能初始化，请检查服务端配置。' || error.message === 'Web 服务内部错误。') throw error;
    if (error.message === '增量连接中断；本轮未自动重试。') throw error;
    throw interrupted(error);
  } finally {
    reader.releaseLock();
  }
}