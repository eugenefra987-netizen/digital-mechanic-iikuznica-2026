'use strict';
const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const formatted = text => esc(text).replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
const dt = value => value ? new Date(value).toLocaleString('ru-RU', {timeZone:'Europe/Moscow',day:'2-digit',month:'2-digit',year:'numeric',hour:'2-digit',minute:'2-digit'}) : '—';
const km = value => Number(value).toLocaleString('ru-RU') + ' км';
let currentUser = null, csrf = '', vehicles = [], masters = [], allCases = [];
let selectedVehicle = null, activeCase = null, selectedSession = null, busy = false;
let checkingLogin = true, engines = [], editStep = null, inspectionPreview = null;
let searchMatches = [], searchIndex = -1, toastTimer;
const normalize = value => String(value ?? '').toUpperCase().replace(/[АВЕКМНОРСТУХГ]/g, c => ({А:'A',В:'B',Е:'E',К:'K',М:'M',Н:'H',О:'O',Р:'P',С:'C',Т:'T',У:'Y',Х:'X',Г:'G'}[c])).replace(/[^A-ZА-ЯЁ0-9]/g, '');

function toast(text) {
  $('toast').textContent = text; $('toast').hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => $('toast').hidden = true, 5500);
}
async function api(path, body) {
  const response = await fetch(path, body === undefined ? {credentials:'same-origin'} : {method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},body:JSON.stringify(body)});
  const raw = await response.text();
  let data = null;
  try { data = raw.trim() ? JSON.parse(raw) : null; } catch { /* Proxy errors may be plain text or empty. */ }
  if (!response.ok) {
    if (response.status === 403 && currentUser && ['MASTER_AUTH_REQUIRED','CSRF_INVALID'].includes(data?.code)) {
      showLogin();
    }
    if (response.status === 401) throw new Error('Нужно повторить внешний вход на стенд. Обновите страницу и в окне браузера войдите как demo с прежним паролем стенда.');
    throw new Error(typeof data?.detail === 'string' ? data.detail : `Сервер не выполнил запрос (HTTP ${response.status}). Повторите попытку.`);
  }
  if (data === null) throw new Error('Сервер вернул пустой или неполный ответ. Обновите страницу и повторите попытку.');
  return data;
}
function showLogin(clearPassword=true) {
  currentUser = null; csrf = ''; activeCase = null; selectedVehicle = null; selectedSession = null;
  document.querySelectorAll('dialog[open]').forEach(dialog => dialog.close());
  $('workshop-view').hidden = true; $('login-view').hidden = false;
  $('conversation').replaceChildren(); if (clearPassword) $('password').value = '';
}
function workflowStep() {
  if (!activeCase || activeCase.closed_at) return null;
  if (activeCase.identity_status !== 'confirmed' || !activeCase.manual_supported) return 'identity';
  if (editStep === 'identity') return 'identity';
  if (activeCase.inspection_status === 'pending' || editStep === 'inspection') return 'inspection';
  if (activeCase.acoustic_status === 'pending' || editStep === 'acoustic') return 'acoustic';
  return null;
}
function canChat() { return !!(activeCase && !activeCase.closed_at && currentUser?.role!=='parts' && !activeCase.work_paused && (!workflowStep() || activeCase.control?.hold)); }
function controls() {
  for (const id of ['diagnose','ask-risk','ask-figure','prepare','question','send']) $(id).disabled = busy || !canChat();
  $('diagnose').disabled = busy || !canChat() || !selectedSession;
  const open = activeCase && !activeCase.closed_at && currentUser?.role!=='parts';
  for (const id of ['continue-case','add-note','finish-case']) $(id).disabled = busy || !open;
  for (const id of ['advance-stage','waiting-parts']) $(id).disabled = busy || !canChat();
  if (activeCase?.control?.hold) for (const id of ['diagnose','ask-risk','prepare','advance-stage']) $(id).disabled=true;
  for (const id of ['vehicle-search','sessions','logout','start-case','inspection-next','inspection-skip','use-session','skip-session']) $(id).disabled = busy;
  if (activeCase) {
    $('identity-summary').disabled = busy;
    $('inspection-summary').disabled = busy || activeCase.identity_status !== 'confirmed';
    $('acoustic-summary').disabled = busy || activeCase.identity_status !== 'confirmed' || activeCase.inspection_status === 'pending';
  }
  if (activeCase) $('use-session').disabled = busy || !activeCase.ml_compatible || !$('sessions').value;
  document.querySelectorAll('[data-identity],#engine-correction button,#engine-correction input,#engine-correction select').forEach(el => el.disabled = busy);
  $('chat-status').hidden = !busy;
  $('chat-status').textContent = busy ? 'Помощник работает…' : '';
}
function renderWorkflow() {
  const step = workflowStep();
  $('identity').hidden = step !== 'identity';
  $('inspection').hidden = step !== 'inspection';
  $('ml-picker').hidden = step !== 'acoustic';
  $('conversation').hidden = !!step;
  $('composer').hidden = !canChat();
  if (step === 'identity') renderIdentity();
  if (step === 'inspection') {
    inspectionPreview = null;
    $('inspection-text').value = activeCase.inspection_items.join('\n');
    $('inspection-text').hidden = false;
    $('inspection-preview').hidden = true;
    $('inspection-edit').hidden = true;
    $('inspection-next').textContent = 'Проверить список';
  }
  $('ml-explanation').textContent = activeCase?.ml_compatible === false
    ? 'В обращении указан другой двигатель. Подготовленные записи относятся к прежней комплектации: их нельзя использовать для нового мотора. Продолжите без акустической проверки.'
    : 'Выберите подготовленную учебную проверку. Новая аудиозапись здесь не создаётся. Можно продолжить по руководству без результата ML.';
  $('sessions').hidden = activeCase?.ml_compatible === false;
  document.querySelector('label[for="sessions"]').hidden = activeCase?.ml_compatible === false;
  controls();
}
function setBusy(value) { busy = value; controls(); }
async function action(work) {
  if (busy) return;
  setBusy(true);
  try { await work(); } catch(error) { toast(error.message); } finally { setBusy(false); }
}
function resetEvidence() {
  $('diagnosis').className = 'muted'; $('diagnosis').textContent = 'Диагностика ещё не запрошена.';
  $('sources').textContent = 'Источники появятся после поиска.';
  $('ticket').textContent = 'Отправка после подтверждения мастером.';
}
function modal(title, html) {
  $('content-title').textContent = title; $('content-body').innerHTML = html;
  $('content-modal').showModal(); $('content-modal').scrollTop=0;
}
function personOptions(selected) { return masters.map(m => `<option value="${m.id}" ${m.id === selected ? 'selected' : ''}>${esc(m.full_name)} · ${esc(m.job_title)}</option>`).join(''); }

async function enter(actor) {
  $('supervisor-inbox').hidden=actor.role!=='supervisor';
  currentUser = actor; csrf = actor.csrf_token;
  $('profile-menu').open = false; setEvidenceVisible(false);
  [vehicles, masters, allCases, engines] = await Promise.all([api('/api/vehicles'),api('/api/masters'),api('/api/cases'),api('/api/engines')]);
  $('account-name').textContent = `${actor.full_name} · ${actor.job_title}`;
  $('assigned-to').innerHTML = personOptions(actor.id);
  $('login-view').hidden = true; $('workshop-view').hidden = false;
  $('vehicle-search').value = '';
  $('vehicle-card').hidden = true; $('passport-actions').hidden = true; $('new-case-details').hidden = true;
  editStep = null; $('case-actions').hidden = true; $('case-summary').hidden = true; $('identity').hidden = true; $('inspection').hidden = true; $('ml-picker').hidden = true; $('composer').hidden = true; $('conversation').hidden = false; $('stage-badge').hidden = true;
  $('case-title').textContent = 'Найдите машину в системе';
  $('conversation').innerHTML = '<div class="intro"><div class="icon">◉</div><h2>Рабочее место мастера</h2><p>Найдите машину по госномеру, VIN или гаражному номеру. Незавершённое обращение можно продолжить под своим профилем.</p></div>';
  setTransportVisible(window.innerWidth > 680); resetEvidence(); renderCases(); controls();
  const initialCase = new URLSearchParams(location.hash.slice(1)).get('case');
  if (initialCase) await openCase(initialCase);
  if(actor.role==='parts'&&typeof showPartsInbox==='function')await showPartsInbox();
}

function renderSearch() {
  const query = normalize($('vehicle-search').value);
  searchMatches = vehicles.filter(v => !query || [v.vehicle_id,v.vin,v.garage_no,v.make,v.model].some(value => normalize(value).includes(query))).slice(0,8);
  searchIndex = -1;
  $('vehicle-results').innerHTML = searchMatches.length ? searchMatches.map(v => `<button type="button" class="search-result" role="option" data-id="${esc(v.vehicle_id)}"><strong>${esc(v.vehicle_id)} · ${esc(v.model)}</strong><small>${esc(v.garage_no)} · VIN ${esc(v.vin)} (демо)</small></button>`).join('') : '<p class="muted" style="padding:12px">Машина не найдена. Проверьте номер.</p>';
  $('vehicle-results').hidden = false; $('vehicle-search').setAttribute('aria-expanded','true');
  document.querySelectorAll('.search-result').forEach(button => button.onclick = () => selectVehicle(button.dataset.id));
}
function hideSearch() { $('vehicle-results').hidden = true; $('vehicle-search').setAttribute('aria-expanded','false'); }
async function selectVehicle(id) {
  const vehicle = vehicles.find(v => v.vehicle_id === id);
  if (!vehicle) return;
  selectedVehicle = vehicle; activeCase = null; selectedSession = null; setEvidenceVisible(false);
  hideSearch(); $('vehicle-search').value = id;
  $('vehicle-card').hidden = false; $('passport-actions').hidden = false; $('new-case-details').hidden = false;
  renderPassport();
  $('mileage').value = ''; $('complaint').value = ''; $('assigned-to').value = String(currentUser.id);
  $('case-title').textContent = `${id} · ${vehicle.model}`;
  editStep = null; $('case-actions').hidden = true; $('case-summary').hidden = true; $('identity').hidden = true; $('inspection').hidden = true; $('ml-picker').hidden = true; $('composer').hidden = true; $('conversation').hidden = false; $('stage-badge').hidden = true;
  $('conversation').innerHTML = '<div class="intro"><h2>Машина найдена</h2><p>Проверьте паспорт. История обслуживания и характеристики открываются отдельно. Для нового обращения укажите текущий пробег.</p></div>';
  history.replaceState(null,'',location.pathname);
  resetEvidence(); renderCases(); controls();
}
function renderPassport() {
  const v = selectedVehicle;
  $('vehicle-card').innerHTML = `<b>${esc(v.vehicle_id)}</b><span>${esc(v.model)} · ${esc(v.year)} г. (демо)</span><span class="vin">VIN ${esc(v.vin)} · демо</span><span>Двигатель: ${esc(activeCase?.engine_model || v.engine_model)}</span><span>Топливо: ${esc(activeCase?.fuel || v.fuel)}</span><span>Гаражный номер: ${esc(v.garage_no)}</span><span style="margin-top:7px">Последний пробег: ${km(v.last_mileage)}</span><small class="muted">${dt(v.mileage_at)}${v.mileage_source === 'synthetic' ? ' · демо' : ''}</small>`;
  const count=activeCase?.control?.findings?.filter(f=>f.status==='open').length || v.unresolved_findings || 0;if(count){const note=document.createElement('span');note.textContent=`Не закрыто дефектов: ${count}`;note.style.color='#ffdda0';$('vehicle-card').append(note);}
  $('last-mileage').textContent = `Последнее показание: ${km(v.last_mileage)}${v.mileage_source === 'synthetic' ? ' (демонстрационное)' : ''}. Введите показание при текущем приёме.`;
}
function caseCard(c) { return `<button class="case-card" data-case="${esc(c.case_id)}"><b>${esc(c.case_id)} · ${esc(c.vehicle_id)}</b><span>${esc(c.stage_title)} · ${km(c.mileage)}</span><small>${esc(c.assigned_master.full_name)}<br>${dt(c.created_at)}</small></button>`; }
function renderCases() {
  const list = allCases.filter(c => (!selectedVehicle || c.vehicle_id === selectedVehicle.vehicle_id) && !c.closed_at).slice(0,8);
  $('vehicle-cases').innerHTML = list.length ? list.map(caseCard).join('') : 'Обращений в работе нет.';
  $('vehicle-cases').querySelectorAll('[data-case]').forEach(button => button.onclick = () => action(() => openCase(button.dataset.case)));
}
async function refreshCases() { allCases = await api('/api/cases'); renderCases(); }
async function openCase(id, continued=false) {
  const c = await api(`/api/cases/${encodeURIComponent(id)}${continued ? '/continue' : ''}`, continued ? {} : undefined);
  if (!selectedVehicle || selectedVehicle.vehicle_id !== c.vehicle_id) await selectVehicle(c.vehicle_id);
  activeCase = c;
  editStep = null;
  selectedSession = c.acoustic_status === 'selected' && c.ml_compatible ? selectedVehicle.sessions.find(s => s.session_id === c.selected_ml_session) || null : null;
  $('sessions').innerHTML = selectedVehicle.sessions.map(s => `<option value="${esc(s.session_id)}">${esc(s.session_id)} · ${dt(s.checked_at)}</option>`).join('');
  $('sessions').value = selectedSession?.session_id || selectedVehicle.sessions.at(-1)?.session_id || '';
  if (window.innerWidth <= 680) setTransportVisible(false);
  history.replaceState(null,'',`${location.pathname}#case=${encodeURIComponent(c.case_id)}`);
  renderCase(); renderConversation();
  if (continued) await refreshCases();
  controls();
}
function renderCase() {
  const c = activeCase;
  $('case-title').textContent = `${c.case_id} · ${c.vehicle_id}`;
  $('stage-badge').textContent = c.stage_title;
  $('stage-badge').hidden = false;
  $('case-actions').hidden = false;
  $('case-summary').hidden = false;
  $('finish-case').hidden = !!c.closed_at;
  $('identity-summary').textContent = c.identity_status === 'confirmed' ? '✓ Комплектация подтверждена' : '⚠ Уточнить комплектацию';
  $('identity-summary').className = c.identity_status === 'confirmed' ? 'confirmed' : 'warning';
  $('inspection-summary').textContent = c.inspection_status === 'confirmed' ? '✓ Внешний осмотр сохранён' : c.inspection_status === 'skipped' ? 'Внешний осмотр · пропущен' : 'Внешний осмотр · не выполнен';
  $('acoustic-summary').textContent = c.acoustic_status === 'selected' ? `Проверка ${c.selected_ml_session} · изменить` : c.acoustic_status === 'skipped' ? 'Без акустической проверки · изменить' : 'Выбрать акустическую проверку';
  $('inspection-summary').disabled = c.identity_status !== 'confirmed';
  $('acoustic-summary').disabled = c.identity_status !== 'confirmed' || c.inspection_status === 'pending';
  $('advance-stage').textContent = c.stage === 'repair' ? 'Вернуться к диагностике' : 'Перейти к ремонту';
  renderPassport(); renderWorkflow();
  renderRepairStatus();
  if(typeof renderFlowSidebar==='function')renderFlowSidebar();
}
function renderIdentity() {
  const c = activeCase;
  const correction = c.identity_status === 'discrepancy' || c.identity_status === 'unknown';
  const warning = !c.manual_supported ? 'Для указанной модели нет подходящего руководства в предоставленных материалах. Диагностика и ремонт заблокированы. Уточните обозначение двигателя; руководство похожей модели не применяется.' : correction ? 'Уточните фактически установленную модель по обозначению на двигателе. До подтверждения поиск схем и ремонт заблокированы.' : '';
  $('identity').innerHTML = `<span class="step-number">Шаг 1 · Проверка комплектации</span><h1>Какой двигатель установлен?</h1><p>В обращении указано: <strong>${esc(c.engine_model)} · ${esc(c.fuel)}</strong>. Сверьте обозначение с установленным двигателем: в одном руководстве могут быть разные модификации.</p>${warning ? `<div class="identity-warning" role="status">${warning}</div>` : ''}<div class="identity-buttons">${c.manual_supported ? '<button class="primary" data-identity="confirmed">Подтверждаю</button>' : ''}<button data-identity="discrepancy">Установлен другой двигатель</button><button data-identity="unknown">Не могу определить</button></div><form id="engine-correction" class="identity-correction" ${correction ? '' : 'hidden'}><label for="actual-engine">Выберите фактически установленную модель</label><select id="actual-engine" required><option value="">Выберите модель</option>${engines.map(e=>`<option value="${esc(e.model)}">${esc(e.model)} · ${esc(e.fuel)}</option>`).join('')}<option value="__other">Другой двигатель — указать вручную</option></select><div id="other-engine-wrap" hidden><label for="other-engine">Точное обозначение двигателя</label><input id="other-engine" maxlength="120" placeholder="Модель с таблички двигателя"></div><p class="muted" style="margin-top:12px">Список содержит модели, для которых предоставлены руководства. Выбор другой модели не подтверждает её заводскую совместимость с машиной.</p><button class="primary" type="submit" style="margin-top:12px">Сохранить и проверить модель</button></form>`;
  document.querySelectorAll('[data-identity]').forEach(button => button.onclick = () => action(async () => {
    activeCase = await api(`/api/cases/${c.case_id}/identity`, {status:button.dataset.identity});
    editStep = null; renderCase(); await refreshCases();
  }));
  const choose = $('actual-engine');
  choose.value = engines.some(e => e.model === c.engine_model) ? c.engine_model : '__other';
  const other = () => { $('other-engine-wrap').hidden = choose.value !== '__other'; $('other-engine').required = choose.value === '__other'; };
  choose.onchange = other; other();
  if (choose.value === '__other') $('other-engine').value = c.engine_model;
  $('engine-correction').onsubmit = event => { event.preventDefault(); action(async () => {
    const engine = choose.value === '__other' ? $('other-engine').value.trim() : choose.value;
    if (!engine) throw new Error('Укажите установленную модель двигателя.');
    activeCase = await api(`/api/cases/${c.case_id}/identity`, {status:'confirmed',engine_model:engine});
    selectedSession = null; editStep = null; renderCase(); renderConversation(); await refreshCases();
  }); };
}
function setTransportVisible(visible) {
  $('transport-panel').hidden = !visible;
  $('work-shell').classList.toggle('sidebar-collapsed', !visible);
  $('transport-toggle').setAttribute('aria-expanded', String(visible));
}
function setEvidenceVisible(visible) {
  $('evidence-panel').hidden = !visible;
  $('evidence-toggle').setAttribute('aria-expanded', String(visible));
}
function sourceUrl(source, context, full=false, turn=0) {
  const params = new URLSearchParams({orientation:'upright'}); if (full) params.set('full','true'); if (turn) params.set('turn',String(turn));
  return `/api/source/${encodeURIComponent(context)}/${encodeURIComponent(source.id)}/page?${params}`;
}
let activeFigure = null, figureContext = '', figureScale = 1, figureTurn = 0;
function zoomFigure(delta) { figureScale = Math.max(1,Math.min(3,figureScale+delta)); $('figure-full').style.width = `${figureScale*100}%`; $('figure-scale').textContent = `${Math.round(figureScale*100)}%`; }
function openFigure(source, context) {
  activeFigure = source; figureContext = context; figureTurn = 0; figureScale = 1; zoomFigure(0);
  $('figure-title').textContent = `${source.caption || 'Страница руководства'} · ${source.manual} · PDF-стр. ${source.pdf_page}`;
  loadFigure(); $('figure-full').alt = source.caption || 'Оригинальная страница руководства';
  $('figure-viewer').showModal(); document.querySelector('.figure-viewport').scrollTo(0,0);
}
function loadFigure(retry=false) {
  const status=$('figure-load-status'),img=$('figure-full');
  status.hidden=false;status.textContent='Загружается оригинальная PDF-страница…';img.hidden=true;
  img.onload=()=>{img.hidden=false;status.hidden=true;};
  img.onerror=()=>{status.textContent='Не удалось загрузить страницу. ';const button=document.createElement('button');button.textContent='Повторить загрузку';button.onclick=()=>loadFigure(true);status.append(button);};
  img.src=sourceUrl(activeFigure,figureContext,true,figureTurn)+(retry?'&retry='+Date.now():'');
}
function rotateFigure(delta) { if (!activeFigure) return; figureTurn = (figureTurn+delta+360)%360; loadFigure(); }
function chat(role, text, author='', created='', response={}) {
  const message = document.createElement('div'); message.className = `message ${role}`;
  message.innerHTML = `<div class="message-meta">${role === 'user' ? esc(author) : `Помощник${author ? ' · запрос: '+esc(author) : ''}`} ${created ? '· '+dt(created) : ''}</div><div class="bubble">${formatted(text)}</div>`;
  if (response.engine_model && response.engine_model !== activeCase.engine_model) { const warning = document.createElement('p'); warning.className = 'identity-warning'; warning.textContent = `Историческая запись: ответ и схемы относятся к двигателю ${response.engine_model}. К текущему двигателю ${activeCase.engine_model} они не применяются.`; message.querySelector('.bubble').prepend(warning); }
  const context = response.source_context || activeCase.case_id;
  const shownPages = [...(response.figures || []),...(response.pages || [])].filter((s,i,a)=>a.findIndex(t=>t.id===s.id)===i);
  for (const source of shownPages) {
    const figure = document.createElement('figure'); figure.className = 'manual-figure';
    figure.innerHTML = `<figcaption><strong>${esc(source.caption || 'Страница руководства')}</strong>${esc(source.manual)} · PDF-стр. ${source.pdf_page}<br>Оригинальная PDF-страница</figcaption><button class="figure-zoom primary page-open" type="button">Открыть PDF-страницу ${source.pdf_page} на весь экран</button><img src="${esc(sourceUrl(source,context))}" alt="${esc(source.caption || 'Страница руководства')}" loading="lazy">`;
    figure.querySelector('img').onclick = figure.querySelector('button').onclick = () => openFigure(source,context);
    figure.querySelector('img').onerror = function () { this.hidden=true; const note=document.createElement('p'); note.className='figure-error'; note.textContent='Страница сейчас недоступна. Повторите поиск схемы.'; figure.prepend(note); };
    message.querySelector('.bubble').append(figure);
  }
  if (response.sources?.length) {
    const links=document.createElement('div');links.className='page-links';
    for(const source of response.sources){const button=document.createElement('button');button.type='button';button.textContent=`PDF-стр. ${source.pdf_page} · ${source.manual}`;button.onclick=()=>openFigure(source,context);links.append(button);}
    message.querySelector('.bubble').append(links);
  }
  $('conversation').append(message);
}
function renderConversation() {
  $('conversation').replaceChildren(); resetEvidence();
  const events = activeCase.events;
  for (const event of events) {
    if (event.kind === 'chat_user') chat('user',event.body,event.actor_name,event.created_at);
    if (event.kind === 'agent_reply') {chat('assistant',event.body,event.actor_name,event.created_at,{...event.payload.response,engine_model:event.payload.engine_model || selectedVehicle.engine_model}); if (event.payload.ml_session_id === (selectedSession?.session_id || null) && (event.payload.engine_model || selectedVehicle.engine_model) === activeCase.engine_model) renderEvidence(event.payload.response);}
    if (event.kind === 'agent_error') chat('assistant','Запрос сохранён, но ответ помощника не получен. Можно повторить его.',event.actor_name,event.created_at);
  }
  if (!$('conversation').children.length) $('conversation').innerHTML = '<div class="intro"><h2>Обращение открыто</h2><p>Записывайте наблюдения и работы в журнал. После подтверждения двигателя можно получить результат проверки, найти схему или задать вопрос по руководству.</p></div>';
  $('conversation').scrollTop = $('conversation').scrollHeight;
}
function renderEvidence(data) {
  if (data.diagnosis) {
    const d=data.diagnosis, title={normal:'Норма',anomaly:'Отклонение',check_failed:'Сбой записи'}[d.status];
    $('diagnosis').className=`diagnosis ${d.status}`;
    $('diagnosis').innerHTML=`<strong>${title}${d.anomaly_title ? ' · '+esc(d.anomaly_title) : ''}</strong><p>${esc(d.description)}</p><span>Уверенность: ${d.confidence ?? '—'} · Качество: ${esc(d.signal_quality)}</span>`;
  }
  if (data.sources?.length) $('sources').innerHTML=data.sources.map(s=>`<div class="source"><b>${esc(s.manual)} · PDF-стр. ${s.pdf_page}</b><p>${esc(s.text)}</p><a href="${esc(sourceUrl(s,data.source_context || activeCase.case_id,true))}" target="_blank" rel="noopener">Открыть страницу ↗</a></div>`).join('');
  if (data.draft) {
    setEvidenceVisible(true);
    const d=data.draft;
    $('ticket').innerHTML=`<div class="ticket"><b>Черновик ${esc(d.anomaly_type)}</b><dl><dt>Заключение</dt><dd>${esc(d.conclusion)}</dd><dt>Приоритет</dt><dd>${esc(d.urgency)}</dd><dt>Работы</dt><dd>${d.operations.map(esc).join('<br>')}</dd><dt>Запчасти</dt><dd>${d.spare_parts.map(esc).join('<br>') || 'Уточнить при дефектовке'}</dd><dt>Источники</dt><dd>${d.references.map(s=>`${esc(s.manual)}, PDF-стр. ${s.pdf_page}`).join('<br>')}</dd></dl><button id="confirm-ticket" class="primary">Подтвердить и отправить</button></div>`;
    $('confirm-ticket').disabled=!canChat(); $('confirm-ticket').onclick=()=>send('Подтверждаю показанный черновик. Отправь заявку в ТОиР.',true);
  }
  if (data.diagnosis && selectedSession) $('acoustic-summary').textContent = `Проверка ${selectedSession.session_id} · ${{normal:'норма',anomaly:'отклонение',check_failed:'сбой записи'}[data.diagnosis.status]}`;
  if (data.ticket_id) $('ticket').innerHTML=`<div class="ticket"><b>Заявка зарегистрирована</b><p>${esc(data.ticket_id)}</p></div>`;
}
async function send(message, confirmTicket=false) {
  if (busy || !canChat() || !message.trim()) return;
  const caseId=activeCase.case_id, session=selectedSession?.session_id || null;
  setBusy(true); $('conversation').querySelector('.intro')?.remove();
  chat('user',message,currentUser.full_name,new Date().toISOString());
  $('conversation').scrollTop=$('conversation').scrollHeight;
  try {
    const data=await api('/api/agent',{case_id:caseId,vehicle_id:activeCase.vehicle_id,session_id:session,message,confirm_ticket:confirmTicket});
    if (currentUser && activeCase?.case_id === caseId) {chat('assistant',data.answer,currentUser.full_name,new Date().toISOString(),data); renderEvidence(data); activeCase=await api(`/api/cases/${caseId}`);renderCase();if(data.pages?.length)openFigure(data.pages[0],data.source_context || caseId);}
  } catch(error) {if(currentUser) toast(error.message);}
  finally {setBusy(false); $('conversation').scrollTop=$('conversation').scrollHeight;}
}
const eventTitles={created:'Приёмка',continued:'Продолжение работы',identity:'Проверка комплектации',inspection:'Внешний осмотр',acoustic:'Акустическая проверка',stage:'Этап работы',observation:'Наблюдение',diagnostic:'Диагностика',repair:'Выполненная работа',parts_request:'Запрос запчастей',comment:'Комментарий',completed:'Завершение',chat_user:'Запрос помощнику',agent_reply:'Ответ помощника',agent_error:'Ошибка ответа помощника'};
function eventHtml(e) {
  const payload=e.payload, performers=payload.performer ? `<div class="muted">Исполнитель: ${esc(payload.performer.full_name)}${payload.helpers?.length ? ' · Помогали: '+payload.helpers.map(h=>esc(h.full_name)).join(', ') : ''}</div>` : '';
  const content=e.kind==='agent_reply' ? `<details><summary>Показать ответ</summary><div class="event-body">${esc(e.body)}</div></details>` : `<div class="event-body">${esc(e.body)}</div>`;
  const detail=payload.items?.join('\n') || payload.note || payload.result || payload.complaint || (e.kind==='identity' ? `${payload.engine_model} · ${payload.fuel}` : e.kind==='acoustic' ? payload.ml_session_id || '' : '');
  return `<article class="event"><div class="event-time">${dt(e.created_at)}</div><h3>${eventTitles[e.kind] || esc(e.kind)}</h3><div class="muted">${e.kind === 'agent_reply' ? 'Запрос инициировал' : 'Записал'}: ${esc(e.actor_name)}${e.login_at ? ` · вход ${dt(e.login_at)}` : ''}</div>${performers}${content}${detail ? `<p class="event-body">${esc(detail)}</p>` : ''}${e.kind==='continued' ? `<div class="muted">Ответственный: ${esc(payload.assigned_to)}</div>` : ''}</article>`;
}
async function showCaseHistory(id) {
  const c=await api(`/api/cases/${id}`);
  modal(`История ${c.case_id} · ${c.vehicle_id}`,c.events.map(eventHtml).join('') || '<p>Записей пока нет.</p>');
}
function caseListHtml(cases) {return cases.length ? cases.map(c=>`<div class="case-list-row"><b>${esc(c.case_id)} · ${esc(c.vehicle_id)} · ${esc(c.stage_title)}</b><p class="muted">Открыл: ${esc(c.opened_by_master.full_name)} · ${dt(c.created_at)}<br>Ответственный: ${esc(c.assigned_master.full_name)}${c.closed_by_master ? '<br>Завершил: '+esc(c.closed_by_master.full_name) : ''}</p><div class="row-actions"><button data-open="${c.case_id}">Открыть</button>${!c.closed_at ? `<button class="primary" data-resume="${c.case_id}">Продолжить работу</button>` : ''}<button data-history="${c.case_id}">История</button></div></div>`).join('') : '<p class="muted">Обращений пока нет.</p>';}
function wireCaseList() {
  $('content-body').querySelectorAll('[data-open],[data-resume]').forEach(button=>button.onclick=()=>action(async()=>{$('content-modal').close();await openCase(button.dataset.open || button.dataset.resume,!!button.dataset.resume);}));
  $('content-body').querySelectorAll('[data-history]').forEach(button=>button.onclick=()=>action(async()=>{$('content-modal').close();await showCaseHistory(button.dataset.history);}));
}

$('login-form').onsubmit=async event=>{event.preventDefault();if(checkingLogin)return;$('login-submit').disabled=true;$('login-error').textContent='';try{const actor=await api('/api/auth/login',{login:$('login').value,password:$('password').value});$('password').value='';await enter(actor);}catch(error){$('login-error').textContent=error.message;}finally{$('login-submit').disabled=false;}};
document.querySelectorAll('[data-login]').forEach(button=>button.onclick=()=>{$('login').value=button.dataset.login;$('password').value='123456';$('login-error').textContent='';document.querySelectorAll('[data-login]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));$('login-submit').focus();});
$('logout').onclick=()=>action(async()=>{await api('/api/auth/logout',{});history.replaceState(null,'',location.pathname);showLogin();});
$('my-activity').onclick=()=>action(async()=>{$('profile-menu').open=false;const rows=await api('/api/auth/activity');modal('Мои входы в систему',rows.map(e=>`<div class="auth-entry">${e.kind==='login'?'Вход':'Выход'} · ${dt(e.created_at)}</div>`).join(''));});
$('vehicle-search').oninput=renderSearch;$('vehicle-search').onfocus=renderSearch;
$('vehicle-search').onkeydown=event=>{if(event.key==='Escape'){hideSearch();return;}if(['ArrowDown','ArrowUp'].includes(event.key)){event.preventDefault();if($('vehicle-results').hidden)renderSearch();searchIndex=Math.max(0,Math.min(searchMatches.length-1,searchIndex+(event.key==='ArrowDown'?1:-1)));document.querySelectorAll('.search-result').forEach((b,i)=>b.classList.toggle('active',i===searchIndex));}if(event.key==='Enter'){event.preventDefault();const v=searchMatches[searchIndex] || (searchMatches.length===1?searchMatches[0]:null);if(v)selectVehicle(v.vehicle_id);}};
document.addEventListener('click',event=>{if(!event.target.closest('.search'))hideSearch();});
$('characteristics').onclick=()=>{const v=selectedVehicle;const fields=[['Госномер',v.vehicle_id],['VIN (синтетический)',v.vin],['Марка и модель',v.model],['Год выпуска (демо)',v.year],['Тип транспорта',v.vehicle_type],['Гаражный номер',v.garage_no],['Модель двигателя',v.engine_model],['Топливо',v.fuel],['Номер двигателя (демо)',v.engine_serial],['Объём двигателя','Не предоставлен'],['Мощность','Не предоставлена']];modal('Характеристики транспорта',`<p class="muted">VIN, год и номер двигателя созданы для демонстрации. Они не подтверждают заводскую комплектацию и не предназначены для реального заказа запчастей.</p><div class="grid-fields">${fields.map(([label,value])=>`<div class="field"><small>${esc(label)}</small>${esc(value)}</div>`).join('')}</div>`);};
$('vehicle-history').onclick=()=>action(async()=>{const h=await api(`/api/vehicle/${encodeURIComponent(selectedVehicle.vehicle_id)}/history`);modal(`История обслуживания · ${selectedVehicle.vehicle_id}`,`<h3>Обращения и работы</h3>${caseListHtml(h.cases)}<h3 style="margin-top:24px">Учебные примеры истории</h3>${h.demo_history.map(r=>`<div class="case-list-row"><span class="badge demo">Синтетические данные</span><p>${esc(r.work)}</p><div class="muted">${esc(r.date)} · ${km(r.mileage)} · ${esc(r.executor)}</div><p class="muted">${esc(r.result)}</p></div>`).join('')}<h3 style="margin-top:24px">Подготовленные акустические проверки</h3>${h.sessions.map(s=>`<p class="muted">${esc(s.session_id)} · ${dt(s.checked_at)} · ${esc({normal:'Норма',anomaly:'Отклонение',check_failed:'Сбой записи'}[s.status])}</p>`).join('')}`);wireCaseList();});
$('all-cases').onclick=()=>action(async()=>{await refreshCases();modal('Обращения в работе',caseListHtml(allCases.filter(c=>!c.closed_at)));wireCaseList();});
$('intake-form').onsubmit=event=>{event.preventDefault();if(!selectedVehicle)return;action(async()=>{const c=await api('/api/cases',{vehicle_id:selectedVehicle.vehicle_id,mileage:Number($('mileage').value),complaint:$('complaint').value,assigned_to:Number($('assigned-to').value)});const passport=await api(`/api/vehicle/${encodeURIComponent(selectedVehicle.vehicle_id)}/passport`);Object.assign(selectedVehicle,passport);renderPassport();$('new-case-details').open=false;await refreshCases();await openCase(c.case_id);toast(`Создано обращение ${c.case_id}. Пробег сохранён.`);});};
$('continue-case').onclick=()=>action(async()=>{await openCase(activeCase.case_id,true);toast('Продолжение работы записано от вашего имени.');});
$('case-history').onclick=()=>action(()=>showCaseHistory(activeCase.case_id));
$('advance-stage').onclick=()=>action(async()=>{activeCase=await api(`/api/cases/${activeCase.case_id}/stage`,{stage:activeCase.stage==='repair'?'diagnostics':'repair'});renderCase();await refreshCases();});
$('waiting-parts').onclick=()=>action(async()=>{activeCase=await api(`/api/cases/${activeCase.case_id}/stage`,{stage:'waiting_parts'});renderCase();await refreshCases();});
$('add-note').onclick=()=>{$('note-author').textContent=`Автор записи: ${currentUser.full_name}. Исполнителя и помогавших коллег можно указать отдельно.`;$('note-performer').innerHTML=personOptions(currentUser.id);$('note-helpers').innerHTML=masters.map(m=>`<label><input type="checkbox" value="${m.id}"> ${esc(m.full_name)}</label>`).join('');$('note-body').value='';$('note-modal').showModal();};
$('note-form').onsubmit=event=>{event.preventDefault();action(async()=>{activeCase=await api(`/api/cases/${activeCase.case_id}/notes`,{kind:$('note-kind').value,body:$('note-body').value,performer_id:Number($('note-performer').value),helper_ids:[...$('note-helpers').querySelectorAll('input:checked')].map(i=>Number(i.value))});$('note-modal').close();renderCase();toast('Запись сохранена с автором, исполнителями и временем.');});};
$('finish-case').onclick=()=>action(async()=>{await refreshRepair();$('finish-result').value='';$('finish-check').value='';$('finish-outcome').value='repaired';$('finish-unrepaired-ack').checked=false;renderFinish();$('finish-modal').showModal();});
$('finish-outcome').onchange=renderFinish;
$('finish-form').onsubmit=event=>{event.preventDefault();action(async()=>{activeCase=await api(`/api/cases/${activeCase.case_id}/stage`,{stage:'completed',result:$('finish-result').value,outcome:$('finish-outcome').value,verification:$('finish-check').value,acknowledge_unrepaired:$('finish-unrepaired-ack').checked});$('finish-modal').close();renderCase();await refreshCases();toast(activeCase.completion_outcome==='unrepaired'?'Закрыто без ремонта. Неисправности сохраняются.':'Обращение завершено. История сохранена.');});};

$('chat-form').onsubmit=event=>{event.preventDefault();const text=$('question').value;$('question').value='';send(text);};
$('diagnose').onclick=()=>send('Получи результат выбранной диагностики и объясни его механику.');
$('ask-risk').onclick=()=>send('Что проверить по руководству с учётом результата диагностики и наблюдений в обращении? Укажи источники и ограничения.');
$('ask-figure').onclick=()=>{$('question').value='Покажи схему ';$('question').focus();};
$('prepare').onclick=()=>send('Подготовь черновик заявки на дефектовку с работами и источниками из руководства.');
$('transport-toggle').onclick=()=>setTransportVisible($('transport-panel').hidden);
$('evidence-toggle').onclick=()=>setEvidenceVisible($('evidence-panel').hidden);
$('evidence-close').onclick=()=>setEvidenceVisible(false);
$('case-details').onclick=()=>{const c=activeCase;modal(`Обращение ${c.case_id}`,`<p>Транспорт: ${esc(c.vehicle_id)}</p><p>Открыто: ${dt(c.created_at)} · ${esc(c.opened_by_master.full_name)}</p><p>Ответственный: ${esc(c.assigned_master.full_name)}</p><p>Пробег при приёме: ${km(c.mileage)}</p><p>Двигатель в обращении: ${esc(c.engine_model)} · ${esc(c.fuel)}</p><p>Причина обращения: ${esc(c.complaint) || 'Не указана'}</p>${c.result?`<p>Результат: ${esc(c.result)}</p>`:''}`);};
for (const [id,step] of [['identity-summary','identity'],['inspection-summary','inspection'],['acoustic-summary','acoustic']]) $(id).onclick=()=>{if(activeCase.closed_at){showCaseHistory(activeCase.case_id);return;}editStep=step;renderWorkflow();if(window.innerWidth<=680)setTransportVisible(false);};
async function saveInspection(status, items=[]) {
  activeCase=await api(`/api/cases/${activeCase.case_id}/inspection`,{status,items});editStep=null;renderCase();await refreshCases();
}
$('inspection-form').onsubmit=event=>{event.preventDefault();if(inspectionPreview){action(()=>saveInspection('confirmed',inspectionPreview));return;}const items=$('inspection-text').value.split('\n').map(v=>v.trim()).filter(Boolean);if(!items.length){toast('Запишите результат осмотра или нажмите «Пропустить этап».');return;}inspectionPreview=items;$('inspection-list').innerHTML=items.map(item=>`<li>${esc(item)}</li>`).join('');$('inspection-preview').hidden=false;$('inspection-text').hidden=true;$('inspection-edit').hidden=false;$('inspection-next').textContent='Подтвердить список и продолжить';};
$('inspection-edit').onclick=()=>{inspectionPreview=null;$('inspection-preview').hidden=true;$('inspection-text').hidden=false;$('inspection-edit').hidden=true;$('inspection-next').textContent='Проверить список';};
$('inspection-skip').onclick=()=>action(()=>saveInspection('skipped'));
async function chooseAcoustic(session) {
  activeCase=await api(`/api/cases/${activeCase.case_id}/acoustic`,{session_id:session});
  selectedSession=session?selectedVehicle.sessions.find(s=>s.session_id===session):null;editStep=null;renderCase();renderConversation();
}
$('use-session').onclick=()=>action(()=>chooseAcoustic($('sessions').value));
$('skip-session').onclick=()=>action(()=>chooseAcoustic(null));
$('figure-close').onclick=()=>$('figure-viewer').close();$('figure-larger').onclick=()=>zoomFigure(.5);$('figure-smaller').onclick=()=>zoomFigure(-.5);$('figure-left').onclick=()=>rotateFigure(-90);$('figure-right').onclick=()=>rotateFigure(90);
document.querySelectorAll('[data-close]').forEach(button=>button.onclick=()=>$(button.dataset.close).close());
$('fleet-open').onclick=()=>action(async()=>{const data=await api('/api/fleet');const names={critical:'Срочно проверить',attention:'Требует внимания',repeat:'Повторить запись',normal:'Норма'};modal('Последние проверки автопарка',`<p class="muted">Сводка основана на подготовленных результатах Mock ML.</p>${data.vehicles.map(v=>`<button class="fleet-row" data-vehicle="${esc(v.vehicle_id)}"><span><b>${esc(v.vehicle_id)}</b> · ${esc(v.make)} · ${esc(v.engine_model)}</span><span>${names[v.category]}</span></button>`).join('')}`);$('content-body').querySelectorAll('[data-vehicle]').forEach(button=>button.onclick=()=>{$('content-modal').close();selectVehicle(button.dataset.vehicle);});});
(async()=>{try{const actor=await api('/api/auth/me');if(actor.authenticated===false)showLogin(false);else await enter(actor);}catch(error){showLogin(false);$('login-error').textContent=error.message;}finally{checkingLogin=false;$('login-submit').disabled=false;$('login-submit').textContent='Войти';}})();

const rub = nano => (nano/1e9).toLocaleString('ru-RU',{minimumFractionDigits:2,maximumFractionDigits:4})+' ₽';
const tokenCount = value => Number(value || 0).toLocaleString('ru-RU');
async function showEconomics(caseId=null) {
  const data=await api(caseId?`/api/cases/${caseId}/costs`:'/api/costs');
  const total=data.totals;
  const rows=data.turns.slice(-60).reverse().map(t=>`<tr><td>${dt(t.created_at)}<br>${esc(t.case_id)}</td><td>${esc(t.message)}<br><span class="muted">${esc(t.actor_name)}</span></td><td>${t.model_calls}</td><td>${t.complete?rub(t.rub_nano):t.rub_nano?'Учтено '+rub(t.rub_nano)+'<br>неполный учёт':'Не определена'}</td></tr>`).join('');
  const detail=data.calls.slice(-200).map(c=>`<tr><td>${esc(c.case_id)} · ${c.call_index}</td><td>${esc(c.step || 'Ожидание ответа')}<br><span class="muted">${esc(c.model || c.requested_model)}</span></td><td>${c.input_tokens===null?'—':tokenCount(c.input_tokens)} / ${c.cached_tokens===null?'—':tokenCount(c.cached_tokens)} / ${c.write_30m_tokens===null?'—':tokenCount(c.write_30m_tokens+c.write_12h_tokens)}</td><td>${c.output_tokens===null?'—':tokenCount(c.output_tokens)}</td><td>${c.rub_nano===null?'Не определена':rub(c.rub_nano)}${c.pricing_note?'<br>'+esc(c.pricing_note):''}<br><span class="muted">${esc(c.status)}</span></td></tr>`).join('');
  const path=caseId?`/api/cases/${caseId}/costs/export.csv`:'/api/costs/export.csv';
  modal(caseId?`Экономика обращения ${caseId}`:'Экономика агента',`
    <div class="cost-stats"><div class="cost-stat"><strong>${data.unpriced_calls&&!total.rub_nano?'Пока неизвестны':rub(total.rub_nano)}</strong><small>Расходы LLM по учтённым вызовам</small></div><div class="cost-stat"><strong>${data.assistant_requests} / ${data.model_calls}</strong><small>Запросов помощнику / вызовов модели</small></div><div class="cost-stat"><strong>${tokenCount(total.input_tokens)}</strong><small>Входных токенов, включая кэш</small></div><div class="cost-stat"><strong>${tokenCount(total.output_tokens)}</strong><small>Выходных токенов</small></div></div>
    <p class="cost-note">Один запрос помощнику может включать несколько вызовов модели: выбор инструментов, поиск, разбор схемы и итоговый ответ. Все вызовы и повторные попытки суммируются. ${caseId?'Стоимость обращения складывается из всех таких запросов по машине.':''}</p>
    ${data.unpriced_calls?`<div class="cost-warning">Для ${data.unpriced_calls} вызовов стоимость пока не определена. Показанная сумма включает только известные расходы; такие вызовы не считаются бесплатными.</div>`:''}
    ${data.legacy_requests?`<div class="cost-warning">До включения счётчика было ${data.legacy_requests} ответов или ошибок. Их стоимость в сумму не включена: полной разбивки по кэшу в старых записях нет.</div>`:''}
    <div class="cost-actions"><a href="${path}" download>Скачать разбивку CSV для Excel</a><button id="cost-refresh">Обновить</button></div>
    <h3>Запросы помощнику</h3><div class="cost-table-wrap"><table class="cost-table"><thead><tr><th>Дата / обращение</th><th>Действие</th><th>Вызовов</th><th>Стоимость</th></tr></thead><tbody>${rows || '<tr><td colspan="4">Новых вызовов модели пока нет. Счётчик работает с '+dt(data.started_at)+'.</td></tr>'}</tbody></table></div>
    <details style="margin-top:18px"><summary>Токены и стоимость каждого вызова модели</summary><div class="cost-table-wrap"><table class="cost-table"><thead><tr><th>Обращение / шаг</th><th>Действие модели</th><th>Вход / кэш чтение / запись</th><th>Выход</th><th>Стоимость</th></tr></thead><tbody>${detail || '<tr><td colspan="5">Вызовов пока нет.</td></tr>'}</tbody></table></div></details>
    ${!caseId?`<section class="cost-assumptions"><h3>Сценарный расчёт на автопарк</h3><p class="cost-note">Это допущения для прогноза. Средняя цена запроса берётся только из измерений текущей модели, включая все внутренние вызовы и повторы. Время механика и инфраструктура задаются отдельно.</p><div class="grid-fields"><div><label for="cost-fleet">Машин в парке</label><input id="cost-fleet" type="number" min="1" value="50"></div><div><label for="cost-checks">Проверок на машину в месяц</label><input id="cost-checks" type="number" min="0" step="0.5" value="2"></div><div><label for="cost-queries">Запросов помощнику на проверку</label><input id="cost-queries" type="number" min="1" step="0.5" value="3"></div><div><label for="cost-infra">Сервер и хранение, ₽/месяц</label><input id="cost-infra" type="number" min="0" placeholder="Укажите затраты"></div><div><label for="cost-rate">Стоимость часа механика, ₽</label><input id="cost-rate" type="number" min="0" placeholder="Укажите ставку"></div><div><label for="cost-before">Время без агента, минут на проверку</label><input id="cost-before" type="number" min="0" placeholder="Замер или допущение"></div><div><label for="cost-after">Время с агентом, минут на проверку</label><input id="cost-after" type="number" min="0" placeholder="Включая проверку ответа"></div></div><div id="cost-forecast" class="cost-forecast"></div></section>`:''}
    <p class="cost-note">Индексация руководств и поиск TF-IDF выполняются локально: платных вызовов модели и API эмбеддингов нет. Сервер, разовую настройку и труд по индексации нужно учитывать отдельно. Расчёт LLM — оценка по опубликованному тарифу, без комиссий пополнения и сверки с платёжным кабинетом.</p>
    <details><summary>Тариф и метод расчёта</summary><p class="cost-note">Исторические вызовы сохраняют тариф на момент выполнения. Ниже — текущий тариф. ${esc(data.price_card.model)} · Standard · тариф проверен ${esc(data.price_card.checked_at)}, требует перепроверки после ${esc(data.price_card.valid_until)}. За 1 млн токенов: вход $${data.price_card.input}, кэш чтение $${data.price_card.cached_input}, запись 30 минут $${data.price_card.write_30m}, запись 12 часов $${data.price_card.write_12h}, выход $${data.price_card.output}. При входе свыше 272 000 токенов применяется тариф длинного контекста. Reasoning включён в выход и повторно не начисляется.</p><p class="cost-source-list"><a href="${data.price_card.source}" target="_blank" rel="noopener">Тариф OpenAI</a> · <a href="${data.price_card.cache_source}" target="_blank" rel="noopener">Учёт кэша</a> · <a href="${data.price_card.fx_source}" target="_blank" rel="noopener">Курс ЦБ ${data.price_card.fx_date}: ${data.price_card.usd_rub} ₽/$</a>. Курс фиксирован по требованию шаблона организатора.</p></details>`);
  $('cost-refresh').onclick=()=>action(()=>showEconomics(caseId));
  if (!caseId) {
    const ids=['cost-fleet','cost-checks','cost-queries','cost-infra','cost-rate','cost-before','cost-after'];
    const forecast=()=>{
      const values=Object.fromEntries(ids.map(id=>[id,$(id).value===''?null:Number($(id).value)]));
      if (Object.values(values).some(v=>v!==null&&(!Number.isFinite(v)||v<0))) { $('cost-forecast').textContent='Введите неотрицательные значения.';return; }
      const checks=(values['cost-fleet'] || 0)*(values['cost-checks'] || 0),queries=checks*(values['cost-queries'] || 0);
      if (data.average_request_rub===null) {$('cost-forecast').textContent='Для прогноза нужен хотя бы один запрос текущей модели с полным учётом стоимости.';return;}
      const model=queries*data.average_request_rub;
      let html=`Средняя цена запроса помощнику: <strong>${rub(data.average_request_rub*1e9)}</strong> (${data.projection_requests} замеров текущей модели ${esc(data.projection_model)}).<br>${checks.toLocaleString('ru-RU')} проверок и ${queries.toLocaleString('ru-RU')} запросов в месяц: <strong>LLM ${rub(model*1e9)}/месяц</strong>.`;
      const infra=values['cost-infra'];
      if(infra!==null)html+=`<br>С инфраструктурой: <strong>${rub((model+infra)*1e9)}/месяц</strong>.`;
      const rate=values['cost-rate'],before=values['cost-before'],after=values['cost-after'];
      if([infra,rate,before,after].every(v=>v!==null)) {const old=checks*before/60*rate,combined=model+infra+checks*after/60*rate;html+=`<br>Процесс без агента: ${rub(old*1e9)}; с агентом: ${rub(combined*1e9)}.<br>Разница: <strong>${rub((old-combined)*1e9)}/месяц</strong>. Реальный эффект должен подтвердить пилот.`;}
      $('cost-forecast').innerHTML=html;
    };
    ids.forEach(id=>$(id).oninput=forecast);forecast();
  }
}
$('case-economics').onclick=()=>action(()=>showEconomics(activeCase.case_id));
$('agent-economics').onclick=()=>action(async()=>{$('profile-menu').open=false;await showEconomics();});

const workStatuses={proposed:'Ожидает согласования',active:'В работе',review:'Нужна проверка старшего',done:'Выполнено',cancelled:'Исключено с обоснованием'};
const incidentStatuses={open:'Работы на паузе',resume:'Продолжение разрешено',resolved:'Разбор завершён',false_report:'Сообщение опровергнуто'};
function renderRepairStatus(){
  const c=activeCase?.control;
  $('repair-plan').textContent=`Дефекты, план и инциденты${c?.closure_blockers.length ? ' · '+c.closure_blockers.length : ''}`;
  const openFindings=c?.findings?.filter(f=>f.status==='open') || [];
  $('repair-hold').hidden=!c?.hold&&!openFindings.length&&activeCase?.completion_outcome!=='unrepaired';
  $('repair-hold').replaceChildren();
  if(c?.hold){const text=document.createElement('span');text.textContent='Работы приостановлены. Требуется разбор старшим смены.';const button=document.createElement('button');button.textContent='Открыть инциденты';button.onclick=()=>action(()=>showRepairPlan('incidents'));$('repair-hold').append(text,button);}
  else if(openFindings.length||activeCase?.completion_outcome==='unrepaired'){const text=document.createElement('span');text.textContent=(activeCase.closed_at?'Обращение закрыто без подтверждения устранения неисправностей. ':'')+`Открытые дефекты: ${openFindings.length}. Готовность транспорта не подтверждена.`;const button=document.createElement('button');button.textContent='Открыть дефекты';button.onclick=()=>action(()=>showRepairPlan('findings'));$('repair-hold').append(text,button);}
  $('question').placeholder=c?.hold?'Уточнение обстоятельств инцидента…':'Вопрос, схема или наблюдение по машине…';
}
async function refreshRepair(){activeCase=await api(`/api/cases/${activeCase.case_id}`);renderCase();await refreshCases();}
async function showRepairPlan(section='all'){
  if(!activeCase)return;
  await refreshRepair();
  const c=activeCase, control=c.control, open=!c.closed_at, senior=currentUser.role==='supervisor';
  const tasks=control.tasks.map(t=>`<article class="control-card ${t.severity==='critical'?'critical':''}"><div class="control-title"><h3>№${t.id} · ${esc(t.title)}</h3><span>${esc(workStatuses[t.status])}</span></div>${t.component?`<p>Узел: ${esc(t.component)}</p>`:''}${t.current_step?`<p>Текущий шаг: ${esc(t.current_step)}</p>`:''}${t.expected_result?`<p>Ожидаемый результат: ${esc(t.expected_result)}</p>`:''}${t.result?`<p>Записано: ${esc(t.result)}</p>`:''}<p class="muted">${t.severity==='critical'?'Критический дефект · результат проверяет старший смены. ':''}${esc(t.author)} · ${dt(t.updated_at)}</p>${open&&!['done','cancelled'].includes(t.status)?`<textarea id="work-result-${t.id}" maxlength="4000" aria-label="Комментарий к работе ${t.id}" placeholder="Результат проверки, выполненная работа или обоснование решения"></textarea><div class="row-actions">${t.status==='proposed'?`<button class="primary" data-work="${t.id}" data-action="approve">Согласовать и начать</button>`:`<button class="primary" data-work="${t.id}" data-action="done">${t.severity==='critical'?(senior?'Подтвердить устранение':'Передать результат старшему'):'Записать выполнение'}</button>`}${t.severity!=='critical'||senior?`<button data-work="${t.id}" data-action="cancel">Исключить с обоснованием</button>`:''}</div>`:''}</article>`).join('');
  const incidents=control.incidents.map(i=>`<article class="control-card critical"><div class="control-title"><h3>Инцидент №${i.id} · ${esc(i.title)}</h3><span>${esc(incidentStatuses[i.status])}</span></div><p>${i.kind==='found_defect'?'Сообщение об обнаруженном дефекте. Причинение повреждения механиком не утверждается.':'Сообщение требует проверки обстоятельств человеком. Вина не установлена.'}</p><blockquote>${esc(i.quote)}</blockquote><p class="muted">Сообщил: ${esc(i.author)} · ${dt(i.created_at)}</p>${i.resolution?`<p>Решение старшего: ${esc(i.resolution)}</p>`:''}<details open><summary>Комментарии и фотографии</summary>${c.events.filter(e=>e.payload.incident_id===i.id&&e.kind==='incident_comment').map(e=>`<p>${esc(e.body)}<br><span class="muted">${esc(e.actor_name)} · ${dt(e.created_at)}</span></p>`).join('') || '<p class="muted">Комментариев пока нет.</p>'}<div class="incident-photos">${i.photos.map(p=>`<a href="/api/cases/${esc(c.case_id)}/photos/${esc(p.id)}" target="_blank" rel="noopener"><img src="/api/cases/${esc(c.case_id)}/photos/${esc(p.id)}" alt="Фото инцидента ${i.id}" loading="lazy"></a>`).join('')}</div></details>${open?`<textarea id="incident-note-${i.id}" maxlength="4000" aria-label="Обстоятельства инцидента ${i.id}" placeholder="Какой узел? Что произошло и после какого действия? Что проверено?"></textarea><div class="row-actions"><button data-comment="${i.id}">Сохранить комментарий</button>${senior&&i.status==='open'?`<button data-review="${i.id}" data-decision="resume">Разрешить продолжение</button><button data-review="${i.id}" data-decision="resolved">Завершить разбор</button><button data-review="${i.id}" data-decision="false_report">Опровергнуть сообщение</button>`:''}</div><label>Фото до 5 МБ (JPG, PNG, WebP)<input type="file" data-photo="${i.id}" accept="image/jpeg,image/png,image/webp"></label>`:''}</article>`).join('');
  const legacyContent=`<p>${control.hold?'Работы на паузе до решения старшего смены.':control.can_complete?'Блокирующих пунктов нет.':'Для завершения обращения закройте или обоснованно исключите пункты плана.'}</p><p class="muted">Предложение агента сначала согласуется человеком. Критический дефект остаётся блокирующим после снятия паузы, пока старший не подтвердит проверку результата. Закрытие обращения не является допуском транспорта на линию.</p>${findingCards(c)}<h2>Инциденты</h2>${incidents||'<p class="muted">Зарегистрированных инцидентов нет.</p>'}<h2>План работ</h2>${tasks||'<p class="muted">План пока не составлен. Опишите проблему помощнику или добавьте цель проверки.</p>'}${open?'<details><summary>Добавить пункт плана</summary><form id="add-work-form"><label for="work-title">Цель</label><input id="work-title" required maxlength="700" style="width:100%"><label for="work-component">Узел</label><input id="work-component" maxlength="200" style="width:100%"><label for="work-step">Текущий шаг</label><textarea id="work-step" maxlength="1000"></textarea><label for="work-expected">Ожидаемый результат</label><textarea id="work-expected" maxlength="1000"></textarea><label><input type="checkbox" id="work-critical"> Критический дефект</label><button class="primary">Добавить для согласования</button></form></details>':''}`;
  modal(section==='incidents'?`Инциденты · ${c.case_id}`:section==='findings'?`Наблюдения и дефекты · ${c.case_id}`:`План и инциденты · ${c.case_id}`,section==='incidents'?(incidents||'<p>Инцидентов нет.</p>'):section==='findings'?findingCards(c):legacyContent);
  wireFindings(c);
  document.querySelectorAll('[data-work]').forEach(b=>b.onclick=()=>action(async()=>{const result=$(`work-result-${b.dataset.work}`).value.trim();if(!result)throw new Error('Запишите комментарий или результат проверки.');await api(`/api/cases/${c.case_id}/plan/${b.dataset.work}`,{action:b.dataset.action,result});await showRepairPlan(section);}));
  document.querySelectorAll('[data-comment]').forEach(b=>b.onclick=()=>action(async()=>{const text=$(`incident-note-${b.dataset.comment}`).value.trim();if(!text)throw new Error('Добавьте комментарий.');await api(`/api/cases/${c.case_id}/incidents/${b.dataset.comment}/comments`,{text});await showRepairPlan(section);}));
  document.querySelectorAll('[data-review]').forEach(b=>b.onclick=()=>action(async()=>{const note=$(`incident-note-${b.dataset.review}`).value.trim();if(!note)throw new Error('Старший смены должен записать обстоятельства проверки и обоснование решения.');await api(`/api/cases/${c.case_id}/incidents/${b.dataset.review}/review`,{decision:b.dataset.decision,note});await showRepairPlan(section);}));
  document.querySelectorAll('[data-photo]').forEach(input=>input.onchange=()=>action(async()=>{const file=input.files[0];if(!file)return;if(file.size>5*1024*1024)throw new Error('Фото должно быть до 5 МБ.');const r=await fetch(`/api/cases/${c.case_id}/incidents/${input.dataset.photo}/photos`,{method:'POST',credentials:'same-origin',headers:{'Content-Type':file.type,'X-CSRF-Token':csrf},body:file});if(!r.ok){const d=await r.json();throw new Error(d.detail||'Не удалось добавить фото');}await showRepairPlan(section);}));
  if($('add-work-form'))$('add-work-form').onsubmit=e=>{e.preventDefault();action(async()=>{await api(`/api/cases/${c.case_id}/plan`,{title:$('work-title').value,component:$('work-component').value,current_step:$('work-step').value,expected_result:$('work-expected').value,severity:$('work-critical').checked?'critical':'routine'});await showRepairPlan(section);});};
}
$('repair-plan').onclick=()=>action(showRepairPlan);
async function showSupervisorInbox(){
  const notices=await api('/api/supervisor/notices');
  modal('Журнал старшего смены',`<p>Уведомления внутри стенда. Сообщения о событиях и возможном использовании вне ремонта требуют проверки человеком.</p>${notices.map(n=>`<article class="control-card ${n.kind==='safety'?'critical':''}"><h3>${esc(n.case_id)} · ${n.kind==='safety'?'Безопасность':n.kind==='unrepaired'?'Закрыто без ремонта':'Повторные запросы вне ремонта'}</h3><p>${esc(n.body)}</p><p class="muted">${dt(n.created_at)} · ${n.reviewed_at?'Рассмотрено '+dt(n.reviewed_at):'Ожидает рассмотрения'}</p>${n.review?`<p>${esc(n.review)}</p>`:''}<button data-notice-case="${esc(n.case_id)}">Открыть обращение</button>${!n.reviewed_at&&n.kind!=='safety'?`<textarea id="notice-${n.id}" maxlength="4000" placeholder="Результат проверки обстоятельств" aria-label="Результат проверки уведомления ${n.id}"></textarea><button data-ack="${n.id}">Записать рассмотрение</button>`:''}</article>`).join('')||'<p>Уведомлений пока нет.</p>'}`);
  document.querySelectorAll('[data-notice-case]').forEach(b=>b.onclick=()=>action(async()=>{await openCase(b.dataset.noticeCase);await showRepairPlan();}));
  document.querySelectorAll('[data-ack]').forEach(b=>b.onclick=()=>action(async()=>{const text=$(`notice-${b.dataset.ack}`).value.trim();if(!text)throw new Error('Запишите результат проверки.');await api(`/api/supervisor/notices/${b.dataset.ack}`,{text});await showSupervisorInbox();}));
}
$('supervisor-inbox').onclick=()=>action(async()=>{$('profile-menu').open=false;await showSupervisorInbox();});
setInterval(async()=>{if(currentUser?.role==='supervisor'&&!document.hidden){try{const rows=await api('/api/supervisor/notices');if(currentUser?.role==='supervisor')$('supervisor-inbox').textContent=`Журнал старшего смены · ${rows.filter(n=>!n.reviewed_at).length}`;}catch{/* Next refresh or user action will retry. */}}},30000);
Object.assign(eventTitles,{plan_initialized:'План работ',plan_proposed:'Предложение в план',plan_updated:'Изменение плана',incident_opened:'Открыт инцидент',incident_reviewed:'Разбор инцидента',incident_comment:'Комментарий к инциденту',incident_photo:'Фото инцидента',supervisor_notice:'Уведомление старшему',notice_reviewed:'Рассмотрение уведомления',offtopic:'Запрос вне ремонта',planned_observation:'Наблюдение по плану'});

function renderFinish(){
  const unrepaired=$('finish-outcome').value==='unrepaired',blockers=activeCase.control?.closure_blockers||[];
  $('finish-check-wrap').hidden=unrepaired;$('finish-check').required=!unrepaired;
  $('finish-unrepaired-wrap').hidden=!unrepaired;$('finish-unrepaired-ack').required=unrepaired;
  $('finish-findings').hidden=!blockers.length;
  $('finish-findings').textContent=blockers.length?(unrepaired?'При закрытии без ремонта останутся: ':'«Ремонт выполнен» пока недоступен. Не закрыто: ')+blockers.join('; '):'';
  $('finish-submit').disabled=!!activeCase.control?.hold||(!unrepaired&&blockers.length>0);
  $('finish-submit').textContent=unrepaired?'Закрыть без ремонта':'Подтвердить завершение ремонта';
}
const findingLabels={open:'Ожидает устранения / проверки',resolved:'Устранён, результат проверки записан',refuted:'Опровергнут старшим'};
const partLabels={unknown:'Не проверено',in_stock:'Есть в наличии',missing:'Нет в наличии',not_required:'Деталь не требуется'};
function findingCards(c){
  const findings=c.control.findings||[],open=!c.closed_at;
  return `<h2>Обнаруженные дефекты</h2><p class="muted">Сообщения механика сохраняются отдельно от инцидентов и плана. Получение детали, снятие паузы и закрытие без ремонта не устраняют дефект.</p>${c.closed_at&&currentUser.role==='supervisor'?'<label for="reopen-reason">Причина возобновления обращения</label><input id="reopen-reason" maxlength="4000" style="width:100%"><button id="reopen-case">Возобновить обращение</button>':''}${findings.map(f=>`<article class="control-card ${f.status==='open'?'critical':''}" data-finding-card="${f.id}"><h3>Дефект №${f.id} · ${esc(f.component)}</h3><span class="badge">${esc(findingLabels[f.status])}</span><blockquote>${esc(f.quote)}</blockquote><p class="muted">Сообщил: ${esc(f.author)} · ${dt(f.reported_at)} · ${esc(f.origin_case)} · сообщение №${f.sources.join(', ')}${f.inferred?' · название узла определено из контекста, требует сверки':''}</p>${f.previous_work&&f.status==='open'?`<p>В плане уже записана работа: ${esc(f.previous_work.result)}.</p><p class="muted">${esc(f.previous_work.author)} · ${dt(f.previous_work.updated_at)}. Осталось записать контрольную проверку.</p>`:''}${f.resolution?`<p>Работа / решение: ${esc(f.resolution)}</p><p>Проверка: ${esc(f.verification)||'Наблюдение опровергнуто'}</p>`:''}<p>Наличие: ${esc(partLabels[f.parts_availability])}</p>${f.requests.map(r=>`<p>ЗЧ-${String(r.id).padStart(6,'0')} · ${esc(r.part_name)} · ${r.quantity} шт. · ${esc({requested:'Запрошено комплектовщику',received:'Получено',cancelled:'Отменено'}[r.status])}</p>`).join('')}${open&&f.status==='open'?`<label for="part-name-${f.id}">Нужная запчасть — артикул и совместимость проверит комплектовщик</label><div class="finding-fields"><input id="part-name-${f.id}" maxlength="500" value="${esc(f.part_name||f.component)}" aria-label="Наименование запчасти"><input id="part-qty-${f.id}" type="number" min="1" max="100" value="1" aria-label="Количество"></div><div class="row-actions"><button data-finding-parts="${f.id}" data-availability="in_stock">Есть в наличии</button><button data-finding-parts="${f.id}" data-availability="missing">Нет — заявка комплектовщику</button><button data-finding-parts="${f.id}" data-availability="not_required">Деталь не требуется</button></div><label for="finding-result-${f.id}">Фактически выполненная работа / обоснование</label><textarea id="finding-result-${f.id}" maxlength="4000">${esc(f.previous_work?.result||'')}</textarea><label for="finding-check-${f.id}">Контрольная проверка и её результат</label><textarea id="finding-check-${f.id}" maxlength="4000"></textarea><div class="row-actions"><button class="primary" data-finding-action="${f.id}" data-decision="resolved">Записать устранение и проверку</button>${currentUser.role==='supervisor'?`<button data-finding-action="${f.id}" data-decision="refuted">Опровергнуть наблюдение с обоснованием</button>`:''}</div>`:''}</article>`).join('')||'<p class="muted">Сообщённых дефектов в реестре пока нет.</p>'}`;
}
function wireFindings(c,section='findings'){
  document.querySelectorAll('[data-finding-parts]').forEach(b=>b.onclick=()=>action(async()=>{const id=b.dataset.findingParts;activeCase=await api(`/api/cases/${c.case_id}/findings/${id}/parts`,{availability:b.dataset.availability,part_name:$(`part-name-${id}`).value,quantity:Number($(`part-qty-${id}`).value)});await showRepairPlan(section);}));
  document.querySelectorAll('[data-finding-action]').forEach(b=>b.onclick=()=>action(async()=>{const id=b.dataset.findingAction;activeCase=await api(`/api/cases/${c.case_id}/findings/${id}`,{action:b.dataset.decision,result:$(`finding-result-${id}`).value,verification:$(`finding-check-${id}`).value});await showRepairPlan(section);}));
  if($('reopen-case'))$('reopen-case').onclick=()=>action(async()=>{const text=$('reopen-reason').value.trim();if(!text)throw new Error('Укажите причину возобновления.');activeCase=await api(`/api/cases/${c.case_id}/reopen`,{text});renderCase();await showRepairPlan(section);});
}
$('parts-inbox').onclick=()=>action(async()=>{$('profile-menu').open=false;await showPartsInbox();});
async function showPartsInbox(){
  const rows=await api('/api/parts-requests');
  modal('Заявки комплектовщику',`<p>Внутренние потребности в запчастях. Комплектовщик проверяет комплектацию, артикул, склад и поставщиков. Поиска в интернете и автоматической покупки здесь нет. Демонстрационный VIN не подтверждает совместимость.</p>${rows.map(r=>`<article class="control-card"><h3>${esc(r.request_number)} · ${esc(r.vehicle_id)}</h3><p>${esc(r.part_name)} · ${r.quantity} шт.</p><p class="muted">${esc(r.case_number)} · ${esc(r.engine_model)} · ${esc(r.author)} · ${dt(r.created_at)}</p><p>${esc({requested:'Запрошено комплектовщику',received:'Получено',cancelled:'Отменено'}[r.status])}</p>${r.result?`<p>${esc(r.result)}</p>`:''}${r.status==='requested'&&currentUser.role==='supervisor'?`<textarea id="part-request-result-${r.id}" maxlength="4000" placeholder="Что получено или почему потребность отменена" aria-label="Результат заявки ${r.id}"></textarea><div class="row-actions"><button data-parts-result="${r.id}" data-status="received">Получение подтверждено человеком</button><button data-parts-result="${r.id}" data-status="cancelled">Отменить потребность</button></div>`:''}</article>`).join('')||'<p>Заявок пока нет.</p>'}`);
  document.querySelectorAll('[data-parts-result]').forEach(b=>b.onclick=()=>action(async()=>{const result=$(`part-request-result-${b.dataset.partsResult}`).value.trim();if(!result)throw new Error('Запишите результат или причину.');await api(`/api/parts-requests/${b.dataset.partsResult}`,{status:b.dataset.status,result});await showPartsInbox();}));
}
Object.assign(eventTitles,{finding_recorded:'Наблюдение о дефекте',finding_reviewed:'Проверка устранения дефекта',parts_availability:'Наличие и потребность в запчастях',parts_request_result:'Получение или отмена потребности',reopened:'Возобновление обращения'});
