// 작은 SVG 선 그래프: 축 하나, 십자선·툴팁, 표 보기. 실제 점만 그린다.
import { h, add, table, state } from './lib.js';
const NS = 'http://www.w3.org/2000/svg';
const s = (t, a, ...k) => { const e = document.createElementNS(NS, t); for (const [x, v] of Object.entries(a || {})) e.setAttribute(x, v); return add(e, k); };
const day = t => new Intl.DateTimeFormat('ko-KR', { timeZone: state.tz, month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false }).format(new Date(t));
function ticks(lo, hi) { const r = (hi - lo) / 3 || 1, m = 10 ** Math.floor(Math.log10(r)), st = [1, 2, 5, 10].map(x => x * m).find(x => x >= r) || r; const o = []; for (let v = Math.ceil(lo / st) * st; v <= hi + st * 1e-9; v += st) o.push(+v.toPrecision(12)); return o; }

// series: [{name, points:[{t, v, note}]}] (최대 3개)
export function line(title, series, { fmt = String, min, max, height = 170 } = {}) {
  series = series.filter(x => x.points.length).slice(0, 3);
  const all = series.flatMap(x => x.points);
  if (!all.length) return h('div', null, h('h3', null, title), h('p', { class: 'muted small' }, '아직 측정값이 없습니다'));
  const W = 360, H = height, L = 58, R = 14, T = 10, B = 24;
  const X = all.map(p => +new Date(p.t)), Y = all.map(p => p.v);
  const x0 = Math.min(...X), x1 = Math.max(...X);
  let y0 = min ?? Math.min(...Y), y1 = max ?? Math.max(...Y);
  if (y0 === y1) { y0 = min ?? Math.min(0, y0); y1 = y1 === y0 ? y0 + 1 : y1; }
  const px = t => x1 === x0 ? (L + W - R) / 2 : L + (t - x0) / (x1 - x0) * (W - L - R), py = v => H - B - (v - y0) / (y1 - y0) * (H - T - B);
  const svg = s('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': title });
  for (const v of ticks(y0, y1)) add(svg, [s('line', { x1: L, x2: W - R, y1: py(v), y2: py(v), stroke: 'var(--line)' }), s('text', { x: L - 6, y: py(v) + 4, 'text-anchor': 'end' }, fmt(v))]);
  add(svg, [s('text', { x: L, y: H - 6 }, day(x0)), x1 > x0 ? s('text', { x: W - R, y: H - 6, 'text-anchor': 'end' }, day(x1)) : null]);
  series.forEach((q, i) => {
    const c = `var(--series-${i + 1})`, pts = q.points.map(p => [px(+new Date(p.t)), py(p.v)]);
    if (pts.length > 1) svg.append(s('polyline', { points: pts.map(p => p.join()).join(' '), fill: 'none', stroke: c, 'stroke-width': 2, 'stroke-linejoin': 'round' }));
    if (pts.length <= 40) pts.forEach(p => svg.append(s('circle', { cx: p[0], cy: p[1], r: 4, fill: c, stroke: 'var(--surface-1)', 'stroke-width': 2 })));
  });
  const cross = s('line', { y1: T, y2: H - B, stroke: 'var(--text-secondary)', 'stroke-dasharray': '3 3', visibility: 'hidden' });
  svg.append(cross);
  const tip = h('div', { class: 'tip' }), box = h('div', { class: 'chart', tabindex: 0 }, svg, tip);
  const times = [...new Set(X)].sort((a, b) => a - b);
  let cur = times.length - 1;
  const show = i => {
    cur = i; const t = times[i], r = svg.getBoundingClientRect(), k = r.width / W;
    cross.setAttribute('x1', px(t)); cross.setAttribute('x2', px(t)); cross.setAttribute('visibility', 'visible');
    tip.replaceChildren(h('div', { class: 'muted' }, day(t)), ...series.flatMap((q, n) => q.points.filter(p => +new Date(p.t) === t).map(p => h('div', null, h('i', { style: `display:inline-block;width:12px;height:3px;margin-right:6px;vertical-align:middle;background:var(--series-${n + 1})` }), h('b', null, fmt(p.v)), series.length > 1 ? ' ' + q.name : '', p.note ? ' · ' + p.note : ''))));
    tip.style.display = 'block';
    const x = px(t) * k; tip.style.left = Math.max(0, Math.min(x + 10, r.width - tip.offsetWidth)) + 'px'; tip.style.top = '4px';
  };
  const hide = () => { tip.style.display = 'none'; cross.setAttribute('visibility', 'hidden'); };
  box.addEventListener('pointermove', e => { const r = svg.getBoundingClientRect(), x = (e.clientX - r.left) / r.width * W; let b = 0; times.forEach((t, i) => { if (Math.abs(px(t) - x) < Math.abs(px(times[b]) - x)) b = i; }); show(b); });
  box.addEventListener('pointerleave', hide); box.addEventListener('focus', () => show(cur)); box.addEventListener('blur', hide);
  box.addEventListener('keydown', e => { const d = { ArrowLeft: -1, ArrowRight: 1 }[e.key]; if (d) { e.preventDefault(); show(Math.max(0, Math.min(times.length - 1, cur + d))); } });
  return h('div', null, h('h3', null, title), series.length > 1 ? h('div', { class: 'legend' }, series.map((q, i) => h('span', null, h('i', { style: `background:var(--series-${i + 1})` }), q.name))) : null, box,
    h('details', null, h('summary', null, '표로 보기'), table([{ t: '시각', f: r => day(r.t) }, ...(series.length > 1 ? [{ t: '계열', f: r => r.n }] : []), { t: '값', n: 1, f: r => fmt(r.v) }], series.flatMap(q => q.points.map(p => ({ ...p, n: q.name }))).slice(-100))));
}
