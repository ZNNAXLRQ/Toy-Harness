const $ = (id) => document.getElementById(id);

export function mountProviderSettings({ get, save, report }) {
  const host = $('provider-editor');
  const form = document.createElement('form');
  form.className = 'provider-form stack';
  form.innerHTML = `<label class="field">提供商<select name="provider"><option value="openai-compatible">OpenAI-compatible</option><option value="custom-gateway">自定义兼容网关</option></select></label>
    <label class="field">默认模型<select name="model"></select></label>
    <label class="field">自定义模型 ID<input name="custom_model" maxlength="2048" autocomplete="off"></label>
    <label class="field">接口地址（Base URL）<input name="base_url" required maxlength="2048" autocomplete="url"></label>
    <label class="field">密钥（API Key）<input name="api_key" type="password" maxlength="2048" autocomplete="new-password"><span class="meta key-status"></span></label>
    <div class="notice meta override-status"></div><div class="actions"><button class="primary" type="submit">保存连接</button><span class="save-status meta" role="status"></span></div>`;
  host.replaceChildren(form);
  const modelSelect = form.elements.model;
  const custom = form.elements.custom_model;
  function syncModel() { custom.hidden = modelSelect.value !== '__custom__'; custom.closest('label').hidden = custom.hidden; }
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
    // Render only the adapters the server actually reports as buildable.  The
    // legacy ids stay available so an old .env/profile remains editable.
    const choices = [...(data.legacy_providers ?? []),
      ...(data.available_providers ?? [])].map(
      (item) => new Option(item.label ?? item.id, item.id));
    if (data.provider && !choices.some((option) => option.value === data.provider)) {
      choices.push(new Option(data.provider, data.provider));
    }
    form.elements.provider.replaceChildren(...choices);
    form.elements.provider.value = data.provider;
    modelSelect.replaceChildren(...(data.available_models ?? []).map((value) => new Option(value, value)), new Option('手填模型', '__custom__'));
    if ((data.available_models ?? []).includes(data.model)) { modelSelect.value = data.model; custom.value = ''; }
    else { modelSelect.value = '__custom__'; custom.value = data.model; }
    form.elements.base_url.value = data.base_url;
    form.querySelector('.key-status').textContent = data.api_key_configured ? '已设置，留空保留原密钥' : '未配置';
    form.querySelector('.override-status').textContent = Object.values(data.overrides ?? {}).some(Boolean)
      ? '启动时指定了部分连接参数，这些参数优先于此处的设置。' : '';
    form.querySelector('.override-status').hidden = !form.querySelector('.override-status').textContent;
    syncModel();
  }
  return { load };
}

// Server-managed model profiles: add, edit and remove extra items.  The form
// never carries a Base URL or API key, so a profile cannot redirect a run or
// leak a secret.
export function mountModelProfiles({ list, create, update, remove, report, offline = false }) {
  const host = $('model-profiles');
  if (!host) return { load: async () => {} };
  const note = $('profile-note');
  if (note) {
    note.textContent = offline
      ? '当前为离线模式。切换模型不会请求外部服务。'
      : '聊天时可从此列表切换模型。添加模型时，填写名称和服务商提供的模型 ID。';
  }
  const listNode = $('profile-list');
  const form = $('profile-form');
  const status = $('profile-status');
  let providerLabels = {
    'openai-compatible': 'OpenAI-compatible', 'custom-gateway': '自定义兼容网关',
    openai: 'OpenAI', deepseek: 'DeepSeek', claude: 'Claude',
  };
  let providers = [];
  let profiles = [];
  const syncProviderChoices = (current) => {
    const choices = providers.map((item) => new Option(
      item.label ?? providerLabels[item.id] ?? item.id, item.id));
    if (current && !choices.some((option) => option.value === current)) {
      choices.push(new Option(providerLabels[current] ?? current, current));
    }
    form.elements.provider.replaceChildren(...choices);
    form.elements.provider.value = current || choices[0]?.value || 'openai-compatible';
  };
  const setStatus = (message) => { if (status) status.textContent = message; };
  const closeForm = () => {
    form.hidden = true;
    form.reset();
    form.elements.id.value = '';
    setStatus('');
  };
  const openForm = (profile = null) => {
    form.hidden = false;
    form.elements.id.value = profile?.id ?? '';
    form.elements.label.value = profile?.label ?? '';
    form.elements.model.value = profile?.model ?? '';
    syncProviderChoices(profile?.provider ?? providers[0]?.id ?? 'openai-compatible');
    // The legacy default keeps its fixed label; its model/provider stay editable.
    form.elements.label.readOnly = profile?.default === true;
    form.elements.label.focus();
    setStatus(profile ? `正在编辑 ${profile.label}。` : '新配置只保存在服务端受管理配置中。');
  };
  const render = () => {
    listNode.replaceChildren(...profiles.map((profile) => {
      const edit = document.createElement('button');
      edit.type = 'button';
      edit.className = 'button';
      edit.dataset.action = 'edit';
      edit.textContent = '编辑';
      edit.setAttribute('aria-label', `编辑模型配置 ${profile.label}`);
      edit.onclick = () => openForm(profile);
      const buttons = [edit];
      if (!profile.default && typeof remove === 'function') {
        const del = document.createElement('button');
        del.type = 'button';
        del.className = 'button';
        del.dataset.action = 'delete';
        del.textContent = '删除';
        del.setAttribute('aria-label', `删除模型配置 ${profile.label}`);
        del.onclick = async () => {
          try {
            await remove(profile.id);
            await load();
            setStatus(`已删除模型配置 ${profile.label}。`);
          } catch (error) { report(error.message); setStatus(error.message); }
        };
        buttons.push(del);
      }
      const item = document.createElement('li');
      item.className = 'profile-item';
      item.dataset.profileId = profile.id;
      const badge = document.createElement('span');
      badge.className = `badge${profile.default ? ' approved' : ''}`;
      badge.textContent = profile.default ? '默认' : '可选';
      const title = document.createElement('strong');
      title.textContent = profile.label;
      const meta = document.createElement('span');
      meta.className = 'meta';
      meta.textContent = `${profile.model} · ${providerLabels[profile.provider] ?? profile.provider}`;
      item.append(title, badge, meta, ...buttons);
      return item;
    }));
  };
  $('profile-add').onclick = () => openForm();
  $('profile-cancel').onclick = closeForm;
  form.onsubmit = async (event) => {
    event.preventDefault();
    const identifier = form.elements.id.value;
    const payload = {
      label: form.elements.label.value.trim(),
      model: form.elements.model.value.trim(),
      provider: form.elements.provider.value,
    };
    if (!payload.label || !payload.model) { setStatus('请填写显示名称和模型标识。'); return; }
    try {
      const saved = identifier ? await update(identifier, payload) : await create(payload);
      closeForm();
      await load();
      setStatus(`已保存模型配置 ${saved.label}。`);
    } catch (error) { report(error.message); setStatus(error.message); }
  };
  async function load() {
    const data = await list();
    providers = [...(data.legacy_providers ?? []), ...(data.available_providers ?? [])];
    providerLabels = { ...providerLabels,
      ...Object.fromEntries(providers.map((item) => [item.id, item.label ?? item.id])) };
    profiles = data.profiles ?? [];
    syncProviderChoices(profiles[0]?.provider ?? providers[0]?.id ?? 'openai-compatible');
    render();
  }
  return { load };
}
