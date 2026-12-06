// Driven by test_web_recovers_after_shared_permissions_are_committed.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');

const config = JSON.parse(fs.readFileSync(0, 'utf8'));
const root = {'X-API-Key': config.rootKey};

async function waitForFile(file) {
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (fs.existsSync(file) && fs.statSync(file).size) return fs.readFileSync(file, 'utf8');
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  assert.fail('Missing recovery checkpoint: ' + file);
}

async function login(page) {
  await page.goto(config.baseUrl + '/memory-viewer/migration');
  await page.locator('#root-key').fill(config.rootKey);
  await page.locator('#login-panel [type=submit]').click();
  await page.locator('#operations').waitFor({state:'visible'});
}

async function run() {
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH});
  try {
    const importing = await browser.newContext();
    const page = await importing.newPage();
    page.on('dialog', dialog => dialog.accept());
    await login(page);
    await page.click('#tab-import');
    await page.locator('#file').setInputFiles(config.archive);
    await page.waitForFunction(() => !document.querySelector('#import').disabled);
    assert.equal(JSON.parse(await page.locator('#plan').textContent()).shared_spaces.action, 'import');
    const submitted = page.waitForResponse(response => response.url().endsWith('/api/v1/migration/jobs')
      && response.request().method() === 'POST');
    await page.click('#import');
    const {job_id: task} = await (await submitted).json();
    await importing.close();
    await waitForFile(config.restarted);

    const fresh = await browser.newContext();
    const recovery = await fresh.newPage();
    recovery.on('dialog', dialog => dialog.accept());
    await login(recovery);
    await recovery.locator('#phase').filter({hasText:'进程中断'}).waitFor();
    const query = () => recovery.request.post(config.baseUrl + '/api/spaces/search', {
      headers:{'X-API-Key':config.memberKey}, data:{query:'compact', space_ids:['team'], mode:'keyword'},
    });
    assert.equal((await query()).status(), 503);
    await recovery.click('#recover');
    const checkpoint = name => path.join(config.checkpoints, name);
    const getStatus = async () => (await recovery.request.get(config.baseUrl + '/api/v1/migration/status',
      {headers:root})).json();
    assert.equal(await waitForFile(checkpoint('restoring')), task);
    const restoring = (await getStatus()).maintenance;
    assert.equal(restoring.phase, 'drain');
    assert.equal(restoring.data_phase, 'modifying');
    assert.equal(restoring.drain, undefined);
    assert.equal((await query()).status(), 503);
    fs.writeFileSync(checkpoint('restoring.release'), '');
    assert.equal(await waitForFile(checkpoint('refreshing')), task);
    const {maintenance} = await getStatus();
    assert.equal(maintenance.data_phase, 'restored');
    assert.equal(maintenance.phase, 'refresh');
    assert.equal((await query()).status(), 503);
    fs.writeFileSync(checkpoint('refreshing.release'), '');
    await recovery.locator('#connection').filter({hasText:'业务已开放'}).waitFor();
    const status = await getStatus();
    assert.equal(status.maintenance, null);
    assert.equal(status.jobs.find(job => job.kind === 'recover' && job.recover_task === task).result.outcome, 'restored');
    const result = await query();
    assert.equal(result.status(), 200);
    assert.equal((await result.json()).total, 0);
  } finally {
    await browser.close();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
