// 사용: node ui.cjs <주소> <토큰> <스크린샷 폴더>
const { chromium } = require('playwright');
const [url, tok, out, key] = process.argv.slice(2);
const must = (c, m) => { if (!c) throw new Error('실패: ' + m); console.log('ok', m); };
(async () => {
  const b = await chromium.launch(), ctx = await b.newContext({ viewport: { width: 1360, height: 900 }, deviceScaleFactor: 1 }), p = await ctx.newPage(), errs = [];
  p.on('pageerror', e => errs.push('pageerror ' + e.message));
  p.on('console', m => { if (m.type() === 'error') errs.push('console ' + m.text()); });
  const shot = n => p.screenshot({ path: `${out}/${n}.png` });
  const go = async h => { await p.goto(url + '/' + h); await p.waitForFunction(() => !document.querySelector('main')?.textContent.includes('불러오는 중')); await p.waitForTimeout(150); };
  await p.goto(url);
  await p.fill('input[type=password]', 'wrong-token-000000'); await p.keyboard.press('Enter');
  await p.waitForSelector('.note.bad'); must(true, '잘못된 토큰 거부');
  errs.length = 0;
  await p.fill('input[type=password]', tok); await p.keyboard.press('Enter');
  await p.waitForSelector('nav.side'); must(true, '로그인');
  await p.click('text=새 대화'); await p.waitForSelector('textarea');
  await p.fill('textarea', '2x+3=7 풀어줘'); await p.keyboard.press('Enter');
  await p.waitForFunction(() => [...document.querySelectorAll('.msg.assistant .body')].some(e => e.textContent === 'x = 2')); must(true, '대화: 학습 모델 단독');
  must((await p.textContent('.msg.assistant .meta')).includes('LLM 호출 0회'), '호출 수 표시');
  await p.click('text=증명·근거 보기'); await shot('chat');
  await p.selectOption('.opts select >> nth=0', 'llm_only'); await p.waitForTimeout(300);
  await p.fill('textarea', '안녕 반가워'); await p.keyboard.press('Enter');
  await p.waitForFunction(() => document.querySelectorAll('.msg.assistant .meta').length === 2); must((await p.locator('.msg.assistant .body').last().textContent()).includes('안녕'), '대화: LLM 스트리밍');
  // AI 공급자: 종류 선택 → 입력 → 연결 시험 → 등록 → 유료 경고 → 채팅 → 근거 등록 → 역할
  await go('#/providers'); must(await p.locator('[data-provider=nvidia]').count() === 1, '공급자 목록');
  await p.click('text=공급자 추가'); await p.waitForSelector('dialog [data-kind]'); await shot('provider-kinds');
  await p.click('dialog [data-kind=openai-compatible]'); await p.waitForSelector('dialog [data-f=base_url]');
  await p.fill('dialog input >> nth=0', '웹에서 등록'); await p.fill('dialog input >> nth=1', 'web-local');
  await p.fill('dialog [data-f=base_url]', 'http://fake-openai:8098/v1'); await p.fill('dialog [data-f=api_key]', 'wrong-key-0000');
  await p.click('dialog >> text=연결 시험'); await p.waitForSelector('dialog .note.bad'); must((await p.textContent('dialog .note.bad')).includes('https'), '로컬 허용 없이는 http 거부');
  await p.check('dialog [data-f=allow_local]'); await p.click('dialog >> text=연결 시험'); await p.waitForFunction(() => document.querySelector('dialog .note.bad')?.textContent.includes('401')); must(true, '틀린 키 사유 표시'); await shot('provider-fail');
  await p.fill('dialog [data-f=api_key]', key); await p.click('dialog >> text=연결 시험'); await p.waitForFunction(() => document.querySelector('dialog .note')?.textContent.includes('연결 성공')); await shot('provider-ok');
  await p.locator('dialog button.primary').click(); await p.waitForSelector('[data-provider=web-local]'); must(!(await p.content()).includes(key) && (await p.textContent('[data-provider=web-local]')).includes('••••5521'), '등록 후 키는 끝 4자리만');
  await p.waitForTimeout(400); await shot('providers');
  errs.length = 0; // 일부러 만든 실패 응답(4xx)의 콘솔 기록
  await go('#/chat'); await p.selectOption('.opts select >> nth=3', 'web-local::qwen-local'); await p.waitForSelector('dialog >> text=요금이 나올 수 있습니다'); await shot('paid-warning');
  await p.click('dialog >> text=유료일 수 있음을 확인하고 사용'); await p.waitForFunction(() => !document.querySelector('dialog')); await p.waitForTimeout(300);
  must(await p.locator('.opts select >> nth=3').inputValue() === 'web-local::qwen-local', '무료 미확인 모델은 확인 뒤 선택');
  await p.fill('textarea', '새 공급자 확인'); await p.keyboard.press('Enter');
  await p.waitForFunction(() => document.querySelectorAll('.msg.assistant .meta').length === 3); must((await p.locator('.msg.assistant .body').last().textContent()).includes('qwen-local'), '등록한 공급자로 대화');
  await go('#/providers/web-local'); await p.locator('main table tr', { hasText: 'llama-local' }).locator('text=근거 등록').click(); await p.fill('dialog input >> nth=0', 'https://example.invalid/free'); await p.fill('dialog input >> nth=1', '시험'); await p.locator('dialog button.primary').click();
  await p.waitForFunction(() => [...document.querySelectorAll('main table tr')].some(r => r.textContent.includes('llama-local') && r.textContent.includes('무료 확인'))); must(true, '모델 근거 등록');
  await p.selectOption('[data-role=chat]', 'web-local::llama-local'); await p.click('text=역할 저장'); await p.waitForSelector('.toast >> text=저장했습니다'); await go('#/providers'); must(await p.locator('[data-role=chat]').inputValue() === 'web-local::llama-local', '역할 배정 유지');
  await p.selectOption('[data-role=chat]', 'auto'); await p.click('text=역할 저장'); await p.waitForTimeout(300);
  await go('#/models'); must(await p.locator('main .card').count() >= 3, '모델 목록'); await shot('models');
  await p.click('text=새 모델'); await p.waitForSelector('dialog');
  await p.fill('dialog input >> nth=0', '화면 시험 모델'); await p.fill('dialog textarea', '너는 C# 코딩에 특화된 모델이다'); await shot('create');
  await p.click('dialog >> text=만들기 >> nth=-1'); await p.waitForFunction(() => location.hash.startsWith('#/models/sp_')); await p.waitForSelector('text=화면 시험 모델'); must(true, '자연어 목표로 모델 만들기');
  await go('#/models'); await p.click('main .card h2 a:has-text("지속")'); await p.waitForSelector('.tabs');
  const base = '#/models/' + (await p.evaluate(() => location.hash)).split('/')[2];
  for (const t of ['overview', 'curriculum', 'learning', 'knowledge', 'points', 'metrics', 'storage', 'lineage']) { await go(`${base}/${t}`); await p.waitForTimeout(400); must(!(await p.locator('main > div > .note.bad').count()), '모델 탭 ' + t); await shot('model-' + t); }
  await go(base + '/knowledge'); await p.click('tr.click >> nth=0'); await p.waitForSelector('dialog >> text=검증 증거'); must(true, '지식 상세'); await shot('record'); await p.click('dialog >> text=닫기');
  await go(base + '/points'); await p.locator('table').last().locator('button').last().click(); await p.waitForSelector('dialog >> text=복원 미리보기'); must(true, '복원 미리보기'); await shot('restore'); await p.click('dialog >> text=닫기');
  for (const t of ['learning', 'engines', 'compare', 'providers', 'monitor']) { await go('#/' + t); await p.waitForTimeout(500); must(!(await p.locator('main > div > .note.bad').count()), '화면 ' + t); await shot(t); }
  await go('#/compare'); await p.selectOption('main select >> nth=0', { index: 0 }); await p.selectOption('main select >> nth=1', { index: 2 }); await p.click('text=병합 미리보기'); await p.waitForSelector('dialog >> text=예상 용량'); await shot('merge'); must(true, '병합 미리보기'); await p.click('dialog >> text=닫기');
  for (const t of ['approvals', 'modules', 'compute', 'datasets', 'settings', 'benchmarks', 'keys', 'backups', 'audit']) { await go('#/system/' + t); must(!(await p.locator('main .note.bad').count()), '관리 ' + t); await shot('sys-' + t); }
  await p.setViewportSize({ width: 390, height: 800 });
  for (const t of ['#/chat', '#/providers', '#/models', base + '/curriculum', '#/monitor']) { await go(t); const w = await p.evaluate(() => document.documentElement.scrollWidth); must(w <= 391, `좁은 화면 넘침 없음 ${t} (${w})`); await shot('m-' + t.replace(/\W+/g, '-')); }
  await p.emulateMedia({ colorScheme: 'dark' }); await p.setViewportSize({ width: 1360, height: 900 }); await go(base + '/metrics'); await shot('dark');
  must(!errs.length, '콘솔 오류 없음 ' + errs.join(' | '));
  await b.close();
})().catch(e => { console.error(e.message); process.exit(1); });
