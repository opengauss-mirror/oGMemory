// Run with node --test. Provide playwright through NODE_PATH and optionally CHROME_PATH.
const assert = require('node:assert/strict');
const {after, before, test} = require('node:test');
const path = require('node:path');
const {chromium} = require('playwright');

const origin = 'http://localhost:18091';
const assets = path.join(__dirname, '../../server/memory_viewer_static');
const time = 1700000000;
const requestTimeout = 10_000;
let browser;
before(async () => { browser = await chromium.launch({executablePath:process.env.CHROME_PATH}); });
after(async () => { await browser?.close(); });

async function viewer(t, api, options = {}, start = '/memory-viewer/migration?embedded=1') {
  const context = await browser.newContext(options);
  t.after(() => context.close());
  const page = await context.newPage();
  await page.route(origin + '/**', async route => {
    const url = new URL(route.request().url());
    if (url.pathname.startsWith('/api/v1/migration/'))
      return api(route, url.pathname.slice('/api/v1/migration/'.length));
    if (url.pathname === '/management/spaces')
      return route.fulfill({json:{items:[]}});
    if (url.pathname.startsWith('/api/'))
      return route.fulfill({json:{account_id:'test',user_id:'tester',agents:[]}});
    let file = path.basename(url.pathname);
    if (url.pathname === '/memory-viewer/migration' && url.searchParams.get('embedded') === '1')
      file = 'online-migration.html';
    else if (['/memory-viewer/', '/memory-viewer/migration'].includes(url.pathname))
      file = 'index.html';
    else if (!/^\/memory-viewer\/[^/]+\.(js|css)$/.test(url.pathname))
      return route.fulfill({status:404});
    return route.fulfill({path:path.join(assets, file)});
  });
  await page.goto(origin + start);
  return page;
}

function pausedMigration(t, id, kind = 'import', targetReady = true) {
  let release, completed = false;
  const held = new Promise(resolve => { release = resolve; });
  t.after(() => release());
  const running = {id,kind,status:'running',phase:'merging',created_at:time};
  const complete = {...running,status:'succeeded',phase:'complete',updated_at:time+1,result:{},target_ready:targetReady};
  const endpoint = 'jobs/' + id;
  return {
    get completed() { return completed; },
    release,
    async api(route, requestedEndpoint) {
      if (requestedEndpoint === 'status') return route.fulfill({json:status([completed ? complete : running])});
      assert.equal(requestedEndpoint, endpoint);
      await held;
      completed = true;
      return route.fulfill({json:complete});
    },
    async open(page) {
      await Promise.all([
        page.waitForRequest(request => request.method() === 'GET'
          && new URL(request.url()).pathname === '/api/v1/migration/' + endpoint, {timeout:requestTimeout}),
        page.getByRole('link', {name:'导入导出'}).click(),
      ]);
    },
  };
}

// Arm only after the previous view has rendered, immediately before its refresh.
// The intercepted request, not its ordinal or path alone, identifies the held response.
async function pauseNextRequest(t, page, matchUrl, reply) {
  let release, capture;
  const held = new Promise(resolve => { release = resolve; });
  const captured = new Promise(resolve => { capture = resolve; });
  t.after(() => release());
  await page.route(matchUrl, async route => {
    capture(route.request());
    await held;
    return reply(route);
  }, {times:1});
  return {
    release,
    async captureDuring(action) {
      let timer;
      const timeout = new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('Timed out waiting for paused request')), requestTimeout);
      });
      try {
        const [request] = await Promise.all([Promise.race([captured, timeout]), action()]);
        assert.equal(request.method(), 'GET');
        return request;
      } finally {
        clearTimeout(timer);
      }
    },
    async releaseAndWait(request) {
      const response = page.waitForResponse(response => response.request() === request, {timeout:requestTimeout});
      release();
      await (await response).finished();
    },
  };
}

async function submitRootLogin(page, panel) {
  await panel.locator('#root-key').fill('root-key');
  await Promise.all([
    page.waitForRequest(request => request.method() === 'GET'
      && new URL(request.url()).pathname === '/api/v1/migration/status'
      && request.headers()['x-api-key'] === 'root-key', {timeout:requestTimeout}),
    panel.getByRole('button', {name:'连接当前实例'}).click(),
  ]);
}

test('migration keeps the live viewer sidebar and supports history navigation', async t => {
  const page = await viewer(t, route => route.fulfill({json:status([])}), {}, '/memory-viewer/');
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const sidebar = page.locator('.app-sidebar');
  const link = sidebar.getByRole('link', {name:'导入导出'});
  const frame = page.frameLocator('#migration-frame');
  await page.locator('.sidebar-connection.online').waitFor();
  await sidebar.evaluate(element => { element.dataset.testMarker = 'original'; });
  await page.getByRole('button', {name:'收起侧栏'}).click();
  const width = (await sidebar.boundingBox()).width;
  await link.click();
  await page.waitForURL('**/memory-viewer/#migration');
  await frame.getByRole('tab', {name:'导出记忆'}).waitFor();
  assert.equal(await sidebar.getAttribute('data-test-marker'), 'original');
  assert.equal((await sidebar.boundingBox()).width, width);
  assert.equal(await link.getAttribute('aria-current'), 'page');
  await page.locator('#theme-button').click();
  await frame.locator('html[data-theme=dark]').waitFor({state:'attached'});
  await page.goBack();
  assert(await page.locator('#memory-view').isVisible());
  await page.goForward();
  await frame.getByRole('tab', {name:'导出记忆'}).waitFor();
  await page.reload();
  await frame.getByRole('tab', {name:'导出记忆'}).waitFor();
  assert.equal(await link.getAttribute('aria-current'), 'page');
  await page.goto(origin + '/memory-viewer/migration');
  await page.waitForURL('**/memory-viewer/#migration');
  await frame.getByRole('tab', {name:'导出记忆'}).waitFor();
  assert.deepEqual(errors, []);
});

test('canceling browser back preserves the migration history entry', async t => {
  const page = await viewer(t, route => route.fulfill({json:status([])}), {}, '/memory-viewer/');
  await page.getByRole('link', {name:'导入导出'}).click();
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  const name = page.getByRole('textbox', {name:'团队空间名称'});
  await name.fill('未保存的空间');
  await page.goBack();
  await page.getByRole('button', {name:'继续编辑'}).click();
  await page.waitForURL('**/memory-viewer/#spaces');
  assert.equal(await name.inputValue(), '未保存的空间');
  await page.goBack();
  assert.equal(new URL(page.url()).hash, '#migration');
  await page.getByRole('button', {name:'放弃更改'}).click();
  await page.frameLocator('#migration-frame').getByRole('tab', {name:'导出记忆'}).waitFor();
  await page.goForward();
  await page.waitForURL('**/memory-viewer/#spaces');
  assert.equal(await name.inputValue(), '');
  await page.goBack();
  await page.waitForURL('**/memory-viewer/#migration');
  await page.goBack();
  await page.waitForURL('**/memory-viewer/#memory');
});

test('canceling consecutive fragment changes restores the original draft entry', async t => {
  const page = await viewer(t, route => route.fulfill({json:status([])}), {}, '/memory-viewer/#spaces');
  const name = page.getByRole('textbox', {name:'团队空间名称'});
  await name.fill('未保存的空间');
  const originalPosition = await page.evaluate(() => history.state.viewerPosition);
  await page.evaluate(() => { location.hash = 'migration'; });
  const dialog = page.getByRole('dialog', {name:'放弃未保存的更改？'});
  await dialog.waitFor();
  await page.evaluate(() => { location.hash = 'dashboard'; });
  await page.waitForFunction(position => history.state?.viewerPosition === position + 2, originalPosition);
  await dialog.getByRole('button', {name:'继续编辑'}).click();
  await page.waitForURL('**/memory-viewer/#spaces');
  assert.equal(await name.inputValue(), '未保存的空间');
  assert.equal(await dialog.count(), 0);
});

test('canceling browser back restores the draft URL after the forward history is replaced', async t => {
  const page = await viewer(t, route => route.fulfill({json:status([])}), {}, '/memory-viewer/#migration');
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  const name = page.getByRole('textbox', {name:'团队空间名称'});
  await name.fill('未保存的空间');
  await page.goBack();
  const dialog = page.getByRole('dialog', {name:'放弃未保存的更改？'});
  await dialog.waitFor();
  await page.evaluate(() => { location.hash = 'dashboard'; });
  await page.waitForFunction(() => location.hash === '#dashboard' && history.state?.viewerPosition === 1);
  await dialog.getByRole('button', {name:'继续编辑'}).click();
  await page.waitForURL('**/memory-viewer/#spaces');
  assert.equal(await name.inputValue(), '未保存的空间');
  await page.goBack();
  await dialog.getByRole('button', {name:'放弃更改'}).click();
  await page.waitForURL('**/memory-viewer/#migration');
});

for (const kind of ['import', 'recover']) {
  test(`the viewer reloads memory after migration ${kind} succeeds`, async t => {
    const migration = pausedMigration(t, 'target-change', kind);
    const page = await viewer(t, migration.api, {}, '/memory-viewer/');
    const tree = page.locator('#hierarchy-tree');
    await tree.getByText('tester', {exact:true}).waitFor();
    await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route => {
      return route.fulfill({json:{account_id:'test',user_id:migration.completed ? 'updated-user' : 'tester',agents:[]}});
    });
    await migration.open(page);
    await page.getByRole('button', {name:'记忆',exact:true}).click();
    migration.release();
    await tree.getByText('updated-user', {exact:true}).waitFor();
    assert.equal(await tree.getByText('tester', {exact:true}).count(), 0);
  });
}

for (const kind of ['import', 'recover']) {
  test('a successful ' + kind + ' invalidates the viewer even when the status refresh fails', async t => {
    const migration = pausedMigration(t, 'status-failure', kind);
    let failStatus = true, refreshedScopes = 0;
    const page = await viewer(t, (route, endpoint) => {
      if (endpoint === 'status' && migration.completed && failStatus)
        return route.fulfill({status:503,json:{error:'状态暂不可用'}});
      return migration.api(route, endpoint);
    }, {}, '/memory-viewer/');
    const tree = page.locator('#hierarchy-tree');
    await tree.getByText('tester', {exact:true}).waitFor();
    await page.evaluate(() => {
      document.body.dataset.migrationNotifications = '0';
      window.addEventListener('message', event => {
        if (event.data?.type === 'memory-migration:target-updated')
          document.body.dataset.migrationNotifications = String(+document.body.dataset.migrationNotifications + 1);
        if (event.data?.type === 'test:status-recovered') document.body.dataset.statusRecovered = 'true';
      });
    });
    await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route => {
      if (migration.completed) refreshedScopes++;
      return route.fulfill({json:{account_id:'test',user_id:migration.completed ? 'updated-user' : 'tester',agents:[]}});
    });
    await migration.open(page);
    await page.getByRole('button', {name:'记忆',exact:true}).click();
    migration.release();
    const panel = page.frameLocator('#migration-frame');
    await panel.locator('#error').getByText('状态暂不可用', {exact:false}).waitFor({state:'attached'});
    await tree.getByText('updated-user', {exact:true}).waitFor({timeout:requestTimeout});
    assert.equal(await tree.getByText('tester', {exact:true}).count(), 0);
    assert.equal(refreshedScopes, 1);

    await page.getByRole('link', {name:'导入导出'}).click();
    failStatus = false;
    await panel.locator('#retry-status').click();
    await panel.locator('#history button').getByText('成功', {exact:false}).waitFor();
    await panel.locator('#history button').evaluate(() => {
      window.parent.postMessage({type:'test:status-recovered'}, location.origin);
    });
    await page.locator('body[data-status-recovered=true]').waitFor({state:'attached'});
    assert.equal(await page.locator('body').getAttribute('data-migration-notifications'), '1');
    assert.equal(refreshedScopes, 1);
  });
}

for (const kind of ['import', 'recover']) {
  test('terminal ' + kind + ' invalidates once and waits for unrelated maintenance to reopen', async t => {
    const migration = pausedMigration(t, 'gate-target', kind, false);
    let gateOpen = false, reads = 0;
    const otherGate = {id:'another-task',mode:'export',phase:'draining'};
    const page = await viewer(t, (route, endpoint) => {
      if (endpoint === 'status' && migration.completed && !gateOpen)
        return route.fulfill({json:status([{id:'gate-target',kind,status:'succeeded',phase:'complete',
          created_at:time,updated_at:time+1,result:{}}], otherGate)});
      return migration.api(route, endpoint);
    }, {}, '/memory-viewer/');
    const tree = page.locator('#hierarchy-tree');
    await tree.getByText('tester', {exact:true}).waitFor();
    await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route => {
      reads++;
      return route.fulfill({json:{account_id:'test',user_id:'updated-user',agents:[]}});
    });
    await page.evaluate(() => {
      document.body.dataset.changes = '0';
      window.addEventListener('message', e => {
        if (e.data?.type === 'memory-migration:target-updated') document.body.dataset.changes = String(+document.body.dataset.changes + 1);
      });
    });
    await migration.open(page);
    await page.getByRole('button', {name:'记忆',exact:true}).click();
    migration.release();
    await page.locator('#directory-refresh-status').getByText('目标业务尚未确认开放', {exact:false}).waitFor();
    assert.equal(await tree.getByText('tester', {exact:true}).count(), 0);
    await page.locator('#refresh-button').click();
    assert.equal(reads, 0);
    gateOpen = true;
    await page.frameLocator('#migration-frame').locator('#retry-status').evaluate(button => button.click());
    await tree.getByText('updated-user', {exact:true}).waitFor();
    assert.equal(reads, 1);
    assert.equal(await page.locator('body').getAttribute('data-changes'), '1');
  });
}

test('a durable import and its final receipt notify the viewer only once', async t => {
  let jobs = [];
  const page = await viewer(t, async (route, endpoint) => {
    assert.equal(endpoint, 'status');
    return route.fulfill({json:{...status(jobs),latest_successful_import_at:time}});
  }, {}, '/memory-viewer/');
  await page.evaluate(() => {
    document.body.dataset.migrationNotifications = '0';
    window.addEventListener('message', event => {
      if (event.data?.type === 'memory-migration:target-updated') {
        document.body.dataset.migrationNotifications = String(+document.body.dataset.migrationNotifications + 1);
      }
      if (event.data?.type === 'test:receipt-rendered') document.body.dataset.receiptRendered = 'true';
    });
  });
  await page.getByRole('link', {name:'导入导出'}).click();
  const panel = page.frameLocator('#migration-frame');
  await page.locator('body[data-migration-notifications="1"]').waitFor({state:'attached'});

  jobs = [{id:'import-receipt',kind:'import',status:'succeeded',phase:'complete',
    created_at:time,updated_at:time+20,result:{}}];
  await panel.locator('#retry-status').click();
  await panel.locator('#history button').waitFor();
  await panel.locator('#history button').evaluate(() => {
    window.parent.postMessage({type:'test:receipt-rendered'}, location.origin);
  });
  await page.locator('body[data-receipt-rendered=true]').waitFor({state:'attached'});
  assert.equal(await page.locator('body').getAttribute('data-migration-notifications'), '1');
});

test('returning from knowledge retries a migration refresh interrupted by that view', async t => {
  let importFinished = false;
  const page = await viewer(t, route => route.fulfill({
    json:{...status([]),latest_successful_import_at:importFinished ? time : 0},
  }), {}, '/memory-viewer/');
  const tree = page.locator('#hierarchy-tree');
  await tree.getByText('tester', {exact:true}).waitFor();
  await page.getByRole('link', {name:'导入导出'}).click();
  const panel = page.frameLocator('#migration-frame');
  await panel.locator('#operations').waitFor();

  let releaseScope;
  const pendingScope = new Promise(resolve => { releaseScope = resolve; });
  t.after(() => releaseScope());
  const isTreeScope = url => url.pathname === '/api/v1/memory-viewer/scope';
  let refreshes = 0;
  await page.route(isTreeScope, async route => {
    refreshes += 1;
    if (refreshes === 1) await pendingScope;
    await route.fulfill({json:{account_id:'test',user_id:'updated-user',agents:[]}});
  });
  await page.route(url => url.pathname === '/api/v1/resources/documents/scope', route =>
    route.fulfill({status:404,json:{code:'KNOWLEDGE_BASE_NOT_CONFIGURED',error:'未配置'}}));
  importFinished = true;
  await Promise.all([
    page.waitForRequest(request => isTreeScope(new URL(request.url())), {timeout:requestTimeout}),
    panel.locator('#retry-status').click(),
  ]);
  await page.locator('.app-sidebar [data-view="knowledge"]').click();
  await page.locator('#knowledge-setup').waitFor();

  const oldResponse = page.waitForResponse(response => isTreeScope(new URL(response.url())), {timeout:requestTimeout});
  releaseScope();
  await oldResponse;
  await page.getByRole('button', {name:'记忆',exact:true}).click();
  await tree.getByText('updated-user', {exact:true}).waitFor();
  assert.equal(await tree.getByText('tester', {exact:true}).count(), 0);
  assert.equal(refreshes, 2);
});

for (const refreshCase of ['scope', 'admin/tree', 'success', 'pending']) {
  test('returning directly to memory handles migration refresh: ' + refreshCase, async t => {
    const admin = refreshCase === 'admin/tree';
    const failed = ['scope', 'admin/tree'].includes(refreshCase);
    let importFinished = false;
    const page = await viewer(t, (route, endpoint) => {
      assert.equal(endpoint, 'status');
      return route.fulfill({json:{...status([]),latest_successful_import_at:importFinished ? time : 0}});
    }, {}, '/memory-viewer/');
    const tree = page.locator('#hierarchy-tree');
    await tree.getByText('tester', {exact:true}).waitFor();

    let scopeReads = 0;
    let adminReads = 0;
    let releaseScope;
    const pendingScope = new Promise(resolve => { releaseScope = resolve; });
    t.after(() => releaseScope());
    const error = {status:503,json:{error:'目录暂不可用'}};
    const scopeUrl = url => url.pathname === '/api/v1/memory-viewer/scope';
    await page.route(scopeUrl, async route => {
      if (importFinished) {
        scopeReads += 1;
        if (refreshCase === 'scope' && scopeReads === 1) return route.fulfill(error);
        if (refreshCase === 'pending' && scopeReads === 1) await pendingScope;
      }
      return route.fulfill({json:{account_id:'test',user_id:importFinished ? 'updated-user' : 'tester',
        agents:[],admin_mode:admin,role:'ROOT'}});
    });
    await page.route(url => url.pathname === '/api/v1/memory-viewer/admin/tree', route => {
      if (importFinished) {
        adminReads += 1;
        if (adminReads === 1) return route.fulfill(error);
      }
      const accounts = [{account_id:'test'}];
      if (!importFinished) accounts.push({account_id:'old-account'});
      return route.fulfill({json:{account_id:'test',accounts,
        users:[{user_id:importFinished ? 'updated-user' : 'tester',agents:[]}],agents:[]}});
    });
    if (admin) {
      await page.locator('#refresh-button').click();
      await tree.getByText('old-account', {exact:true}).waitFor();
    }
    await page.getByRole('link', {name:'导入导出'}).click();
    const panel = page.frameLocator('#migration-frame');
    await panel.locator('#operations').waitFor();
    await page.evaluate(() => {
      document.body.dataset.migrationNotifications = '0';
      window.addEventListener('message', event => {
        if (event.data?.type === 'memory-migration:target-updated') {
          document.body.dataset.migrationNotifications = String(+document.body.dataset.migrationNotifications + 1);
        }
      });
    });

    importFinished = true;
    await Promise.all([
      page.waitForRequest(request => scopeUrl(new URL(request.url())), {timeout:requestTimeout}),
      panel.locator('#retry-status').click(),
    ]);
    if (failed) {
      await tree.locator('.root-error', {hasText:'目录暂不可用'}).waitFor({state:'attached'});
    } else if (refreshCase === 'success') {
      await tree.getByText('updated-user', {exact:true}).waitFor({state:'attached'});
    }
    assert.equal(new URL(page.url()).hash, '#migration');

    await page.getByRole('button', {name:'记忆',exact:true}).click();
    if (refreshCase === 'pending') {
      await tree.getByText('正在刷新目录…', {exact:true}).waitFor();
      assert.equal(await tree.getByText('tester', {exact:true}).count(), 0);
      releaseScope();
    }
    await tree.getByText('updated-user', {exact:true}).waitFor({timeout:requestTimeout});
    assert.equal(await tree.getByText('tester', {exact:true}).count(), 0);
    assert.equal(await tree.getByText('old-account', {exact:true}).count(), 0);
    assert.equal(await tree.locator('.root-error').count(), 0);
    assert.equal(scopeReads, failed ? 2 : 1);
    assert.equal(adminReads, admin ? 2 : 0);
    assert.equal(await page.locator('body').getAttribute('data-migration-notifications'), '1');
  });
}

for (const [view, refreshButton, endpoint, oldSelector, newValue] of [
  ['dashboard', '#refresh-button', '/api/v1/memory-viewer/metrics', '#metrics-today-total', '222'],
  ['monitoring', '#monitoring-refresh', '/api/v1/memory-viewer/monitoring', '#monitoring-summary', 'updated-account'],
  ['tasks', '#tasks-refresh', '/api/v1/memory-viewer/tasks', '#tasks-panel', 'updated-task'],
  ['scenes', '#scenes-refresh', '/api/v1/scenes', '#scenes-list', 'updated-scene'],
  ['scenes', '#refresh-button', '/api/v1/scenes', '#scenes-list', 'updated-scene'],
]) {
  test('migration refresh failure is visible and recoverable: ' + view + ' / ' + refreshButton, async t => {
    let importFinished = false;
    let directoryReads = 0;
    let contentReads = 0;
    let holdNextMetrics = false;
    let releaseMetrics, releaseDirectory, signalMetricsStarted;
    const metricsStarted = new Promise(resolve => { signalMetricsStarted = resolve; });
    const pendingMetrics = new Promise(resolve => { releaseMetrics = resolve; });
    const pendingDirectory = new Promise(resolve => { releaseDirectory = resolve; });
    t.after(() => { releaseMetrics(); releaseDirectory(); });
    const page = await viewer(t, (route, endpoint) => {
      assert.equal(endpoint, 'status');
      return route.fulfill({json:{...status([]),latest_successful_import_at:importFinished ? time : 0}});
    }, {}, '/memory-viewer/');
    await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
    await page.evaluate(() => sessionStorage.setItem('ogmemory-viewer-api-key', 'test-key'));
    const directoryUrl = url => url.pathname === '/api/v1/memory-viewer/scope';
    await page.route(directoryUrl, async route => {
      if (importFinished && ++directoryReads <= 2) {
        return route.fulfill({status:503,json:{error:'目录暂不可用'}});
      }
      if (importFinished && directoryReads === 3) await pendingDirectory;
      return route.fulfill({json:{account_id:'test',user_id:importFinished ? 'updated-user' : 'tester',agents:[]}});
    });
    await page.route(url => url.pathname === '/api/v1/memory-viewer/inventory', route => {
      return route.fulfill({json:{directories:{},memories:importFinished ? 22 : 11,skills:importFinished ? 4 : 2}});
    });
    const oldValue = {dashboard:'111', monitoring:'old-account', tasks:'old-task', scenes:'old-scene'}[view];
    await page.route(url => url.pathname === endpoint, async route => {
      contentReads += 1;
      if (view === 'dashboard' && holdNextMetrics) {
        holdNextMetrics = false;
        signalMetricsStarted();
        await pendingMetrics;
        return route.fulfill({json:{today:{total:999},series:[{date:'2026-12-23',llm_input:999}]}});
      }
      const value = importFinished ? newValue : oldValue;
      if (view === 'dashboard') {
        const tokens = Number(value);
        return route.fulfill({json:{today:{total:tokens},series:[{date:'2026-12-23',llm_input:tokens}]}});
      }
      if (view === 'monitoring') {
        return route.fulfill({json:{account_id:value,status:'ok',healthy:true,healthy_count:1,total_count:1,
          components:[{id:'service',name:'服务',status:'ok'}]}});
      }
      if (view === 'tasks') {
        return route.fulfill({json:{tasks:[{task_id:value,task_type:'memory_index',status:'pending'}]}});
      }
      return route.fulfill({json:{total:1,items:[{scene_id:'scene-id',cluster:{label:value,summary:'摘要',members:[]}}]}});
    });
    await page.reload();
    await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
    await page.locator('.app-sidebar [data-view="' + view + '"]').click();
    const panel = page.locator(oldSelector);
    await panel.getByText(oldValue, {exact:view !== 'monitoring'}).waitFor({timeout:requestTimeout});
    if (view === 'dashboard') {
      holdNextMetrics = true;
      await page.evaluate(() => {
        const field = document.querySelector('#metrics-today-total');
        document.body.dataset.lateMetricsRendered = 'false';
        new MutationObserver(() => {
          if (field.textContent.includes('999')) document.body.dataset.lateMetricsRendered = 'true';
        }).observe(field, {childList:true,characterData:true,subtree:true});
      });
      await Promise.all([
        page.waitForRequest(request => new URL(request.url()).pathname === endpoint, {timeout:requestTimeout}),
        page.locator('#refresh-button').click(),
      ]);
      await metricsStarted;
    }
    const initialContentReads = contentReads;
    await page.getByRole('link', {name:'导入导出'}).click();
    const migration = page.frameLocator('#migration-frame');
    await migration.locator('#operations').waitFor();
    importFinished = true;
    await migration.locator('#retry-status').click();
    await page.locator('#hierarchy-tree .root-error').waitFor({state:'attached'});
    assert.equal(directoryReads, 1);

    await page.locator('.app-sidebar [data-view="' + view + '"]').click();
    const notice = page.locator('#directory-refresh-status');
    await notice.getByText('目录暂不可用', {exact:false}).waitFor({timeout:requestTimeout});
    assert.equal(directoryReads, 2);
    assert.equal(contentReads, initialContentReads);
    assert.equal(await panel.getByText(oldValue, {exact:view !== 'monitoring'}).count(), 0);
    if (view === 'dashboard') {
      assert.equal(await page.locator('#dashboard-users').textContent(), '—');
      assert.equal(await page.locator('#dashboard-memories').textContent(), '—');
      assert.equal(await page.locator('#token-trend-chart svg').count(), 0);
      assert.equal(await page.locator('#token-chart-data').isVisible(), false);
    }

    if (view === 'dashboard') {
      const lateResponse = page.waitForResponse(response => new URL(response.url()).pathname === endpoint,
        {timeout:requestTimeout});
      releaseMetrics();
      await (await lateResponse).finished();
    }
    await Promise.all([
      page.waitForRequest(request => directoryUrl(new URL(request.url())), {timeout:requestTimeout}),
      page.locator(refreshButton).click(),
    ]);
    await notice.getByText('正在刷新记忆目录…', {exact:true}).waitFor();
    // The spinning header button is still actionable; bypass only Playwright's stability wait.
    await page.locator(refreshButton).click({force:true});
    releaseDirectory();
    await panel.getByText(newValue, {exact:view !== 'monitoring'}).waitFor({timeout:requestTimeout});
    await notice.waitFor({state:'hidden'});
    assert.equal(directoryReads, 3);
    assert.equal(await panel.getByText(oldValue, {exact:view !== 'monitoring'}).count(), 0);
    if (view === 'dashboard') {
      await page.locator('#dashboard-memories').getByText('22', {exact:true}).waitFor();
      assert.equal(await page.locator('body').getAttribute('data-late-metrics-rendered'), 'false');
    }
  });
}

for (const directoryFailure of [true, false]) {
  test('migration closes task details and restores keyboard focus to task refresh / failed=' + directoryFailure, async t => {
    const migration = pausedMigration(t, 'target-change');
    const page = await viewer(t, migration.api, {}, '/memory-viewer/');
    await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
    await page.evaluate(() => sessionStorage.setItem('ogmemory-viewer-api-key', 'test-key'));
    await page.reload();
    await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
    await page.route(url => url.pathname === '/api/v1/memory-viewer/tasks', route =>
      route.fulfill({json:{tasks:[{task_id:migration.completed ? 'new-task' : 'old-task',task_type:'memory_index',status:'pending'}]}}));
    await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route =>
      route.fulfill(directoryFailure ? {status:503,json:{error:'目录暂不可用'}}
        : {json:{account_id:'test',user_id:'tester',agents:[]}}));
    await migration.open(page);
    await page.locator('.app-sidebar [data-view="tasks"]').click();
    await page.getByRole('button', {name:'old-task'}).click();
    const dialog = page.locator('#task-detail-dialog');
    await dialog.waitFor();
    migration.release();
    await dialog.waitFor({state:'hidden'});
    if (directoryFailure) await page.locator('#directory-refresh-status').getByText('目录暂不可用', {exact:false}).waitFor();
    else await page.getByRole('button', {name:'new-task'}).waitFor();
    assert.equal(await page.locator('#tasks-panel [data-task-id="old-task"]').count(), 0);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'tasks-refresh');
  });
}

const billingEndpoint = endpoint => url => url.pathname === '/api/v1/billing/' + endpoint;
const rawUsage = url => billingEndpoint('usage')(url) && url.searchParams.get('granularity') === 'raw';

async function mockBilling(page) {
  // Register defaults first so each scenario can override just the relevant reads.
  const defaults = {
    pricing: {rules:[]}, summary: {breakdown:[]}, quota: {}, usage: {total_credits:10,series:[]},
  };
  for (const [endpoint, json] of Object.entries(defaults)) {
    await page.route(billingEndpoint(endpoint), route => route.fulfill({json}));
  }
}

async function trackBillingSubmit(page) {
  // Both form handlers await the reload before their returned promise settles.
  await page.addInitScript(() => {
    const register = HTMLFormElement.prototype.addEventListener;
    HTMLFormElement.prototype.addEventListener = function(type, listener, options) {
      if (type !== 'submit' || !['billing-rate-form', 'billing-topup-form'].includes(this.id))
        return register.call(this, type, listener, options);
      return register.call(this, type, async function(event) {
        window.billingSubmitFinished = false;
        await listener.call(this, event);
        window.billingSubmitFinished = true;
      }, options);
    };
  });
}

async function finishBillingReload(page, pending, request) {
  assert.equal(await page.evaluate(() => window.billingSubmitFinished), false);
  await pending.releaseAndWait(request);
  await page.waitForFunction(() => window.billingSubmitFinished, null, {timeout:requestTimeout});
}

for (const focusCase of ['success', 'failed', 'no-dialog', 'hidden-view']) {
  test('migration restores focus only when closing a visible billing detail / ' + focusCase, async t => {
    const migration = pausedMigration(t, 'billing-target-change');
    const page = await viewer(t, migration.api, {}, '/memory-viewer/');
    await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
    await page.evaluate(() => sessionStorage.setItem('ogmemory-viewer-api-key', 'test-key'));
    await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route => {
      if (migration.completed && focusCase === 'failed') return route.fulfill({status:503,json:{error:'目录暂不可用'}});
      return route.fulfill({json:{account_id:'test',user_id:migration.completed ? 'updated-user' : 'tester',
        agents:[],role:'ROOT',role_control_active:true,billing_enabled:true}});
    });
    await mockBilling(page);
    await page.route(rawUsage, route => {
      const name = migration.completed ? 'new-user' : 'old-user';
      return route.fulfill({json:{events:[{event_id:name,user_id:name,meter_key:'op.memory.search'}]}});
    });
    await page.reload();
    await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
    await migration.open(page);
    await page.locator('.app-sidebar [data-view="billing"]').click();
    await page.locator('#billing-kpi-credits').getByText('10.0 Credits').waitFor();
    await page.locator('#billing-tab-usage').click();
    const usage = page.locator('#billing-usage-wrap');
    await usage.getByText('old-user').waitFor();
    const dialog = page.locator('#billing-detail-dialog');
    if (focusCase !== 'no-dialog') {
      await usage.getByRole('button').click();
      await dialog.waitFor();
    } else {
      await page.locator('#theme-button').focus();
    }
    if (focusCase === 'hidden-view') {
      // Browser fragment navigation is allowed even with a native dialog open.
      await page.evaluate(() => { location.hash = '#memory'; });
      await page.locator('#billing-view').waitFor({state:'hidden'});
      assert(await dialog.isVisible());
    }
    migration.release();
    await dialog.waitFor({state:'hidden'});
    if (focusCase === 'failed') {
      await page.locator('#directory-refresh-status').getByText('目录暂不可用', {exact:false}).waitFor();
    } else if (focusCase === 'hidden-view') {
      await page.locator('#hierarchy-tree').getByText('updated-user', {exact:true}).waitFor();
    } else {
      await usage.getByText('new-user').waitFor();
    }
    const focused = await page.evaluate(() => document.activeElement.id);
    if (focusCase === 'success' || focusCase === 'failed') {
      assert.equal(focused, 'billing-refresh');
      assert(await page.locator('#billing-refresh').isEnabled());
    } else if (focusCase === 'no-dialog') {
      assert.equal(focused, 'theme-button');
    } else {
      assert.notEqual(focused, 'billing-refresh');
    }
  });
}

for (const submitting of [false, true, 'before', 'conflict']) test('migration protects same-scope billing editor / submitted=' + submitting, async t => {
  const migration = pausedMigration(t, 'rate-target-change', 'import', false);
  let gateOpen = false, pricingReads = 0;
  const page = await viewer(t, (route, endpoint) => {
    if (endpoint === 'status' && migration.completed && !gateOpen)
      return route.fulfill({status:503,json:{error:'状态暂不可用'}});
    return migration.api(route, endpoint);
  }, {}, '/memory-viewer/');
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await page.evaluate(() => sessionStorage.setItem('ogmemory-viewer-api-key', 'test-key'));
  await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route =>
    route.fulfill({json:{account_id:'test',user_id:'tester',agents:[],role:'ROOT',
      role_control_active:true,billing_enabled:true}}));
  await mockBilling(page);
  const capability = {id:'op.memory.search',label:'search',quota_exempt:false};
  const rule = {editable:true,editable_governance:true,rate_card_id:'test-card',
    meter_key:capability.id,billing_mode:'*',sub_operation:'*',version:1,unit_label:'次',
    metric:'calls',editable_metrics:['calls','chars'],base_credits_decimal:'1',
    unit_step_decimal:'1',step_credits_decimal:'1',formula:'stable-rule'};
  await page.route(billingEndpoint('pricing'), route => {
    pricingReads++;
    return route.fulfill({json:{rate_card_version:1,rules:[rule],capabilities:[capability]}});
  });
  await trackBillingSubmit(page);
  await page.reload();
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await migration.open(page);
  await page.locator('.app-sidebar [data-view="billing"]').click();
  await page.locator('#billing-kpi-credits').getByText('10.0 Credits').waitFor();
  await page.locator('#billing-tab-pricing').click();
  const pricing = page.locator('#billing-pricing-wrap');
  await pricing.getByText('stable-rule').waitFor();
  await page.locator('#billing-rate-base').fill('42');
  const before = pricingReads;
  let releaseWrite;
  if (submitting) {
    const heldWrite = new Promise(resolve => { releaseWrite = resolve; });
    t.after(() => releaseWrite());
    await page.route(url => url.pathname === '/api/v1/admin/billing/policy', async route => {
      await heldWrite;
      rule.version = 2;
      rule.base_credits_decimal = '42';
      return submitting === 'conflict' ? route.fulfill({status:409,json:{error:'版本冲突'}}) : route.fulfill({json:{}});
    });
    await Promise.all([
      page.waitForRequest(req => req.method() === 'PUT' && new URL(req.url()).pathname === '/api/v1/admin/billing/policy',
        {timeout:requestTimeout}),
      page.locator('#billing-rate-save').click(),
    ]);
  }
  const beforeMigration = submitting === 'before' || submitting === 'conflict';
  let pendingReload, reloadRequest;
  if (beforeMigration) {
    pendingReload = await pauseNextRequest(t, page, billingEndpoint('pricing'),
      route => route.fulfill({json:{rate_card_version:1,rules:[{...rule,formula:'late-rate'}],capabilities:[capability]}}));
    reloadRequest = await pendingReload.captureDuring(() => releaseWrite());
  }
  migration.release();
  await page.locator('#directory-refresh-status').getByText('目标业务尚未确认开放', {exact:false}).waitFor();
  assert.equal(await page.locator('#billing-body').isVisible(), false);
  await page.locator('#billing-refresh').click();
  assert.equal(pricingReads, before);
  if (submitting && !beforeMigration) {
    const response = page.waitForResponse(res => res.request().method() === 'PUT'
      && new URL(res.url()).pathname === '/api/v1/admin/billing/policy', {timeout:requestTimeout});
    releaseWrite();
    await (await response).finished();
    await page.waitForFunction(() => document.querySelector('#billing-status').textContent.includes('已发布费率'));
    assert.equal(await page.locator('#billing-status').isVisible(), false);
    assert.equal(pricingReads, before);
  }
  // The migration iframe remains mounted; retry the authoritative gate status.
  gateOpen = true;
  await page.frameLocator('#migration-frame').locator('#retry-status').evaluate(button => button.click());
  await pricing.getByText('stable-rule').waitFor();
  assert.equal(await page.locator('#billing-rate-base').inputValue(), '42');
  assert.equal(pricingReads, before + Number(Boolean(submitting)));
  if (pendingReload) {
    await finishBillingReload(page, pendingReload, reloadRequest);
    assert.equal(await pricing.getByText('late-rate').count(), 0);
  }
});

for (const beforeMigration of [false, true, 'pricing']) test('billing topup reload survives migration / before=' + beforeMigration, async t => {
  const migration = pausedMigration(t, 'wallet-target', 'import', false);
  let gateOpen = false, walletReads = 0, balance = 10;
  const page = await viewer(t, (route, endpoint) => {
    if (endpoint === 'status' && migration.completed && !gateOpen)
      return route.fulfill({status:503,json:{error:'状态暂不可用'}});
    return migration.api(route, endpoint);
  }, {}, '/memory-viewer/');
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await page.evaluate(() => sessionStorage.setItem('ogmemory-viewer-api-key', 'test-key'));
  await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route =>
    route.fulfill({json:{account_id:'test',user_id:'tester',agents:[],role:'ROOT',
      role_control_active:true,billing_enabled:true}}));
  await mockBilling(page);
  let pricingReads = 0;
  const rule = {editable:true,rate_card_id:'test-card',meter_key:'op.memory.search',billing_mode:'*',
    sub_operation:'*',version:1,unit_label:'次',metric:'calls',editable_metrics:['calls'],
    base_credits_decimal:'1',unit_step_decimal:'1',step_credits_decimal:'1',formula:'stable-rate'};
  await page.route(billingEndpoint('pricing'), route => {
    pricingReads++;
    return route.fulfill({json:{rules:[rule]}});
  });
  await page.route(billingEndpoint('ledger'), route => {
    walletReads++;
    return route.fulfill({json:{quota:{balance_credits:balance},ledger:{entries:[]}}});
  });
  await trackBillingSubmit(page);
  await page.reload();
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await migration.open(page);
  await page.locator('.app-sidebar [data-view="billing"]').click();
  await page.locator('#billing-kpi-credits').getByText('10.0 Credits').waitFor();
  await page.locator('#billing-tab-wallet').click();
  const wallet = page.locator('#billing-wallet-balance');
  await wallet.getByText('10.000 Credits').waitFor();
  const before = walletReads;
  let releaseWrite;
  const heldWrite = new Promise(resolve => { releaseWrite = resolve; });
  t.after(() => releaseWrite());
  const path = '/api/v1/admin/billing/accounts/test/credits';
  await page.route(url => url.pathname === path, async route => {
    const draft = route.request().postDataJSON();
    await heldWrite;
    balance = 15;
    return route.fulfill({json:{entry:{idempotency_key:draft.idempotency_key}}});
  });
  await page.locator('#billing-topup-amount').fill('5');
  await Promise.all([
    page.waitForRequest(req => req.method() === 'POST' && new URL(req.url()).pathname === path,
      {timeout:requestTimeout}),
    page.locator('#billing-topup-submit').click(),
  ]);
  let pendingReload, reloadRequest;
  if (beforeMigration === true) {
    pendingReload = await pauseNextRequest(t, page, billingEndpoint('ledger'),
      route => route.fulfill({json:{quota:{balance_credits:11},ledger:{entries:[]}}}));
    reloadRequest = await pendingReload.captureDuring(() => releaseWrite());
  }
  if (beforeMigration === 'pricing') {
    await page.locator('#billing-tab-pricing').click();
    await page.locator('#billing-pricing-wrap').getByText('stable-rate').waitFor();
    await page.locator('#billing-rate-base').fill('42');
  }
  const beforePricing = pricingReads;
  migration.release();
  await page.locator('#directory-refresh-status').getByText('目标业务尚未确认开放', {exact:false}).waitFor();
  if (beforeMigration !== true) {
    const response = page.waitForResponse(res => res.request().method() === 'POST'
      && new URL(res.url()).pathname === path, {timeout:requestTimeout});
    releaseWrite();
    await (await response).finished();
  }
  await page.waitForFunction(() => document.querySelector('#billing-status').textContent.includes('已为 test 入账'));
  assert.equal(await page.locator('#billing-status').isVisible(), false);
  assert.equal(walletReads, before);
  gateOpen = true;
  await page.frameLocator('#migration-frame').locator('#retry-status').evaluate(button => button.click());
  if (beforeMigration === 'pricing') {
    await page.locator('#billing-pricing-wrap').getByText('stable-rate').waitFor();
    assert.equal(await page.locator('#billing-rate-base').inputValue(), '42');
    assert.equal(pricingReads, beforePricing);
    await page.locator('#billing-tab-wallet').click();
  }
  await wallet.getByText('15.000 Credits').waitFor();
  assert.equal(walletReads, before + 1);
  assert.equal(await page.locator('#billing-topup-amount').inputValue(), '');
  if (pendingReload) {
    await finishBillingReload(page, pendingReload, reloadRequest);
    assert.equal(await wallet.textContent(), '15.000 Credits');
  }
});

for (const identityChange of [false, true]) test('historical billing tabs clear stale read state / identity=' + identityChange, async t => {
  const migration = pausedMigration(t, 'billing-history');
  const page = await viewer(t, migration.api, {}, '/memory-viewer/');
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await page.evaluate(() => sessionStorage.setItem('ogmemory-viewer-api-key', 'test-key'));
  await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route =>
    route.fulfill({json:{account_id:'test',user_id:'tester',agents:[],role:'ROOT',
      role_control_active:true,billing_enabled:true}}));
  await mockBilling(page);
  const rule = {editable:true,rate_card_id:'test-card',meter_key:'op.memory.search',billing_mode:'*',
    sub_operation:'*',version:1,unit_label:'次',metric:'calls',editable_metrics:['calls'],
    base_credits_decimal:'1',unit_step_decimal:'1',step_credits_decimal:'1',formula:'old-rate'};
  const cursors = [];
  let switched = false;
  const stale = () => migration.completed || switched;
  await page.route(billingEndpoint('pricing'), route => stale()
    ? route.fulfill({status:503,json:{error:'pricing failed'}})
    : route.fulfill({json:{rules:[rule]}}));
  await page.route(billingEndpoint('summary'), route => stale()
    ? route.fulfill({status:503,json:{error:'summary failed'}})
    : route.fulfill({json:{breakdown:[]}}));
  await page.route(billingEndpoint('quota'), route => route.fulfill({json:{limit_credits:100,usage_pct:42}}));
  await page.route(rawUsage, route => {
    const params = new URL(route.request().url()).searchParams;
    cursors.push(params.get('cursor'));
    return stale() ? route.fulfill({status:503,json:{error:'usage failed'}})
      : route.fulfill({json:{next_cursor:'old-cursor',events:[{event_id:'old-event',user_id:'old-user',meter_key:'op.memory.search'}]}});
  });
  await page.route(billingEndpoint('ledger'), route => {
    const params = new URL(route.request().url()).searchParams;
    if (stale()) {
      assert.equal(params.get('cursor'), null);
      return route.fulfill({status:503,json:{error:'wallet failed'}});
    }
    return route.fulfill({json:{quota:{balance_credits:10},ledger:{truncated:true,next_cursor:'old-ledger',
      entries:[{entry_type:'topup',note:'old-ledger-entry'}]}}});
  });
  await page.reload();
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await migration.open(page);
  await page.locator('.app-sidebar [data-view="billing"]').click();
  await page.locator('#billing-kpi-credits').getByText('10.0 Credits').waitFor();
  await page.locator('#billing-tab-usage').click();
  const usage = page.locator('#billing-usage-wrap');
  await usage.getByText('old-user').waitFor();
  await page.locator('#billing-usage-next').click();
  await page.locator('#billing-usage-page').getByText('第 2 页').waitFor();
  await usage.getByRole('button').click();
  await page.locator('#billing-detail-dialog').waitFor();
  await page.keyboard.press('Escape');
  await page.locator('#billing-tab-wallet').click();
  await page.locator('#billing-ledger-wrap').getByText('old-ledger-entry').waitFor();
  await page.locator('#billing-ledger-wrap + .billing-pager').getByRole('button', {name:'下一页'}).click();
  await page.locator('#billing-ledger-wrap + .billing-pager').getByText('第 2 页').waitFor();
  await page.locator('#billing-topup-amount').fill('123');
  await page.locator('#billing-tab-pricing').click();
  await page.locator('#billing-pricing-wrap').getByText('old-rate').waitFor();
  await page.locator('#billing-rate-base').fill('42');
  const scopeResponse = page.waitForResponse(res => new URL(res.url()).pathname === '/api/v1/memory-viewer/scope',
    {timeout:requestTimeout});
  if (identityChange) {
    switched = true;
    await page.evaluate(() => {
      const sender = new BroadcastChannel('ogmemory-viewer-api-key-sync');
      sender.postMessage({type:'update',apiKey:'other-key'});
      sender.close();
    });
    await (await scopeResponse).finished();
    await page.locator('#billing-status').getByText('pricing failed').waitFor();
    assert.equal(await page.locator('#billing-usage-page').textContent(), '');
    assert(await page.locator('#billing-usage-prev').isDisabled());
    assert(await page.locator('#billing-usage-next').isDisabled());
    const ledgerPager = page.locator('#billing-ledger-wrap + .billing-pager');
    assert.equal(await ledgerPager.locator('span').textContent(), '');
    assert(await ledgerPager.getByRole('button', {name:'上一页',includeHidden:true}).isDisabled());
    assert(await ledgerPager.getByRole('button', {name:'下一页',includeHidden:true}).isDisabled());
    assert.equal(await page.locator('#billing-topup-amount').inputValue(), '');
    assert.notEqual(await page.locator('#billing-rate-base').inputValue(), '42');
    return;
  }
  migration.release();
  await (await scopeResponse).finished();
  await page.locator('#directory-refresh-status').waitFor({state:'hidden'});
  await page.locator('#billing-body').waitFor();
  assert.equal(await page.locator('#billing-rate-base').inputValue(), '42');
  await page.locator('#billing-tab-usage').click();
  await page.locator('#billing-status').getByText('usage failed').waitFor();
  assert.equal(await usage.getByText('old-user').count(), 0);
  assert.deepEqual(cursors, [null,'old-cursor',null]);
  assert.equal(await page.locator('#billing-detail-fields').textContent(), '');
  assert.equal(await page.locator('#billing-usage-page').textContent(), '');
  assert(await page.locator('#billing-usage-next').isDisabled());
  await page.locator('#billing-tab-wallet').click();
  await page.locator('#billing-status').getByText('wallet failed').waitFor();
  assert.equal(await page.locator('#billing-wallet-balance').textContent(), '');
  assert.equal(await page.locator('#billing-ledger-wrap').textContent(), '');
  assert.equal(await page.locator('#billing-ledger-wrap + .billing-pager').isVisible(), false);
  await page.locator('#billing-tab-overview').click();
  await page.locator('#billing-status').getByText('summary failed').waitFor();
  assert.equal(await page.locator('#billing-kpi-credits').textContent(), '');
  assert.equal(await page.locator('#billing-quota-fill').evaluate(el => el.parentElement.hidden), true);
  await page.locator('#billing-tab-pricing').click();
  await page.locator('#billing-status').getByText('pricing failed').waitFor();
  assert.equal(await page.locator('#billing-pricing-wrap').textContent(), '');
  assert.equal(await page.locator('#billing-rate-form').isVisible(), false);
  assert.equal(await page.locator('#billing-rate-base').inputValue(), '42');
});

test('late billing read and export from an invalidated directory cannot restore old data', async t => {
  let imported = false;
  let directoryReads = 0;
  let downloads = 0;
  const page = await viewer(t, (route, endpoint) => {
    assert.equal(endpoint, 'status');
    return route.fulfill({json:{...status([]),latest_successful_import_at:imported ? time : 0}});
  }, {}, '/memory-viewer/');
  page.on('download', () => { downloads += 1; });
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await page.evaluate(() => sessionStorage.setItem('ogmemory-viewer-api-key', 'test-key'));
  await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route => {
    if (imported && ++directoryReads === 1) return route.fulfill({status:503,json:{error:'目录暂不可用'}});
    return route.fulfill({json:{account_id:'test',user_id:imported ? 'updated-user' : 'tester',agents:[],role:'ROOT',
      role_control_active:true,billing_enabled:true}});
  });
  await mockBilling(page);
  const usageData = name => ({events:[{event_id:name,user_id:name,meter_key:'op.memory.search'}]});
  await page.route(rawUsage, route => route.fulfill({json:usageData(imported ? 'new-user' : 'old-user')}));
  await page.reload();
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await page.locator('.app-sidebar [data-view="billing"]').click();
  await page.locator('#billing-kpi-credits').getByText('10.0 Credits').waitFor();
  const exportRead = await pauseNextRequest(t, page, billingEndpoint('export'),
    route => route.fulfill({status:200,contentType:'text/csv',body:'user,credits\nold-user,10'}));
  try {
    const exportRequest = await exportRead.captureDuring(() => page.locator('#billing-export-csv').click());
    await page.locator('#billing-tab-usage').click();
    const usage = page.locator('#billing-usage-wrap');
    await usage.getByText('old-user').waitFor();
    const usageRead = await pauseNextRequest(t, page, rawUsage,
      route => route.fulfill({json:usageData('late-user')}));
    try {
      const usageRequest = await usageRead.captureDuring(() => page.locator('#billing-refresh').click());
      await page.getByRole('link', {name:'导入导出'}).click();
      const migration = page.frameLocator('#migration-frame');
      await migration.locator('#operations').waitFor();
      imported = true;
      await migration.locator('#retry-status').click();
      await page.locator('#hierarchy-tree .root-error').waitFor({state:'attached'});
      assert.equal(await page.locator('#billing-body').isVisible(), false);
      await page.evaluate(() => {
        const field = document.querySelector('#billing-usage-wrap');
        document.body.dataset.lateBillingRendered = 'false';
        new MutationObserver(() => {
          if (field.textContent.includes('late-user')) document.body.dataset.lateBillingRendered = 'true';
        }).observe(field, {childList:true,characterData:true,subtree:true});
      });
      await Promise.all([usageRead.releaseAndWait(usageRequest), exportRead.releaseAndWait(exportRequest)]);
      await page.locator('.app-sidebar [data-view="billing"]').click();
      await usage.getByText('new-user').waitFor();
      assert.equal(await page.locator('body').getAttribute('data-late-billing-rendered'), 'false');
      assert.equal(await usage.getByText('late-user').count(), 0);
      assert.equal(downloads, 0);
      assert.equal(directoryReads, 2);
    } finally {
      usageRead.release();
    }
  } finally {
    exportRead.release();
  }
});

test('billing refresh uses the same directory recovery gate without showing old status', async t => {
  let importFinished = false;
  let directoryReads = 0;
  const page = await viewer(t, (route, endpoint) => {
    assert.equal(endpoint, 'status');
    return route.fulfill({json:{...status([]),latest_successful_import_at:importFinished ? time : 0}});
  }, {}, '/memory-viewer/');
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await page.evaluate(() => sessionStorage.setItem('ogmemory-viewer-api-key', 'test-key'));
  await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route => {
    if (importFinished && ++directoryReads <= 2) return route.fulfill({status:503,json:{error:'目录暂不可用'}});
    return route.fulfill({json:{account_id:'test',user_id:'tester',agents:[],role:'MEMBER',billing_enabled:false}});
  });
  await page.reload();
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await page.locator('.app-sidebar [data-view="billing"]').click();
  const disabled = page.locator('#billing-disabled');
  await disabled.waitFor();
  await page.getByRole('link', {name:'导入导出'}).click();
  const migration = page.frameLocator('#migration-frame');
  await migration.locator('#operations').waitFor();
  importFinished = true;
  await migration.locator('#retry-status').click();
  await page.locator('#hierarchy-tree .root-error').waitFor({state:'attached'});
  await page.locator('.app-sidebar [data-view="billing"]').click();
  const notice = page.locator('#directory-refresh-status');
  await notice.getByText('目录暂不可用', {exact:false}).waitFor({timeout:requestTimeout});
  assert.equal(await disabled.isVisible(), false);
  assert.equal(directoryReads, 2);
  await page.locator('#billing-refresh').click();
  await disabled.waitFor({timeout:requestTimeout});
  await notice.waitFor({state:'hidden'});
  assert.equal(directoryReads, 3);
});

for (const viaKnowledge of [false, true]) {
  test('independent team space view remains usable while the memory directory is invalidated / knowledge=' + viaKnowledge, async t => {
    let imported = false;
    let directoryReads = 0;
    let recoverDirectory = false;
    const page = await viewer(t, (route, endpoint) => {
      assert.equal(endpoint, 'status');
      return route.fulfill({json:{...status([]),latest_successful_import_at:imported ? time : 0}});
    }, {}, '/memory-viewer/');
    const tree = page.locator('#hierarchy-tree');
    await tree.getByText('tester', {exact:true}).waitFor();
    await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route => {
      directoryReads += 1;
      if (!recoverDirectory) return route.fulfill({status:503,json:{error:'目录暂不可用'}});
      return route.fulfill({json:{account_id:'test',user_id:'updated-user',agents:[]}});
    });
    await page.getByRole('link', {name:'导入导出'}).click();
    const migration = page.frameLocator('#migration-frame');
    await migration.locator('#operations').waitFor();
    imported = true;
    await migration.locator('#retry-status').click();
    await tree.locator('.root-error').waitFor({state:'attached'});

    if (viaKnowledge) {
      await page.route(url => url.pathname === '/api/v1/resources/documents/scope', route =>
        route.fulfill({status:404,json:{code:'KNOWLEDGE_BASE_NOT_CONFIGURED',error:'未配置'}}));
      await page.locator('.app-sidebar [data-view="knowledge"]').click();
      await page.locator('#knowledge-setup').waitFor();
    }
    await Promise.all([
      page.waitForResponse(response => new URL(response.url()).pathname === '/management/spaces',
        {timeout:requestTimeout}),
      page.locator('.app-sidebar [data-view="spaces"]').click(),
    ]);
    await page.locator('#spaces-view').waitFor();
    assert.equal(await page.locator('#directory-refresh-status').isVisible(), false);
    assert.equal(directoryReads, 1);
    recoverDirectory = true;
    await page.getByRole('button', {name:'记忆',exact:true}).click();
    await tree.getByText('updated-user', {exact:true}).waitFor();
    assert.equal(directoryReads, 2);
  });
}

for (const dirty of [false, true]) {
  test('background migration refreshes current team details and members, preserving dirty drafts / ' + dirty, async t => {
    const migration = pausedMigration(t, 'team-target', 'import', !dirty);
    let gateOpen = !dirty;
    const page = await viewer(t, (route, endpoint) => {
      if (endpoint === 'status' && migration.completed && !gateOpen)
        return route.fulfill({status:503,json:{error:'状态暂不可用'}});
      return migration.api(route, endpoint);
    }, {}, '/memory-viewer/');
    await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
    await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route =>
      migration.completed && !gateOpen
        ? route.fulfill({status:503,json:{error:'migration_maintenance'}})
        : route.fulfill({json:{account_id:'test',user_id:'tester',agents:[]}}));
    let freshReads = 0;
    await page.route(url => url.pathname.startsWith('/management/spaces'), route => {
      const url = new URL(route.request().url());
      const fresh = migration.completed;
      freshReads += Number(fresh);
      const space = {space_id:'team',name:fresh ? 'New Team' : 'Old Team',owner_user_id:'tester',
        authz_rev:fresh ? 2 : 1,members:[{principal:'user:tester',role:'owner'},
          {principal:fresh ? 'user:new-member' : 'user:old-member',role:'member'}],sources:[]};
      if (url.pathname.endsWith('/permissions')) return route.fulfill({json:{capabilities:{manage_members:true,manage_space:true}}});
      if (url.pathname !== '/management/spaces') return route.fulfill({json:{items:[]}});
      return route.fulfill({json:url.searchParams.has('space_id') ? {space} : {items:[space]}});
    });
    await migration.open(page);
    await page.locator('.app-sidebar [data-view="spaces"]').click();
    const header = page.locator('#space-header');
    await header.getByText('Old Team').waitFor();
    await page.locator('#space-tab-members').click();
    await page.locator('#space-members').getByText('old-member', {exact:false}).waitFor();
    if (dirty) await page.locator('[data-member-role="user:old-member"]').selectOption('manager');
    migration.release();
    if (dirty) {
      await page.locator('#space-message').getByText('未保存的更改已保留', {exact:false}).waitFor();
      assert.equal(await page.locator('[data-member-role="user:old-member"]').inputValue(), 'manager');
      assert.equal(freshReads, 0);
      await page.locator('#refresh-button').click();
      assert.equal(await page.locator('.space-delete-dialog').count(), 0);
      assert.equal(await page.locator('[data-member-role="user:old-member"]').inputValue(), 'manager');
      gateOpen = true;
      await page.locator('#refresh-button').click();
      await page.waitForFunction(() => migrationTargetReady);
      const draftCopy = page.locator('#space-draft-copy textarea');
      await draftCopy.waitFor();
      assert.match(await draftCopy.inputValue(), /user:old-member：manager/);
      assert(await draftCopy.evaluate(el => el.readOnly));
      await draftCopy.focus();
      assert(await draftCopy.evaluate(el => document.activeElement === el));
      assert(await page.locator('.space-layout').evaluate(el => el.inert));
      await page.locator('#refresh-button').click();
      await page.getByRole('button', {name:'保留草稿'}).click();
      assert.match(await draftCopy.inputValue(), /user:old-member：manager/);
      assert.equal(freshReads, 0);
      await page.locator('#refresh-button').click();
      await page.getByRole('button', {name:'放弃更改'}).click();
    }
    await header.getByText('New Team').waitFor();
    assert.equal(await page.locator('#space-draft-copy').count(), 0);
    await page.locator('#space-members').getByText('new-member', {exact:false}).waitFor();
    assert.equal(await page.locator('#space-members').getByText('old-member', {exact:false}).count(), 0);
    assert.equal(await page.locator('#space-picker').locator('option:checked').textContent(), 'New Team');
    assert(freshReads >= 3);
  });
}

for (const error of ['migration_maintenance', '连接失败']) test('target readiness supersedes pending space probe / ' + error, async t => {
  const migration = pausedMigration(t, 'pending-probe', 'import', false);
  let open;
  const waiting = new Promise(resolve => { open = resolve; });
  t.after(() => open());
  const page = await viewer(t, async (route, endpoint) => {
    if (migration.completed && endpoint === 'status') await waiting;
    return migration.api(route, endpoint);
  }, {}, '/memory-viewer/');
  await page.locator('.sidebar-connection.online').waitFor();
  await migration.open(page);
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  await page.getByRole('textbox', {name:'团队空间名称'}).waitFor();
  migration.release();
  await page.locator('#space-message').getByText('待刷新', {exact:false}).waitFor();
  const probe = await pauseNextRequest(t, page, url => url.pathname === '/api/v1/memory-viewer/scope',
    route => route.fulfill({status:503,json:{error}}));
  const refresh = page.locator('#refresh-button');
  const request = await probe.captureDuring(() => refresh.click());
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  assert.equal(await refresh.getAttribute('aria-busy'), 'true');
  assert.equal(await page.locator('#space-message').textContent(), '正在检查目标状态…');
  open();
  await page.getByRole('textbox', {name:'团队空间名称'}).waitFor();
  assert.equal(await refresh.getAttribute('aria-busy'), 'false');
  await probe.releaseAndWait(request);
  await page.waitForLoadState('networkidle');
  assert.equal(await page.locator('#space-message').isVisible(), false);
  assert(await page.getByRole('textbox', {name:'团队空间名称'}).isEnabled());
});

for (const early of [true, false]) test('leaving spaces ignores invalidated tree refresh / early response=' + early, async t => {
  const page = await viewer(t, route => route.fulfill({json:status([])}), {}, '/memory-viewer/');
  await page.locator('.sidebar-connection.online').waitFor();
  const refresh = page.locator('#refresh-button');
  const scope = await pauseNextRequest(t, page, url => url.pathname === '/api/v1/memory-viewer/scope',
    route => route.fulfill({json:{account_id:'test',user_id:'stale-user',agents:[]}}));
  const request = await scope.captureDuring(() => refresh.click());
  await page.route(url => url.pathname === '/api/v1/resources/documents/scope', route =>
    route.fulfill({status:404,json:{code:'KNOWLEDGE_BASE_NOT_CONFIGURED',error:'未配置'}}));
  await page.locator('.app-sidebar [data-view="knowledge"]').click();
  await page.locator('#knowledge-setup').waitFor();
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  await page.getByRole('textbox', {name:'团队空间名称'}).waitFor();
  if (early) await scope.releaseAndWait(request);
  await page.locator('.app-sidebar [data-view="memory"]').click();
  assert.equal(await refresh.getAttribute('aria-busy'), 'false');
  if (!early) await scope.releaseAndWait(request);
  await page.waitForLoadState('networkidle');
  assert.equal(await refresh.getAttribute('aria-busy'), 'false');
  assert.equal(await refresh.evaluate(button => button.classList.contains('loading')), false);
  assert.equal(await page.locator('#hierarchy-tree').getByText('stale-user').count(), 0);
});

test('a migration receipt preserves the pending knowledge scope busy state', async t => {
  const migration = pausedMigration(t, 'knowledge-import');
  const page = await viewer(t, migration.api, {}, '/memory-viewer/');
  await page.locator('.sidebar-connection.online').waitFor();
  await migration.open(page);
  const scope = await pauseNextRequest(t, page, url => url.pathname === '/api/v1/resources/documents/scope',
    route => route.fulfill({status:404,json:{code:'KNOWLEDGE_BASE_NOT_CONFIGURED',error:'未配置'}}));
  const request = await scope.captureDuring(() => page.locator('.app-sidebar [data-view="knowledge"]').click());
  const refresh = page.locator('#refresh-button');
  assert.equal(await refresh.getAttribute('aria-busy'), 'true');
  migration.release();
  await page.waitForFunction(() => migrationTreeInvalidated());
  assert.equal(await refresh.getAttribute('aria-busy'), 'true');
  await scope.releaseAndWait(request);
  await page.locator('#knowledge-setup').waitFor();
  assert.equal(await refresh.getAttribute('aria-busy'), 'false');
});

async function switchViewerIdentity(page, key) {
  await page.locator('#settings-button').click();
  await page.locator('#api-key-input').fill(key);
  await page.locator('#save-settings').click();
  await page.locator('#settings-dialog').waitFor({state:'hidden'});
}

for (const receipt of ['timestamp', 'import', 'recover']) test('late status only invalidates after identity change / ' + receipt, async t => {
  const page = await viewer(t, route => route.fulfill({status:403,json:{error:'ROOT required'}}), {}, '/memory-viewer/');
  await page.locator('.sidebar-connection.online').waitFor();
  await switchViewerIdentity(page, 'root-key');
  const data = receipt === 'timestamp' ? {...status([]),latest_successful_import_at:time}
    : status([{kind:receipt,id:'old-task',status:'succeeded',created_at:time,target_ready:true}]);
  const old = await pauseNextRequest(t, page, url => url.pathname === '/api/v1/migration/status',
    route => route.fulfill({json:data}));
  const request = await old.captureDuring(() => page.getByRole('link', {name:'导入导出'}).click());
  assert.equal(request.headers()['x-api-key'], 'root-key');
  await switchViewerIdentity(page, 'member-key');
  const panel = page.frameLocator('#migration-frame');
  await panel.locator('#login-panel').waitFor();
  await old.releaseAndWait(request);
  await page.waitForFunction(() => migrationTreeInvalidated(), null, {timeout:requestTimeout});
  assert.equal(await page.evaluate(() => migrationTargetReady), false);
  assert.equal(await panel.locator('#operations').isVisible(), false);
  assert.equal(await panel.locator('#history').textContent(), '');
  await page.locator('.app-sidebar [data-view="memory"]').click();
  await page.waitForFunction(() => !migrationTreeInvalidated(), null, {timeout:requestTimeout});
});

test('identity switch clears previous reports before reconnect and on failure', async t => {
  const exported = {kind:'export',id:'report-1',status:'succeeded',result:{export_path:'/exports/old.tar.gz'}};
  const page = await viewer(t, route => route.request().headers()['x-api-key'] === 'root-key'
    ? route.fulfill({json:status([exported])})
    : route.fulfill({status:403,json:{error:'ROOT required'}}), {}, '/memory-viewer/');
  await page.locator('.sidebar-connection.online').waitFor();
  await switchViewerIdentity(page, 'root-key');
  await page.getByRole('link', {name:'导入导出'}).click();
  const panel = page.frameLocator('#migration-frame');
  await panel.locator('#download').waitFor();
  const pending = await pauseNextRequest(t, page, url => url.pathname === '/api/v1/migration/status',
    route => route.fulfill({status:503,json:{error:'状态暂不可用'}}));
  const request = await pending.captureDuring(() => switchViewerIdentity(page, 'member-key'));
  assert.equal(await panel.locator('#operations').isVisible(), false);
  await pending.releaseAndWait(request);
  await panel.locator('#reconnect').waitFor();
  assert.equal(await panel.locator('#operations').isVisible(), false);
  for (const id of ['task-context', 'result', 'history', 'export-directory'])
    assert.equal(await panel.locator('#' + id).textContent(), '');
  await panel.locator('#reconnect').click();
  await panel.locator('#login-panel').waitFor();
  await submitRootLogin(page, panel);
  await panel.locator('#download').waitFor();
});

for (const [deniedFirst, oldReady] of [[false, false], [true, false], [true, true]]) test('member refresh after late import / 403 first=' + deniedFirst + ' / old ready=' + oldReady, async t => {
  const migration = pausedMigration(t, 'late-import', 'import', oldReady);
  let rejectStatus;
  const pendingStatus = new Promise(resolve => { rejectStatus = resolve; });
  t.after(() => rejectStatus());
  const page = await viewer(t, async (route, endpoint) => {
    if (route.request().headers()['x-api-key'] === 'member-key') {
      await pendingStatus;
      return route.fulfill({status:403,json:{error:'ROOT required'}});
    }
    return migration.api(route, endpoint);
  }, {}, '/memory-viewer/');
  const tree = page.locator('#hierarchy-tree');
  await tree.getByText('tester', {exact:true}).waitFor();
  let open = false;
  await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route => {
    assert.equal(route.request().headers()['x-api-key'], 'member-key');
    if (migration.completed && !open)
      return route.fulfill({status:503,json:{error:'migration_maintenance'}});
    return route.fulfill({json:{account_id:'test',user_id:'member',agents:[]}});
  });
  await migration.open(page);
  await page.evaluate(() => {
    const channel = new BroadcastChannel('ogmemory-viewer-api-key-sync');
    channel.postMessage({type:'update',apiKey:'member-key'});
    channel.close();
  });
  await page.waitForFunction(() => state.tenantScope?.user_id === 'member');
  const panel = page.frameLocator('#migration-frame');
  if (deniedFirst) {
    rejectStatus();
    await panel.locator('#login-panel').waitFor();
  }
  migration.release();
  await page.waitForFunction(() => migrationTreeInvalidated(), null, {timeout:requestTimeout});
  assert.equal(await page.evaluate(() => migrationTargetReady), false);
  if (!deniedFirst) rejectStatus();
  await panel.locator('#login-panel').waitFor();
  assert.equal(await panel.locator('#operations').isVisible(), false);
  await page.locator('.app-sidebar [data-view="memory"]').click();
  await page.locator('#directory-refresh-status').getByText('目标业务尚未确认开放', {exact:false}).waitFor();
  await page.waitForFunction(() => !activeTreeLoad);
  assert.equal(await tree.getByText('member', {exact:true}).count(), 0);
  open = true;
  await page.locator('#refresh-button').click();
  await tree.getByText('member', {exact:true}).waitFor();
});

test('spaces load independently after migration in tenant administration', async t => {
  const migration = pausedMigration(t, 'tenant-import');
  const page = await viewer(t, migration.api, {}, '/memory-viewer/');
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  let directoryOffline = false;
  const scope = {account_id:'test',user_id:'tester',agents:[],admin_mode:true,role:'ROOT'};
  await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route => directoryOffline
    ? route.fulfill({status:503,json:{error:'目录暂不可用'}}) : route.fulfill({json:scope}));
  await page.route(url => url.pathname === '/api/v1/memory-viewer/admin/tree', route =>
    route.fulfill({json:{account_id:'test',accounts:[{account_id:'test'}],users:[],agents:[]}}));
  await page.locator('#refresh-button').click();
  const tenants = page.locator('.app-sidebar [data-view="tenants"]');
  await tenants.waitFor();
  await migration.open(page);
  await tenants.click();
  migration.release();
  await page.waitForFunction(() => migrationTreeInvalidated() && state.tenantDirectoryChanged && !activeTreeLoad);
  directoryOffline = true;
  const space = {space_id:'current',name:'Current Team',owner_user_id:'tester',members:[],sources:[]};
  await page.route(url => url.pathname.startsWith('/management/spaces'), route => {
    const url = new URL(route.request().url());
    if (url.pathname !== '/management/spaces') return route.fulfill({json:{items:[],capabilities:{}}});
    return route.fulfill({json:url.searchParams.has('space_id') ? {space} : {items:[space]}});
  });
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  await page.locator('#space-header').getByText('Current Team').waitFor();
  await page.locator('.app-sidebar [data-view="memory"]').click();
  await page.locator('#directory-refresh-status').getByText('目录暂不可用',{exact:false}).waitFor();
});

for (const directory of ['ready', 'offline', 'maintenance', 'probe-from-memory', 'slow-list', 'slow-directory']) test('migration recovery loads only the new identity spaces / ' + directory, async t => {
  const fromMemory = directory === 'probe-from-memory';
  const initiallyReady = directory !== 'maintenance' && !fromMemory;
  const migration = pausedMigration(t, 'identity-switch-target', 'import', initiallyReady);
  let businessOpen = initiallyReady;
  let blockedReads = 0;
  const page = await viewer(t, (route, endpoint) => {
    if (route.request().headers()['x-api-key'] === 'member-key')
      return route.fulfill({status:403,json:{error:'ROOT required'}});
    if (endpoint === 'status' && migration.completed && !initiallyReady)
      return route.fulfill({status:503,json:{error:'状态暂不可用'}});
    return migration.api(route, endpoint);
  }, {}, '/memory-viewer/');
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  let releaseList, releaseDirectory;
  const listPending = new Promise(resolve => { releaseList = resolve; });
  const directoryPending = new Promise(resolve => { releaseDirectory = resolve; });
  t.after(() => { releaseList(); releaseDirectory(); });
  let memberLists = 0;
  await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', async route => {
    const member = route.request().headers()['x-api-key'] === 'member-key';
    if (member && directory === 'slow-directory') await directoryPending;
    if (member && directory === 'offline') return route.fulfill({status:503,json:{error:'目录暂不可用'}});
    if (member && !businessOpen) {
      blockedReads++;
      return route.fulfill({status:503,json:{error:'migration_maintenance'}});
    }
    return route.fulfill({json:{account_id:'test',user_id:member ? 'member' : 'tester',agents:[]}});
  });
  const details = [];
  await page.route(url => url.pathname.startsWith('/management/spaces'), async route => {
    const url = new URL(route.request().url());
    const member = route.request().headers()['x-api-key'] === 'member-key';
    const space = {space_id:member ? 'member-team' : 'original-team',name:member ? 'Member Team' : 'Original Team',
      owner_user_id:member ? 'member' : 'tester',authz_rev:1,members:[],sources:[]};
    if (url.pathname.endsWith('/permissions')) return route.fulfill({json:{capabilities:{}}});
    if (url.pathname !== '/management/spaces') return route.fulfill({json:{items:[]}});
    if (url.searchParams.has('space_id')) {
      details.push([member,url.searchParams.get('space_id')]);
      return route.fulfill({json:{space}});
    }
    if (member) {
      memberLists++;
      if (directory === 'slow-list') await listPending;
    }
    return route.fulfill({json:{items:[space]}});
  });
  await migration.open(page);
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  await page.locator('#space-header').getByText('Original Team').waitFor();
  migration.release();
  await page.waitForFunction(() => migrationTreeInvalidated());
  await page.evaluate(() => {
    const channel = new BroadcastChannel('ogmemory-viewer-api-key-sync');
    channel.postMessage({type:'update',apiKey:'member-key'});
    channel.close();
  });
  if (directory === 'slow-list') {
    await page.waitForFunction(() => state.tenantScope?.user_id === 'member' && !activeTreeLoad);
    const refresh = page.locator('#refresh-button');
    assert.equal(await refresh.getAttribute('aria-busy'), 'true');
    await refresh.press('Enter');
    await refresh.press('Enter');
    releaseList();
  }
  if (!initiallyReady) {
    await page.waitForFunction(() => sessionStorage.getItem('ogmemory-viewer-api-key') === 'member-key');
    await page.waitForFunction(() => !document.querySelector('#refresh-button').classList.contains('loading'));
    assert.equal(blockedReads, 1);
    const feedback = page.locator('#space-message');
    await feedback.getByText('目标仍在维护', {exact:false}).waitFor();
    const refresh = page.locator('#refresh-button');
    const label = await refresh.getAttribute('aria-label');
    const pending = await pauseNextRequest(t, page, url => url.pathname === '/api/v1/memory-viewer/scope',
      route => route.fulfill({status:503,json:{error:'连接暂不可用'}}));
    if (fromMemory) {
      await pending.captureDuring(() => page.locator('.app-sidebar [data-view="memory"]').click());
      await page.locator('.app-sidebar [data-view="spaces"]').click();
    } else {
      await pending.captureDuring(() => refresh.click());
    }
    assert.equal(await feedback.textContent(), '正在检查目标状态…');
    assert(await feedback.isVisible());
    assert.equal(await feedback.evaluate(node => node.classList.contains('error')), false);
    const announcement = await feedback.evaluateHandle(node => node.firstChild);
    await page.locator('.app-sidebar [data-view="spaces"]').click();
    assert(await feedback.evaluate((node, original) => node.firstChild === original, announcement));
    await announcement.dispose();
    // Identical error text is not a pending announcement.
    await page.evaluate(() => window.sharedSpaces.notify('正在检查目标状态…', true));
    await page.locator('.app-sidebar [data-view="spaces"]').click();
    assert.equal(await feedback.evaluate(node => node.classList.contains('error')), false);
    assert.equal(await feedback.textContent(), '正在检查目标状态…');
    assert.equal(memberLists, 0);
    assert.equal(await refresh.getAttribute('aria-busy'), 'true');
    assert.equal(await refresh.getAttribute('aria-label'), label);
    await refresh.press('Enter');
    pending.release();
    await feedback.getByText('连接暂不可用', {exact:false}).waitFor();
    assert.equal(await refresh.getAttribute('aria-busy'), 'false');
    assert.equal(blockedReads, 1);
    assert.equal(await page.getByText('Original Team',{exact:true}).count(), 0);
    assert.equal(await page.locator('#space-picker option').filter({hasText:'Member Team'}).count(), 0);
    businessOpen = true;
    await page.locator('#refresh-button').click();
  }
  await page.locator('#space-header').getByText('Member Team').waitFor();
  await page.locator('#refresh-button[aria-busy="false"]').waitFor({timeout:requestTimeout});
  assert.equal(memberLists, 1);
  assert.equal(await page.locator('#space-picker option:checked').textContent(), 'Member Team');
  assert.equal(await page.getByText('Original Team',{exact:true}).count(), 0);
  assert(details.some(([member,id]) => member && id === 'member-team'));
  assert(!details.some(([member,id]) => member && id === 'original-team'));
  if (directory === 'slow-directory') {
    await page.locator('.app-sidebar [data-view="memory"]').click();
    assert.equal(await page.locator('#refresh-button').getAttribute('aria-busy'), 'true');
    releaseDirectory();
    await page.locator('#hierarchy-tree').getByText('member', {exact:true}).waitFor();
    assert.equal(await page.locator('#refresh-button').getAttribute('aria-busy'), 'false');
  }
});

for (const initiallyReady of [false, true]) test('stale ACL draft identifies team and memory and describes refresh versus leave / ready=' + initiallyReady, async t => {
  const migration = pausedMigration(t, 'acl-target', 'import', initiallyReady);
  let gateOpen = initiallyReady;
  const page = await viewer(t, (route, endpoint) => {
    if (endpoint === 'status' && migration.completed && !gateOpen)
      return route.fulfill({status:503,json:{error:'状态暂不可用'}});
    return migration.api(route, endpoint);
  }, {}, '/memory-viewer/');
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  await page.route(url => url.pathname === '/api/v1/memory-viewer/scope', route =>
    migration.completed && !gateOpen
      ? route.fulfill({status:503,json:{error:'migration_maintenance'}})
      : route.fulfill({json:{account_id:'test',user_id:'tester',agents:[]}}));
  await page.route(url => url.pathname.startsWith('/management/spaces'), route => {
    const url = new URL(route.request().url());
    const space = {space_id:'team-id',name:'同名团队',owner_user_id:'tester',
      authz_rev:1,members:[{principal:'user:tester',role:'owner'},{principal:'user:reader',role:'member'}]};
    if (url.pathname.endsWith('/permissions')) return route.fulfill({json:{capabilities:{manage_acl:true}}});
    if (url.pathname.endsWith('/items')) return route.fulfill({json:{items:[
      {item_id:'memory-id',title:'同名记忆',content:'test',acl_mode:'inherit',readers:[]},
    ]}});
    return route.fulfill({json:url.searchParams.has('space_id') ? {space} : {items:[space]}});
  });
  await migration.open(page);
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  await page.getByRole('button', {name:'查看详情'}).click();
  await page.locator('[data-space-action="edit-acl"]').click();
  const acl = page.locator('[data-space-form="acl"]');
  await acl.locator('[name="acl_mode"]').selectOption('restricted');
  migration.release();
  await page.locator('#space-message').getByText('未保存的更改已保留', {exact:false}).waitFor();
  const leave = page.getByRole('button', {name:'记忆',exact:true});
  const dialog = page.getByRole('dialog', {name:'放弃未保存的更改？'});
  const impact = dialog.locator('#space-delete-impact');
  if (!initiallyReady) {
    await page.locator('.app-sidebar [data-view="spaces"]').click();
    assert.equal(await dialog.count(), 0);
    assert.equal(await acl.locator('[name="acl_mode"]').inputValue(), 'restricted');
    await leave.click();
    await impact.getByText('待目标业务开放方可查看、复制草稿；放弃后离开团队空间', {exact:false}).waitFor();
    assert.equal(await page.locator('#space-draft-copy').count(), 0);
    await dialog.getByRole('button', {name:'保留草稿'}).click();
    gateOpen = true;
    await page.locator('#refresh-button').click();
  }
  const copy = page.locator('#space-draft-copy textarea');
  await copy.waitFor();
  assert.match(await copy.inputValue(), /团队空间：team-id（同名团队）/);
  assert.match(await copy.inputValue(), /团队记忆：memory-id（同名记忆）/);
  assert.match(await copy.inputValue(), /读取方式：restricted/);
  await leave.click();
  await impact.getByText('保留后可查看、复制草稿；放弃后离开团队空间', {exact:false}).waitFor();
  await dialog.getByRole('button', {name:'保留草稿'}).click();
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  await impact.getByText('保留后可查看、复制草稿；放弃后读取最新团队空间', {exact:false}).waitFor();
  await dialog.getByRole('button', {name:'保留草稿'}).click();
  await page.locator('#refresh-button').click();
  await impact.getByText('保留后可查看、复制草稿；放弃后读取最新团队空间', {exact:false}).waitFor();
  await dialog.getByRole('button', {name:'放弃更改'}).click();
  await page.getByRole('button', {name:'查看详情'}).waitFor();
  assert.equal(await copy.count(), 0);
});

for (const failAt of ['list', 'detail', 'tab']) test('team refresh preserves concrete read failure and safe navigation / ' + failAt, async t => {
  const migration = pausedMigration(t, 'team-partial-' + failAt);
  const page = await viewer(t, migration.api, {}, '/memory-viewer/');
  await page.locator('#hierarchy-tree').getByText('tester', {exact:true}).waitFor();
  let fail = true;
  await page.route(url => url.pathname.startsWith('/management/spaces'), route => {
    const url = new URL(route.request().url());
    const fresh = migration.completed;
    const space = {space_id:'team',name:fresh ? 'New Team' : 'Old Team',owner_user_id:'tester',members:[],sources:[]};
    const other = {...space,space_id:'other',name:'Other Team'};
    const id = url.searchParams.get('space_id');
    const kind = url.pathname === '/management/spaces' ? (id ? 'detail' : 'list')
      : url.pathname.endsWith('/items') ? 'tab' : 'other';
    if (fresh && fail && kind === failAt && id !== 'other' && !url.pathname.includes('/other/'))
      return route.fulfill({status:503,json:{error:'具体读取失败-' + failAt}});
    if (url.pathname.endsWith('/permissions')) return route.fulfill({json:{capabilities:{}}});
    if (url.pathname !== '/management/spaces') return route.fulfill({json:{items:[]}});
    return route.fulfill({json:id ? {space:id === 'other' ? other : space} : {items:[space,other]}});
  });
  await migration.open(page);
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  await page.locator('#space-header').getByText('Old Team').waitFor();
  await page.locator('#space-body .space-cards').waitFor();
  migration.release();
  await page.locator('#space-message').getByText('具体读取失败-' + failAt).waitFor();
  if (failAt === 'list') {
    assert(await page.locator('.space-layout').evaluate(el => el.inert));
    fail = false;
    await page.locator('#refresh-button').click();
    await page.locator('#space-header').getByText('New Team').waitFor();
  } else {
    const picker = page.locator('#space-picker');
    await page.waitForFunction(() => !document.querySelector('.space-layout').inert);
    assert.equal(await page.locator('#space-message').textContent(), '具体读取失败-' + failAt);
    if (failAt === 'tab') {
      await page.locator('#space-tab-members').click();
      await page.locator('#space-members').waitFor();
    }
    await picker.selectOption('other');
    await page.locator('#space-header').getByText('Other Team').waitFor();
  }
  assert.equal(await page.locator('#space-header').getByText('Old Team').count(), 0);
});

test('a delayed migration login cannot clear a team space draft without confirmation', async t => {
  let releaseLogin;
  const pendingLogin = new Promise(resolve => { releaseLogin = resolve; });
  t.after(() => releaseLogin());
  const page = await viewer(t, async route => {
    if (route.request().headers()['x-api-key'] !== 'root-key')
      return route.fulfill({status:401,json:{error:'需要 ROOT 密钥'}});
    await pendingLogin;
    return route.fulfill({json:status([])});
  }, {}, '/memory-viewer/#migration');
  const panel = page.frameLocator('#migration-frame');
  await submitRootLogin(page, panel);
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  const name = page.getByRole('textbox', {name:'团队空间名称'});
  await name.fill('未保存的空间');
  releaseLogin();
  await page.getByRole('button', {name:'继续编辑'}).click();
  assert.equal(await name.inputValue(), '未保存的空间');
  assert.equal(await page.evaluate(() => sessionStorage.getItem('ogmemory-viewer-api-key')), null);

  await page.getByRole('link', {name:'导入导出'}).click();
  await page.getByRole('button', {name:'放弃更改'}).click();
  await panel.locator('#root-key').fill('root-key');
  await panel.getByRole('button', {name:'连接当前实例'}).click();
  await panel.getByRole('tab', {name:'导出记忆'}).waitFor();
  assert.equal(await page.evaluate(() => sessionStorage.getItem('ogmemory-viewer-api-key')), 'root-key');
});

test('migration and cross-tab key updates use one draft confirmation', async t => {
  let allowLogin;
  const pendingLogin = new Promise(resolve => { allowLogin = resolve; });
  t.after(() => allowLogin());
  const page = await viewer(t, async route => {
    if (route.request().headers()['x-api-key'] === 'root-key') {
      await pendingLogin;
      return route.fulfill({json:status([])});
    }
    return route.fulfill({status:401,json:{error:'需要 ROOT 密钥'}});
  }, {}, '/memory-viewer/#migration');
  const panel = page.frameLocator('#migration-frame');
  await submitRootLogin(page, panel);
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  await page.getByRole('textbox', {name:'团队空间名称'}).fill('未保存的空间');
  allowLogin();
  const dialog = page.getByRole('dialog', {name:'放弃未保存的更改？'});
  await dialog.waitFor();
  await page.evaluate(timeout => new Promise((resolve, reject) => {
    const sender = new BroadcastChannel('ogmemory-viewer-api-key-sync');
    const receiver = new BroadcastChannel('ogmemory-viewer-api-key-sync');
    const closeChannels = () => { sender.close(); receiver.close(); };
    const timer = setTimeout(() => {
      closeChannels();
      reject(new Error('Cross-tab API key update was not delivered'));
    }, timeout);
    receiver.addEventListener('message', () => {
      clearTimeout(timer);
      closeChannels();
      resolve();
    }, { once: true });
    sender.postMessage({type:'update', apiKey:'cross-tab-key'});
  }), requestTimeout);
  assert.equal(await page.locator('dialog.space-delete-dialog[open]').count(), 1);
  assert.equal(await page.evaluate(() => sessionStorage.getItem('ogmemory-viewer-api-key')), null);
  await dialog.getByRole('button', {name:'放弃更改'}).click();
  await dialog.waitFor({state:'hidden'});
  assert.equal(await page.evaluate(() => sessionStorage.getItem('ogmemory-viewer-api-key')), 'cross-tab-key');
});

test('a clean team space refresh does not block navigation or alter migration history', async t => {
  const page = await viewer(t, route => route.fulfill({json:status([])}), {}, '/memory-viewer/#migration');
  await page.locator('.app-sidebar [data-view="spaces"]').click();
  await page.getByRole('textbox', {name:'团队空间名称'}).waitFor();

  let releaseRefresh;
  const held = new Promise(resolve => { releaseRefresh = resolve; });
  t.after(() => releaseRefresh());
  await page.route(url => url.pathname === '/management/spaces', async route => {
    await held;
    await route.fulfill({json:{items:[]}});
  });
  await Promise.all([
    page.waitForRequest(request => request.method() === 'GET'
      && new URL(request.url()).pathname === '/management/spaces', {timeout:requestTimeout}),
    page.locator('#refresh-button').click(),
  ]);
  await page.locator('.app-sidebar [data-view="dashboard"]').click();
  await page.locator('#dashboard-view').waitFor({timeout:5000});
  await page.goBack();
  await page.waitForURL('**/memory-viewer/#migration');
  const refreshResponse = page.waitForResponse(response => new URL(response.url()).pathname === '/management/spaces');
  releaseRefresh();
  await refreshResponse;
  await page.frameLocator('#migration-frame').getByRole('tab', {name:'导出记忆'}).waitFor();
  await page.goForward();
  await page.waitForURL('**/memory-viewer/#dashboard');
});

for (const loginFirst of [false, true]) {
  test(`browser back and migration login serialize draft decisions (login first: ${loginFirst})`, async t => {
    let releaseLogin;
    const pendingLogin = new Promise(resolve => { releaseLogin = resolve; });
    t.after(() => releaseLogin());
    const page = await viewer(t, async route => {
      if (route.request().headers()['x-api-key'] !== 'root-key')
        return route.fulfill({status:401,json:{error:'需要 ROOT 密钥'}});
      await pendingLogin;
      return route.fulfill({json:status([])});
    }, {}, '/memory-viewer/#migration');
    const panel = page.frameLocator('#migration-frame');
    await page.evaluate(() => {
      window.addEventListener('message', event => {
        if (event.data?.type === 'memory-migration:login') document.body.dataset.testLoginReceived = 'true';
      });
    });
    await submitRootLogin(page, panel);
    await page.locator('.app-sidebar [data-view="spaces"]').click();
    await page.getByRole('textbox', {name:'团队空间名称'}).fill('未保存的空间');
    const dialog = page.getByRole('dialog', {name:'放弃未保存的更改？'});
    if (loginFirst) {
      releaseLogin();
      await dialog.waitFor();
      await page.goBack();
    } else {
      await page.goBack();
      await dialog.waitFor();
      releaseLogin();
    }
    await page.waitForURL('**/memory-viewer/#migration');
    await page.locator('body[data-test-login-received=true]').waitFor({state:'attached'});
    assert.equal(await page.locator('dialog.space-delete-dialog[open]').count(), 1);
    assert.equal(await page.evaluate(() => sessionStorage.getItem('ogmemory-viewer-api-key')), null);
    await dialog.getByRole('button', {name:'放弃更改'}).click();
    await panel.getByRole('tab', {name:'导出记忆'}).waitFor();
    assert.equal(await dialog.count(), 0);
    assert.equal(await page.evaluate(() => sessionStorage.getItem('ogmemory-viewer-api-key')), 'root-key');
  });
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
  const [text] = await Promise.all([
    page.waitForEvent('dialog', {timeout:requestTimeout}).then(async dialog => {
      const message = dialog.message();
      await dialog.dismiss();
      return message;
    }),
    page.click('#import'),
  ]);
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
