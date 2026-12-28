// R-123 (2026-11-12): CSP を script-src 'self' にするため、サーバーが画面に埋め込む設定は
// 実行されるインラインスクリプトではなく JSON ブロック(<script type="application/json" id="ez-config">)で渡し、
// この外部スクリプトが window.EZ に展開する。他のスクリプトより先に読み込むこと。
(function () {
  var el = document.getElementById('ez-config');
  var cfg = { authed: false, view: '', lang: 'ja', home: '' };
  try { if (el) cfg = JSON.parse(el.textContent); } catch (e) { /* 壊れていれば既定値 */ }
  window.EZ = cfg;
})();

// 全ページ共通の小さな道具(読み込み順: boot.js が最初なので、どのスクリプトからも使える)。
(function () {
  var EZ = window.EZ;

  // HTML エスケープ(null/undefined は空文字)
  EZ.esc = function (s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g,
      function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; });
  };

  // クリップボードへコピー(Clipboard API優先、失敗時は textarea+execCommand フォールバック)
  function fallbackCopy(text) {
    try {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0;pointer-events:none';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    } catch (e) { /* noop */ }
  }
  EZ.copyText = function (text) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).catch(function () { fallbackCopy(text); });
    } else {
      fallbackCopy(text);
    }
  };

  // JSON API(失敗なら throw)。data があれば POST、無ければ GET。CSRF 対策の独自ヘッダー付き。
  EZ.api = async function (path, data) {
    var opt = data !== undefined
      ? { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'ezos' }, body: JSON.stringify(data) }
      : { headers: { 'X-Requested-With': 'ezos' } };
    var res = await fetch(path, opt);
    var json = await res.json().catch(function () { return { error: window.EZ.t('common.serverError') }; });
    if (!res.ok) throw new Error(json.error || ('HTTP ' + res.status));
    return json;
  };

  // WebAuthn: サーバーが返した options をブラウザ用に変換して呼び、サーバーへ返す形に直す。
  function b64u2buf(s) {
    var pad = s.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(s.length / 4) * 4, '=');
    return Uint8Array.from(atob(pad), function (c) { return c.charCodeAt(0); }).buffer;
  }
  function buf2b64u(buf) {
    return btoa(String.fromCharCode.apply(null, new Uint8Array(buf)))
      .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }
  function credentialJson(cred, response) {
    return {
      id: cred.id,
      rawId: buf2b64u(cred.rawId),
      type: cred.type,
      clientExtensionResults: cred.getClientExtensionResults(),
      response: Object.assign({ clientDataJSON: buf2b64u(cred.response.clientDataJSON) }, response),
    };
  }
  EZ.webauthn = {
    // ログイン・再認証の署名(authResp)
    get: async function (options) {
      options.challenge = b64u2buf(options.challenge);
      (options.allowCredentials || []).forEach(function (c) { c.id = b64u2buf(c.id); });
      var cred = await navigator.credentials.get({ publicKey: options });
      return credentialJson(cred, {
        authenticatorData: buf2b64u(cred.response.authenticatorData),
        signature: buf2b64u(cred.response.signature),
        userHandle: cred.response.userHandle ? buf2b64u(cred.response.userHandle) : null,
      });
    },
    // パスキーの登録(attResp)
    create: async function (options) {
      options.challenge = b64u2buf(options.challenge);
      options.user.id = b64u2buf(options.user.id);
      (options.excludeCredentials || []).forEach(function (c) { c.id = b64u2buf(c.id); });
      var cred = await navigator.credentials.create({ publicKey: options });
      return credentialJson(cred, {
        attestationObject: buf2b64u(cred.response.attestationObject),
        transports: (cred.response.getTransports && cred.response.getTransports()) || [],
      });
    },
  };
})();
