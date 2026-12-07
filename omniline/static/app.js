// Progressive enhancement for the server-rendered web interface.
//
// Design contract (do not break casually):
// - Everything here is optional. With JS disabled (Lynx/w3m) the page must stay
//   fully usable; never move essential behavior out of the server templates.
// - The server contract is the rendered DOM of templates/index.html: the JS
//   selects classes/ids/urls from there. Change template and JS together.
// - No hover interactions anywhere (user decision): click-only UI.
// - No client-side state that outlives one interaction: fetch fresh, replace,
//   remove. Cached server fragments go stale.
// - Forms carry their own CSRF token from the server; the JS never fabricates
//   tokens, it just relays FormData.
// - Interactions happen through document-level delegated listeners so that
//   nodes swapped in by replaceConversation are covered without re-binding.
(() => {
  // Open a chat at the first unread message. Called once per page load,
  // only when the load is a navigation (not a refresh, not back/forward).
  const scrollToUnread = () => {
    const divider = document.querySelector('.messages .unread-divider');
    if (divider) divider.scrollIntoView();
  };

  const setStatus = (form, text) => {
    const status = form.querySelector('.async-status');
    if (status) status.textContent = text;
  };

  // Swap the .conversation section for the one in the fetched page. Used for
  // every enhanced POST (send/reply/reaction). Deliberately does NOT scroll:
  // the previous scroll position is preserved (clamped) so sending a message
  // does not yank the reading position. The composer draft is only restored
  // when the server reported a form error — otherwise the draft was accepted.
  const replaceConversation = (html, form) => {
    const documentView = new DOMParser().parseFromString(html, 'text/html');
    const conversation = documentView.querySelector('.conversation');
    const current = document.querySelector('.conversation');
    if (!conversation || !current) return false;
    const draft = form.id === 'composer'
      ? form.querySelector('textarea')?.value || ''
      : '';
    const messages = current.querySelector('.messages');
    const savedScroll = messages?.scrollTop;
    current.replaceWith(conversation);
    initializeReactionLinks();
    const newMessages = document.querySelector('.messages');
    if (newMessages && savedScroll !== undefined) {
      newMessages.scrollTop = Math.min(savedScroll, newMessages.scrollHeight - newMessages.clientHeight);
    }
    const replacement = document.getElementById(form.id);
    if (replacement && replacement.id === 'composer') {
      const textarea = replacement.querySelector('textarea');
      if (textarea && draft && documentView.querySelector('.form-error')) textarea.value = draft;
      if (textarea) textarea.focus();
    }
    return true;
  };

  // POST the form as FormData, then swap the conversation. On failure the
  // form is re-enabled and the draft kept; on success the swapped-in nodes
  // are fresh, so the submit button stays disabled without leaking state.
  const submitEnhancedForm = async (form) => {
    const submit = form.querySelector('button[type="submit"]');
    if (submit) submit.disabled = true;
    form.setAttribute('aria-busy', 'true');
    setStatus(form, 'Sending…');

    try {
      const response = await fetch(form.action, {
        method: 'POST',
        body: new FormData(form),
        credentials: 'same-origin',
        headers: {
          Accept: 'text/html',
          'X-Requested-With': 'XMLHttpRequest',
        },
      });
      const html = await response.text();
      if (!response.ok || !replaceConversation(html, form)) {
        throw new Error('The server returned an unusable response.');
      }
    } catch (error) {
      form.removeAttribute('aria-busy');
      if (submit) submit.disabled = false;
      setStatus(form, 'The operation failed. The draft was kept; try again.');
    }
  };

  // Delegated submit interception. Only #composer and #reaction-form are
  // enhanced; #unsend-form intentionally posts normally (destructive action
  // gets the full-page round trip). Forms cloned into popups have the same
  // id and are therefore covered by this listener too.
  const installFormEnhancement = () => {
    document.addEventListener('submit', (event) => {
      const form = event.target;
      if (!(form instanceof HTMLFormElement)) return;
      if (form.id !== 'composer' && form.id !== 'reaction-form') return;
      event.preventDefault();
      void submitEnhancedForm(form);
    });
  };

  // Popups are throwaway: removed (not hidden) on close and rebuilt from a
  // fresh fetch on every open, so reaction data can never go stale.
  const closePopups = () => {
    document.querySelectorAll('.reaction-popup').forEach((popup) => {
      popup.remove();
    });
  };

  // One fetch returns both lists because the template's React link carries
  // both react_to and show_reactions params. The popup holds the existing
  // reaction details (.reaction-details) and the placement form (#reaction-
  // form); the cloned form keeps its server-issued CSRF token. A failed
  // fetch just closes the popup; the link's own href remains the fallback
  // for a normal navigation.
  const loadReactionPopup = async (link, container) => {
    closePopups();
    const popup = document.createElement('div');
    popup.className = 'reaction-popup';
    if (link.getAttribute('aria-controls')) popup.id = link.getAttribute('aria-controls');
    popup.setAttribute('role', 'dialog');
    popup.setAttribute('aria-label', 'Reaction details');
    popup.textContent = 'Loading reactions…';
    container.appendChild(popup);
    link.setAttribute('aria-expanded', 'true');

    try {
      const response = await fetch(link.href, {
        credentials: 'same-origin',
        headers: { Accept: 'text/html' },
      });
      if (!response.ok) throw new Error('reaction popup request failed');
      const documentView = new DOMParser().parseFromString(await response.text(), 'text/html');
      const details = documentView.querySelector('.reaction-details');
      const form = documentView.querySelector('#reaction-form');
      if (!form) throw new Error('reaction choices were not returned');
      if (details) popup.appendChild(details.cloneNode(true));
      popup.appendChild(form.cloneNode(true));
      popup.hidden = false;
    } catch (error) {
      closePopups();
    }
  };

  // Click-only reaction UI. Both the summary link and the per-message React
  // link open the same popup; a second click, Escape, or any click outside
  // closes it. Clicks inside the popup are ignored here so the form's submit
  // listener can run first. The popup is appended to .message-meta, which
  // has position:relative in the CSS to anchor the absolute popup.
  const installReactionEnhancement = () => {
    document.addEventListener('click', (event) => {
      if (event.target.closest('.reaction-popup')) return;
      const link = event.target.closest('.reaction-summary, .message-actions a[href*="react_to"]');
      if (!link) {
        closePopups();
        return;
      }
      event.preventDefault();
      const container = link.closest('.message-meta');
      if (container.querySelector('.reaction-popup')) {
        closePopups();
        return;
      }
      void loadReactionPopup(link, container);
    });

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') closePopups();
    });
  };

  const baseTitle = document.title;
  // Polling state machine: null timer = not polling. loggedOut permanently
  // stops polling (announceLoggedOut fires when the poll is redirected to
  // the login page: HTTP 200 but HTML, not JSON). A 503 JSON from
  // /notifications (stale LINE tokens) is deliberately ignored as transient.
  let previousUnread = null;
  let pollTimer = null;
  let loggedOut = false;

  const previousUnreads = new Map();

  const announceLoggedOut = () => {
    if (pollTimer !== null) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
    loggedOut = true;
    document.title = `Log in · ${baseTitle}`;
    const status = document.querySelector('.async-status');
    if (status) status.textContent = 'Your session has ended. Reload the page to log in again.';
  };

  // Per-poll unread bookkeeping: badge update per chat row, desktop
  // notification only on a total increase after the first poll, and the
  // notification body names the chats whose count grew (from the sidebar
  // rows, not the payload — the JSON has no chat names).
  const updateNotificationIndicators = (payload) => {
    const totalUnread = Number(payload.total_unread) || 0;
    const chats = Array.isArray(payload.chats) ? payload.chats : [];
    const increasedChats = chats.filter((chat) => (Number(chat.unread_count) || 0)
      > (previousUnreads.get(String(chat.id)) ?? 0));
    chats.forEach((chat) => {
      const row = [...document.querySelectorAll('.chat-row')]
        .find((item) => item.dataset.chatId === String(chat.id));
      if (!row) return;
      const count = Number(chat.unread_count) || 0;
      const timestamp = row.querySelector('small');
      let badge = row.querySelector('.unread');
      if (count > 0) {
        if (!badge) {
          badge = document.createElement('strong');
          badge.className = 'unread';
          if (timestamp) row.querySelector('a').insertBefore(badge, timestamp);
        }
        badge.textContent = String(count);
      } else if (badge) {
        badge.remove();
      }
    });

    if (previousUnread !== null && totalUnread > previousUnread
        && typeof Notification !== 'undefined'
        && Notification.permission === 'granted') {
      const increase = totalUnread - previousUnread;
      const names = increasedChats
        .map((chat) => document.querySelector(`.chat-row[data-chat-id="${chat.id}"] .chat-name`)?.textContent)
        .filter(Boolean);
      const where = names.length
        ? ` in ${names.slice(0, 2).join(', ')}${names.length > 2 ? ` and ${names.length - 2} more` : ''}`
        : '';
      new Notification('OmniLine', {
        body: `${increase} new unread message${increase === 1 ? '' : 's'}${where}`,
      });
    }
    chats.forEach((chat) => previousUnreads.set(String(chat.id), Number(chat.unread_count) || 0));
    previousUnread = totalUnread;
    document.title = totalUnread > 0 ? `(${totalUnread}) ${baseTitle}` : baseTitle;
  };

  const pollNotifications = async () => {
    try {
      const response = await fetch(document.querySelector('.messenger')?.dataset.notificationsUrl || '/notifications', {
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { Accept: 'application/json' },
      });
      const type = response.headers.get('Content-Type') || '';
      if (response.ok && type.includes('application/json')) {
        updateNotificationIndicators(await response.json());
      } else if (new URL(response.url).pathname === '/login') {
        announceLoggedOut();
      }
    } catch (error) {
      // Polling is optional enhancement; the server-rendered page remains usable.
    }
  };

  // Restartable 30 s poll; pauses while the tab is hidden (see the
  // visibilitychange listener at the bottom) and refuses to restart after
  // logout. On unhide it polls immediately so the count is fresh on return.
  const startPolling = () => {
    if (loggedOut || pollTimer !== null) return;
    pollTimer = window.setInterval(pollNotifications, 30000);
  };

  // Opt-in only: the button exists just while permission is still 'default'.
  // Never auto-prompt; never re-ask after granted/denied. Created here (not
  // in the template) so no-JS browsers never see a dead button.
  const installNotificationOptIn = () => {
    if (typeof Notification === 'undefined' || Notification.permission !== 'default') return;
    const nav = document.querySelector('.site-header nav');
    if (!nav) return;
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = 'Enable notifications';
    button.addEventListener('click', () => {
      void Notification.requestPermission().then(() => button.remove());
    });
    nav.appendChild(button);
  };

  // ARIA wiring for the popup triggers. Re-run after every conversation
  // swap; ids are positional and only need to be unique per document.
  function initializeReactionLinks() {
    document.querySelectorAll('.reaction-summary').forEach((link, index) => {
      if (!link.hasAttribute('aria-controls')) {
        link.setAttribute('aria-controls', `reaction-popup-${index}`);
      }
      link.setAttribute('aria-expanded', 'false');
    });
  }

  // Startup. Deferred script: DOM is ready. Order matters only in that the
  // notification opt-in must see the header and the first poll must run
  // before the interval is armed (so an expired session stops things at
  // once via announceLoggedOut).
  initializeReactionLinks();

  installFormEnhancement();
  installReactionEnhancement();
  installNotificationOptIn();
  if (performance.getEntriesByType('navigation')[0]?.type !== 'reload') scrollToUnread();

  void pollNotifications();
  startPolling();
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (pollTimer !== null) {
        window.clearInterval(pollTimer);
        pollTimer = null;
      }
    } else {
      void pollNotifications();
      startPolling();
    }
  });
})();
