'use strict';
const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const formatted = text => esc(text).replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
const dt = value => value ? new Date(value).toLocaleString('ru-RU', {timeZone:'Europe/Moscow',day:'2-digit',month:'2-digit',year:'numeric',hour:'2-digit',minute:'2-digit'}) : '—';
const km = value => Number(value).toLocaleString('ru-RU') + ' км';
let currentUser = null, csrf = '', vehicles = [], masters = [], allCases = [];
let selectedVehicle = null, activeCase = null, selectedSession = null, busy = false;
let checkingLogin = true;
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
    if (response.status === 403 && currentUser) {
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
function canChat() { return !!(activeCase && !activeCase.closed_at && activeCase.identity_status === 'confirmed' && selectedSession); }
function controls() {
  for (const id of ['diagnose','ask-risk','ask-figure','prepare','question','send']) $(id).disabled = busy || !canChat();
  const open = activeCase && !activeCase.closed_at;
  for (const id of ['continue-case','add-note','case-stage','save-stage','finish-case']) $(id).disabled = busy || !open;
  $('vehicle-search').disabled = busy;
  $('sessions').disabled = busy;
  $('logout').disabled = busy;
  $('start-case').disabled = busy;
  $('chat-status').textContent = busy ? 'Помощник работает…' :
    !activeCase ? 'Откройте обращение для работы с помощником.' :
    activeCase.closed_at ? 'Обращение завершено. Диалог и источники доступны в истории.' :
    activeCase.identity_status !== 'confirmed' ? 'Подтвердите двигатель и топливо перед запросом к помощнику.' :
    `Запросы сохраняются в ${activeCase.case_id} от имени ${currentUser.full_name}.`;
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
  $('content-modal').showModal();
}
function personOptions(selected) { return masters.map(m => `<option value="${m.id}" ${m.id === selected ? 'selected' : ''}>${esc(m.full_name)} · ${esc(m.job_title)}</option>`).join(''); }

async function enter(actor) {
  currentUser = actor; csrf = actor.csrf_token;
  [vehicles, masters, allCases] = await Promise.all([api('/api/vehicles'),api('/api/masters'),api('/api/cases')]);
  $('account-name').textContent = `${actor.full_name} · ${actor.job_title}`;
  $('assigned-to').innerHTML = personOptions(actor.id);
  $('login-view').hidden = true; $('workshop-view').hidden = false;
  $('vehicle-search').value = '';
  $('vehicle-card').hidden = true; $('passport-actions').hidden = true; $('new-case-details').hidden = true;
  $('case-actions').hidden = true; $('identity').hidden = true; $('ml-picker').hidden = true;
  $('case-title').textContent = 'Найдите машину в системе';
  $('case-meta').textContent = 'Паспорт, история обслуживания и новое обращение';
  $('conversation').innerHTML = '<div class="intro"><div class="icon">◉</div><h2>Рабочее место мастера</h2><p>Найдите машину по госномеру, VIN или гаражному номеру. Незавершённое обращение можно продолжить под своим профилем.</p></div>';
  resetEvidence(); renderCases(); controls();
  const initialCase = new URLSearchParams(location.hash.slice(1)).get('case');
  if (initialCase) await openCase(initialCase);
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
  selectedVehicle = vehicle; activeCase = null; selectedSession = null;
  hideSearch(); $('vehicle-search').value = id;
  $('vehicle-card').hidden = false; $('passport-actions').hidden = false; $('new-case-details').hidden = false;
  renderPassport();
  $('mileage').value = ''; $('complaint').value = ''; $('assigned-to').value = String(currentUser.id);
  $('case-title').textContent = `${id} · ${vehicle.model}`;
  $('case-meta').textContent = 'Откройте обращение в работе или создайте новое с текущим пробегом.';
  $('case-actions').hidden = true; $('identity').hidden = true; $('ml-picker').hidden = true;
  $('conversation').innerHTML = '<div class="intro"><h2>Машина найдена</h2><p>Проверьте паспорт. История обслуживания и характеристики открываются отдельно. Для нового обращения укажите текущий пробег.</p></div>';
  history.replaceState(null,'',location.pathname);
  resetEvidence(); renderCases(); controls();
}
function renderPassport() {
  const v = selectedVehicle;
  $('vehicle-card').innerHTML = `<b>${esc(v.vehicle_id)}</b><span>${esc(v.model)} · ${esc(v.year)} г. (демо)</span><span class="vin">VIN ${esc(v.vin)} · демо</span><span>Двигатель: ${esc(v.engine_model)}</span><span>Топливо: ${esc(v.fuel)}</span><span>Гаражный номер: ${esc(v.garage_no)}</span><span style="margin-top:7px">Последний пробег: ${km(v.last_mileage)}</span><small class="muted">${dt(v.mileage_at)}${v.mileage_source === 'synthetic' ? ' · демо' : ''}</small>`;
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
  selectedSession = selectedVehicle.sessions.find(s => s.session_id === c.last_ml_session_id) || selectedVehicle.sessions.at(-1);
  $('sessions').innerHTML = selectedVehicle.sessions.map(s => `<option value="${esc(s.session_id)}">${esc(s.session_id)} · ${dt(s.checked_at)}</option>`).join('');
  $('sessions').value = selectedSession.session_id;
  history.replaceState(null,'',`${location.pathname}#case=${encodeURIComponent(c.case_id)}`);
  renderCase(); renderConversation();
  if (continued) await refreshCases();
  controls();
}
function renderCase() {
  const c = activeCase;
  $('case-title').textContent = `${c.case_id} · ${c.vehicle_id} · ${c.stage_title}`;
  $('case-meta').innerHTML = `Открыто ${dt(c.created_at)} · ${esc(c.opened_by_master.full_name)}<br>Ответственный: <strong>${esc(c.assigned_master.full_name)}</strong> · При приёме: ${km(c.mileage)}${c.complaint ? `<br>Жалоба: ${esc(c.complaint)}` : ''}${c.closed_at ? `<br>Завершил: ${esc(c.closed_by_master.full_name)} · ${dt(c.closed_at)}<br>Результат: ${esc(c.result)}` : ''}`;
  $('case-actions').hidden = false; $('ml-picker').hidden = !!c.closed_at;
  $('case-stage').value = c.stage === 'completed' ? 'reception' : c.stage;
  $('identity').hidden = !!c.closed_at;
  $('identity').className = `identity${c.identity_status === 'confirmed' ? ' ok' : ''}`;
  const status = {pending:'Подтвердите комплектацию перед работой с помощником.',confirmed:'Комплектация подтверждена.',discrepancy:'Есть расхождение. Запишите наблюдения; нормативы до уточнения не применяются.',unknown:'Комплектация пока не определена. Можно сохранить наблюдения и вернуться к проверке.'}[c.identity_status];
  $('identity').innerHTML = `<strong>${esc(c.engine_model)} · ${esc(c.fuel)}</strong> — соответствует машине?<div style="margin-top:5px">${status}</div><div class="identity-buttons"><button data-identity="confirmed">Подтверждаю</button><button data-identity="discrepancy">Есть расхождение</button><button data-identity="unknown">Не могу определить</button></div>`;
  document.querySelectorAll('[data-identity]').forEach(button => button.onclick = () => action(async () => {
    activeCase = await api(`/api/cases/${activeCase.case_id}/identity`, {status:button.dataset.identity}); renderCase(); controls();
  }));
}
function sourceUrl(source, context, full=false, turn=0) {
  const params = new URLSearchParams({orientation:'upright'}); if (full) params.set('full','true'); if (turn) params.set('turn',String(turn));
  return `/api/source/${encodeURIComponent(context)}/${encodeURIComponent(source.id)}/page?${params}`;
}
let activeFigure = null, figureContext = '', figureScale = 1, figureTurn = 0;
function zoomFigure(delta) { figureScale = Math.max(1,Math.min(3,figureScale+delta)); $('figure-full').style.width = `${figureScale*100}%`; $('figure-scale').textContent = `${Math.round(figureScale*100)}%`; }
function openFigure(source, context) {
  activeFigure = source; figureContext = context; figureTurn = 0; figureScale = 1; zoomFigure(0);
  $('figure-title').textContent = `${source.caption} · ${source.manual} · PDF-стр. ${source.pdf_page}`;
  $('figure-full').src = sourceUrl(source,context,true); $('figure-full').alt = source.caption;
  $('figure-viewer').showModal(); document.querySelector('.figure-viewport').scrollTo(0,0);
}
function rotateFigure(delta) { if (!activeFigure) return; figureTurn = (figureTurn+delta+360)%360; $('figure-full').src = sourceUrl(activeFigure,figureContext,true,figureTurn); }
function chat(role, text, author='', created='', response={}) {
  const message = document.createElement('div'); message.className = `message ${role}`;
  message.innerHTML = `<div class="message-meta">${role === 'user' ? esc(author) : `Помощник${author ? ' · запрос: '+esc(author) : ''}`} ${created ? '· '+dt(created) : ''}</div><div class="bubble">${formatted(text)}</div>`;
  const context = response.source_context || activeCase.case_id;
  for (const source of response.figures || []) {
    const figure = document.createElement('figure'); figure.className = 'manual-figure';
    figure.innerHTML = `<img src="${esc(sourceUrl(source,context))}" alt="${esc(source.caption)}" loading="lazy"><figcaption><strong>${esc(source.caption)}</strong>${esc(source.manual)} · PDF-стр. ${source.pdf_page}<br>Оригинальная страница со схемой</figcaption><button class="figure-zoom" type="button">Увеличить схему</button>`;
    figure.querySelector('img').onclick = figure.querySelector('button').onclick = () => openFigure(source,context);
    figure.querySelector('img').onerror = function () { this.hidden=true; const note=document.createElement('p'); note.className='figure-error'; note.textContent='Страница сейчас недоступна. Повторите поиск схемы.'; figure.prepend(note); };
    message.querySelector('.bubble').append(figure);
  }
  $('conversation').append(message);
}
function renderConversation() {
  $('conversation').replaceChildren(); resetEvidence();
  const events = activeCase.events.filter(e => e.payload.ml_session_id === selectedSession.session_id);
  for (const event of events) {
    if (event.kind === 'chat_user') chat('user',event.body,event.actor_name,event.created_at);
    if (event.kind === 'agent_reply') {chat('assistant',event.body,event.actor_name,event.created_at,event.payload.response); renderEvidence(event.payload.response);}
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
    const d=data.draft;
    $('ticket').innerHTML=`<div class="ticket"><b>Черновик ${esc(d.anomaly_type)}</b><dl><dt>Заключение</dt><dd>${esc(d.conclusion)}</dd><dt>Приоритет</dt><dd>${esc(d.urgency)}</dd><dt>Работы</dt><dd>${d.operations.map(esc).join('<br>')}</dd><dt>Запчасти</dt><dd>${d.spare_parts.map(esc).join('<br>') || 'Уточнить при дефектовке'}</dd><dt>Источники</dt><dd>${d.references.map(s=>`${esc(s.manual)}, PDF-стр. ${s.pdf_page}`).join('<br>')}</dd></dl><button id="confirm-ticket" class="primary">Подтвердить и отправить</button></div>`;
    $('confirm-ticket').disabled=!canChat(); $('confirm-ticket').onclick=()=>send('Подтверждаю показанный черновик. Отправь заявку в ТОиР.',true);
  }
  if (data.ticket_id) $('ticket').innerHTML=`<div class="ticket"><b>Заявка зарегистрирована</b><p>${esc(data.ticket_id)}</p></div>`;
}
async function send(message, confirmTicket=false) {
  if (busy || !canChat() || !message.trim()) return;
  const caseId=activeCase.case_id, session=selectedSession.session_id;
  setBusy(true); $('conversation').querySelector('.intro')?.remove();
  chat('user',message,currentUser.full_name,new Date().toISOString());
  $('conversation').scrollTop=$('conversation').scrollHeight;
  try {
    const data=await api('/api/agent',{case_id:caseId,vehicle_id:activeCase.vehicle_id,session_id:session,message,confirm_ticket:confirmTicket});
    if (currentUser && activeCase?.case_id === caseId) {chat('assistant',data.answer,currentUser.full_name,new Date().toISOString(),data); renderEvidence(data); activeCase=await api(`/api/cases/${caseId}`);}
  } catch(error) {if(currentUser) toast(error.message);}
  finally {setBusy(false); $('conversation').scrollTop=$('conversation').scrollHeight;}
}
const eventTitles={created:'Приёмка',continued:'Продолжение работы',identity:'Проверка комплектации',stage:'Этап работы',observation:'Наблюдение',diagnostic:'Диагностика',repair:'Выполненная работа',parts_request:'Запрос запчастей',comment:'Комментарий',completed:'Завершение',chat_user:'Запрос помощнику',agent_reply:'Ответ помощника',agent_error:'Ошибка ответа помощника'};
function eventHtml(e) {
  const payload=e.payload, performers=payload.performer ? `<div class="muted">Исполнитель: ${esc(payload.performer.full_name)}${payload.helpers?.length ? ' · Помогали: '+payload.helpers.map(h=>esc(h.full_name)).join(', ') : ''}</div>` : '';
  const content=e.kind==='agent_reply' ? `<details><summary>Показать ответ</summary><div class="event-body">${esc(e.body)}</div></details>` : `<div class="event-body">${esc(e.body)}</div>`;
  const detail=payload.note || payload.result || payload.complaint || '';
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
document.querySelectorAll('[data-login]').forEach(button=>button.onclick=()=>{$('login').value=button.dataset.login;$('password').focus();});
$('logout').onclick=()=>action(async()=>{await api('/api/auth/logout',{});history.replaceState(null,'',location.pathname);showLogin();});
$('my-activity').onclick=()=>action(async()=>{const rows=await api('/api/auth/activity');modal('Мои входы в систему',rows.map(e=>`<div class="auth-entry">${e.kind==='login'?'Вход':'Выход'} · ${dt(e.created_at)}</div>`).join(''));});
$('vehicle-search').oninput=renderSearch;$('vehicle-search').onfocus=renderSearch;
$('vehicle-search').onkeydown=event=>{if(event.key==='Escape'){hideSearch();return;}if(['ArrowDown','ArrowUp'].includes(event.key)){event.preventDefault();if($('vehicle-results').hidden)renderSearch();searchIndex=Math.max(0,Math.min(searchMatches.length-1,searchIndex+(event.key==='ArrowDown'?1:-1)));document.querySelectorAll('.search-result').forEach((b,i)=>b.classList.toggle('active',i===searchIndex));}if(event.key==='Enter'){event.preventDefault();const v=searchMatches[searchIndex] || (searchMatches.length===1?searchMatches[0]:null);if(v)selectVehicle(v.vehicle_id);}};
document.addEventListener('click',event=>{if(!event.target.closest('.search'))hideSearch();});
$('characteristics').onclick=()=>{const v=selectedVehicle;const fields=[['Госномер',v.vehicle_id],['VIN (синтетический)',v.vin],['Марка и модель',v.model],['Год выпуска (демо)',v.year],['Тип транспорта',v.vehicle_type],['Гаражный номер',v.garage_no],['Модель двигателя',v.engine_model],['Топливо',v.fuel],['Номер двигателя (демо)',v.engine_serial],['Объём двигателя','Не предоставлен'],['Мощность','Не предоставлена']];modal('Характеристики транспорта',`<p class="muted">VIN, год и номер двигателя созданы для демонстрации. Они не подтверждают заводскую комплектацию и не предназначены для реального заказа запчастей.</p><div class="grid-fields">${fields.map(([label,value])=>`<div class="field"><small>${esc(label)}</small>${esc(value)}</div>`).join('')}</div>`);};
$('vehicle-history').onclick=()=>action(async()=>{const h=await api(`/api/vehicle/${encodeURIComponent(selectedVehicle.vehicle_id)}/history`);modal(`История обслуживания · ${selectedVehicle.vehicle_id}`,`<h3>Обращения и работы</h3>${caseListHtml(h.cases)}<h3 style="margin-top:24px">Учебные примеры истории</h3>${h.demo_history.map(r=>`<div class="case-list-row"><span class="badge demo">Синтетические данные</span><p>${esc(r.work)}</p><div class="muted">${esc(r.date)} · ${km(r.mileage)} · ${esc(r.executor)}</div><p class="muted">${esc(r.result)}</p></div>`).join('')}<h3 style="margin-top:24px">Подготовленные акустические проверки</h3>${h.sessions.map(s=>`<p class="muted">${esc(s.session_id)} · ${dt(s.checked_at)} · ${esc({normal:'Норма',anomaly:'Отклонение',check_failed:'Сбой записи'}[s.status])}</p>`).join('')}`);wireCaseList();});
$('all-cases').onclick=()=>action(async()=>{await refreshCases();modal('Обращения в работе',caseListHtml(allCases.filter(c=>!c.closed_at)));wireCaseList();});
$('intake-form').onsubmit=event=>{event.preventDefault();if(!selectedVehicle)return;action(async()=>{const c=await api('/api/cases',{vehicle_id:selectedVehicle.vehicle_id,mileage:Number($('mileage').value),complaint:$('complaint').value,assigned_to:Number($('assigned-to').value)});const passport=await api(`/api/vehicle/${encodeURIComponent(selectedVehicle.vehicle_id)}/passport`);Object.assign(selectedVehicle,passport);renderPassport();$('new-case-details').open=false;await refreshCases();await openCase(c.case_id);toast(`Создано обращение ${c.case_id}. Пробег сохранён.`);});};
$('continue-case').onclick=()=>action(async()=>{await openCase(activeCase.case_id,true);toast('Продолжение работы записано от вашего имени.');});
$('case-history').onclick=()=>action(()=>showCaseHistory(activeCase.case_id));
$('save-stage').onclick=()=>action(async()=>{activeCase=await api(`/api/cases/${activeCase.case_id}/stage`,{stage:$('case-stage').value});renderCase();await refreshCases();});
$('add-note').onclick=()=>{$('note-author').textContent=`Автор записи: ${currentUser.full_name}. Исполнителя и помогавших коллег можно указать отдельно.`;$('note-performer').innerHTML=personOptions(currentUser.id);$('note-helpers').innerHTML=masters.map(m=>`<label><input type="checkbox" value="${m.id}"> ${esc(m.full_name)}</label>`).join('');$('note-body').value='';$('note-modal').showModal();};
$('note-form').onsubmit=event=>{event.preventDefault();action(async()=>{activeCase=await api(`/api/cases/${activeCase.case_id}/notes`,{kind:$('note-kind').value,body:$('note-body').value,performer_id:Number($('note-performer').value),helper_ids:[...$('note-helpers').querySelectorAll('input:checked')].map(i=>Number(i.value))});$('note-modal').close();toast('Запись сохранена с автором, исполнителями и временем.');});};
$('finish-case').onclick=()=>{$('finish-result').value='';$('finish-modal').showModal();};
$('finish-form').onsubmit=event=>{event.preventDefault();action(async()=>{activeCase=await api(`/api/cases/${activeCase.case_id}/stage`,{stage:'completed',result:$('finish-result').value});$('finish-modal').close();renderCase();await refreshCases();toast('Обращение завершено. История сохранена.');});};
$('sessions').onchange=()=>{selectedSession=selectedVehicle.sessions.find(s=>s.session_id===$('sessions').value);renderConversation();controls();};
$('chat-form').onsubmit=event=>{event.preventDefault();const text=$('question').value;$('question').value='';send(text);};
$('diagnose').onclick=()=>send('Получи результат выбранной диагностики и объясни его механику.');
$('ask-risk').onclick=()=>send('Что проверить по руководству с учётом результата диагностики и наблюдений в обращении? Укажи источники и ограничения.');
$('ask-figure').onclick=()=>{$('question').value='Покажи схему ';$('question').focus();};
$('prepare').onclick=()=>send('Подготовь черновик заявки на дефектовку с работами и источниками из руководства.');
$('figure-close').onclick=()=>$('figure-viewer').close();$('figure-larger').onclick=()=>zoomFigure(.5);$('figure-smaller').onclick=()=>zoomFigure(-.5);$('figure-left').onclick=()=>rotateFigure(-90);$('figure-right').onclick=()=>rotateFigure(90);
document.querySelectorAll('[data-close]').forEach(button=>button.onclick=()=>$(button.dataset.close).close());
$('fleet-open').onclick=()=>action(async()=>{const data=await api('/api/fleet');const names={critical:'Срочно проверить',attention:'Требует внимания',repeat:'Повторить запись',normal:'Норма'};modal('Последние проверки автопарка',`<p class="muted">Сводка основана на подготовленных результатах Mock ML.</p>${data.vehicles.map(v=>`<button class="fleet-row" data-vehicle="${esc(v.vehicle_id)}"><span><b>${esc(v.vehicle_id)}</b> · ${esc(v.make)} · ${esc(v.engine_model)}</span><span>${names[v.category]}</span></button>`).join('')}`);$('content-body').querySelectorAll('[data-vehicle]').forEach(button=>button.onclick=()=>{$('content-modal').close();selectVehicle(button.dataset.vehicle);});});
(async()=>{try{const actor=await api('/api/auth/me');if(actor.authenticated===false)showLogin(false);else await enter(actor);}catch(error){showLogin(false);$('login-error').textContent=error.message;}finally{checkingLogin=false;$('login-submit').disabled=false;$('login-submit').textContent='Войти';}})();
