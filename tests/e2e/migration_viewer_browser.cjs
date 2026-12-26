// Run with node --test. Provide playwright through NODE_PATH and optionally CHROME_PATH.
const assert = require('node:assert/strict');
const {after, before, test} = require('node:test');
const path = require('node:path');
const {chromium} = require('playwright');

const origin = 'http://localhost:18091';
const assets = path.join(__dirname, '../../server/memory_viewer_static');
const time = 1700000000;
let browser;
before(async () => { browser = await chromium.launch({executablePath:process.env.CHROME_PATH}); });
after(async () => { await browser?.close(); });

async function viewer(t, api, options = {}) {
  const context = await browser.newContext(options);
  t.after(() => context.close());
  const page = await context.newPage();
  await page.route(origin + '/**', async route => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname.startsWith('/api/v1/migration/'))
      return api(route, pathname.slice('/api/v1/migration/'.length));
    const file = path.basename(pathname);
    if (file === 'migration' || /\.(js|css)$/.test(file))
      return route.fulfill({path:path.join(assets, file === 'migration' ? 'online-migration.html' : file)});
    return route.fulfill({status:404});
  });
  await page.goto(origin + '/memory-viewer/migration');
  return page;
}
function status(jobs, maintenance = null) {
  return {storage:'sql',vector:'none',jobs,maintenance};
}
const preflight = {id:'plan',kind:'preflight',status:'succeeded',phase:'complete',created_at:time,
  updated_at:time+12,archive_name:'team.tar.gz',result:{artifact_id:'artifact',counts:{new:8,unchanged:2,conflicts:3}}};
const invalid = {id:'invalid',kind:'preflight',status:'failed',phase:'validating',created_at:time-60,
  archive_name:'broken.tar.gz',error:'internal.call:42\nInvalidArchive: invalid archive',
  error_action:'replace_archive',error_hint:'迁移包无法读取或校验未通过，请重新选择文件。'};

test('returning to a preview rechecks the target before allowing import', async t => {
  let latest = 0;
  let release;
  const held = new Promise(resolve => { release = resolve; });
  t.after(() => release());
  const page = await viewer(t, async (route, endpoint) => {
    assert.equal(route.request().method(), 'GET');
    if (endpoint === 'jobs/plan') return route.fulfill({json:preflight});
    assert.equal(endpoint, 'status');
    if (latest) await held;
    return route.fulfill({json:{...status([preflight]),latest_successful_import_at:latest}});
  });
  await page.getByRole('button', {name:/预检.*成功/}).click();
  await page.locator('#import:enabled').waitFor();
  latest = time + 1;
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  assert(await page.locator('#import').isDisabled());
  release();
  await page.locator('#upload').filter({hasText:'原预检已过期'}).waitFor({timeout:5000});
  assert(await page.locator('#import').isDisabled());
  assert(await page.getByRole('button', {name:'重新预检'}).isEnabled());
});

const refreshOrders = [
  {manual:false, oldFirst:true}, {manual:false, oldFirst:false},
  {manual:true, oldFirst:true}, {manual:true, oldFirst:false},
];
for (const {manual, oldFirst} of refreshOrders) test('only the latest return can validate the preview / manual=' + manual + ' / old first=' + oldFirst, {timeout:10000}, async t => {
  let capture;
  const page = await viewer(t, (route, endpoint) => {
    assert.equal(route.request().method(), 'GET');
    if (endpoint === 'jobs/plan') return route.fulfill({json:preflight});
    assert.equal(endpoint, 'status');
    if (capture) return capture(route);
    return route.fulfill({json:status([preflight])});
  });
  await page.getByRole('button', {name:/预检.*成功/}).click();
  await page.locator('#import:enabled').waitFor();
  async function captureStatus(action) {
    const intercepted = new Promise(resolve => { capture = resolve; });
    await action();
    return intercepted;
  }
  const returnToPage = () => page.evaluate(() => window.dispatchEvent(new Event('focus')));
  const submit = page.locator('#import');
  if (manual) {
    const failed = await captureStatus(returnToPage);
    await failed.fulfill({status:503,json:{error:'状态暂不可用'}});
    await page.locator('#error').filter({hasText:'状态暂不可用'}).waitFor();
    assert(await submit.isDisabled());
  }
  const older = await captureStatus(manual ? () => page.locator('#retry-status').click() : returnToPage);
  const latest = await captureStatus(returnToPage);
  assert(await submit.isDisabled());
  for (const route of oldFirst ? [older, latest] : [latest, older]) {
    const response = page.waitForResponse(r => r.request() === route.request());
    const snapshot = {...status([preflight]),latest_successful_import_at:route === latest ? time + 1 : 0};
    await route.fulfill({json:snapshot});
    await (await response).finished();
    await page.evaluate(() => new Promise(requestAnimationFrame));
    assert(await submit.isDisabled());
  }
  await page.locator('#upload').filter({hasText:'原预检已过期'}).waitFor();
  assert(await page.getByRole('button', {name:'重新预检'}).isEnabled());
});

test('selected task owns its feedback, confirmation, path and download', async t => {
  const exported = {id:'export-id',kind:'export',status:'succeeded',phase:'complete',created_at:time-30,
    updated_at:time-15,result:{export_path:'/exports/saved.tar.gz'}};
  const jobs = [invalid, preflight, exported];
  let refuseDownload = false;
  const page = await viewer(t, (route, endpoint) => {
    if (endpoint === 'status') return route.fulfill({json:status(jobs)});
    if (endpoint === 'jobs/export-id/download') {
      assert.equal(route.request().method(), 'POST');
      if (refuseDownload) return route.fulfill({status:400,json:{error:'下载失败：包摘要不一致'}});
      return route.fulfill({headers:{'Content-Disposition':'attachment; filename=saved.tar.gz'},body:'test archive'});
    }
    const job = jobs.find(item => endpoint === 'jobs/' + item.id);
    assert.ok(job, endpoint);
    return route.fulfill({json:job});
  }, {permissions:['clipboard-read','clipboard-write']});
  await page.locator('#task-error').filter({hasText:'重新选择文件'}).waitFor();
  const plan = page.getByRole('button',{name:/预检.*成功.*team\.tar\.gz/});
  assert.match(await plan.textContent(), /2023.*耗时 12 秒/);
  await plan.click(); await page.waitForFunction(()=>!document.querySelector('#import').disabled);
  assert.equal(await page.locator('#task-error').textContent(), '');
  const confirmation = new Promise(resolve => page.once('dialog',async dialog => {
    const text = dialog.message(); await dialog.dismiss(); resolve(text);
  }));
  await page.click('#import');
  const text = await confirmation;
  for (const detail of [origin,'team.tar.gz','artifact','新增 8','重复 2','冲突 3','业务读写将暂停'])
    assert.ok(text.includes(detail), detail);
  await page.getByRole('button',{name:/导出.*saved\.tar\.gz/}).click();
  await page.getByRole('button',{name:'复制服务端路径'}).click();
  assert.equal(await page.evaluate(()=>navigator.clipboard.readText()), '/exports/saved.tar.gz');
  const download = page.waitForEvent('download');
  await page.getByRole('button',{name:'下载到本机'}).click();
  assert.equal((await download).suggestedFilename(), 'saved.tar.gz');
  refuseDownload = true;
  await page.getByRole('button',{name:'下载到本机'}).click();
  await page.locator('#task-error').filter({hasText:'包摘要不一致'}).waitFor();
  await plan.click();
  await page.waitForFunction(()=>document.querySelector('#task-context').textContent.includes('team.tar.gz'));
  assert.equal(await page.locator('#task-error').textContent(), '');
  assert.equal(await page.locator('#error').textContent(), '');
  await page.getByRole('button',{name:/预检.*broken\.tar\.gz/}).click();
  await page.locator('#task-error').filter({hasText:'重新选择文件'}).waitFor();
  assert.equal(await page.locator('#download').isVisible(), false);
  assert.equal(await page.locator('#copy-path').isVisible(), false);
  assert.match(await page.locator('#upload').innerText(), /请选择其他迁移包/);
  assert.equal(await page.locator('#import').isDisabled(), true);
});

test('bad upload offers a new file and keeps diagnostic details', async t => {
  let submitted;
  const page = await viewer(t, (route, endpoint) => {
    if (endpoint === 'status') return route.fulfill({json:status(submitted ? [invalid] : [])});
    if (endpoint === 'uploads') return route.fulfill({status:201,json:{artifact_id:'bad',size:3}});
    if (endpoint === 'jobs') {
      submitted = route.request().postDataJSON();
      return route.fulfill({status:202,json:{job_id:invalid.id}});
    }
    assert.equal(endpoint,'jobs/invalid'); return route.fulfill({json:invalid});
  });
  await page.click('#tab-import');
  await page.locator('#file').setInputFiles({name:'broken.tar.gz',mimeType:'application/gzip',buffer:Buffer.from('bad')});
  await page.locator('#task-error').filter({hasText:'重新选择文件'}).waitFor();
  assert.equal(submitted.archive_name,'broken.tar.gz');
  assert.doesNotMatch(await page.locator('#task-error').innerText(), /internal\.call/);
  assert.match(await page.locator('#result').textContent(), /internal\.call/);
  assert.equal(await page.locator('#inspect').isDisabled(), true);
  assert.equal(await page.locator('#file').isEnabled(), true);
  assert.equal(await page.locator('#import').isDisabled(), true);
});

test('mobile recovery prioritizes the gate owner and separates restoration from reopening', async t => {
  let recovering = false, released = false;
  const gate = {id:'original',mode:'import',data_phase:'modifying'};
  const owner = {id:gate.id,kind:'import',status:'failed',phase:'interrupted',maintenance:gate,error:'导入进程中断'};
  const recovery = {id:'recovery',kind:'recover',recover_task:gate.id,phase:'recovering',status:'running'};
  const page = await viewer(t, (route, endpoint) => {
    if (endpoint === 'status') return route.fulfill({json:status(
      released ? [{...recovery,status:'succeeded'}] : [preflight], released ? null : gate)});
    if (endpoint === 'jobs/original') return route.fulfill({json:owner});
    if (endpoint === 'jobs') {
      assert.equal(route.request().postDataJSON().recover_task,gate.id); recovering = true;
      return route.fulfill({status:202,json:{job_id:'recovery'}});
    }
    assert.equal(endpoint,'jobs/recovery');
    return route.fulfill({json:released ? {...recovery,status:'succeeded',result:{outcome:'restored'}} :
      {...recovery,maintenance:{...gate,data_phase:'restored'}}});
  }, {viewport:{width:390,height:844}});
  await page.locator('#phase').filter({hasText:'进程中断'}).waitFor();
  const button = page.getByRole('button',{name:'恢复维护任务'});
  const bounds = await button.boundingBox();
  assert.ok(bounds && bounds.y >= 0 && bounds.y+bounds.height < 844);
  assert.match(await page.locator('#connection').innerText(), /业务读写已暂停/);
  page.once('dialog',dialog=>dialog.accept());
  await button.click();
  await page.locator('#connection').filter({hasText:'原数据已恢复，仍在维护中'}).waitFor();
  assert.equal(recovering,true);
  assert.doesNotMatch(await page.locator('#connection').innerText(),/业务已开放/);
  released = true;
  await page.locator('#connection').filter({hasText:'业务已开放'}).waitFor();
  assert.equal(await button.isVisible(),false);
});

test('failed recovery keeps its report while the original import still owns maintenance', async t => {
  const gate = {id:'original', mode:'import', data_phase:'modifying'};
  const owner = {id:gate.id, kind:'import', status:'failed', phase:'interrupted',
    maintenance:gate, error:'原导入进程中断'};
  const failure = {id:'recovery', kind:'recover', recover_task:gate.id, status:'failed',
    phase:'recovering', error:'备份目录无法读取'};
  let submitted = false;
  const page = await viewer(t, (route, endpoint) => {
    if (endpoint === 'status') return route.fulfill({json:status(submitted ? [failure] : [preflight], gate)});
    if (endpoint === 'jobs/original') return route.fulfill({json:owner});
    if (endpoint === 'jobs') {
      assert.equal(route.request().postDataJSON().recover_task, gate.id);
      submitted = true;
      return route.fulfill({status:202, json:{job_id:failure.id}});
    }
    assert.equal(endpoint, 'jobs/recovery');
    return route.fulfill({json:failure});
  });
  const recover = page.getByRole('button', {name:'恢复维护任务'});
  await recover.waitFor();
  page.once('dialog', dialog => dialog.accept());
  await recover.click();
  await page.getByRole('button', {name:/恢复.*失败/}).waitFor();
  assert.equal(await page.locator('#task-error').textContent(), failure.error);
  assert.equal(await page.locator('#result').textContent(), failure.error);
  assert.match(await page.locator('#connection').textContent(), /业务读写已暂停/);
  assert.equal(await recover.isEnabled(), true);
});

test('draining diagnostics update during polling and disappear when draining ends', async t => {
  const job = {id:'import-job',kind:'import',status:'running',phase:'draining'};
  const maintenance = {id:job.id,mode:'import',phase:'drain',data_phase:'planning',drain:{
    pending_participants:[{id:'observer',pid:42}],pending_writes:2,elapsed_seconds:8,
  }};
  const page = await viewer(t, (route, endpoint) => {
    if (endpoint === 'status') return route.fulfill({json:status([job], maintenance)});
    assert.equal(endpoint, 'jobs/' + job.id);
    return route.fulfill({json:{...job,maintenance}});
  });
  const diagnostics = page.locator('#drain-diagnostics');
  const announce = page.locator('#drain-status');
  const details = page.getByText('排空等待详情', {exact:true});
  await details.waitFor();
  assert.equal(await diagnostics.isVisible(), false);
  assert.equal(await announce.textContent(), '');
  await details.focus();
  await details.press('Enter');
  await diagnostics.filter({hasText:'已等待 8 秒 · 待处理写入登记 2 条 · 未确认参与者：observer（PID 42）'}).waitFor();
  await announce.filter({hasText:'待处理写入登记 2 条'}).waitFor({state:'attached'});
  await announce.evaluate(node => {
    window.drainAnnouncements = 0;
    new MutationObserver(() => { window.drainAnnouncements++; }).observe(node, {childList:true});
  });
  maintenance.drain.elapsed_seconds = 9;
  await diagnostics.filter({hasText:'已等待 9 秒'}).waitFor();
  assert.equal(await page.evaluate(() => window.drainAnnouncements), 0);
  await details.press('Enter');
  assert.equal(await diagnostics.isVisible(), false);
  await page.waitForFunction(() => !document.querySelector('#drain-status').textContent);
  const afterClosing = await page.evaluate(() => window.drainAnnouncements);
  maintenance.drain = {pending_participants:[],pending_writes:1,elapsed_seconds:10};
  await diagnostics.filter({hasText:'已等待 10 秒 · 待处理写入登记 1 条 · 未确认参与者：无'}).waitFor({state:'attached'});
  assert.equal(await page.evaluate(() => window.drainAnnouncements), afterClosing);
  await details.press('Enter');
  await announce.filter({hasText:'待处理写入登记 1 条'}).waitFor({state:'attached'});
  assert.equal(await page.evaluate(() => document.activeElement.tagName), 'SUMMARY');
  delete maintenance.drain;
  job.phase = 'backing_up';
  await details.waitFor({state:'hidden'});
  assert.equal(await page.evaluate(() => document.activeElement.id), 'progress-heading');
});

for (const action of ['import', 'skipped']) {
  test(`shared spaces are visible in preflight, confirmation and result when action is ${action}`, async t => {
    const skipped = action === 'skipped';
    const selection = {action, spaces:2, reason:skipped ? 'target_source_authority_changed' : null};
    const result = {shared_spaces:selection, shared_space_reason:skipped ? {zh:'目标授权主体权限已变化'} : undefined};
    const plan = {...preflight, result:{...preflight.result, ...result}};
    const imported = {id:'shared-import',kind:'import',status:'succeeded',phase:'complete',
      created_at:time+1,result};
    let submitted = false;
    const page = await viewer(t, (route, endpoint) => {
      if (endpoint === 'status') return route.fulfill({json:status(submitted ? [imported, plan] : [plan])});
      if (endpoint === 'jobs/plan') return route.fulfill({json:plan});
      if (endpoint === 'jobs/shared-import') return route.fulfill({json:imported});
      assert.equal(endpoint, 'jobs');
      assert.equal(route.request().postDataJSON().preflight_id, plan.id);
      submitted = true;
      return route.fulfill({status:202,json:{job_id:imported.id}});
    });
    await page.getByRole('button',{name:/预检.*成功.*team\.tar\.gz/}).click();
    await page.waitForFunction(() => !document.querySelector('#import').disabled);
    const planned = skipped ? '将整批跳过 2 个共享空间（目标授权主体权限已变化）' : '将迁入 2 个共享空间';
    assert.ok((await page.locator('#plan-summary').innerText()).includes(planned));
    const dialog = page.waitForEvent('dialog');
    const clicking = page.click('#import');
    const confirmation = await dialog;
    assert.ok(confirmation.message().includes(planned));
    await confirmation.accept();
    await clicking;
    const completed = skipped ? '已整批跳过 2 个共享空间（目标授权主体权限已变化）' : '已迁入 2 个共享空间';
    await page.locator('#result-summary').filter({hasText:completed}).waitFor();
    await page.getByRole('button',{name:/导入.*成功/}).click();
    await page.locator('#result-summary').filter({hasText:completed}).waitFor();
  });
}

test('target index mismatch offers rechecking the retained archive', async t => {
  const hint = '目标向量索引与正文数据不一致。若仍在构建，等待完成后重新预检；若已完成仍报错，修复目标向量索引后重新预检。';
  const failed = {...invalid, id:'index-mismatch', artifact_id:'keep-package', archive_name:'usable.tar.gz',
    error_action:undefined, error_hint:hint, error:'VectorProjectionMismatch: index record count differs from canonical data'};
  const page = await viewer(t, (route, endpoint) => {
    if (endpoint === 'status') return route.fulfill({json:status([failed])});
    assert.equal(endpoint, 'jobs/' + failed.id);
    return route.fulfill({json:failed});
  });
  await page.getByRole('button',{name:/预检.*失败.*usable\.tar\.gz/}).click();
  await page.locator('#task-error').filter({hasText:hint}).waitFor();
  await page.click('#tab-import');
  assert.match(await page.locator('#upload').innerText(), /keep-package.*已保留/);
  assert.equal(await page.getByRole('button',{name:'重新预检'}).isEnabled(), true);
  assert.equal(await page.locator('#import').isDisabled(), true);
  assert.match(await page.locator('#result').textContent(), /VectorProjectionMismatch/);
});
