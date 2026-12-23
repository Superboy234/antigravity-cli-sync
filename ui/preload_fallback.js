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

  const CSS_VAR_NAME_RE = /^--[a-zA-Z0-9_-]{1,64}$/;
  const MAX_THEME_VARS = 256;
  const MAX_THEME_VAL_LEN = 256;

  window.addEventListener('message', (event) => {
    // Theme updates may only come from the embedding host (or this window itself when
    // opened top-level); any other frame or opener could otherwise restyle the page.
    if (!event.source || (event.source !== window.parent && event.source !== window)) {
      return;
    }
    if (event.data && event.data.type === 'theme-change') {
      const vars = event.data.payload && event.data.payload.cssVariables;
      if (vars && typeof vars === 'object') {
        let applied = 0;
        for (const [key, value] of Object.entries(vars)) {
          if (applied >= MAX_THEME_VARS) break;
          if (
            typeof key === 'string' &&
            CSS_VAR_NAME_RE.test(key) &&
            typeof value === 'string' &&
            value.length <= MAX_THEME_VAL_LEN
          ) {
            document.documentElement.style.setProperty(key, value);
            applied += 1;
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
