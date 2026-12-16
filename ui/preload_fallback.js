/* Lightweight fallback bridge when opened outside Antigravity's built-in sidecar_sdk. */
(() => {
  if (window.sidecar && typeof window.sidecar.fetch === 'function') {
    return;
  }

  function resolveToken() {
    const injected = window.__ANTIGRAVITY_SIDECAR_CONFIG__;
    if (injected && typeof injected.token === 'string' && injected.token) {
      return injected.token;
    }
    const rawSearch =
      typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === 'string' &&
      window.__ANTIGRAVITY_SIDECAR_SEARCH__
        ? window.__ANTIGRAVITY_SIDECAR_SEARCH__
        : window.location.search || '';
    const params = new URLSearchParams(
      rawSearch && !rawSearch.startsWith('?') ? '?' + rawSearch : rawSearch
    );
    const queryToken = params.get('token');
    if (queryToken) {
      return queryToken;
    }
    const meta = document.querySelector('meta[name="sidecar-csrf"]');
    return meta ? (meta.getAttribute('content') || '').trim() : '';
  }

  window.addEventListener('message', (event) => {
    if (event.data && event.data.type === 'theme-change') {
      const vars = event.data.payload && event.data.payload.cssVariables;
      if (vars && typeof vars === 'object') {
        for (const [key, value] of Object.entries(vars)) {
          if (typeof key === 'string' && key.startsWith('--') && typeof value === 'string') {
            document.documentElement.style.setProperty(key, value);
          }
        }
      }
    }
  });

  function secureFetch(url, options) {
    const opts = options ? { ...options } : {};
    const headers = new Headers(opts.headers || {});
    const token = resolveToken();
    if (token && !headers.has('X-Sidecar-Token')) {
      headers.set('X-Sidecar-Token', token);
    }
    if (opts.body && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json');
    }
    return fetch(url, { ...opts, headers });
  }

  window.sidecar = {
    conversationId: null,
    fetch: secureFetch,
    ui: {
      toggleConversation(conversationId) {
        if (window.parent && window.parent !== window && conversationId) {
          window.parent.postMessage(
            { type: 'toggle-conversation', payload: { conversationId } },
            '*'
          );
        }
      },
    },
  };
})();
