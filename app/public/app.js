/* EZOS ログイン画面(未ログインのときだけ読み込まれる) */
'use strict';

const { api, webauthn } = window.EZ;

const msg = document.getElementById('login-msg');
const showErr = (e) => { msg.textContent = e.message || String(e); msg.hidden = false; };

document.getElementById('btn-login')?.addEventListener('click', async () => {
  try {
    const { options, challengeId } = await api('/api/login-options', {});
    const authResp = await webauthn.get(options);
    await api('/api/login-verify', { authResp, challengeId });
    location.reload();
  } catch (e) { showErr(e); }
});

document.getElementById('btn-register')?.addEventListener('click', async () => {
  try {
    const setupKey = document.getElementById('setup-key')?.value || '';
    const label = document.getElementById('reg-label')?.value || '';
    const { options, challengeId } = await api('/api/reg-options', { setupKey });
    const attResp = await webauthn.create(options);
    await api('/api/reg-verify', { attResp, challengeId, label });
    location.reload();
  } catch (e) { showErr(e); }
});
