// ==UserScript==
// @name         WhatsApp Web Local Archive + Telegram Backup (hardened)
// @namespace    local.whatsapp.archive
// @version      3.1
// @description  Saves messages (open chat + chat-list previews) locally and relays them to your own Telegram bot/channel. Shows real errors, backs off on failure, lighter on memory.
// @match        https://web.whatsapp.com/*
// @grant        GM_xmlhttpRequest
// @connect      api.telegram.org
// @run-at       document-idle
// ==/UserScript==

(function () {
  'use strict';

  const DB_NAME = 'wa_local_archive';
  const MSG = 'messages';
  const PRV = 'previews';
  const OUTBOX = 'tg_outbox';
  const DELETED_HINTS = ['this message was deleted', 'you deleted this message'];
  const ROWS = ['[role="listitem"]', '[role="row"]', '[data-testid="cell-frame-container"]']
    .map((s) => '#pane-side ' + s).join(',');

  // Slower intervals = less CPU/memory churn on constrained boxes; still well under a second of
  // delay for anything already captured by the live MutationObserver below.
  const SCAN_INTERVAL_MS = 3000;
  const SEND_INTERVAL_MS = 2000;
  const MAX_OUTBOX_PER_TICK = 10; // smaller batches = smaller memory spikes

  const CFG_KEY = 'wa_archive_tg_cfg';
  function getCfg() {
    try { return JSON.parse(localStorage.getItem(CFG_KEY)) || {}; } catch { return {}; }
  }
  function setCfg(cfg) { localStorage.setItem(CFG_KEY, JSON.stringify(cfg)); }

  // ---------- IndexedDB ----------
  const dbPromise = new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, 3);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(MSG)) db.createObjectStore(MSG, { keyPath: 'id' });
      if (!db.objectStoreNames.contains(PRV)) db.createObjectStore(PRV, { keyPath: 'id' });
      if (!db.objectStoreNames.contains(OUTBOX)) db.createObjectStore(OUTBOX, { keyPath: 'id', autoIncrement: true });
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });

  async function dbGet(store, id) {
    const db = await dbPromise;
    return new Promise((res, rej) => {
      const r = db.transaction(store).objectStore(store).get(id);
      r.onsuccess = () => res(r.result);
      r.onerror = () => rej(r.error);
    });
  }
  async function dbPut(store, rec) {
    const db = await dbPromise;
    return new Promise((res, rej) => {
      const tx = db.transaction(store, 'readwrite');
      const req = tx.objectStore(store).put(rec);
      tx.oncomplete = () => res(req.result);
      tx.onerror = () => rej(tx.error);
    });
  }
  async function dbAll(store) {
    const db = await dbPromise;
    return new Promise((res, rej) => {
      const r = db.transaction(store).objectStore(store).getAll();
      r.onsuccess = () => res(r.result);
      r.onerror = () => rej(r.error);
    });
  }
  async function dbDelete(store, id) {
    const db = await dbPromise;
    return new Promise((res, rej) => {
      const tx = db.transaction(store, 'readwrite');
      tx.objectStore(store).delete(id);
      tx.oncomplete = res;
      tx.onerror = () => rej(tx.error);
    });
  }
  async function dbCount(store) {
    const db = await dbPromise;
    return new Promise((res, rej) => {
      const r = db.transaction(store).objectStore(store).count();
      r.onsuccess = () => res(r.result);
      r.onerror = () => rej(r.error);
    });
  }

  let chain = Promise.resolve();
  const enqueue = (fn) => { chain = chain.then(fn).catch((e) => logErr('capture', e)); };

  function logErr(where, e) {
    const msg = (e && (e.message || e.toString())) || String(e);
    console.warn(`[WA Archive] ${where}:`, e);
    setStatus(`Error (${where}): ${msg.slice(0, 80)}`);
  }

  // ---------- Helpers ----------
  const isDeleted = (t) => DELETED_HINTS.some((h) => (t || '').toLowerCase().includes(h));
  const phoneRe = /^\+\d{7,15}$/;
  const jidToPhone = (jid) => (jid && /@(c\.us|s\.whatsapp\.net)$/.test(jid) ? '+' + jid.split('@')[0] : '');
  const nowStamp = () => { const ms = Date.now(); return { capturedAtMs: ms, capturedAt: new Date(ms).toISOString() }; };
  const chatTitle = () => {
    const el = document.querySelector('#main header span[title]');
    return (el && (el.getAttribute('title') || el.textContent)) || 'unknown';
  };

  // ---------- A) Full messages from the open chat ----------
  function captureMessage(node) {
    const id = node.getAttribute('data-id');
    if (!id || !/^(true|false)_/.test(id)) return;

    const p = id.split('_');
    const fromMe = p[0] === 'true';
    const chatJid = p[1] || '';
    const partJid = p[3] || '';
    const isGroup = chatJid.endsWith('@g.us');

    const meta = node.querySelector('[data-pre-plain-text]');
    let time = '', name = '';
    if (meta) {
      const m = meta.getAttribute('data-pre-plain-text').match(/^\[(.*?)\]\s*(.*?):\s*$/);
      if (m) { time = m[1]; name = m[2]; }
    }

    const text = Array.from(node.querySelectorAll('span.selectable-text'))
      .map((s) => s.innerText).join('\n').trim();
    const hasMedia = !!node.querySelector('img, video, audio, [data-icon*="audio"], [data-icon*="document"]');
    const senderJid = fromMe ? 'me' : (isGroup ? partJid : chatJid);

    const rec = {
      id, source: 'open-chat', chat: chatTitle(),
      chatPhone: isGroup ? '' : jidToPhone(chatJid), isGroup,
      direction: fromMe ? 'outgoing' : 'incoming',
      senderName: fromMe ? 'me' : name,
      senderPhone: fromMe ? '' : jidToPhone(senderJid),
      senderJid: fromMe ? '' : senderJid,
      time, text, hasMedia, deletedSeen: false,
      ...nowStamp(),
    };

    enqueue(async () => {
      const existing = await dbGet(MSG, id);
      if (isDeleted(text)) {
        if (existing && !existing.deletedSeen) {
          existing.deletedSeen = true;
          existing.deletedSeenAt = new Date().toISOString();
          await dbPut(MSG, existing);
        }
        return;
      }
      if (!existing) {
        if (text || hasMedia) { await dbPut(MSG, rec); queueTelegram(rec); }
      } else if (!existing.text && text) {
        existing.text = text;
        await dbPut(MSG, existing);
      }
    });
  }

  // ---------- B) Chat-list previews ----------
  const lastSeen = new Map();

  function capturePreview(row) {
    // WhatsApp injects a screen-reader-only line like "1 unread message" / "2 unread messages"
    // into the row's text, invisible on screen but still present in innerText. It shifts every
    // other line down by one and changes every time the unread count ticks up, which was causing
    // both the wrong sender/time and repeated re-sends of the same message. Strip it first.
    const lines = (row.innerText || '').split('\n').map((s) => s.trim())
      .filter(Boolean)
      .filter((l) => !/^\d+\s+unread messages?$/i.test(l));
    if (lines.length < 3) return;

    const title = lines[0];
    const timeLabel = lines[1];
    let rest = lines.slice(2).filter((l) => !/^(Read|Delivered|Sent|Pending)$/i.test(l));
    let unread = 0;
    if (rest.length > 1 && /^\d{1,4}$/.test(rest[rest.length - 1])) unread = +rest.pop();

    const raw = rest.join(' ').replace(/\s+/g, ' ').trim();
    if (!raw) return;
    if (/(typing|recording audio)(…|\.\.\.)?$/i.test(raw) || /^Draft:/i.test(raw)) return;
    if (isDeleted(raw)) return;

    const tick = row.querySelector('[data-icon^="msg-"]');
    const m = raw.match(/^([^:]{1,60}?):\s+([\s\S]+)$/);
    const digits = title.replace(/[\s\-()]/g, '');
    const chatPhone = phoneRe.test(digits) ? digits : '';

    let direction = 'incoming', senderName = title, senderPhone = chatPhone, text = raw;
    if ((m && m[1] === 'You') || tick) {
      direction = 'outgoing'; senderName = 'me'; senderPhone = '';
      if (m && m[1] === 'You') text = m[2];
    } else if (m) {
      senderName = m[1];
      senderPhone = phoneRe.test(m[1].replace(/[\s\-()]/g, '')) ? m[1].replace(/[\s\-()]/g, '') : '';
      text = m[2];
    }

    // Keyed on chat + message text only, not the time label: WhatsApp sometimes relabels the
    // same message from an absolute time ("15:38") to a relative one ("Yesterday") between scans,
    // which made this look like a new message under the old key and caused duplicate sends.
    const sig = raw;
    const prev = lastSeen.get(title);
    lastSeen.set(title, sig);
    if (prev === sig) return;
    if (prev === undefined && !unread && !/^\d{1,2}:\d{2}/.test(timeLabel)) return;

    const rec = {
      id: `${title}|${raw}`, source: 'chat-list', chat: title, chatPhone,
      direction, senderName, senderPhone, time: timeLabel, text, previewRaw: raw, unread,
      ...nowStamp(),
    };
    enqueue(async () => {
      if (!(await dbGet(PRV, rec.id))) { await dbPut(PRV, rec); queueTelegram(rec); }
    });
  }

  // ---------- Telegram relay ----------
  function escapeHtml(s) {
    return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  function formatMessage(rec) {
    const who = rec.direction === 'outgoing' ? 'You' : (rec.senderName || rec.chat);
    const phone = rec.senderPhone || rec.chatPhone;
    const lines = [
      `<b>${escapeHtml(rec.chat)}</b>${rec.isGroup ? ' (group)' : ''}`,
      `${rec.direction === 'outgoing' ? '⬅️ Sent' : '➡️ Received'} by ${escapeHtml(who)}${phone ? ' (' + escapeHtml(phone) + ')' : ''}`,
    ];
    if (rec.time) lines.push(`🕒 ${escapeHtml(rec.time)}`);
    lines.push('');
    lines.push(rec.hasMedia && !rec.text ? '[media attachment]' : escapeHtml(rec.text || ''));
    return lines.join('\n');
  }

  function queueTelegram(rec) {
    const cfg = getCfg();
    if (!cfg.enabled || !cfg.botToken || !cfg.chatId) return;
    enqueue(() => dbPut(OUTBOX, { text: formatMessage(rec), addedAt: Date.now() }));
  }

  let sending = false;
  let backoffUntil = 0; // epoch ms; skip sends until this passes (set after repeated failures)
  let consecutiveFailures = 0;

  // GM_xmlhttpRequest runs outside the page's Content Security Policy sandbox, unlike fetch(),
  // which WhatsApp's CSP blocks for third-party domains. Wrapped in a promise for async/await use.
  function gmRequest(opts) {
    return new Promise((resolve, reject) => {
      if (typeof GM_xmlhttpRequest !== 'function') {
        reject(new Error('GM_xmlhttpRequest unavailable — check @grant in the script header and that Tampermonkey reloaded it'));
        return;
      }
      GM_xmlhttpRequest({
        ...opts,
        onload: (res) => resolve(res),
        onerror: (err) => reject(new Error(err && err.statusText ? err.statusText : 'GM_xmlhttpRequest transport error')),
        ontimeout: () => reject(new Error('Request timed out')),
      });
    });
  }

  async function pumpOutbox() {
    if (sending) return;
    if (Date.now() < backoffUntil) return;

    const cfg = getCfg();
    if (!cfg.enabled || !cfg.botToken || !cfg.chatId) return;

    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      setStatus('Offline — will resume when connection returns');
      return;
    }

    sending = true;
    try {
      const items = await dbAll(OUTBOX);
      if (!items.length) { setStatus('Up to date'); return; }
      items.sort((a, b) => a.id - b.id);

      for (const item of items.slice(0, MAX_OUTBOX_PER_TICK)) {
        let res;
        try {
          res = await gmRequest({
            method: 'POST',
            url: `https://api.telegram.org/bot${cfg.botToken}/sendMessage`,
            headers: { 'Content-Type': 'application/json' },
            data: JSON.stringify({ chat_id: cfg.chatId, text: item.text, parse_mode: 'HTML' }),
            timeout: 15000,
          });
        } catch (networkErr) {
          consecutiveFailures++;
          const backoffSec = Math.min(60, 2 ** consecutiveFailures);
          backoffUntil = Date.now() + backoffSec * 1000;
          logErr('network', networkErr);
          setStatus(`Network error: ${networkErr.message || networkErr}. Retrying in ${backoffSec}s`);
          break;
        }

        let data = {};
        try { data = JSON.parse(res.responseText); } catch { /* non-JSON response, handled below */ }
        const ok = res.status >= 200 && res.status < 300;

        if (ok && data.ok) {
          consecutiveFailures = 0;
          backoffUntil = 0;
          await dbDelete(OUTBOX, item.id);
          setStatus(`Sent ✓ (${new Date().toLocaleTimeString()})`);
        } else if (res.status === 429 && data.parameters && data.parameters.retry_after) {
          backoffUntil = Date.now() + data.parameters.retry_after * 1000;
          setStatus(`Rate limited by Telegram, waiting ${data.parameters.retry_after}s`);
          break;
        } else {
          backoffUntil = Date.now() + 60000;
          setStatus(`Telegram rejected it: ${data.description || res.status}. Check token/chat ID. Pausing 60s.`);
          break;
        }
      }
    } catch (e) {
      logErr('pump', e);
    } finally {
      sending = false;
    }
  }

  // ---------- Observer ----------
  function handle(n) {
    const el = n.nodeType === 1 ? n : n.parentElement;
    if (!el) return;
    const row = el.closest ? el.closest(ROWS) : null;
    if (row) capturePreview(row);
    const msg = el.closest ? el.closest('#main [data-id]') : null;
    if (msg) captureMessage(msg);
    if (el.querySelectorAll) {
      el.querySelectorAll(ROWS).forEach(capturePreview);
      el.querySelectorAll('#main [data-id]').forEach(captureMessage);
    }
  }
  function fullScan() {
    document.querySelectorAll('#main [data-id]').forEach(captureMessage);
    document.querySelectorAll(ROWS).forEach(capturePreview);
  }

  function start() {
    const root = document.querySelector('#app');
    if (!root) return setTimeout(start, 1000);
    new MutationObserver((muts) => {
      for (const m of muts) { handle(m.target); m.addedNodes.forEach(handle); }
    }).observe(root, { childList: true, subtree: true, characterData: true });
    fullScan();
    setInterval(fullScan, SCAN_INTERVAL_MS);
    setInterval(pumpOutbox, SEND_INTERVAL_MS);
    window.addEventListener('online', () => { backoffUntil = 0; setStatus('Back online'); });
    window.addEventListener('offline', () => setStatus('Offline'));
    addUI();
  }

  // ---------- Export ----------
  function download(name, content, type) {
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([content], { type }));
    a.download = name; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  }
  const csvCell = (v) => '"' + String(v ?? '').replace(/"/g, '""') + '"';

  async function exportData(kind) {
    const msgs = await dbAll(MSG);
    const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
    const known = new Set(msgs.map((m) => m.chat + '|' + norm(m.text)));
    const previews = (await dbAll(PRV)).filter((p) => !known.has(p.chat + '|' + norm(p.text)));
    const all = msgs.concat(previews).sort((a, b) => (a.capturedAtMs || 0) - (b.capturedAtMs || 0));
    const stamp = new Date().toISOString().slice(0, 10);
    if (kind === 'json') {
      download(`whatsapp-archive-${stamp}.json`, JSON.stringify(all, null, 2), 'application/json');
    } else {
      const cols = ['source', 'chat', 'chatPhone', 'direction', 'senderName', 'senderPhone',
        'time', 'text', 'hasMedia', 'deletedSeen', 'capturedAt'];
      const rows = [cols.join(',')].concat(all.map((r) => cols.map((c) => csvCell(r[c])).join(',')));
      download(`whatsapp-archive-${stamp}.csv`, '\ufeff' + rows.join('\n'), 'text/csv');
    }
  }

  // ---------- UI ----------
  let statusEl = null;
  function setStatus(text) { if (statusEl) statusEl.textContent = text; }

  function addUI() {
    if (document.getElementById('wa-archive-ui')) return;
    const box = document.createElement('div');
    box.id = 'wa-archive-ui';
    box.style.cssText = 'position:fixed;bottom:12px;right:12px;z-index:99999;display:flex;flex-direction:column;' +
      'gap:4px;background:#202c33;padding:8px 10px;border-radius:8px;font:12px sans-serif;color:#fff;opacity:.92;max-width:280px';

    const row1 = document.createElement('div');
    row1.style.cssText = 'display:flex;gap:6px;align-items:center';
    const label = document.createElement('span'); label.textContent = 'Archive:';
    row1.appendChild(label);
    [['JSON', 'json'], ['CSV', 'csv']].forEach(([n, k]) => {
      const b = document.createElement('button');
      b.textContent = n;
      b.style.cssText = 'cursor:pointer;border:0;border-radius:4px;padding:3px 8px;';
      b.onclick = () => exportData(k);
      row1.appendChild(b);
    });
    const settingsBtn = document.createElement('button');
    settingsBtn.textContent = '⚙';
    settingsBtn.style.cssText = 'cursor:pointer;border:0;border-radius:4px;padding:3px 8px;';
    settingsBtn.onclick = openSettings;
    row1.appendChild(settingsBtn);
    box.appendChild(row1);

    statusEl = document.createElement('div');
    statusEl.style.cssText = 'font-size:11px;color:#8696a0;word-break:break-word';
    statusEl.textContent = getCfg().enabled ? 'Telegram backup: on' : 'Telegram backup: off';
    box.appendChild(statusEl);

    // Quick counts so you can see at a glance whether the outbox is backing up
    const countsEl = document.createElement('div');
    countsEl.style.cssText = 'font-size:10px;color:#667781';
    box.appendChild(countsEl);
    const refreshCounts = async () => {
      try {
        const [m, p, o] = await Promise.all([dbCount(MSG), dbCount(PRV), dbCount(OUTBOX)]);
        countsEl.textContent = `msgs:${m} previews:${p} pending:${o}`;
      } catch { /* ignore */ }
    };
    refreshCounts();
    setInterval(refreshCounts, 5000);

    document.body.appendChild(box);
  }

  function openSettings() {
    const cfg = getCfg();
    const overlay = document.createElement('div');
    overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:100000;' +
      'display:flex;align-items:center;justify-content:center;font:13px sans-serif';
    overlay.innerHTML = `
      <div style="background:#202c33;color:#fff;padding:18px;border-radius:10px;width:320px;max-width:90vw">
        <h3 style="margin:0 0 10px">Telegram backup (your own bot)</h3>
        <label style="display:block;margin:8px 0 2px">Bot token</label>
        <input id="wa-tg-token" style="width:100%;box-sizing:border-box;padding:6px;border-radius:4px;border:0"
               value="${(cfg.botToken || '').replace(/"/g, '&quot;')}" placeholder="123456:ABC-DEF...">
        <label style="display:block;margin:8px 0 2px">Channel / chat ID</label>
        <input id="wa-tg-chat" style="width:100%;box-sizing:border-box;padding:6px;border-radius:4px;border:0"
               value="${(cfg.chatId || '').replace(/"/g, '&quot;')}" placeholder="@mychannel or -1001234567890">
        <label style="display:flex;align-items:center;gap:6px;margin-top:10px">
          <input id="wa-tg-enabled" type="checkbox" ${cfg.enabled ? 'checked' : ''}> Enable forwarding
        </label>
        <div id="wa-tg-test-result" style="font-size:11px;margin-top:6px;color:#8696a0"></div>
        <p style="font-size:11px;color:#8696a0;margin-top:8px">
          Stored only in this browser's local storage — never sent anywhere except Telegram's API.
        </p>
        <div style="display:flex;gap:8px;margin-top:12px;justify-content:flex-end">
          <button id="wa-tg-test" style="padding:6px 10px;border:0;border-radius:4px;cursor:pointer">Test</button>
          <button id="wa-tg-cancel" style="padding:6px 10px;border:0;border-radius:4px;cursor:pointer">Cancel</button>
          <button id="wa-tg-save" style="padding:6px 10px;border:0;border-radius:4px;cursor:pointer;background:#00a884;color:#fff">Save</button>
        </div>
      </div>`;
    document.body.appendChild(overlay);

    const resultEl = overlay.querySelector('#wa-tg-test-result');
    overlay.querySelector('#wa-tg-test').onclick = async () => {
      const botToken = overlay.querySelector('#wa-tg-token').value.trim();
      const chatId = overlay.querySelector('#wa-tg-chat').value.trim();
      resultEl.textContent = 'Testing…';
      try {
        const res = await gmRequest({
          method: 'POST',
          url: `https://api.telegram.org/bot${botToken}/sendMessage`,
          headers: { 'Content-Type': 'application/json' },
          data: JSON.stringify({ chat_id: chatId, text: '✅ Test message from WhatsApp Archive script' }),
          timeout: 15000,
        });
        let data = {};
        try { data = JSON.parse(res.responseText); } catch { /* ignore */ }
        const ok = res.status >= 200 && res.status < 300;
        resultEl.textContent = (ok && data.ok)
          ? '✅ Success — check your channel.'
          : `❌ ${data.description || res.status}`;
      } catch (e) {
        resultEl.textContent = `❌ ${e.message || e}`;
      }
    };

    overlay.querySelector('#wa-tg-cancel').onclick = () => overlay.remove();
    overlay.querySelector('#wa-tg-save').onclick = () => {
      const botToken = overlay.querySelector('#wa-tg-token').value.trim();
      const chatId = overlay.querySelector('#wa-tg-chat').value.trim();
      const enabled = overlay.querySelector('#wa-tg-enabled').checked;
      setCfg({ botToken, chatId, enabled });
      backoffUntil = 0; consecutiveFailures = 0;
      setStatus(enabled ? 'Telegram backup: on' : 'Telegram backup: off');
      overlay.remove();
    };
  }

  start();
})();
