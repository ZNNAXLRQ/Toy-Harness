const $ = (id) => document.getElementById(id);

export function mountProviderSettings({ get, save, report }) {
  const host = $('provider-editor');
  const form = document.createElement('form');
  form.className = 'provider-form stack';
  form.innerHTML = `<label class="field">提供商<select name="provider"><option value="openai-compatible">OpenAI-compatible</option><option value="custom-gateway">自定义兼容网关</option></select></label>
    <label class="field">模型<select name="model"></select></label>
    <label class="field">或手填模型<input name="custom_model" maxlength="2048" autocomplete="off"></label>
    <label class="field">Base URL<input name="base_url" required maxlength="2048" autocomplete="url"></label>
    <label class="field">API Key<input name="api_key" type="password" maxlength="2048" autocomplete="new-password"><span class="meta key-status"></span></label>
    <div class="notice meta override-status"></div><div class="actions"><button class="primary" type="submit">保存设置</button><span class="save-status meta" role="status"></span></div>`;
  host.replaceChildren(form);
  const modelSelect = form.elements.model;
  const custom = form.elements.custom_model;
  function syncModel() { custom.hidden = modelSelect.value !== '__custom__'; }
  modelSelect.onchange = syncModel;
  form.onsubmit = async (event) => {
    event.preventDefault();
    const model = custom.hidden ? modelSelect.value : custom.value.trim();
    try {
      const saved = await save({ provider: form.elements.provider.value, model, base_url: form.elements.base_url.value,
        api_key: form.elements.api_key.value });
      form.elements.api_key.value = '';
      const overridden = Object.values(saved?.overrides ?? {}).some(Boolean);
      form.querySelector('.save-status').textContent = overridden
        ? '项目 .env 已保存；下一轮仍以显式进程变量为优先。'
        : '已保存；下一轮运行读取新配置。';
      await load();
    } catch (error) { report(error.message); }
  };
  async function load() {
    const data = await get();
    form.elements.provider.value = data.provider;
    modelSelect.replaceChildren(...(data.available_models ?? []).map((value) => new Option(value, value)), new Option('手填模型', '__custom__'));
    if ((data.available_models ?? []).includes(data.model)) { modelSelect.value = data.model; custom.value = ''; }
    else { modelSelect.value = '__custom__'; custom.value = data.model; }
    form.elements.base_url.value = data.base_url;
    form.querySelector('.key-status').textContent = data.api_key_configured ? '已配置（不显示密钥）' : '未配置';
    form.querySelector('.override-status').textContent = Object.values(data.overrides ?? {}).some(Boolean)
      ? '存在显式进程变量覆盖；保存不会覆盖进程变量。' : '当前使用项目 .env。';
    syncModel();
  }
  return { load };
}