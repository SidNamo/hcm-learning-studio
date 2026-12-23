// AI 공급자: 종류 선택 → 정보 입력 → 연결 시험 → 등록 → 모델 선택. 입력 폼은 종류 manifest 의 fields 로 만든다.
import { h, fill, get, post, patch, del, api, btn, badge, table, kv, card, tile, field, select, modal, modelSelect, more, toast, jobBox, when, num, pct, dur, admin, NA } from './lib.js';
const refresh = () => window.dispatchEvent(new HashChangeEvent('hashchange'));
const ROLE = [['chat', '대화'], ['planner', '커리큘럼 작성'], ['teacher', '교사'], ['critic', '비평']];

// 비밀 값은 화면에 다시 채우지 않는다. 비워 두면 저장된 값을 유지한다.
function inputs(kind, p) {
  const I = {}, box = h('div'), adv = h('div');
  for (const f of kind.fields) {
    const old = p && p.secrets[f.name], cur = p && !f.secret ? p.config[f.name] : f.default;
    const a = { value: cur || '', placeholder: old ? (old.hint ? `저장됨 ${old.hint} — 바꿀 때만 입력` : `저장됨 (${(old.names || []).join(', ')}) — 바꿀 때만 입력`) : f.placeholder, autocomplete: 'off', spellcheck: 'false', 'data-f': f.name };
    I[f.name] = f.type === 'headers' ? h('textarea', { rows: 2, ...a }) : h('input', { type: f.type === 'password' ? 'password' : f.type === 'url' ? 'url' : 'text', ...a, ...(f.type === 'password' ? { autocomplete: 'new-password' } : {}) });
    (f.advanced ? adv : box).append(field(f.label + (f.required ? '' : ' (선택)'), I[f.name], f.help));
  }
  const local = h('input', { type: 'checkbox', checked: !!(p && p.allow_local), 'data-f': 'allow_local' });
  box.append(h('label', { class: 'c' }, local, '로컬 공급자 허용'), h('p', { class: 'small muted' }, '내 컴퓨터나 사내망의 서버(사설 주소, http)에 연결할 때만 켭니다. 이 연결은 관리자 책임으로 내부망에 접근합니다.'));
  if (adv.children.length) box.append(more('고급 설정', adv));
  return { box, value: () => ({ allow_local: local.checked, fields: Object.fromEntries(kind.fields.map(f => [f.name, I[f.name].value.trim()]).filter(([n, v]) => v && !(p && v === p.config[n]))) }) };
}
const result = r => h('div', { class: 'note ' + (r.ok ? '' : 'bad'), role: 'status' }, h('b', null, r.ok ? '연결 성공: ' : '연결 실패: '), r.message, r.note ? h('div', { class: 'small' }, r.note) : null, r.detail && !r.ok ? h('div', { class: 'small' }, r.detail) : null, r.sample && r.sample.length ? h('div', { class: 'small muted' }, r.sample.slice(0, 5).join(', ') + (r.models > 5 ? ' …' : '')) : null);

function edit(kind, p, items) {
  let n = 1, id = kind.id;
  while (!p && items.some(x => x.id === id)) id = `${kind.id}-${++n}`;
  const f = inputs(kind, p), name = h('input', { value: p ? p.name : n > 1 ? `${kind.title} ${n}` : kind.title, maxlength: 60 }), pid = h('input', { value: id, maxlength: 40, pattern: '[a-z0-9-]+' }), out = h('div', { 'aria-live': 'polite' });
  const anyway = h('input', { type: 'checkbox' }), any = h('label', { class: 'c', style: 'display:none' }, anyway, '연결에 실패해도 저장(서버가 잠시 꺼져 있을 때)');
  const test = async () => { fill(out, h('p', { class: 'muted' }, '연결을 시험하는 중…')); try { const r = await post('/api/providers/test', { ...(p ? { provider_id: p.id } : { kind: kind.id }), ...f.value() }); fill(out, result(r)); any.style.display = r.ok ? 'none' : ''; } catch (e) { fill(out, result({ ok: false, message: e.message })); } return false; };
  const save = async () => {
    const b = { ...f.value(), name: name.value, save_anyway: anyway.checked };
    fill(out, h('p', { class: 'muted' }, '연결을 확인하고 저장하는 중…'));
    let r;
    try { r = p ? await patch('/api/providers/' + p.id, b) : await post('/api/providers', { ...b, kind: kind.id, id: pid.value.trim() }); } catch (e) { fill(out, result({ ok: false, message: e.message, detail: e.details.detail })); if (e.code === 'connection_failed') any.style.display = ''; return false; }
    toast(p ? '저장했습니다' : `등록했습니다. 모델 ${num(r.models.total)}개`); location.hash = '#/providers/' + r.id; refresh();
  };
  modal(p ? `${p.name} 수정` : `${kind.title} 연결`, h('div', null, h('p', { class: 'small' }, kind.description, kind.docs_url ? [' ', h('a', { href: kind.docs_url, target: '_blank', rel: 'noopener noreferrer' }, '공식 사이트')] : null), field('표시 이름', name), p ? null : field('공급자 ID', pid, '모델 ID 앞에 붙습니다. 나중에 바꿀 수 없습니다.'), f.box, any, out), [['연결 시험', test], [p ? '저장' : '등록', save, 'primary']]);
}
const choose = (kinds, items) => { const d = modal('어떤 공급자를 연결할까요?', h('div', { class: 'grid' }, kinds.map(k => h('button', { type: 'button', class: 'card', 'data-kind': k.id, style: 'text-align:left;margin:0;white-space:normal;height:auto', onclick: () => { d.close(); edit(k, null, items); } }, h('b', null, k.title), h('div', { class: 'small muted' }, k.description))))); };

function evidence(title, hint, url, save) {
  const u = h('input', { type: 'url', placeholder: 'https://…', value: url || '' }), w = h('input', { value: '' });
  modal(title, h('div', null, h('p', { class: 'small' }, hint, ' 무료 제공과 할당량은 제공자가 언제든 바꿀 수 있고, HCM 은 무료를 보증하지 못합니다.'), field('근거 URL', u), field('확인자', w)), [['등록', async () => { await save(u.value.trim(), w.value.trim()); refresh(); }, 'primary']]);
}
function remove(p) {
  const u = p.in_use, n = u.sessions + u.specialists.length + u.roles.length;
  modal(`${p.name} 삭제`, h('div', null, h('p', null, '저장된 키와 모델 목록을 지웁니다. 되돌릴 수 없습니다. 지난 호출 기록은 남습니다.'), n ? h('p', { class: 'note warn' }, `쓰는 곳: 대화 ${u.sessions}개, 전문 모델 ${u.specialists.map(s => s.name).join(', ') || '없음'}, 역할 배정 ${u.roles.length}개. 삭제하면 모두 “자동”으로 바뀝니다.`) : null), [[n ? '자동으로 바꾸고 삭제' : '삭제', async () => { await del('/api/providers/' + p.id + (n ? '?reassign=auto' : '')); location.hash = '#/providers'; refresh(); }, 'primary']]);
}

export default async function (box, [cur]) {
  const [pv, kd, d] = await Promise.all([get('/api/providers'), get('/api/providers/kinds'), get('/api/llm')]);
  const items = pv.items, kinds = kd.items, kind = p => kinds.find(k => k.id === p.kind), s = d.status, b = s.budget;
  const addB = () => btn('공급자 추가', () => choose(kinds, items), 'primary');
  const one = p => {
    const k = kind(p), act = admin() ? h('div', { class: 'row', style: 'margin-top:12px' }, btn('연결 시험', async () => { const r = await post('/api/providers/test', { provider_id: p.id }); modal(p.name, result(r)); }, 'sm'), btn('모델 목록 갱신', async () => { const r = await post('/api/llm/refresh', { provider: p.id }); toast(r.ok ? `모델 ${r.models}개, 무료 확인 ${r.verified_free}개` : r.message, !r.ok); refresh(); }, 'sm'),
      k ? btn('수정·키 교체', () => edit(k, p, items), 'sm') : null, btn(p.enabled ? '끄기' : '켜기', async () => { await patch('/api/providers/' + p.id, { enabled: !p.enabled }); refresh(); }, 'sm'),
      p.evidence ? btn('무료 근거 거두기', async () => { await post(`/api/providers/${p.id}/evidence`, { evidence_url: '' }); refresh(); }, 'sm') : btn('공급자 전체 무료 근거', () => evidence(`${p.name}: 모든 모델이 무료라는 근거`, '이 공급자의 모든 모델이 무료일 때만 등록하세요(예: 내 컴퓨터의 로컬 서버).', p.config.base_url, (url, by) => post(`/api/providers/${p.id}/evidence`, { evidence_url: url, checked_by: by })), 'sm'), btn('삭제', () => remove(p), 'sm')) : null;
    const key = p.secrets && p.secrets.api_key, hd = p.secrets && p.secrets.headers;
    return h('section', { class: 'card', 'data-provider': p.id }, h('div', { class: 'row between' }, h('h2', { style: 'margin:0' }, p.name), badge(p.status)), h('p', { class: 'small muted' }, `${p.kind_title} · ID ${p.id}`), p.reason ? h('p', { class: 'note ' + (p.usable ? 'warn' : 'bad') }, p.reason) : null,
      kv({ ...(p.config ? { 주소: p.config.base_url, 'API 키': key ? key.hint : '없음', ...(hd ? { '추가 헤더': hd.names.join(', ') } : {}), ...(p.allow_local ? { '로컬 연결': '허용' } : {}) } : {}), 모델: `${num(p.models.total)}개 (무료 확인 ${num(p.models.free)}개)`, '목록 갱신': when(p.refreshed_at), ...(p.evidence ? { '무료 근거': h('a', { href: p.evidence.url, target: '_blank', rel: 'noopener noreferrer' }, `${p.evidence.checked_on} ${p.evidence.checked_by}`) } : {}) }), act);
  };
  const q = h('input', { type: 'search', placeholder: '모델 검색', 'aria-label': '모델 검색', style: 'max-width:240px' }), pf = select([['', '모든 공급자'], ...items.map(p => [p.id, p.name])], items.some(p => p.id === cur) ? cur : '', { style: 'width:auto', 'aria-label': '공급자' }), ff = select([['', '모든 모델'], ['verified_free', '무료 확인'], ['unverified', '근거 미확인'], ['blocked_paid', '유료 차단']], '', { style: 'width:auto', 'aria-label': '무료 판정' }), out = h('div');
  const draw = () => {
    const ms = d.models.filter(m => (!pf.value || m.provider === pf.value) && (!ff.value || m.status === ff.value) && m.id.toLowerCase().includes(q.value.trim().toLowerCase()));
    fill(out, table([{ t: '모델', f: m => [m.model, h('div', { class: 'small muted' }, `${m.provider_name} · revision ${m.revision}`)] }, { t: '무료 판정', f: m => [badge(m.status), m.in_catalog ? null : h('div', { class: 'small muted' }, '현재 목록에 없음')] }, { t: '근거', f: m => m.evidence_url ? [h('a', { href: m.evidence_url, target: '_blank', rel: 'noopener noreferrer' }, m.evidence_source === 'provider' ? '공급자 근거' : '열기'), ` ${m.checked_on} ${m.checked_by}`] : '' },
      { t: '상태', f: m => [m.health ? badge(m.health) : '검사 전', m.circuit_open ? h('div', { class: 'small' }, '회로 열림 ~ ', when(m.circuit_until)) : null, m.next_retry_at ? h('div', { class: 'small muted' }, '다음 재시도 ', when(m.next_retry_at)) : null] }, { t: '성공률', n: 1, f: m => pct(m.stats.success_rate) }, { t: 'p50', n: 1, f: m => m.stats.p50_ms === null ? NA : dur(m.stats.p50_ms / 1000) }, { t: '교사 통과율', n: 1, f: m => `${pct(m.stats.verified_rate)} (${m.stats.candidates})` }, { t: '갱신', f: m => when(m.catalog_at) },
      ...(admin() ? [{ t: '', f: m => m.in_catalog && m.status === 'unverified' ? btn('근거 등록', () => { const k = kind(items.find(p => p.id === m.provider) || {}); evidence(`무료 근거 등록: ${m.model}`, (k && k.evidence_hint) || '제공자의 공식 페이지에서 무료임을 직접 확인한 뒤 그 주소를 적으세요.', '', (url, by) => post('/api/llm/evidence', { model_id: m.id, evidence_url: url, checked_by: by })); }, 'sm') : '' }] : [])], ms.slice(0, 200), { empty: items.length ? '조건에 맞는 모델이 없습니다' : '먼저 공급자를 등록하세요' }), ms.length > 200 ? h('p', { class: 'small muted' }, `${num(ms.length)}개 중 200개만 표시합니다. 검색어로 좁혀 보세요.`) : null);
  };
  q.oninput = pf.onchange = ff.onchange = draw;
  const R = Object.fromEntries(ROLE.map(([k]) => [k, modelSelect(d.models, d.roles[k] || 'auto', { head: [['auto', '자동 선택']], attrs: { disabled: !admin(), 'data-role': k } })]));
  fill(box, h('div', { class: 'row between' }, h('h1', null, 'AI 공급자'), admin() ? h('div', { class: 'row' }, items.length ? btn('모델 상태 검사', async () => jobBox(await post('/api/llm/probe'), refresh)) : null, addB()) : null),
    items.length ? null : card('아직 연결한 AI 공급자가 없습니다', h('p', null, '공급자를 연결하면 자연어 대화, 교사 학습, 협력 추론을 쓸 수 있습니다. 연결하지 않아도 학습 모델은 그대로 동작합니다.'), h('ol', null, h('li', null, '공급자를 고르고 API 키나 주소를 입력합니다.'), h('li', null, '연결을 시험하고 등록합니다.'), h('li', null, '모델에 무료 근거를 등록하면 자동 선택과 자율 학습에 쓰입니다.')), admin() ? addB() : h('p', { class: 'muted' }, '등록은 관리자만 할 수 있습니다.')),
    h('div', { class: 'grid' }, items.map(one)),
    h('div', { class: 'grid tiles', style: 'margin:16px 0' }, tile('LLM 상태', badge(s.status), s.reason || ''), tile('오늘 요청', `${num(b.used.requests)} / ${num(b.limits.daily_requests)}`, `분당 ${b.limits.rpm} · 동시 ${b.limits.concurrency}(채팅 예약 ${b.limits.chat_reserved}) · 모든 공급자 합계`), tile('오늘 토큰', `${num(b.used.tokens)} / ${num(b.limits.daily_tokens)}`)),
    items.length ? [card('역할별 모델', h('p', { class: 'small muted' }, '“자동”으로 둔 대화와 전문 모델이 먼저 쓸 모델입니다. 무료로 확인된 모델만 고를 수 있습니다. 전문 모델마다 따로 정한 교사가 우선합니다.'), h('div', { class: 'grid' }, ROLE.map(([k, l]) => field(l, R[k]))), admin() ? h('div', { class: 'row end' }, btn('역할 저장', async () => { await api('PUT', '/api/llm/roles', Object.fromEntries(ROLE.map(([k]) => [k, R[k].value]))); toast('저장했습니다'); }, 'primary')) : null),
      card('모델', h('p', { class: 'note' }, '자동 선택과 자율 학습은 무료로 확인된 모델만 씁니다. 확인되지 않은 모델은 대화에서 직접 고르고 유료 가능성을 확인한 때만 쓸 수 있습니다.'), h('div', { class: 'row', style: 'margin-bottom:10px' }, q, pf, ff), out)] : null);
  draw();
}
