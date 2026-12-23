// 공용: DOM 생성(textContent 만 사용), API 호출, SSE, 표시 형식
export const state = { me: null, tz: 'Asia/Seoul' };
const KEY = 'hcm-token';
export const token = { get: () => sessionStorage.getItem(KEY), set: v => sessionStorage.setItem(KEY, v), clear: () => sessionStorage.removeItem(KEY) };

export function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k === 'class') e.className = v;
    else if (k === 'value') e.value = v;
    else if (k === 'checked') e.checked = v;
    else e.setAttribute(k, v === true ? '' : v);
  }
  add(e, kids);
  return e;
}
export function add(e, kids) {
  for (const k of [kids].flat(9)) if (k !== null && k !== undefined && k !== false) e.append(k.nodeType ? k : document.createTextNode(String(k)));
  return e;
}
export const fill = (e, ...kids) => { e.replaceChildren(); return add(e, kids); };

export class ApiError extends Error { constructor(code, msg, details, status) { super(msg); this.code = code; this.details = details || {}; this.status = status; } }
export async function api(method, path, body, opt = {}) {
  const head = { Authorization: 'Bearer ' + token.get() };
  let data = body;
  if (body !== undefined && !(body instanceof FormData)) { head['Content-Type'] = 'application/json'; data = JSON.stringify(body); }
  let r;
  try { r = await fetch(path, { method, headers: head, body: data, signal: opt.signal }); } catch (e) { if (e.name === 'AbortError') throw e; throw new ApiError('network', '서버에 연결할 수 없습니다'); }
  if (opt.raw && r.ok) return r;
  const j = await r.json().catch(() => ({}));
  if (!r.ok) {
    if (r.status === 401 && state.me) { token.clear(); location.reload(); }
    const er = j.error || {};
    throw new ApiError(er.code || 'http_' + r.status, er.message || (Array.isArray(j.detail) ? '입력 형식이 올바르지 않습니다' : '오류 ' + r.status), er.details, r.status);
  }
  return j;
}
export const get = (p, q) => api('GET', p + (q ? '?' + new URLSearchParams(Object.entries(q).filter(([, v]) => v !== undefined && v !== null && v !== '')) : ''));
export const post = (p, b) => api('POST', p, b || {});
export const patch = (p, b) => api('PATCH', p, b);
export const del = p => api('DELETE', p);

// 헤더로 인증하는 SSE. 끊기면 마지막 id 부터 다시 잇는다.
export function stream(path, on, { reconnect = false } = {}) {
  const ac = new AbortController();
  let last = null, stop = false;
  (async () => {
    while (!stop) {
      try {
        const r = await fetch(path, { headers: { Authorization: 'Bearer ' + token.get(), ...(last ? { 'Last-Event-ID': last } : {}) }, signal: ac.signal });
        if (!r.ok) throw new Error('http ' + r.status);
        const rd = r.body.getReader(), dec = new TextDecoder();
        let buf = '';
        for (;;) {
          const { done, value } = await rd.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let i;
          while ((i = buf.indexOf('\n\n')) >= 0) {
            const part = buf.slice(0, i); buf = buf.slice(i + 2);
            let d = null;
            for (const l of part.split('\n')) { if (l.startsWith('id: ')) last = l.slice(4); else if (l.startsWith('data: ')) d = l.slice(6); }
            if (d) on(JSON.parse(d));
          }
        }
        if (!reconnect) break;
      } catch (e) { if (stop || !reconnect) { if (!stop) on({ e: 'disconnected' }); break; } }
      await new Promise(r => setTimeout(r, 2000));
    }
  })();
  return () => { stop = true; ac.abort(); };
}

export function toast(msg, bad) {
  const t = h('div', { class: 'toast' + (bad ? ' bad' : '') }, msg);
  document.getElementById('toasts').append(t);
  setTimeout(() => t.remove(), bad ? 9000 : 4000);
}
export const guard = f => async ev => {
  const b = ev && ev.currentTarget;
  if (b && 'disabled' in b) b.disabled = true;
  try { return await f(ev); } catch (e) { if (e.name !== 'AbortError') toast(e.message, true); } finally { if (b && 'disabled' in b) b.disabled = false; }
};
export const btn = (label, f, cls = '', attrs = {}) => h('button', { type: 'button', class: cls, onclick: guard(f), ...attrs }, label);
export const admin = () => state.me && state.me.role === 'admin';
export const canUse = () => state.me && state.me.role !== 'readonly';

// ---- 표시 형식. 값이 없으면 N/A 로 둔다.
export const NA = 'N/A';
export const num = v => v === null || v === undefined ? NA : Number(v).toLocaleString('ko-KR', { maximumFractionDigits: 3 });
export const pct = v => v === null || v === undefined ? NA : (v * 100).toFixed(1).replace(/\.0$/, '') + '%';
export function bytes(v) { if (v === null || v === undefined) return NA; const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0; while (v >= 1024 && i < 4) { v /= 1024; i++; } return (i ? v.toFixed(1) : v) + ' ' + u[i]; }
export function dur(s) { if (s === null || s === undefined) return NA; if (s < 1) return Math.round(s * 1000) + 'ms'; if (s < 60) return s.toFixed(1) + '초'; if (s < 3600) return Math.floor(s / 60) + '분 ' + Math.round(s % 60) + '초'; if (s < 86400) return Math.floor(s / 3600) + '시간 ' + Math.floor(s % 3600 / 60) + '분'; return Math.floor(s / 86400) + '일 ' + Math.floor(s % 86400 / 3600) + '시간'; }
const two = (d, tz) => new Intl.DateTimeFormat('ko-KR', { timeZone: tz, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }).format(d);
export function when(t) {
  if (!t) return NA;
  const d = typeof t === 'number' ? new Date(t * 1000) : new Date(t);
  return h('time', { datetime: d.toISOString(), title: d.toISOString() + ' (UTC)' }, two(d, state.tz), h('span', { class: 'muted small' }, ' · UTC ' + new Intl.DateTimeFormat('ko-KR', { timeZone: 'UTC', hour: '2-digit', minute: '2-digit', hour12: false }).format(d)));
}
const ST = { active: ['good', '활성'], verified: ['good', '검증됨'], completed: ['good', '완료'], available: ['good', '사용 가능'], ok: ['good', '정상'], passed: ['good', '통과'], approved: ['good', '승인됨'], verified_free: ['good', '무료 확인'], done: ['good', '완료'], answered: ['good', '답변'],
  candidate: ['warn', '후보'], pending: ['info', '대기'], queued: ['info', '대기'], retry_wait: ['warn', '재시도 대기'], blocked: ['bad', '막힘'], paused_quota: ['warn', '한도 초과로 학습 중지'], unverified: ['warn', '근거 미확인'], degraded: ['warn', '제한됨'], manual: ['info', '관리자 확인'], regressed: ['bad', '퇴화'], partial: ['warn', '일부 완료'], abstain: ['warn', '답 보류'], empty: ['warn', '결과 없음'],
  rejected: ['bad', '거부됨'], failed: ['bad', '실패'], error: ['bad', '오류'], unavailable: ['', '사용 불가'], down: ['bad', '중단'], cancelled: ['', '취소됨'], deprecated: ['', '폐기'], excluded: ['', '제외'], archived: ['', '보관'], blocked_paid: ['bad', '유료 차단'], auth_blocked: ['bad', '인증 막힘'], key_missing: ['warn', '키 없음'], key_unreadable: ['bad', '키를 다시 입력'], unchecked: ['', '확인 전'], disabled: ['', '꺼짐'], registered: ['info', '등록됨'], removed: ['', '제거됨'], interrupted: ['warn', '중단됨'],
  planning: ['info', '계획 중'], asking: ['info', '교사에게 질문 중'], verifying: ['info', '검증 중'], committing: ['info', '반영 중'], evaluating: ['info', '평가 중'], running: ['info', '실행 중'] };
export const badge = s => { const [c, l] = ST[s] || ['', s || NA]; return h('span', { class: 'badge ' + c }, l); };
export const label = s => (ST[s] || ['', s])[1];

export function table(cols, rows, { empty = '항목이 없습니다', onrow } = {}) {
  if (!rows.length) return h('p', { class: 'muted' }, empty);
  return h('div', { class: 'scroll' }, h('table', null, h('thead', null, h('tr', null, cols.map(c => h('th', { class: c.n ? 'n' : '' }, c.t)))),
    h('tbody', null, rows.map(r => h('tr', onrow ? { class: 'click', tabindex: 0, onclick: () => onrow(r), onkeydown: e => { if (e.key === 'Enter' && e.target === e.currentTarget) onrow(r); } } : null, cols.map(c => h('td', { class: c.n ? 'n' : c.id ? 'id' : '' }, c.f(r))))))));
}
export const kv = o => h('dl', { class: 'kv' }, Object.entries(o).map(([k, v]) => [h('dt', null, k), h('dd', null, v === null || v === undefined || v === '' ? NA : v)]));
export const tile = (l, v, sub) => h('div', { class: 'card tile', style: 'margin:0' }, h('div', { class: 'l' }, l), h('div', { class: 'v' }, v), sub ? h('div', { class: 'small muted' }, sub) : null);
export const card = (title, ...k) => h('section', { class: 'card' }, title ? h('h2', null, title) : null, k);
export const json = v => h('pre', null, JSON.stringify(v, null, 2));
export const more = (t, ...k) => h('details', null, h('summary', null, t), k);
export const field = (l, input, hint) => h('label', { class: 'f' }, h('span', null, l), input, hint ? h('span', { class: 'small' }, hint) : null);
export const select = (opts, value, attrs) => { const s = h('select', attrs, opts.map(o => { const [v, l] = Array.isArray(o) ? o : [o, o]; return h('option', { value: v }, l); })); if (value !== undefined && value !== null) s.value = value; return s; };
// 공급자별로 묶은 모델 선택 상자. any 면 무료 미확인 모델도 보여 준다(경고 확인은 부르는 쪽에서).
export function modelSelect(models, value, { head = [['auto', '자동'], ['none', '쓰지 않음']], any = false, attrs } = {}) {
  const s = select(head, undefined, attrs), g = {};
  for (const m of models) {
    if (!m.selectable && !(any && m.manual) && m.id !== value) continue;
    if (!g[m.provider]) s.append(g[m.provider] = h('optgroup', { label: m.provider_name }));
    g[m.provider].append(h('option', { value: m.id, disabled: !m.selectable && !m.manual }, m.model + (m.selectable ? '' : m.manual ? ' (무료 미확인)' : ' (사용 불가)')));
  }
  if (value && ![...s.options].some(o => o.value === value)) s.append(h('option', { value, disabled: true }, value + ' (없음)'));
  if (value) s.value = value;
  return s;
}
export const bar = v => v === null || v === undefined ? h('span', { class: 'muted' }, NA) : h('div', { class: 'bar', role: 'img', 'aria-label': pct(v) }, h('i', { style: `width:${Math.min(100, v * 100)}%` }));

export function modal(title, content, actions = []) {
  const d = h('dialog', { 'aria-label': title }, h('h2', null, title), content, h('div', { class: 'row end', style: 'margin-top:14px' }, actions.map(([l, f, c]) => btn(l, async () => { if (await f() !== false) d.close(); }, c || '')), btn('닫기', () => d.close())));
  d.addEventListener('close', () => d.remove());
  document.body.append(d); d.showModal();
  return d;
}
export const confirmBox = (title, text, f, label = '확인') => modal(title, h('p', null, text), [[label, f, 'primary']]);

export async function waitJob(j, on) {
  const id = j.id || j.job_id;
  for (;;) {
    const x = await get('/api/jobs/' + id);
    if (on) on(x);
    if (['completed', 'failed', 'rejected', 'cancelled'].includes(x.status)) return x;
    await new Promise(r => setTimeout(r, 600));
  }
}
// 작업 진행을 실제 단계와 기록으로 보여 준다. 임의의 진행률은 만들지 않는다.
export function jobBox(j, done) {
  const st = h('span'), log = h('div', { class: 'log' }), out = h('div');
  const d = modal('작업 진행', h('div', null, h('p', null, st), log, out), [['작업 취소', async () => { await post(`/api/jobs/${j.id || j.job_id}/cancel`); return false; }]]);
  const t0 = Date.now();
  waitJob(j, x => { if (!d.isConnected) return; fill(st, badge(x.status), ' 경과 ' + dur((Date.now() - t0) / 1000)); fill(log, x.events.slice(-30).map(e => h('div', null, e.message || e.type))); })
    .then(x => { fill(out, x.error ? h('p', { class: 'note bad' }, x.error) : h('p', { class: 'note' }, (x.result && x.result.summary) || '끝났습니다')); if (done) done(x, out); }).catch(e => toast(e.message, true));
}
export async function download(path, name) {
  const r = await api('GET', path, undefined, { raw: true });
  const u = URL.createObjectURL(await r.blob());
  const m = /filename\*=UTF-8''([^;]+)/.exec(r.headers.get('content-disposition') || '');
  h('a', { href: u, download: name || (m ? decodeURIComponent(m[1]) : 'download') }).click();
  setTimeout(() => URL.revokeObjectURL(u), 10000);
}
