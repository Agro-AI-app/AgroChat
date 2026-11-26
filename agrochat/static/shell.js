(() => {
  const svg = '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><circle cx="12" cy="8" r="3.5"/><path d="M5 21v-2a7 7 0 0 1 14 0v2"/></svg>';
  function sync() {
    if (location.pathname === '/auth') {
      location.replace('/profiles' + location.search);
      return;
    }
    const sidebar = document.querySelector('#sidebar');
    const userMenu = sidebar?.querySelector('button img[src*="/profile/image"]')?.closest('button');
    if (userMenu && !sidebar.querySelector('.agrochat-account-link')) {
      const link = document.createElement('a');
      link.className = 'agrochat-account-link';
      link.href = '/account';
      link.dataset.sveltekitReload = '';
      link.title = 'Account & memory';
      link.setAttribute('aria-label', 'Account & memory');
      link.innerHTML = svg + '<span>Account &amp; memory</span>';
      userMenu.parentElement.before(link);
      const projectsLink = link.cloneNode(false);
      projectsLink.href = '/projects'; projectsLink.title = projectsLink.ariaLabel = 'All projects';
      projectsLink.innerHTML = '<b aria-hidden="true">▤</b><span>All projects</span>';
      link.before(projectsLink);
    }
    const projects = sidebar?.querySelector('#sidebar-folders-button');
    if (projects) {
      const title = projects.querySelector(':scope > span');
      if (title?.textContent === 'Folders') title.textContent = 'Projects';
      const add = projects.closest('h2')?.parentElement.querySelector('[aria-label="New Folder"]');
      if (add) add.setAttribute('aria-label', 'New Project');
    }
  }
  sync();
  new MutationObserver(sync).observe(document.body, {subtree: true, childList: true});
  addEventListener('popstate', sync);

  // Saved messages keep their original file URLs. Render expired MP4s as names,
  // including the assistant's markdown link, without rewriting chat history.
  const metadata = new Map();
  async function syncVideos() {
    const items = document.querySelectorAll('main video[src], main video source[src], main a[href*="/api/v1/files/"]');
    for (const item of items) {
      const url = new URL(item.href || item.src, location.href);
      const id = /^\/api\/v1\/files\/([\w-]+)\/content$/.exec(url.pathname)?.[1];
      if (!id || url.origin !== location.origin) continue;
      if (!metadata.has(id)) metadata.set(id, fetch(`/agrochat/api/videos/${id}/retention`, {cache:'no-store'})
        .then(r => r.ok ? r.json() : null).catch(() => null));
      const file = await metadata.get(id);
      if (!file || !item.isConnected) continue;
      const node = item.closest('video') || item;
      if (!file.expired) {
        if (node.tagName === 'VIDEO' && node.nextElementSibling?.dataset.retention !== id) {
          const note = document.createElement('small'); note.dataset.retention = id;
          note.textContent = `Download to keep · Expires after ${file.hours} hours of inactivity`;
          node.after(note);
        }
        continue;
      }
      if (node.nextElementSibling?.dataset.retention === id) node.nextElementSibling.remove();
      const label = document.createElement('span');
      label.className = 'agro-video-expired';
      label.textContent = `${file.name} — Video expired`;
      node.replaceWith(label);
    }
  }
  let scheduled = false;
  function refreshVideos() {
    if (!scheduled) { scheduled = true; requestAnimationFrame(() => { scheduled = false; syncVideos(); }); }
  }
  new MutationObserver(refreshVideos).observe(document.body, {subtree:true, childList:true, attributes:true, attributeFilter:['src','href']});
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { metadata.clear(); refreshVideos(); } });
  setInterval(() => { metadata.clear(); if (!document.hidden) refreshVideos(); }, 3600000);
  document.addEventListener('error', e => { if (e.target instanceof HTMLVideoElement) { metadata.clear(); refreshVideos(); } }, true);
  refreshVideos();
})();
