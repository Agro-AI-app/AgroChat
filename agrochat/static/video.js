// Extend the native composer; the selection applies only to its chat requests.
(() => {
  const models = JSON.parse(document.currentScript.dataset.models);
  const currentId = () => /^\/c\/([^/]+)/.exec(location.pathname)?.[1];
  const key = id => 'agrochat.video.' + id;
  let draft = '', draftPath = location.pathname;
  function draftModel() {
    if (location.pathname !== draftPath) { draft = ''; draftPath = location.pathname; }
    return draft;
  }
  function selected() {
    return currentId() ? sessionStorage.getItem(key(currentId())) || '' : draftModel();
  }
  function save(model) {
    if (currentId()) {
      if (model) sessionStorage.setItem(key(currentId()), model);
      else sessionStorage.removeItem(key(currentId()));
    } else { draft = model; draftPath = location.pathname; }
  }
  const nativeFetch = window.fetch;
  window.fetch = async function(input, init) {
    const url = new URL(input instanceof Request ? input.url : input, location.href);
    if (url.origin === location.origin && init?.method?.toUpperCase() === 'POST') {
      if (url.pathname === '/api/chat/completions' && typeof init.body === 'string') {
        const body = JSON.parse(init.body);
        const isDraft = !currentId() && (!body.chat_id || body.chat_id.startsWith('local:') || body.chat_id.startsWith('temporary:'));
        const model = isDraft ? draftModel() : sessionStorage.getItem(key(body.chat_id));
        if (models.includes(model)) {
          body.features = {...body.features, agrochat_video: model};
          init = {...init, body: JSON.stringify(body)};
          // The first completion creates the saved chat; its ID is in the acknowledgement.
          if (isDraft && !body.chat_id && body.session_id) {
            const response = await nativeFetch.call(this, input, init);
            if (response.ok && response.headers.get('content-type')?.includes('application/json')) {
              const {chat_id} = await response.clone().json();
              if (chat_id) { sessionStorage.setItem(key(chat_id), model); draft = ''; }
            }
            return response;
          }
        }
      }
    }
    return nativeFetch.call(this, input, init);
  };
  function sync() {
    draftModel();
    if (!document.querySelector('#input-menu-button[aria-expanded="true"]')) return;
    const menu = document.querySelector('[role="menu"] .app-dropdown-menu');
    if (!menu || menu.querySelector('.agro-video-options')) return;
    const row = document.createElement('div'); row.className = 'agro-video-options';
    const label = document.createElement('label'), check = document.createElement('input');
    check.type = 'checkbox'; check.checked = !!selected();
    label.append(check, 'Video generation');
    const select = document.createElement('select'); select.setAttribute('aria-label', 'Video generation model');
    for (const model of models) select.add(new Option(model, model));
    select.value = selected() || models[0]; select.hidden = !check.checked;
    check.onchange = () => { select.hidden = !check.checked; save(check.checked ? select.value : ''); };
    select.onchange = () => save(select.value);
    row.append(label, select); menu.append(row);
  }
  new MutationObserver(sync).observe(document.body, {subtree: true, childList: true, attributes: true, attributeFilter: ['aria-expanded']});
  sync();
})();
