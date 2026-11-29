// Progressive enhancement for the server-rendered web interface.
(() => {
  const scrollMessagesToBottom = () => {
    document.querySelectorAll('.messages').forEach((messages) => {
      messages.scrollTop = messages.scrollHeight;
    });
  };

  const setStatus = (form, text) => {
    const status = form.querySelector('.async-status');
    if (status) status.textContent = text;
  };

  const replaceConversation = (html, form) => {
    const documentView = new DOMParser().parseFromString(html, 'text/html');
    const conversation = documentView.querySelector('.conversation');
    const current = document.querySelector('.conversation');
    if (!conversation || !current) return false;
    const draft = form.id === 'composer'
      ? form.querySelector('textarea')?.value || ''
      : '';
    current.replaceWith(conversation);
    initializeReactionLinks();
    scrollMessagesToBottom();
    const replacement = document.getElementById(form.id);
    if (replacement && replacement.id === 'composer') {
      const textarea = replacement.querySelector('textarea');
      if (textarea && draft && documentView.querySelector('.form-error')) textarea.value = draft;
      if (textarea) textarea.focus();
    }
    return true;
  };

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

  const installFormEnhancement = () => {
    document.addEventListener('submit', (event) => {
      const form = event.target;
      if (!(form instanceof HTMLFormElement)) return;
      if (form.id !== 'composer' && form.id !== 'reaction-form') return;
      event.preventDefault();
      void submitEnhancedForm(form);
    });
  };

  const closePopup = (container) => {
    const popup = container.querySelector('.reaction-popup');
    const link = container.querySelector('.reaction-summary');
    if (popup) popup.hidden = true;
    if (link) link.setAttribute('aria-expanded', 'false');
  };

  const loadReactionPopup = async (link, container) => {
    let popup = container.querySelector('.reaction-popup');
    if (!popup) {
      popup = document.createElement('div');
      popup.className = 'reaction-popup';
      popup.id = link.getAttribute('aria-controls');
      popup.setAttribute('role', 'dialog');
      popup.setAttribute('aria-label', 'Reaction details');
      popup.hidden = true;
      container.appendChild(popup);
    }

    if (popup.dataset.loaded !== 'true' && !popup.reactionRequest) {
      popup.textContent = 'Loading reaction details…';
      popup.reactionRequest = (async () => {
        try {
          const response = await fetch(link.href, {
            credentials: 'same-origin',
            headers: { Accept: 'text/html' },
          });
          if (!response.ok) throw new Error('reaction details request failed');
          const html = await response.text();
          const documentView = new DOMParser().parseFromString(html, 'text/html');
          const details = documentView.querySelector('.reaction-details');
          if (!details) throw new Error('reaction details were not returned');
          popup.replaceChildren(details.cloneNode(true));
          popup.querySelector('.reaction-details').removeAttribute('id');
          popup.dataset.loaded = 'true';
          return true;
        } catch (error) {
          popup.textContent = 'Reaction details are unavailable.';
          popup.dataset.loaded = 'error';
          return false;
        }
      })();
    }
    const loaded = popup.dataset.loaded === 'true'
      || await popup.reactionRequest;
    popup.reactionRequest = null;
    popup.hidden = false;
    link.setAttribute('aria-expanded', 'true');
    return loaded;
  };

  const installReactionEnhancement = () => {
    document.addEventListener('pointerenter', (event) => {
      const container = event.target.closest('.reactions');
      if (!container) return;
      window.clearTimeout(container.reactionTimer);
      const link = event.target.closest('.reaction-summary');
      if (!link) return;
      container.reactionTimer = window.setTimeout(
        () => void loadReactionPopup(link, container),
        150,
      );
    }, true);

    document.addEventListener('focusin', (event) => {
      const link = event.target.closest('.reaction-summary');
      if (!link) return;
      const container = link.parentElement;
      if (container) void loadReactionPopup(link, container);
    });

    document.addEventListener('click', (event) => {
      const link = event.target.closest('.reaction-summary');
      if (!link) return;
      event.preventDefault();
      const container = link.parentElement;
      if (!container) return;
      const popup = container.querySelector('.reaction-popup');
      if (popup && !popup.hidden) {
        closePopup(container);
      } else {
        void loadReactionPopup(link, container).then((loaded) => {
          if (!loaded) window.location.assign(link.href);
        });
      }
    });

    document.addEventListener('pointerleave', (event) => {
      const container = event.target.closest('.reactions');
      if (!container) return;
      window.clearTimeout(container.reactionTimer);
      container.reactionTimer = window.setTimeout(() => closePopup(container), 250);
    }, true);

    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      document.querySelectorAll('.reaction-popup:not([hidden])').forEach((popup) => {
        closePopup(popup.parentElement);
      });
    });
  };

  const baseTitle = document.title;
  let previousUnread = null;

  const updateNotificationIndicators = (payload) => {
    const totalUnread = Number(payload.total_unread) || 0;
    (Array.isArray(payload.chats) ? payload.chats : []).forEach((chat) => {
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
      new Notification('OmniLine', {
        body: `${increase} new unread message${increase === 1 ? '' : 's'}`,
      });
    }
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
      if (!response.ok) return;
      updateNotificationIndicators(await response.json());
    } catch (error) {
      // Polling is optional enhancement; the server-rendered page remains usable.
    }
  };

  function initializeReactionLinks() {
    document.querySelectorAll('.reaction-summary').forEach((link, index) => {
      if (!link.hasAttribute('aria-controls')) {
        link.setAttribute('aria-controls', `reaction-popup-${index}`);
      }
      link.setAttribute('aria-expanded', 'false');
    });
  }

  initializeReactionLinks();

  installFormEnhancement();
  installReactionEnhancement();
  void pollNotifications();
  window.setInterval(pollNotifications, 30000);
  scrollMessagesToBottom();
  window.addEventListener('load', scrollMessagesToBottom);
})();
