/* ИИ-ассистент «Александр» — виджет сбоку экрана для /admin и /accounts.
   Подключение: <script src="/assistant.js" defer></script>
   API для страниц:  PHAssistant.open(),  PHAssistant.openSetup({target:'center'|'funnel', account, fresh}) */
(function () {
  if (window.PHAssistant) return;
  const BASE = '/assistant';
  const $ = (s, r) => (r || document).querySelector(s);
  const store = {
    get(k, d) { try { const v = sessionStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch (e) { return d; } },
    set(k, v) { try { sessionStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* приватный режим */ } }
  };
  const S = { open: store.get('ph-ai-open', false), tab: 'chat', msgs: store.get('ph-ai-chat', []), busy: false,
              target: 'center', targets: null, proposal: null, phrase: 0, timer: null };

  /* ───── CSS ───── */
  const css = document.createElement('link'); css.rel = 'stylesheet'; css.href = '/assistant.css'; document.head.appendChild(css);

  /* ───── мини-markdown (без HTML и ссылок: только безопасная разметка) ───── */
  const esc = s => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const inl = s => esc(s).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>')
                          .replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g, '$1<i>$2</i>');
  function md(src) {
    const L = String(src || '').replace(/\r/g, '').split('\n'); let out = '', i = 0, list = null;
    const close = () => { if (list) { out += `</${list}>`; list = null; } };
    while (i < L.length) {
      const ln = L[i];
      if (/^\s*\|.*\|\s*$/.test(ln) && i + 1 < L.length && /^\s*\|[\s:|-]+\|\s*$/.test(L[i + 1])) {
        close(); const row = r => r.trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim());
        const head = row(ln); i += 2; let body = '';
        while (i < L.length && /^\s*\|.*\|\s*$/.test(L[i])) { body += '<tr>' + row(L[i]).map(c => `<td>${inl(c)}</td>`).join('') + '</tr>'; i++; }
        out += `<table><thead><tr>${head.map(c => `<th>${inl(c)}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table>`; continue;
      }
      let m;
      if ((m = ln.match(/^\s*[-*•]\s+(.*)/))) { if (list !== 'ul') { close(); out += '<ul>'; list = 'ul'; } out += `<li>${inl(m[1])}</li>`; }
      else if ((m = ln.match(/^\s*\d+[.)]\s+(.*)/))) { if (list !== 'ol') { close(); out += '<ol>'; list = 'ol'; } out += `<li>${inl(m[1])}</li>`; }
      else if ((m = ln.match(/^\s*#{1,4}\s+(.*)/))) { close(); out += `<h4>${inl(m[1])}</h4>`; }
      else if (!ln.trim()) { close(); }
      else { close(); out += `<p>${inl(ln)}</p>`; }
      i++;
    }
    close(); return out;
  }

  /* ───── контекст страницы ───── */
  function pageCtx() {
    const o = { path: location.pathname, title: document.title };
    try {
      if (location.pathname.indexOf('/admin') === 0) {
        const a = $('.nav-item.active'); o.section = a ? (a.dataset.section || '') : '';
        const sec = $('.section.active'); o.text = (sec ? sec.innerText : document.body.innerText).replace(/\n{3,}/g, '\n\n').slice(0, 6000);
      } else {
        o.view = typeof view !== 'undefined' ? view : ''; o.tab = typeof sub !== 'undefined' ? sub : '';
        if (typeof sel !== 'undefined' && sel && typeof accs !== 'undefined') {
          const a = accs.find(x => x.id === sel);
          if (a) o.account = `id ${a.id}: ${a.label || a.first_name || ''}, статус ${a.status}, бот-номер ${100 + a.id}`;
        }
        const m = $('#main'); o.text = (m ? m.innerText : document.body.innerText).replace(/\n{3,}/g, '\n\n').slice(0, 6000);
      }
    } catch (e) { /* страница ещё грузится */ }
    return o;
  }
  const isAdmin = () => location.pathname.indexOf('/admin') === 0;
  const chips = () => isAdmin()
    ? ['Сколько звёзд выведено?', 'Оцени графики на этой странице', 'Откуда мы получаем больше всего звёзд?', 'Когда был добавлен каждый аккаунт?', 'Что с аккаунтами не так?']
    : ['Сводка по аккаунтам центра', 'Какие аккаунты готовы к воронке?', 'Где спамблок или проблемы с прокси?', 'Когда добавлен и перенесён каждый аккаунт?'];

  /* ───── сеть ───── */
  async function call(path, body, method) {
    const ctl = new AbortController(), tm = setTimeout(() => ctl.abort(), 160000);   // без таймаута зависший запрос «думает» вечно
    let r;
    try {
      r = await fetch('/api/assistant' + path, { method: method || 'POST', credentials: 'same-origin', signal: ctl.signal,
        headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined });
    } catch (e) { throw new Error(e.name === 'AbortError' ? 'сервер не ответил вовремя — попробуй ещё раз' : (e.message || 'нет связи с сервером')); }
    finally { clearTimeout(tm); }
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || j.detail || (r.status === 401 ? 'нужно войти в админку' : 'HTTP ' + r.status));
    return j;
  }

  /* ───── DOM ───── */
  const root = document.createElement('div'); root.className = 'ph-ai'; root.setAttribute('data-state', 'idle'); root.setAttribute('data-open', 'false');
  root.innerHTML = `
    <div class="ph-bub" id="ph-bub" role="status" aria-live="polite"></div>
    <button class="ph-fig" id="ph-fig" aria-label="Открыть ассистента Александра" title="Александр — ИИ-ассистент"><img src="${BASE}/alexander.webp" alt="" draggable="false"></button>
    <section class="ph-panel" id="ph-panel" role="dialog" aria-label="Ассистент Александр">
      <header class="ph-head">
        <div class="ph-face"><img src="${BASE}/alexander_face.jpg" alt=""></div>
        <div class="ph-ttl"><b>Александр</b><span id="ph-sub">ИИ-ассистент</span></div>
        <button class="ph-x" id="ph-clear" title="Очистить чат" aria-label="Очистить чат" style="font-size:13px">⟲</button>
        <button class="ph-x" id="ph-close" aria-label="Закрыть">✕</button>
      </header>
      <nav class="ph-tabs"><button class="on" data-t="chat">Чат</button><button data-t="setup">✨ Настройка</button></nav>
      <div class="ph-body" id="ph-body">
        <div class="ph-pane on" id="ph-chat"><div id="ph-hello"></div><div class="ph-msgs" id="ph-msgs" aria-live="polite"></div></div>
        <div class="ph-pane" id="ph-setup"></div>
      </div>
      <form class="ph-comp" id="ph-form"><textarea id="ph-in" rows="1" placeholder="Спроси про звёзды, графики, аккаунты…" aria-label="Сообщение"></textarea>
        <button class="ph-send" id="ph-send" type="submit" aria-label="Отправить"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 19V5M5 12l7-7 7 7"/></svg></button></form>
    </section>`;

  const el = id => root.querySelector('#' + id);
  const PH = { chat: ['Размышляю', 'Сверяю данные', 'Считаю звёзды', 'Изучаю карту', 'Взвешиваю цифры'],
               setup: ['Изучаю аккаунт', 'Строю план кампании', 'Сверяю с опытом проекта', 'Просчитываю риски'] };

  function thinking(on, kind) {
    S.busy = on; root.setAttribute('data-state', on ? 'thinking' : 'idle'); el('ph-send').disabled = on;
    clearInterval(S.timer); const b = el('ph-bub');
    if (on) {
      const list = PH[kind || 'chat']; S.phrase = 0;
      const tick = () => { b.innerHTML = esc(list[S.phrase++ % list.length]) + '<span class="ph-dots"><i></i><i></i><i></i></span>'; b.classList.add('on'); };
      tick(); S.timer = setInterval(tick, 2600);
    } else b.classList.remove('on');
  }
  function hint(text, ms) {
    if (S.busy || S.open) return; const b = el('ph-bub'); b.textContent = text; b.classList.add('on'); setTimeout(() => { if (!S.busy) b.classList.remove('on'); }, ms || 7000);
  }

  /* ───── чат ───── */
  function drawMsgs() {
    const box = el('ph-msgs'); box.innerHTML = '';
    S.msgs.forEach(m => {
      const d = document.createElement('div'); d.className = 'ph-m ' + (m.role === 'user' ? 'u' : 'a') + (m.err ? ' err' : '');
      if (m.role === 'user') d.textContent = m.content; else d.innerHTML = md(m.content);
      box.appendChild(d);
      if (m.proposal) {
        const c = document.createElement('div'); c.className = 'ph-m a ph-wide'; box.appendChild(c);
        if (m.applied) c.innerHTML = '<span class="ph-ok">✓ Применено.</span>' + (m.result ? ' ' + esc(m.result) : ''); else showProposal(m.proposal, c, a => { m.applied = true; m.result = a ? ((a.errors && a.errors.length ? 'Ошибки: ' + a.errors.join('; ') : 'Всё выполнено') + (a.notes && a.notes.length ? ' · ' + a.notes.join(' · ') : '')) : ''; save(); });
      }
      if (m.meta) { const t = document.createElement('div'); t.className = 'ph-meta'; t.textContent = m.meta; box.appendChild(t); }
    });
    const h = el('ph-hello');
    if (!S.msgs.length) {
      h.innerHTML = `<p class="ph-hello">Я вижу данные проекта и эту страницу. Спрашивай — посчитаю, сравню, оценю графики. Чтобы подобрать настройки аккаунта, открой вкладку «✨ Настройка».</p><div class="ph-chips"></div>`;
      const c = h.querySelector('.ph-chips');
      chips().forEach(t => { const b = document.createElement('button'); b.type = 'button'; b.className = 'ph-chip'; b.textContent = t; b.onclick = () => ask(t); c.appendChild(b); });
    } else h.innerHTML = '';
    el('ph-body').scrollTop = el('ph-body').scrollHeight;
  }
  const save = () => store.set('ph-ai-chat', S.msgs.slice(-30));

  async function ask(text) {
    text = String(text || '').trim(); if (!text || S.busy) return;
    S.msgs.push({ role: 'user', content: text }); save(); drawMsgs(); el('ph-in').value = ''; grow();
    thinking(true, 'chat');
    try {
      const r = await call('/chat', { messages: S.msgs.filter(m => !m.err).slice(-12).map(m => ({ role: m.role, content: m.content })), page: pageCtx() });
      S.msgs.push({ role: 'assistant', content: r.answer || '…', meta: r.tools && r.tools.length ? 'использовал данные: ' + r.tools.join(', ') : '', proposal: r.proposal || null });
    } catch (e) { S.msgs.push({ role: 'assistant', content: 'Не вышло: ' + e.message, err: true }); }
    thinking(false); save(); drawMsgs();
  }
  function grow() { const t = el('ph-in'); t.style.height = 'auto'; t.style.height = Math.min(120, t.scrollHeight) + 'px'; }

  /* ───── вкладки / открытие ───── */
  function setTab(t) {
    S.tab = t; root.querySelectorAll('.ph-tabs button').forEach(b => b.classList.toggle('on', b.dataset.t === t));
    el('ph-chat').classList.toggle('on', t === 'chat'); el('ph-setup').classList.toggle('on', t === 'setup');
    root.querySelector('.ph-comp').style.display = t === 'chat' ? '' : 'none';
    el('ph-sub').textContent = t === 'chat' ? 'ИИ-ассистент · отвечает по данным проекта' : 'ИИ-настройка аккаунта · сначала предпросмотр';
    if (t === 'setup') drawSetup();
  }
  function setOpen(o) {
    S.open = o; root.setAttribute('data-open', String(o)); store.set('ph-ai-open', o); el('ph-bub').classList.remove('on');
    if (o) { drawMsgs(); setTimeout(() => { if (S.tab === 'chat') el('ph-in').focus(); }, 60); }
  }

  /* ───── ИИ-настройка ───── */
  const SPAM = [['auto', 'Авто (по проверке аккаунта)'], ['yes', 'Есть спамблок'], ['no', 'Нет спамблока']];
  const NUM = [['unknown', 'Неизвестно'], ['real', 'Реальная SIM'], ['virtual', 'Виртуальный номер']];
  const PRX = [['unknown', 'Неизвестно'], ['yes', 'Есть, той же страны'], ['no', 'Нет / другая страна']];
  const opt = (arr, v) => arr.map(([k, t]) => `<option value="${k}" ${k === v ? 'selected' : ''}>${esc(t)}</option>`).join('');
  const RISK = { low: 'риск низкий', medium: 'риск средний', high: 'риск высокий' };

  async function ensureTargets(force) {
    if (S.targets && !force) return S.targets;
    S.targets = await call('/setup/targets', null, 'GET'); return S.targets;
  }
  function acctOptions() {
    const t = S.targets || { center: [], funnel: [] };
    if (S.target === 'center') return t.center.map(a => `<option value="${a.id}">#${a.id} · ${esc(a.title)}${a.username ? ' @' + esc(a.username) : ''} — ${esc(a.status)}</option>`).join('');
    return t.funnel.map(a => `<option value="${a.number}">${esc(a.title)}${a.center_id ? ' (из центра #' + a.center_id + ')' : ''}${a.dead ? ' — остановлен' : ''}</option>`).join('');
  }
  async function drawSetup() {
    const box = el('ph-setup');
    box.innerHTML = '<p class="ph-hello">Загружаю аккаунты…</p>';
    try { await ensureTargets(true); } catch (e) { box.innerHTML = `<div class="ph-note">Не удалось загрузить аккаунты: ${esc(e.message)}</div>`; return; }
    const p = S.preset || {}, cf = (S.targets.center || []);
    box.innerHTML = `<div class="ph-set">
      ${p.fresh ? '<div class="ph-note">Аккаунт добавлен. Укажи вводные — подберу план прогрева под него (ничего не применится, пока не подтвердишь).</div>' : ''}
      <div class="ph-seg"><button type="button" data-tg="center" class="${S.target === 'center' ? 'on' : ''}">Центр аккаунтов</button>
        <button type="button" data-tg="funnel" class="${S.target === 'funnel' ? 'on' : ''}">Воронка (бот)</button>
        <button type="button" data-tg="command" class="${S.target === 'command' ? 'on' : ''}">Своя команда</button></div>
      ${S.target === 'command' ? `<label for="ph-cmd">Опиши словами, что настроить</label>
        <textarea id="ph-cmd" style="min-height:110px" placeholder="Например: у всех новых аккаунтов отключи комментарии и сделай прогрев 10 дней; включи уведомления и дайджест в 21:00; аккаунту №105 поставь ультра-прогрев на 40 дней…"></textarea>
        <button class="ph-pri" id="ph-go" type="button">✨ Составить план настройки</button><div id="ph-res"></div></div>` : ''}
      ${S.target === 'command' ? '' : `<label for="ph-acc">Аккаунт</label><select id="ph-acc">${acctOptions() || '<option value="">— нет аккаунтов —</option>'}</select>
      <div class="ph-g2">
        <div><label for="ph-country">Страна номера</label><input id="ph-country" placeholder="US, TW, UA…" maxlength="40"></div>
        <div><label for="ph-spam">Спамблок</label><select id="ph-spam">${opt(SPAM, 'auto')}</select></div>
        <div><label for="ph-rest">«Отлежка», месяцев</label><input id="ph-rest" type="number" min="0" max="240" step="0.5" placeholder="например 3"></div>
        <div><label for="ph-num">Тип номера</label><select id="ph-num">${opt(NUM, 'unknown')}</select></div>
      </div>
      <label for="ph-prx">Прокси</label><select id="ph-prx">${opt(PRX, 'unknown')}</select>
      <label for="ph-note">Что ещё известно / чего хочешь</label><textarea id="ph-note" placeholder="Например: куплен у такого-то продавца, живёт в США, раньше был спамблок, нужно быстро в воронку…"></textarea>
      <label class="ph-chk"><input type="checkbox" id="ph-auto"> Применять сразу, без предпросмотра (и запускать прогрев)</label>
      <button class="ph-pri" id="ph-go" type="button">✨ Подобрать настройки</button>
      <div id="ph-res"></div></div>`}`;
    if (S.target === 'command') { box.querySelectorAll('[data-tg]').forEach(b => b.onclick = () => { S.target = b.dataset.tg; S.preset = null; drawSetup(); }); el('ph-go').onclick = go; return; }
    const fill = () => {
      const id = +el('ph-acc').value, a = cf.find(x => x.id === id);
      if (S.target === 'center' && a) { el('ph-country').value = a.country || ''; }
      else if (S.target === 'funnel') { const f = (S.targets.funnel || []).find(x => x.number === id); const c = f && f.center_id && cf.find(x => x.id === f.center_id); el('ph-country').value = (c && c.country) || ''; }
    };
    const want = p.account != null ? String(p.account) : ''; if (want && [...el('ph-acc').options].some(o => o.value === want)) el('ph-acc').value = want;
    fill(); el('ph-acc').onchange = fill;
    box.querySelectorAll('[data-tg]').forEach(b => b.onclick = () => { S.target = b.dataset.tg; S.preset = null; drawSetup(); });
    el('ph-go').onclick = go;
  }
  const facts = () => ({ country: el('ph-country').value, spam: el('ph-spam').value, rest_months: el('ph-rest').value, number_type: el('ph-num').value,
                         proxy: el('ph-prx').value, note: el('ph-note').value });
  async function go() {
    if (S.target === 'command') {
      const text = el('ph-cmd').value.trim(), res = el('ph-res'); if (!text) { res.innerHTML = '<div class="ph-note">Опиши, что нужно настроить.</div>'; return; }
      el('ph-go').disabled = true; res.innerHTML = ''; thinking(true, 'setup');
      try { showProposal(await call('/setup/suggest', { target: 'command', text })); } catch (e) { res.innerHTML = `<div class="ph-note">Не вышло: ${esc(e.message)}</div>`; }
      thinking(false); el('ph-go').disabled = false; return;
    }
    const acc = el('ph-acc').value; if (!acc) { el('ph-res').innerHTML = '<div class="ph-note">Сначала выбери аккаунт.</div>'; return; }
    const btn = el('ph-go'), res = el('ph-res'); btn.disabled = true; res.innerHTML = ''; thinking(true, 'setup');
    try {
      const r = await call('/setup/suggest', { target: S.target, account: +acc, facts: facts() });
      if (el('ph-auto').checked) { await apply(r, true); } else showProposal(r);
    } catch (e) { res.innerHTML = `<div class="ph-note">Не вышло: ${esc(e.message)}</div>`; }
    thinking(false); btn.disabled = false;
  }
  function showProposal(r, host, done) {
    S.proposal = r; const res = host || el('ph-res');
    const chg = (r.changes || []).map(c => `<tr class="${c.danger ? 'dng' : ''}"><td>${esc(c.label)}</td><td>${esc(c.from)}</td><td>${esc(c.to)}</td></tr>`).join('');
    const funnel = r.target === 'funnel';
    res.innerHTML = `<div class="ph-res"><span class="ph-risk ${esc(r.risk)}">${esc(RISK[r.risk] || r.risk)}</span>
      <div>${md(r.summary)}</div>
      ${r.reasoning && r.reasoning.length ? `<h5>Почему так</h5><ul>${r.reasoning.map(x => `<li>${inl(x)}</li>`).join('')}</ul>` : ''}
      ${r.warnings && r.warnings.length ? `<h5>Проверь</h5><ul class="warn">${r.warnings.map(x => `<li>${inl(x)}</li>`).join('')}</ul>` : ''}
      <h5>Что изменится</h5>${chg ? `<table class="ph-chg"><thead><tr><th>Параметр</th><th>Было</th><th>Станет</th></tr></thead><tbody>${chg}</tbody></table>` : '<p class="ph-hello">Изменений нет — текущие настройки уже подходят.</p>'}
      ${r.danger ? '<label class="ph-chk ph-dng"><input type="checkbox" data-dng> Понимаю: среди действий есть необратимые (удаление / вывод звёзд)</label>' : ''}
      <div class="ph-acts">
        ${r.target === 'command' ? (r.empty ? '' : '<button class="ph-pri" data-a="save" type="button">Применить всё</button>') : funnel ? '<button class="ph-pri" data-a="start" type="button">Применить и запустить прогрев</button>'
                 : `<button class="ph-pri" data-a="${r.can_start ? 'start' : 'save'}" type="button">${r.can_start ? 'Применить и запустить прогрев' : 'Применить'}</button>${r.can_start ? '<button class="ph-sec" data-a="save" type="button">Только применить</button>' : ''}`}
        <button class="ph-sec" data-a="no" type="button">Отмена</button></div></div>`;
    res.querySelectorAll('[data-a]').forEach(b => b.onclick = () => {
      if (b.dataset.a === 'no') { res.innerHTML = ''; return; }
      const cb = res.querySelector('[data-dng]'); if (cb && !cb.checked) { cb.parentNode.style.outline = '1px solid #c55'; return; }
      apply(r, b.dataset.a === 'start', res, done);
    });
    el('ph-body').scrollTop = el('ph-body').scrollHeight;
  }
  async function apply(r, start, host, done) {
    const res = host || el('ph-res'); res.querySelectorAll('button').forEach(b => b.disabled = true);
    try {
      const a = await call('/setup/apply', { token: r.token, start: !!start });
      const bad = a.errors && a.errors.length, cnt = a.total != null ? ` (${a.done} из ${a.total})` : '';
      res.innerHTML = `<div class="ph-note"><span class="ph-ok">${bad ? 'Применено частично' + cnt + '.' : '✓ Применено' + cnt + '.'}</span> ${a.started ? 'Прогрев запущен.' : ''}${bad ? ' Ошибки: ' + esc(a.errors.join('; ')) : ''}${a.start_error ? ' Прогрев не запущен: ' + esc(a.start_error) : ''}${a.notes && a.notes.length ? '<ul>' + a.notes.map(n => '<li>' + esc(n) + '</li>').join('') + '</ul>' : ''}</div>`;
      if (done) done(a); refreshHost();
    } catch (e) { res.innerHTML = `<div class="ph-note">Не применилось: ${esc(e.message)}</div>`; }
  }
  function refreshHost() {   // обновить страницу-хозяина, чтобы увидеть новые настройки
    try { if (typeof load === 'function' && !isAdmin()) load(); } catch (e) { /* ignore */ }
    try { if (isAdmin()) { if (typeof loadControl === 'function') loadControl(true); if (typeof loadAccountsInfo === 'function') loadAccountsInfo(); } } catch (e) { /* ignore */ }
  }

  /* ───── события ───── */
  function mount() {
    document.body.appendChild(root);
    el('ph-fig').onclick = () => setOpen(!S.open);
    el('ph-close').onclick = () => setOpen(false);
    el('ph-clear').onclick = () => { S.msgs = []; save(); drawMsgs(); };
    root.querySelectorAll('.ph-tabs button').forEach(b => b.onclick = () => setTab(b.dataset.t));
    el('ph-form').onsubmit = e => { e.preventDefault(); ask(el('ph-in').value); };
    el('ph-in').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); ask(el('ph-in').value); } });
    el('ph-in').addEventListener('input', grow);
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && S.open) setOpen(false); });
    setTab('chat'); if (S.open) setOpen(true);
    if (!S.open && !store.get('ph-ai-hinted', false)) { store.set('ph-ai-hinted', true); setTimeout(() => hint('Спроси меня про звёзды, графики или аккаунты.'), 3500); }
  }

  window.PHAssistant = {
    open() { setOpen(true); },
    ask(t) { setOpen(true); setTab('chat'); ask(t); },
    openSetup(o) { o = o || {}; if (o.target) S.target = o.target; S.preset = o; setOpen(true); setTab('setup'); }
  };
  if (document.body) mount(); else document.addEventListener('DOMContentLoaded', mount);
})();
