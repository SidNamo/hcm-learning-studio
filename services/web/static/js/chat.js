import { h, fill, modal, modelSelect, get, post, patch, del, api, stream, btn, badge, select, toast, more, json, num, canUse, guard, dur, confirmBox } from './lib.js';
const MODES = [['auto', '자동 선택'], ['structure_only', '학습 모델만'], ['llm_only', 'LLM만'], ['hybrid', '협력(LLM+학습 모델)'], ['compare', '나란히 비교']];
const MODE = Object.fromEntries(MODES);
const ROUTE = { structure_only: '학습 모델만', llm_only: 'LLM만', hybrid: '협력', 'hybrid:llm_fallback': '협력 → LLM 답변(미검증)', compare: '비교' };

export const proofTree = p => {
  if (!p) return null;
  if (Array.isArray(p)) return p.map(proofTree);
  const t = p.fact || (p.absent ? `${p.absent} 가 없음` : p.calc) || '';
  return h('div', { class: 'proof' }, h('div', null, h('code', null, t), ' ', h('span', { class: 'muted' }, [p.rule ? `규칙 ${p.rule}` : p.source ? `근거 ${p.source}` : p.method || p.assumption || '', p.capabilities && p.capabilities.length ? ` (${p.capabilities.join(', ')})` : '', p.check ? ` · ${p.check}` : ''])), p.because ? p.because.map(proofTree) : null);
};
function meta(m, names) {
  if (!m || (!m.route && !m.error)) return null;
  const bits = [m.route && `경로: ${ROUTE[m.route] || m.route}`, m.specialist_id && `모델: ${names[m.specialist_id] || m.specialist_id}`, m.revision !== null && m.revision !== undefined && `rev ${m.revision}`, m.llm_model && `LLM: ${m.llm_model}`, `LLM 호출 ${num(m.llm_calls)}회`, m.latency_ms !== undefined && dur(m.latency_ms / 1000)].filter(Boolean);
  return h('div', { class: 'meta' }, m.error ? h('p', { class: 'note bad' }, m.error.message) : null, m.unverified ? h('p', { class: 'note warn' }, '학습 모델이 증명하지 못한 LLM 답변입니다.') : null, bits.join(' · '),
    m.why && m.why.length ? h('div', null, '선택 이유: ' + m.why.join(' / ')) : null, m.proof && m.proof.length ? more('증명·근거 보기', proofTree(m.proof)) : null,
    m.compare ? h('div', { class: 'grid', style: 'margin-top:8px' }, [['학습 모델', m.compare.structure], ['LLM', m.compare.llm]].map(([l, x]) => h('div', { class: 'card', style: 'margin:0' }, h('h3', { style: 'margin-top:0' }, l), h('div', { class: 'body' }, x.content || (x.error && x.error.message) || ''), h('div', { class: 'small muted' }, `호출 ${num(x.llm_calls)}회 · ${dur((x.latency_ms || 0) / 1000)}`)))) : null, m.steps && m.steps.length ? more('실행 단계', json(m.steps)) : null);
}
export default async function (box, [cur], on) {
  const [ss, sp, lm] = await Promise.all([get('/api/sessions'), get('/api/specialists'), get('/api/llm')]);
  let sessions = ss.items, sid = cur || (sessions[0] && sessions[0].id), running = null;
  const names = Object.fromEntries(sp.items.map(x => [x.id, x.name]));
  const list = h('div', { class: 'list card' }), pane = h('div', { class: 'pane' });
  fill(box, h('div', { class: 'chat' }, list, pane));
  const drawList = () => fill(list, canUse() ? btn('새 대화', async () => { const s = await post('/api/sessions', {}); location.hash = '#/chat/' + s.id; }, 'primary') : null, h('div', { style: 'height:8px' }), sessions.map(s => h('div', { class: 'item' + (s.id === sid ? ' on' : ''), tabindex: 0, onclick: () => { location.hash = '#/chat/' + s.id; }, onkeydown: e => { if (e.key === 'Enter' && e.target === e.currentTarget) location.hash = '#/chat/' + s.id; } }, h('span', null, s.title),
    h('button', { class: 'sm', title: '삭제', 'aria-label': s.title + ' 삭제', onclick: e => { e.stopPropagation(); confirmBox('대화 삭제', `"${s.title}" 대화를 지울까요? 되돌릴 수 없습니다.`, async () => { await del('/api/sessions/' + s.id); sessions = sessions.filter(x => x.id !== s.id); if (s.id === sid) location.hash = '#/chat'; drawList(); }, '삭제'); } }, '×'))));
  drawList();
  if (!sid) return void fill(pane, h('div', { class: 'card' }, h('h1', null, '대화'), h('p', null, '학습 모델은 배운 범위의 질문을 LLM 없이 풀고 증명을 보여 줍니다. 범위 밖이면 답을 보류하거나 LLM 과 협력합니다.'), h('p', { class: 'muted' }, '예: “3+5*2는?”, “5 km를 m로 변환”, “[3,1,2] 오름차순 정렬”, “2x+3=7 풀어줘”')));
  const d = await get(`/api/sessions/${sid}/messages`);
  let s = d.session;
  const msgs = h('div', { class: 'msgs', 'aria-live': 'polite' }), opts = h('div', { class: 'opts' });
  const save = async b => { try { s = await patch('/api/sessions/' + sid, b); } catch (e) { toast(e.message, true); } await drawOpts(); };
  // 무료 근거가 없는 모델은 요금이 나올 수 있음을 확인한 뒤에만 쓴다
  const pickLlm = id => {
    const m = lm.models.find(x => x.id === id);
    if (!m || m.selectable) return save({ llm_model: id });
    const d = modal('요금이 나올 수 있습니다', h('div', null, h('p', null, h('b', null, m.model), ` (${m.provider_name})`), h('p', null, '이 모델은 무료인지 확인되지 않았습니다. 계속하면 공급자가 요금을 청구할 수 있습니다. 이 대화에서만 쓰이고, 자동 선택과 자율 학습에는 쓰이지 않습니다.')), [['유료일 수 있음을 확인하고 사용', () => save({ llm_model: id, confirm_paid_risk: true }), 'primary']]);
    d.addEventListener('close', () => drawOpts());
  };
  async function drawOpts() {
    const cps = !['auto', 'none'].includes(s.specialist_id) ? (await get(`/api/specialists/${s.specialist_id}/checkpoints`)).checkpoints : [];
    const f = (l, e) => h('label', { class: 'small' }, l, e), dis = canUse() ? {} : { disabled: true };
    fill(opts, f('추론 방식', select(MODES, s.mode, { ...dis, onchange: e => save({ mode: e.target.value }) })),
      f('학습 모델', select([['auto', '자동'], ['none', '쓰지 않음'], ...sp.items.filter(x => ['active', 'candidate', 'paused_quota'].includes(x.status)).map(x => [x.id, x.name + (x.status === 'candidate' ? ' (후보)' : '')])], s.specialist_id, { ...dis, onchange: e => save({ specialist_id: e.target.value }) })),
      f('체크포인트', select([['', '현재 상태'], ...cps.slice().reverse().map(c => [c.id, `rev ${c.revision} · ${c.name || c.reason}`])], s.checkpoint_id || '', { disabled: !cps.length || !canUse(), onchange: e => save({ checkpoint_id: e.target.value || null }) })),
      f('LLM', modelSelect(lm.models, s.llm_model, { any: true, attrs: { ...dis, onchange: e => pickLlm(e.target.value) } })));
  }
  const bubble = m => { const body = h('div', { class: 'body' }, m.content || (m.status === 'running' ? '…' : '')); const e = h('div', { class: 'msg ' + m.role }, body, m.role === 'assistant' ? h('div', { class: 'metabox' }, m.status !== 'done' && m.status !== 'running' ? badge(m.status) : null, meta(m.meta, names)) : null); e.body = body; return e; };
  fill(msgs, d.items.map(bubble));
  const input = h('textarea', { rows: 2, placeholder: '메시지 (Enter 전송, Shift+Enter 줄바꿈)', 'aria-label': '메시지', disabled: !canUse() });
  const sendB = h('button', { class: 'primary', type: 'submit', disabled: !canUse() }, '보내기'), stopB = btn('중지', async () => { if (running) await post(`/api/runs/${running}/cancel`); }, '', { style: 'display:none' });
  const live = h('div', { class: 'small muted', role: 'status' });
  function follow(rid, el) {
    running = rid; sendB.style.display = 'none'; stopB.style.display = '';
    let text = '';
    const stop = stream(`/api/runs/${rid}/events`, async x => {
      if (x.e === 'route') live.textContent = `${MODE[x.mode] || x.mode} 경로로 실행 중` + (x.specialist_id ? ` · ${names[x.specialist_id] || ''} rev ${x.revision}` : '');
      else if (x.e === 'llm') { const v = x.event; live.textContent = { model: `LLM ${v.model} (${v.reason})`, queued: '요청 한도로 순서를 기다리는 중', wait: `${v.reason}: ${v.seconds}초 뒤 다시 시도 (HTTP ${v.status || '연결 오류'})`, attempt: `${v.n}번째 요청 중`, fallback: `다른 무료 모델로 전환(${v.code})`, to_dsl: '자연어를 질의로 바꾸는 중' }[v.e] || live.textContent; }
      else if (x.e === 'token') { text += x.t; el.body.textContent = text; msgs.scrollTop = msgs.scrollHeight; }
      else if (x.e === 'final' || x.e === 'disconnected') {
        running = null; sendB.style.display = ''; stopB.style.display = 'none'; live.textContent = '';
        if (x.e === 'final') el.replaceWith(bubble({ role: 'assistant', content: x.content, status: x.status === 'error' ? (x.partial ? 'partial' : 'error') : x.status === 'cancelled' ? 'cancelled' : 'done', meta: x }));
        else { const r = await get(`/api/sessions/${sid}/messages`); fill(msgs, r.items.map(bubble)); }
        msgs.scrollTop = msgs.scrollHeight;
      }
    });
    on(stop);
  }
  const send = guard(async () => {
    const text = input.value.trim();
    if (!text || running) return;
    const r = await post(`/api/sessions/${sid}/messages`, { text });
    input.value = '';
    const el = bubble({ role: 'assistant', content: '', status: 'running' });
    msgs.append(bubble({ role: 'user', content: text }), el); msgs.scrollTop = msgs.scrollHeight;
    const it = sessions.find(x => x.id === sid);
    if (it && it.title === '새 대화') { it.title = text.slice(0, 40); drawList(); }
    follow(r.run_id, el);
  });
  input.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); } });
  fill(pane, opts, msgs, live, h('form', { class: 'row', style: 'flex-wrap:nowrap;align-items:flex-end', onsubmit: e => { e.preventDefault(); send(); } }, input, sendB, stopB));
  await drawOpts();
  const last = d.items[d.items.length - 1];
  if (last && last.status === 'running' && last.meta.request_id) follow(last.meta.request_id, msgs.lastChild);
  msgs.scrollTop = msgs.scrollHeight;
}
