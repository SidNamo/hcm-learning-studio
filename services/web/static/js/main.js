import { h, fill, get, token, state, toast, guard, btn } from './lib.js';
import chat from './chat.js';
import { models, model } from './models.js';
import providers from './providers.js';
import { learning, engines, compare, monitor, system } from './admin.js';

const PAGES = [['chat', '대화', chat], ['models', '전문 모델', models], ['learning', '학습 현황', learning], ['engines', '엔진·협력', engines], ['compare', '비교·병합·이동', compare], ['providers', 'AI 공급자', providers], ['monitor', '모니터링', monitor], ['system', '시스템 관리', system]];
const app = document.getElementById('app');
let cleanup = [];

function login(msg) {
  const i = h('input', { type: 'password', autocomplete: 'off', required: true, 'aria-label': '접근 토큰' });
  fill(app, h('form', { class: 'login card', onsubmit: async e => { e.preventDefault(); token.set(i.value.trim()); boot(); } }, h('h1', null, 'HCM Studio'), h('p', null, '접근 토큰을 입력하세요. 관리자 토큰은 설치한 컴퓨터의 HCM Studio 폴더에서 이 명령으로 볼 수 있습니다.'),
    h('pre', null, 'docker compose exec core hcm admin-token'),
    msg ? h('p', { class: 'note bad' }, msg) : null, i, h('div', { class: 'row end', style: 'margin-top:12px' }, h('button', { class: 'primary' }, '들어가기')), h('p', { class: 'small muted' }, '토큰은 이 탭의 세션 저장소에만 두고, 탭을 닫으면 지워집니다.')));
  i.focus();
}
async function boot() {
  if (!token.get()) return login();
  try { state.me = await get('/api/me'); state.tz = state.me.display_tz; } catch (e) { token.clear(); return login(e.message); }
  const main = h('main');
  const nav = h('nav', { class: 'side', 'aria-label': '주 메뉴' }, h('div', { class: 'brand' }, h('img', { src: '/icon.svg', width: 26, height: 26, alt: '' }), 'HCM Studio', h('button', { class: 'menu sm', onclick: () => nav.classList.toggle('open') }, '메뉴')),
    h('div', { class: 'links' }, PAGES.map(([k, l]) => h('a', { href: '#/' + k, 'data-k': k }, l)), h('div', { class: 'who' }, state.me.name, h('br'), { admin: '관리자', user: '사용자', readonly: '조회 전용' }[state.me.role], ' · v' + state.me.version, h('br'), btn('나가기', () => { token.clear(); location.reload(); }, 'sm'))));
  fill(app, h('div', { class: 'shell' }, nav, main));
  const go = guard(async () => {
    cleanup.forEach(f => f()); cleanup = [];
    const [k, ...rest] = (location.hash.slice(2) || 'chat').replace(/^llm$/, 'providers').split('/').map(decodeURIComponent);
    const p = PAGES.find(x => x[0] === k) || PAGES[0];
    nav.classList.remove('open');
    nav.querySelectorAll('a').forEach(a => { a.classList.toggle('on', a.dataset.k === p[0]); a.dataset.k === p[0] ? a.setAttribute('aria-current', 'page') : a.removeAttribute('aria-current'); });
    const box = h('div', null, h('p', { class: 'muted' }, '불러오는 중…'));
    fill(main, box);
    const on = f => cleanup.push(f);
    try { await (p[0] === 'models' && rest[0] ? model : p[2])(box, rest, on); } catch (e) { fill(box, h('p', { class: 'note bad' }, e.message)); }
  });
  window.onhashchange = go;
  go();
}
window.addEventListener('unhandledrejection', e => { if (e.reason && e.reason.name !== 'AbortError') toast(e.reason.message || '오류', true); });
boot();
