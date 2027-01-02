// The page of a failure that the app can't cure by itself. The host says which one it is, and every
// action here is a name that the host knows.
(() => {
  const storage = 'StorageOutlined';
  const pages = {
    start: () => ({ title: 'Conversation Analytics can’t start', help: true }),
    stops: () => ({ title: 'Conversation Analytics keeps stopping', help: true }),
    program: ({ program }) => ({ title: `Close ${program} to open Conversation Analytics`, line: 'They can’t run at the same time.' }),
    account: () => ({ title: 'The app is already open in another Windows account', line: 'Restart this PC to close it there.' }),
    newer: ({ newest }) => ({ title: 'Your saved data needs a newer version of the app', icon: storage,
      ...(newest === 'address' && { line: 'Download it, then open the file.', button: 'Get the newest version', action: 'newest_version' }),
      ...(newest === 'store' && { line: 'Look for an update in the Microsoft Store.' }) }),
    saved: () => ({ title: 'Your saved data can’t be opened', help: true, icon: storage }),
    room: ({ size, drive }) => ({ title: `Free up ${size}${drive ? ` on drive ${drive}` : ''} to open Conversation Analytics`, icon: storage,
      button: 'Open Windows settings', action: 'storage_settings' }),
  };
  const find = (id) => document.getElementById(id);
  const invoke = async (action) => window.__TAURI__.core.invoke('desktop_window', { action });
  // Text that stays the same isn't set again, so a screen reader says only what has changed.
  const say = (node, text = '') => { if (node.textContent !== text) node.textContent = text; };
  const local = (time) => new Date(time).toLocaleString('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  const utc = (time) => `${new Date(time).toISOString().slice(0, 16).replace('T', ' ')} UTC`;
  let details = null;
  let timer;

  async function show() {
    try { details = await invoke('details'); } catch { details = null; }
    const failure = details?.failure;
    const page = (pages[failure?.page] ?? pages.start)(failure ?? {});
    document.documentElement.toggleAttribute('data-help-on-page', Boolean(page.help));
    say(find('failure-title'), page.title);
    say(find('failure-line'), page.line);
    say(find('failure-action'), page.button);
    find('failure-action').dataset.action = page.action ?? '';
    document.querySelector('.failure-actions').hidden = !page.button;
    document.querySelector('[data-support-help]').hidden = !page.help;
    for (const icon of document.querySelectorAll('.spot-tile svg')) {
      icon.toggleAttribute('hidden', !icon.classList.contains(page.icon ?? 'LaptopOutlined'));
    }
    document.querySelector('.failure-details').hidden = !failure;
    if (failure) {
      say(find('details-code'), [failure.code, local(failure.time), `version ${details.version}`].join(' · '));
      say(find('details-entries'), details.entries.join('\n'));
    }
    document.querySelector('.startup-card').hidden = false;
  }

  function open(opened) {
    find('details-toggle').setAttribute('aria-expanded', String(opened));
    find('details-text').hidden = !opened;
  }

  async function copy() {
    const { failure, version, entries } = details;
    const button = find('details-copy');
    try {
      await navigator.clipboard.writeText([`Conversation Analytics: ${failure.code}`, `Since: ${utc(failure.time)}`,
        `Copied: ${utc(Date.now())}`, `Version: ${version}`, 'Last entries:', ...entries].join('\n'));
    } catch {
      open(true);
      getSelection().selectAllChildren(find('details-text'));
      return;
    }
    button.dataset.copied = '';
    say(find('details-status'), 'Copied');
    clearTimeout(timer);
    timer = setTimeout(() => { delete button.dataset.copied; say(find('details-status')); }, 2000);
  }

  document.addEventListener('click', (event) => {
    const button = event.target.closest?.('button');
    if (!button) return;
    const action = button.dataset.support ? `support_${button.dataset.support}` : button.dataset.action;
    if (button.id === 'details-toggle') open(button.getAttribute('aria-expanded') !== 'true');
    else if (button.id === 'details-copy') void copy();
    else if (action) void invoke(action).catch(() => {});
  });
  window.addEventListener('desktop-failure', () => void show());
  void show();
})();
