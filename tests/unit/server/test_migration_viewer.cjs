const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const script = readFileSync(path.join(__dirname, '../../../server/memory_viewer_static/online-migration.js'), 'utf8');
class Element {
  constructor() { this.children = []; this.files = []; this.checked = true; this.attributes = {}; this.click = () => {}; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  setAttribute(key, value) { this.attributes[key] = value; }
  removeAttribute(key) { delete this.attributes[key]; if (key === 'value') delete this.value; }
}
async function viewer(storage = new Map()) {
  const nodes = new Map();
  const el = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  let response = {mode:'online', storage:'sql', vector:'opengauss', jobs:[]};
  let error = null, status = 200;
  const ctx = vm.createContext({document:{getElementById:el, createElement:() => new Element(), documentElement:{dataset:{}}}, localStorage:{getItem:()=>null},
    sessionStorage:{getItem:k=>storage.get(k) ?? null,setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)}, location:{origin:"http://target.test"},crypto:require("node:crypto").webcrypto, confirm:()=>true, setTimeout, AbortSignal, fetch:async () => { if (error) throw error; return {ok:status < 400,status,json:async()=>response}; }});
  vm.runInContext(script, ctx);
  await new Promise(setImmediate);
  return {ctx, el, respond:data => {response = data; error = null;}, reject:e => {error = e;}, status:code => {status = code;}};
}
test('viewing historical jobs cannot unlock a running migration', async () => {
  const v = await viewer();
  v.respond({mode:'online', storage:'sql', vector:'opengauss', jobs:[{id:'old',kind:'export',status:'succeeded'}, {id:'running',kind:'import',status:'running'}]});
  await v.ctx.refresh({resume:false});
  v.el('history').children[0].onclick();
  assert.equal(v.el('export').disabled, true);
  assert.match(v.el('error').textContent, /当前任务/);
});
test('unknown submission outcome stays locked until server status is recovered', async () => {
  const v = await viewer();
  v.reject(new Error('connection lost'));
  await assert.rejects(v.ctx.submit('export'), /connection lost/);
  assert.equal(v.el('export').disabled, true);
  v.respond({mode:'online',storage:'sql',vector:'opengauss',jobs:[]});
  await v.ctx.refresh({resume:false});
  assert.equal(v.el('export').disabled, true);
});
test('restored preflight can be selected, but choosing a new file invalidates it', async () => {
  const v = await viewer();
  v.ctx.applyPlan({id:'plan',result:{artifact_id:'old-file',data:{nodes:{count:2}}}});
  assert.equal(v.el('import').disabled, false);
  v.el('file').files = [{name:'new.tar.gz'}];
  v.el('file').onchange();
  assert.equal(v.el('import').disabled, true);
  assert.equal(v.el('plan').textContent, '');
});
test('unknown totals are indeterminate and successful tasks complete the progress bar', async () => {
  const v = await viewer();
  v.ctx.showJob({kind:'import',phase:'reindexing',status:'running',index_records:12});
  assert.equal(v.el('progress').value, undefined);
  assert.match(v.el('progress-label').textContent, /12/);
  v.ctx.showJob({kind:'import',phase:'complete',status:'succeeded'});
  assert.equal(v.el('progress').value, 100);
});

test('expired authentication invalidates the import plan and download action', async () => {
  const v = await viewer();
  v.ctx.applyPlan({id:'plan',result:{artifact_id:'old-file'}});
  v.ctx.offerDownload({id:'old-export'});
  v.status(401);
  await assert.rejects(v.ctx.refresh(), /HTTP 401/);
  assert.equal(v.el('operations').hidden, true);
  assert.equal(v.el('import').disabled, true);
  assert.equal(v.el('download').hidden, true);
  assert.equal(v.el('plan').textContent, '');
  v.status(200);
  await v.ctx.refresh({resume:false});
  assert.equal(v.el('import').disabled, true);
});

const statusData = jobs => ({mode:'online',storage:'sql',vector:'opengauss',jobs});
const responseData = data => ({ok:true,status:200,json:async()=>data});
test('a delayed status snapshot cannot unlock a newly submitted task', async () => {
  const v = await viewer(); let finishStatus;
  v.ctx.fetch = async url => {
    if (url.endsWith('/status')) return new Promise(resolve => {finishStatus = resolve;});
    if (url.endsWith('/jobs')) return responseData({job_id:'new-job'});
    return new Promise(()=>{});
  };
  const stale = v.ctx.refresh();
  void v.ctx.submit('export');
  await new Promise(setImmediate);
  finishStatus(responseData(statusData([]))); await stale;
  assert.equal(v.el('export').disabled, true);
  assert.equal(v.el('file').disabled, true);
  assert.equal(vm.runInContext('activeJob', v.ctx), 'new-job');
});
test('a task discovered after completion is watched until controls unlock', async () => {
  const v = await viewer(); const requests = []; let statuses = 0;
  v.ctx.fetch = async url => {
    requests.push(url);
    if (url.endsWith('/status')) return responseData(statusData(statuses++ === 0 ? [{id:'next',kind:'export',status:'running'}] : []));
    return responseData({id:url.split('/').pop(),kind:'export',status:'succeeded'});
  };
  await v.ctx.watch('old');
  await new Promise(setImmediate);
  assert.equal(requests.some(url => url.endsWith('/jobs/next')), true);
  assert.equal(v.el('export').disabled, false);
  assert.equal(vm.runInContext('activeJob', v.ctx), null);
});

test('unknown instance request locks new files and cannot silently reuse another package', async () => {
  const v = await viewer();
  vm.runInContext("artifactId='package-a'",v.ctx);
  v.reject(new Error('connection lost'));
  await assert.rejects(v.ctx.submit('preflight'), /connection lost/);
  v.respond({mode:'online',storage:'sql',vector:'opengauss',jobs:[]});
  await v.ctx.refresh({resume:false});
  assert.equal(v.el('file').disabled,true);
  vm.runInContext("artifactId='package-b'",v.ctx);
  await assert.rejects(v.ctx.submit('preflight'), /上次提交尚未确认/);
  const sent=[];
  v.ctx.fetch=async (url,options) => {
    if(url.endsWith('/jobs')) {sent.push(JSON.parse(options.body));return responseData({job_id:'retry'});}
    if(url.endsWith('/jobs/retry')) return responseData({id:'retry',kind:'preflight',status:'failed',error:'test'});
    return responseData({mode:'online',storage:'sql',vector:'opengauss',jobs:[]});
  };
  await v.ctx.submit('preflight',{retry:true});
  assert.equal(sent[0].artifact_id,'package-a');
});

test('recovery uses the interrupted import ID from the maintenance gate', async () => {
  const v = await viewer();
  const failed = {id:'original', kind:'import', status:'failed', error:'导入中断'};
  v.respond({...statusData([failed]), maintenance:{id:'original',mode:'import'}});
  await v.ctx.refresh();
  assert.equal(v.el('recover').hidden, false);
  assert.equal(v.el('task-error').textContent, '导入中断');
  let payload;
  v.ctx.fetch = async (url, options) => {
    if (url.endsWith('/jobs')) {
      payload = JSON.parse(options.body);
      return responseData({job_id:'recovery'});
    }
    if (url.endsWith('/jobs/recovery')) {
      return responseData({id:'recovery',kind:'recover',status:'succeeded',result:{outcome:'restored'}});
    }
    return responseData(statusData([]));
  };
  await v.el('recover').onclick();
  assert.equal(payload.kind, 'recover');
  assert.equal(payload.recover_task, 'original');
  assert.equal(v.el('recover').hidden, true);
});

test('late history selection cannot replace the selected preflight', async () => {
  const v = await viewer();
  const plans = ['a', 'b'].map(id => ({id, kind:'preflight',status:'succeeded',result:{artifact_id:id}}));
  v.respond(statusData(plans)); await v.ctx.refresh();
  let resolveFirst;
  v.ctx.fetch = async url => url.endsWith('/a') ? new Promise(resolve=>{resolveFirst=resolve;}) : responseData(plans[1]);
  const [a,b] = v.el('history').children;
  const late = a.onclick(); await b.onclick(); resolveFirst(responseData(plans[0])); await late;
  assert.equal(vm.runInContext('preflightId',v.ctx), 'b');
});

test('restored data stays distinct from reopening the current gate', async () => {
  const v = await viewer();
  v.respond({...statusData([]), maintenance:{id:'current',mode:'import',phase:'refresh',data_phase:'restored'}});
  await v.ctx.refresh(); v.ctx.showJob({id:'older',kind:'recover',status:'succeeded',result:{outcome:'restored'}});
  assert.match(v.el('connection').textContent,/仍在维护/);
  assert.doesNotMatch(v.el('phase').textContent,/业务已开放/);
});

test('a lost submit response survives a reload with the original request and artifact', async () => {
  const storage = new Map();
  const first = await viewer(storage);
  vm.runInContext("artifactId='original-upload'", first.ctx);
  let original;
  first.ctx.fetch = async (_, options) => {
    original = JSON.parse(options.body);
    throw new Error('response lost');
  };
  await assert.rejects(first.ctx.submit('preflight'), /response lost/);
  const next = await viewer(storage);
  let retry;
  next.ctx.fetch = async (url,options) => {
    if (url.endsWith('/status')) return responseData(statusData([]));
    if (options.method === 'POST') {
      retry = JSON.parse(options.body);
      return responseData({job_id:original.request_id});
    }
    if (!retry) return {ok:false,status:404,json:async()=>({error:'missing'})};
    return responseData({id:original.request_id,kind:'preflight',status:'failed',error:'fixture'});
  };
  await next.el('retry-status').onclick();
  assert.equal(retry,undefined);
  await next.el('retry-submit').onclick();
  assert.deepEqual(retry,original);
  assert.equal(storage.has('ogmemory-migration-pending'),false);
});

test('reconnecting during maintenance validates the key against migration status', async () => {
  const storage = new Map(), v = await viewer(storage);
  v.status(401);
  await assert.rejects(v.ctx.refresh());
  assert.equal(v.el('login-panel').hidden, false);
  const connect = async key => {
    v.el('root-key').value = key;
    await v.el('login-panel').onsubmit({preventDefault() {}});
    assert.equal(v.el('root-key').value, '');
  };
  await connect('wrong');
  assert.equal(storage.has('ogmemory-viewer-api-key'), false);
  v.ctx.fetch = async (url, options) => {
    assert.equal(url, '/api/v1/migration/status');
    assert.equal(options.headers['X-API-Key'], 'root');
    return responseData({...statusData([{id:'interrupted',kind:'import',status:'failed'}]), maintenance:{mode:'import',id:'interrupted'}});
  };
  await connect('root');
  assert.equal(storage.get('ogmemory-viewer-api-key'), 'root');
  assert.equal(v.el('login-panel').hidden, true);
  assert.equal(v.el('recover').hidden, false);
});

test('refresh applies the completed pending preflight even when another job is newer', async () => {
  const pending = {kind:'preflight',request_id:'mine',artifact_id:'upload'};
  const storage = new Map([['ogmemory-migration-pending',JSON.stringify(pending)]]);
  const v = await viewer(storage);
  v.respond(statusData(['other','mine'].map(id => ({id,kind:'preflight',status:'succeeded',
    result:{artifact_id:id === 'mine' ? 'upload' : 'unrelated'}}))));
  await v.el('retry-status').onclick();
  assert.equal(v.el('import').disabled, false);
  assert.equal(vm.runInContext('preflightId', v.ctx), 'mine');
  assert.equal(vm.runInContext('artifactId', v.ctx), 'upload');
  assert.equal(storage.has('ogmemory-migration-pending'), false);
});

test('refresh retires an import plan when its accepted submission lost the response', async () => {
  const storage = new Map(), v = await viewer(storage);
  v.ctx.applyPlan({id:'preview',result:{artifact_id:'upload'}});
  v.reject(new Error('lost'));
  await assert.rejects(v.ctx.submit('import'), /lost/);
  const {request_id:id} = JSON.parse(storage.get('ogmemory-migration-pending'));
  v.respond(statusData([{id,kind:'import',status:'succeeded'}]));
  await v.el('retry-status').onclick();
  assert.equal(v.el('import').disabled, true);
  assert.equal(storage.has('ogmemory-migration-pending'), false);
});

test('selecting a failed export hides the previous download', async () => {
  const v = await viewer();
  v.ctx.offerDownload({id:'previous'});
  const failed = {id:'failed',kind:'export',status:'failed',error:'failed'};
  v.respond(statusData([failed]));
  await v.ctx.refresh();
  v.respond(failed);
  await v.el('history').children[0].onclick();
  assert.equal(v.el('download').hidden, true);
});

for (const kind of ['preflight', 'export']) {
  test('a disconnected poll recovers the accepted ' + kind + ' by ID after reload', async () => {
    const storage = new Map(), first = await viewer(storage);
    first.ctx.fetch = async (url, options) => {
      if (options.method === 'POST') return responseData({job_id:'accepted'});
      throw new Error('poll disconnected');
    };
    await assert.rejects(first.ctx.submit(kind), /poll disconnected/);
    const next = await viewer(storage);
    const requests = [];
    next.ctx.fetch = async (url, options) => {
      assert.notEqual(options.method, 'POST');
      requests.push(url);
      return responseData(url.endsWith('/status') ? statusData([]) :
        {id:'accepted',kind,status:'succeeded',result:{artifact_id:'package'}});
    };
    await next.el('retry-status').onclick();
    assert.ok(requests.includes('/api/v1/migration/jobs/accepted'));
    assert.equal(storage.has('ogmemory-migration-pending'), false);
    if (kind === 'export') assert.equal(next.el('download').hidden, false);
    else assert.equal(next.el('import').disabled, false);
  });
}

for (const oldFirst of [true, false]) {
  test('overlapping ROOT logins ignore stale rejection, oldFirst=' + oldFirst, async () => {
    const storage = new Map(), v = await viewer(storage), replies = {};
    v.ctx.fetch = (_, options) => new Promise(resolve => { replies[options.headers['X-API-Key']] = resolve; });
    const login = key => {
      v.el('root-key').value = key;
      return v.el('login-panel').onsubmit({preventDefault() {}});
    };
    const old = login('wrong'), current = login('valid');
    const rejectOld = async () => { replies.wrong({ok:false,status:403,json:async()=>({error:'stale'})}); await old; };
    if (oldFirst) await rejectOld();
    replies.valid(responseData(statusData([]))); await current;
    if (!oldFirst) await rejectOld();
    assert.equal(storage.get('ogmemory-viewer-api-key'), 'valid');
    assert.equal(v.el('operations').hidden, false);
    assert.equal(v.el('error').textContent, '');
  });
}

test('selecting a historical preflight replaces the local selection and identifies the submitted archive', async () => {
  const v = await viewer();
  vm.runInContext("artifactId = 'archive-A'", v.ctx);
  v.el('file').value = 'A.tar.gz';
  v.ctx.applyPlan({id:'plan-A',result:{artifact_id:'archive-A'}});
  assert.equal(v.el('file').value, 'A.tar.gz');

  const historical = {id:'plan-B',kind:'preflight',status:'succeeded',result:{artifact_id:'archive-B'}};
  v.respond(statusData([historical]));
  await v.ctx.refresh();
  v.respond(historical);
  await v.el('history').children[0].onclick();
  assert.equal(v.el('file').value, '');
  assert.match(v.el('upload').textContent, /archive-B/);
  assert.equal(v.el('import').disabled, false);

  let prompt, payload;
  v.ctx.confirm = message => { prompt = message; return true; };
  v.ctx.fetch = async (url, options) => {
    if (options.method === 'POST') {
      payload = JSON.parse(options.body);
      return responseData({job_id:'import-B'});
    }
    return responseData(url.endsWith('/status') ? statusData([]) :
      {id:'import-B',kind:'import',status:'succeeded'});
  };
  await v.el('import').onclick();
  assert.ok(prompt.includes(payload.artifact_id));
  assert.equal(payload.artifact_id, 'archive-B');
  assert.equal(payload.preflight_id, 'plan-B');
});

test('arrow and boundary keys move the tab stop, selection and visible panel together', async () => {
  const v = await viewer();
  let focused;
  for (const name of ['export','import']) v.el('tab-' + name).focus = () => { focused = name; };
  for (const [from,key,to] of [['export','ArrowRight','import'],['import','Home','export'],
                              ['export','ArrowLeft','import'],['import','End','import']]) {
    let prevented = false;
    v.el('tab-' + from).onkeydown({key,preventDefault() { prevented = true; }});
    assert.ok(prevented);
    assert.equal(focused, to);
    for (const name of ['export','import']) {
      assert.equal(v.el('tab-' + name).tabIndex, name === to ? 0 : -1);
      assert.equal(v.el('tab-' + name).attributes['aria-selected'], String(name === to));
      assert.equal(v.el(name + '-panel').hidden, name !== to);
    }
  }
});

test('revealed ROOT key is masked and cleared when submitted', async () => {
  const v = await viewer();
  v.el('root-key').type = 'password';
  v.el('root-key').value = 'test';
  v.el('toggle-key').onclick();
  assert.equal(v.el('root-key').type, 'text');
  assert.equal(v.el('toggle-key').attributes['aria-label'], '隐藏 ROOT 密钥');
  await v.el('login-panel').onsubmit({preventDefault() {}});
  assert.equal(v.el('root-key').value, '');
  assert.equal(v.el('root-key').type, 'password');
  assert.equal(v.el('toggle-key').attributes['aria-label'], '显示 ROOT 密钥');
});

test('refresh binds download to the latest successful export and hides it after a failed export', async () => {
  const v = await viewer();
  v.ctx.offerDownload({id:'older'});
  v.respond(statusData([{id:'newer',kind:'export',status:'succeeded'}]));
  await v.ctx.refresh();
  assert.equal(v.el('download').hidden, false);
  let posted;
  v.ctx.document.createElement = () => Object.assign(new Element(), {
    submit() { posted = this.action; }, remove() {}
  });
  v.ctx.document.body = new Element();
  v.el('download').onclick();
  assert.equal(posted, '/api/v1/migration/jobs/newer/download');
  v.respond(statusData([{id:'failed',kind:'export',status:'failed',error:'export failed'}]));
  await v.ctx.refresh();
  assert.equal(v.el('download').hidden, true);
});

test('viewing a completed historical import preserves the selected preflight and upload status', async () => {
  const v = await viewer();
  v.ctx.applyPlan({id:'current-plan',created_at:20,result:{artifact_id:'current-archive'}});
  const upload = v.el('upload').textContent;
  const past = {id:'old-import',kind:'import',created_at:10,status:'succeeded'};
  v.respond(statusData([past])); await v.ctx.refresh();
  v.respond(past); await v.el('history').children[0].onclick();
  assert.equal(v.el('upload').textContent, upload);
  assert.equal(v.el('import').disabled, false);
  assert.equal(vm.runInContext('preflightId', v.ctx), 'current-plan');
  assert.equal(v.el('phase').textContent, '导入与校验完成');
});

test('observing another completed preflight does not select its archive for import', async () => {
  const v = await viewer();
  v.ctx.applyPlan({id:'my-plan',result:{artifact_id:'my-archive'}});
  const other = {id:'other-plan',kind:'preflight',status:'succeeded',result:{artifact_id:'other-archive'}};
  let polls = 0;
  v.ctx.fetch = async url => {
    if (url.endsWith('/status')) {
      return responseData(statusData([polls++ ? other : {...other,status:'running'}]));
    }
    return responseData(other);
  };
  await v.ctx.refresh();
  await new Promise(setImmediate);
  assert.equal(polls, 2);
  assert.equal(vm.runInContext('preflightId', v.ctx), 'my-plan');
  assert.equal(vm.runInContext('artifactId', v.ctx), 'my-archive');
  assert.equal(v.el('import').disabled, false);
});

test('a later completed import expires an old preflight and rechecks the same server archive', async () => {
  const v = await viewer();
  const plan = {id:'preview',kind:'preflight',created_at:10,status:'succeeded',result:{artifact_id:'archive'}};
  const imported = {id:'elsewhere',kind:'import',created_at:20,status:'succeeded'};
  v.ctx.applyPlan(plan);
  v.respond(statusData([imported,plan]));
  await v.ctx.refresh();
  assert.match(v.el('upload').textContent, /预检已过期/);
  assert.equal(v.el('plan').textContent, '');
  assert.equal(v.el('import').disabled, true);
  assert.equal(v.el('inspect').disabled, false);
  v.respond(plan);
  await v.el('history').children[1].onclick();
  assert.equal(v.el('import').disabled, true);
  let request;
  v.ctx.fetch = async (url, options) => {
    if (options.method === 'POST') {
      assert.ok(url.endsWith('/jobs'));
      request = JSON.parse(options.body);
      return responseData({job_id:'new-plan'});
    }
    const fresh = {...plan,id:'new-plan',created_at:30};
    return responseData(url.endsWith('/status') ? statusData([fresh,imported]) : fresh);
  };
  await v.el('inspect').onclick();
  assert.equal(request.artifact_id, 'archive');
  assert.equal(request.kind, 'preflight');
  assert.equal(v.el('import').disabled, false);
  assert.equal(vm.runInContext('preflightId',v.ctx),'new-plan');
});

test('a lost import submission cannot retry an expired preview after reload', async () => {
  const pending = {kind:'import',request_id:'possibly-lost',preflight_id:'old',artifact_id:'archive'};
  const storage = new Map([['ogmemory-migration-pending',JSON.stringify(pending)]]);
  const v = await viewer(storage), requests = [];
  v.ctx.fetch = async (url, options) => {
    requests.push([url, options.method]);
    if (url.endsWith('/status')) return responseData({...statusData([]),latest_successful_import_at:20});
    if (url.endsWith('/possibly-lost')) return {ok:false,status:404,json:async()=>({error:'missing'})};
    if (url.endsWith('/old')) return responseData({id:'old',kind:'preflight',created_at:10,status:'succeeded',
      result:{artifact_id:'archive'}});
    throw new Error('unexpected request');
  };
  await v.el('retry-status').onclick();
  assert.deepEqual(requests.map(([url])=>url), ['/api/v1/migration/status',
    '/api/v1/migration/jobs/possibly-lost','/api/v1/migration/jobs/old']);
  assert.equal(storage.has('ogmemory-migration-pending'),false);
  assert.equal(v.el('import').disabled,true);
  assert.equal(v.el('inspect').disabled,false);
  assert.match(v.el('upload').textContent,/预检已过期/);
});

test('failed recheck leaves the current archive available without an import action', async () => {
  const v = await viewer();
  v.ctx.applyPlan({id:'plan',created_at:5,result:{artifact_id:'archive'}});
  v.ctx.fetch = async (url, options) => {
    if (options.method === 'POST') return responseData({job_id:'recheck'});
    const failed = {kind:'preflight',id:'recheck',status:'failed',error:'invalid package'};
    return responseData(url.endsWith('/status') ? statusData([failed]) : failed);
  };
  await v.el('inspect').onclick();
  assert.match(v.el('upload').textContent,/预检失败.*archive/);
  assert.equal(v.el('task-error').textContent,'invalid package');
  assert.equal(v.el('inspect').disabled,false);
  assert.equal(v.el('import').disabled,true);
});

for (const rejected of [true, false]) {
  test('recheck reports its submission outcome before a receipt arrives: rejected=' + rejected, async () => {
    const storage = new Map(), v = await viewer(storage);
    v.ctx.applyPlan({id:'plan',created_at:5,result:{artifact_id:'archive'}});
    v.ctx.fetch = async () => {
      if (rejected) return {ok:false,status:409,json:async()=>({error:'busy'})};
      throw new Error('disconnected');
    };
    await v.el('inspect').onclick();
    assert.match(v.el('upload').textContent, rejected ? /预检提交失败/ : /预检提交待确认/);
    assert.match(v.el('phase').textContent, rejected ? /请求被拒绝/ : /结果待确认/);
    assert.equal(v.el('import').disabled,true);
    assert.equal(vm.runInContext('artifactId',v.ctx),'archive');
    assert.equal(storage.has('ogmemory-migration-pending'),!rejected);
  });
}

for (const stage of ['headers', 'body']) test('submission timeout preserves the request through ' + stage, async () => {
  const storage = new Map();
  const v = await viewer(storage);
  const controller = new AbortController();
  v.ctx.AbortSignal = { timeout(ms) {
    assert.equal(ms, 30000);
    return controller.signal;
  }};
  let submitted;
  v.ctx.fetch = async (url, options) => {
    assert.equal(url, '/api/v1/migration/jobs');
    assert.equal(options.signal, controller.signal);
    submitted = JSON.parse(options.body);
    const timeout = async () => {
      controller.abort(new DOMException('timeout', 'TimeoutError'));
      throw controller.signal.reason;
    };
    return stage === 'headers' ? timeout() : {ok:true,status:202,json:timeout};
  };
  await v.el('export').onclick();
  assert.match(v.el('error').textContent, /提交超时/);
  assert.equal(v.el('retry-status').disabled, false);
  assert.equal(v.el('export').disabled, true);
  assert.equal(JSON.parse(storage.get('ogmemory-migration-pending')).request_id, submitted.request_id);
  v.ctx.AbortSignal = AbortSignal;
  v.ctx.fetch = async url => {
    assert.equal(url, '/api/v1/migration/status');
    return responseData(statusData([{id:submitted.request_id,kind:'export',status:'succeeded',result:{}}]));
  };
  await v.el('retry-status').onclick();
  assert.equal(storage.has('ogmemory-migration-pending'), false);
  assert.equal(v.el('export').disabled, false);
  assert.equal(v.el('download').hidden, false);
});

test('connection failure exposes a timed retry before authenticating', async () => {
  const v = await viewer();
  v.status(503); await v.el('reconnect').onclick();
  assert.equal(v.el('reconnect').hidden, false);
  assert.match(v.el('connection').textContent, /连接失败/);
  v.ctx.fetch = async (_, options) => {
    assert.ok(options.signal instanceof AbortSignal);
    return responseData(statusData([]));
  };
  await v.el('reconnect').onclick();
  assert.equal(v.el('operations').hidden, false);
  assert.equal(v.el('reconnect').hidden, true);
});

test('maintenance blocks new work and refreshing a missing recovery receipt never submits it', async () => {
  const payload = {kind:'recover',request_id:'original-request',recover_task:'original-task',maintenance_confirmed:true};
  const storage = new Map([['ogmemory-migration-pending',JSON.stringify(payload)]]);
  const v = await viewer(storage);
  const data = {...statusData([{id:payload.recover_task,kind:'import',status:'failed'}]), maintenance:{mode:'import',id:payload.recover_task}};
  let posted, confirmations = 0;
  v.ctx.fetch = async (url, options) => {
    if (url.endsWith('/status')) return responseData(data);
    if (options.method === 'POST') { posted = JSON.parse(options.body); return responseData({job_id:payload.request_id}); }
    return posted ? responseData({id:payload.request_id,kind:'recover',status:'succeeded'}) :
      {ok:false,status:404,json:async()=>({error:'missing'})};
  };
  await v.el('retry-status').onclick();
  assert.equal(posted, undefined);
  assert.equal(v.el('retry-submit').textContent, '重试恢复');
  v.ctx.confirm = () => ++confirmations > 1;
  await v.el('retry-submit').onclick(); assert.equal(posted, undefined);
  await v.el('retry-submit').onclick();
  assert.equal(posted.request_id, payload.request_id);
  assert.equal(posted.recover_task, payload.recover_task);
  assert.equal(v.el('recover').disabled, false);
  v.ctx.applyPlan({id:'plan',result:{artifact_id:'artifact'}});
  for (const name of ['export','import','file','inspect']) assert.equal(v.el(name).disabled,true);
});

test('an upload from a previous identity cannot start preflight', async () => {
  const storage = new Map([['ogmemory-viewer-api-key', 'first']]);
  const v = await viewer(storage);
  let upload;
  v.ctx.XMLHttpRequest = class {
    upload = {};
    open() {} setRequestHeader() {}
    send() { upload = this; }
  };
  const requests = [];
  v.ctx.fetch = async url => { requests.push(url); return responseData({}); };
  v.el('file').files = [{name:'package.gz',size:8}];
  const pending = v.el('inspect').onclick();
  // The parent has switched, but the frame's storage event is still queued.
  storage.set('ogmemory-viewer-api-key', 'second');
  upload.status = 201;
  upload.responseText = JSON.stringify({artifact_id:'old-archive',size:8});
  upload.onload();
  await pending;
  assert.equal(vm.runInContext('artifactId', v.ctx), null);
  assert.deepEqual(requests, []);
});

test('a late submission acknowledgement cannot start polling under a changed identity', async () => {
  const storage = new Map([['ogmemory-viewer-api-key', 'first']]);
  const v = await viewer(storage);
  const requests = [];
  v.ctx.fetch = async url => {
    requests.push(url);
    storage.set('ogmemory-viewer-api-key', 'second');
    return responseData({job_id:'previous-job'});
  };
  await v.el('export').onclick();
  assert.deepEqual(requests, ['/api/v1/migration/jobs']);
  assert.equal(vm.runInContext('activeJob', v.ctx), null);
  const pending = JSON.parse(storage.get('ogmemory-migration-pending'));
  assert.ok(pending.request_id);
  assert.equal(pending.job_id, undefined);
});

test('a failed upload stops progress and preserves the chosen file', async () => {
  const v = await viewer();
  v.ctx.XMLHttpRequest = class {
    upload = {};
    open() {} setRequestHeader() {}
    send() { this.upload.onprogress({loaded:2,total:8,lengthComputable:true}); this.onerror(); }
  };
  v.el('file').files = [{name:'package.gz',size:8}];
  await v.el('inspect').onclick();
  assert.equal(v.el('phase').textContent,'上传失败');
  assert.equal(v.el('progress').value,0);
  assert.match(v.el('progress-label').textContent,/已停止/);
  assert.equal(v.el('inspect').disabled,false);
  assert.equal(v.el('file').files[0].name,'package.gz');
});

test('terminal refresh updates history without replacing the tracked failure report', async () => {
  const v = await viewer();
  v.ctx.fetch = async url => responseData(url.endsWith('/status') ?
    statusData([{id:'newer',kind:'export',status:'succeeded'}]) :
    {id:'mine',kind:'import',phase:'merging',status:'failed',error:'my error'});
  await v.ctx.watch('mine');
  assert.match(v.el('phase').textContent,/导入.*失败/);
  assert.equal(v.el('task-error').textContent,'my error');
  assert.match(v.el('history').children[0].textContent,/导出.*成功/);
});

test('temporary maintenance defers a missing preflight without replacing its request or archive', async () => {
  const original = {kind:'preflight', request_id:'pending', artifact_id:'uploaded'};
  const key = 'ogmemory-migration-pending';
  const storage = new Map([[key, JSON.stringify(original)]]);
  const v = await viewer(storage);
  let maintenance = {id:'another-import', mode:'import'}, posted;
  v.ctx.fetch = async (url, options) => {
    if (url.endsWith('/status')) return responseData({...statusData([]), maintenance});
    if (url.endsWith('/jobs/another-import')) return responseData({id:'another-import',kind:'import',status:'failed',maintenance});
    if (options.method === 'POST') { posted = JSON.parse(options.body); return {ok:false,status:409,json:async()=>({error:'busy'})}; }
    return {ok:false, status:404, json:async()=>({error:'missing'})};
  };
  await v.el('retry-status').onclick();
  assert.deepEqual(JSON.parse(storage.get(key)), original);
  assert.equal(v.el('retry-submit').disabled, true);
  assert.match(v.el('connection').textContent, /新标签页.*恢复维护任务/);
  assert.equal(v.el('recover').disabled, true);
  assert.match(v.el('connection').textContent, /原请求已保留/);
  maintenance = null;
  await v.el('retry-status').onclick();
  assert.equal(posted, undefined);
  await v.el('retry-submit').onclick();
  assert.equal(posted.request_id, original.request_id);
  assert.equal(posted.artifact_id, original.artifact_id);
  await v.el('retry-status').onclick();
  assert.equal(v.el('inspect').disabled, false);
  assert.match(v.el('upload').textContent, /uploaded 已保留/);
  await v.el('inspect').onclick();
  assert.equal(posted.artifact_id, original.artifact_id);
  assert.notEqual(posted.request_id, original.request_id);
});

test('active maintenance calls for waiting, then offers recovery when the import stops', async () => {
  const v = await viewer();
  const job = {id:'import', kind:'import', status:'running'};
  v.respond({...statusData([job]), maintenance:{id:job.id, mode:'import'}});
  await v.ctx.refresh({resume:false});
  assert.match(v.el('connection').textContent, /等待当前任务/);
  assert.doesNotMatch(v.el('connection').textContent, /恢复维护任务/);
  assert.equal(v.el('recover').disabled, true);
  v.respond({...statusData([{id:'old',kind:'import',status:'failed',error:'old failure'}]), maintenance:{id:job.id, mode:'import'}});
  await v.ctx.refresh();
  assert.doesNotMatch(v.el('connection').textContent, /恢复维护任务/);
  assert.doesNotMatch(v.el('progress-label').textContent, /恢复维护任务/);
  job.status = 'failed';
  v.respond({...statusData([job]), maintenance:{id:job.id, mode:'import'}});
  await v.ctx.refresh({resume:false});
  assert.match(v.el('connection').textContent, /恢复维护任务/);
  assert.equal(v.el('recover').disabled, false);
});

test('failed receipt lookup keeps the authenticated connection and retries only the lookup', async () => {
  const key = 'ogmemory-migration-pending';
  const storage = new Map([[key, JSON.stringify({kind:'export', request_id:'original'})]]);
  const v = await viewer(storage);
  let available = false;
  v.ctx.fetch = async (url, options) => {
    assert.notEqual(options.method, 'POST');
    if (url.endsWith('/status')) return responseData(statusData([]));
    assert.match(url, /jobs\/original$/);
    return available ? responseData({id:'original',kind:'export',status:'succeeded'}) :
      {ok:false,status:503,json:async()=>({error:'receipt unavailable'})};
  };
  await v.el('reconnect').onclick();
  assert.match(v.el('connection').textContent, /已连接/);
  assert.match(v.el('error').textContent, /刷新任务状态/);
  assert.equal(v.el('reconnect').hidden, true);
  assert.equal(v.el('operations').hidden, false);
  assert.equal(v.el('export').disabled, true);
  assert.ok(storage.has(key));
  available = true;
  await v.el('retry-status').onclick();
  assert.equal(storage.has(key), false);
  assert.equal(v.el('export').disabled, false);
});

for (const nextGate of [null, {mode:'export',id:'replacement'}]) {
  test('rechecks global maintenance when owner lookup races recovery: ' + (nextGate?.id || 'released'), async () => {
    const v = await viewer(), gate = {mode:'import',id:'original'};
    let reads = 0;
    v.ctx.fetch = async url => {
      if (url.endsWith('/status')) return responseData({...statusData([]), maintenance:++reads === 1 ? gate : nextGate});
      assert.ok(url.endsWith('/jobs/original'));
      return responseData({id:gate.id, kind:'import', status:'failed', maintenance:null});
    };
    await v.ctx.refresh();
    assert.equal(reads, 2);
    assert.equal(v.el('recover').hidden, true);
    assert.equal(v.el('export').disabled, !!nextGate);
    assert.doesNotMatch(v.el('connection').textContent, /恢复维护任务|业务读写已暂停/);
  });
}

test('history selection during maintenance lookup preserves both the selected details and recovery action', async () => {
  const v = await viewer(), gate = {mode:'import',id:'owner'};
  const jobs = ['latest','selected'].map(id => ({id, kind:'export', status:'failed',error:id,counts:{id}}));
  v.respond(statusData(jobs)); await v.ctx.refresh();
  let release;
  v.ctx.fetch = async url => {
    if (url.endsWith('/status')) return responseData({...statusData(jobs), maintenance:gate});
    if (url.endsWith('/jobs/selected')) return responseData(jobs[1]);
    assert.ok(url.endsWith('/jobs/owner'));
    return new Promise(resolve => {release = () => resolve(responseData({id:gate.id, kind:'import', status:'failed', maintenance:gate}));});
  };
  const refresh = v.ctx.refresh();
  await new Promise(setImmediate);
  await v.el('history').children[1].onclick();
  release(); await refresh;
  assert.equal(v.el('recover').hidden, false);
  assert.equal(v.el('recover').disabled, false);
  assert.match(v.el('connection').textContent, /请先恢复维护任务/);
  assert.match(v.el('result').textContent, /selected/);
});

for (const login of [false, true]) {
  test('503 during gate recheck keeps authentication and allows status retry: login=' + login, async () => {
    const v = await viewer(), gate = {mode:'import',id:'original'};
    let reads = 0;
    v.ctx.fetch = async url => {
      if (url.endsWith('/jobs/original')) return responseData({id:gate.id,kind:'import',status:'failed',maintenance:null});
      assert.ok(url.endsWith('/status'));
      if (++reads === 2) return {ok:false,status:503,json:async()=>({error:'temporary failure'})};
      return responseData({...statusData([]),maintenance:reads === 1 ? gate : null});
    };
    if (login) {
      v.el('root-key').value = 'root';
      await v.el('login-panel').onsubmit({preventDefault() {}});
    } else await v.el('reconnect').onclick();
    assert.equal(reads, 2);
    assert.match(v.el('connection').textContent, /已连接.*维护状态待确认/);
    assert.match(v.el('error').textContent, /刷新任务状态/);
    assert.equal(v.el('reconnect').hidden, true);
    assert.equal(v.el('operations').hidden, false);
    assert.equal(v.el('export').disabled, true);
    assert.equal(v.el('recover').disabled, true);
    await v.el('retry-status').onclick();
    assert.equal(reads, 3);
    assert.equal(v.el('export').disabled, false);
  });
}

for (const receiptFirst of [true, false]) {
  test('successful export receipt takes precedence over history: receiptFirst=' + receiptFirst, async () => {
    const v = await viewer(), old = {id:'old',kind:'export',status:'failed',error:'old failure'};
    v.respond(statusData([old])); await v.ctx.refresh();
    v.reject(new Error('response lost')); await assert.rejects(v.ctx.submit('export'), /response lost/);
    let receipt, history;
    v.ctx.fetch = async url => {
      if (url.endsWith('/status')) return responseData(statusData([old]));
      return new Promise(resolve => {
        if (url.endsWith('/old')) history = () => resolve(responseData(old));
        else receipt = () => resolve(responseData({id:url.split('/').pop(),kind:'export',status:'succeeded',phase:'complete'}));
      });
    };
    const refresh = v.el('retry-status').onclick();
    await new Promise(setImmediate);
    const selection = v.el('history').children[0].onclick();
    if (receiptFirst) {
      receipt(); await refresh;
      assert.equal(v.el('download').hidden, false);
      history(); await selection;
    } else {
      history(); await selection;
      assert.equal(v.el('task-error').textContent, '导出失败：' + old.error);
      receipt(); await refresh;
    }
    assert.match(v.el('phase').textContent, /成功/);
    assert.equal(v.el('download').hidden, false);
    assert.doesNotMatch(v.el('task-error').textContent, /old failure/);
  });
}

for (const status of [401, 403]) {
  test('authentication rejected during gate recheck shows the server reason: ' + status, async () => {
    const v = await viewer(), gate = {mode:'import',id:'original'};
    const reason = status === 401 ? '凭据已失效' : '需要 ROOT 权限';
    let reads = 0;
    v.ctx.fetch = async url => {
      if (url.endsWith('/jobs/original')) return responseData({id:gate.id,kind:'import',status:'failed',maintenance:null});
      assert.ok(url.endsWith('/status'));
      if (++reads === 1) return responseData({...statusData([]),maintenance:gate});
      return {ok:false,status,json:async()=>({error:reason})};
    };
    await v.el('reconnect').onclick();
    assert.equal(reads, 2);
    assert.equal(v.el('login-panel').hidden, false);
    assert.equal(v.el('operations').hidden, true);
    assert.equal(v.el('error').textContent, reason);
  });
}

test('export shows server destination, live counts, and an actionable snapshot timeout', async () => {
  const v = await viewer();
  v.respond({...statusData([]),export_directory:'/srv/exports'});
  await v.ctx.refresh();
  assert.match(v.el('export-directory').textContent, /\/srv\/exports/);
  v.ctx.showJob({kind:'export',phase:'snapshotting',status:'running',completed:24});
  assert.match(v.el('progress-label').textContent, /24 条/);
  const job = {id:'failed',kind:'export',phase:'snapshotting',status:'failed',
    error_hint:'源端快照读取超时，请检查存储。',error:'raw diagnostic'};
  v.respond(statusData([job])); await v.ctx.refresh();
  assert.match(v.el('task-error').textContent, /源端快照读取超时/);
  assert.equal(v.el('result').textContent, job.error);
});

test('invalid export directory leaves the authenticated page ready to retry', async () => {
  const v = await viewer();
  v.ctx.fetch = async () => ({ok:false,status:400,json:async()=>({error:'无法使用服务端导出目录'})});
  await v.el('export').onclick();
  assert.match(v.el('error').textContent, /导出目录/);
  assert.equal(v.el('progress-label').textContent, '未启动导出任务');
  assert.equal(v.el('operations').hidden, false);
  assert.equal(v.el('export').disabled, false);
});

test('an export rejected by a competing task stops waiting for acceptance', async () => {
  const storage = new Map(), v = await viewer(storage);
  v.ctx.fetch = async () => ({ok:false,status:409,json:async()=>({error:'已有迁移任务正在运行'})});
  await v.el('export').onclick();
  assert.equal(v.el('error').textContent, '已有迁移任务正在运行');
  assert.match(v.el('progress-label').textContent, /未启动导出任务.*刷新任务状态/);
  assert.equal(storage.has('ogmemory-migration-pending'), false);
  assert.equal(v.el('export').disabled, true);
  v.ctx.fetch = async () => responseData(statusData([]));
  await v.el('retry-status').onclick();
  assert.equal(v.el('export').disabled, false);
});

for (const selectedArchive of ['current-archive', 'original']) {
  test('replaying a nameless preflight clears the current name: ' + selectedArchive, async () => {
    const storage = new Map(), v = await viewer(storage);
    v.ctx.applyPlan({id:'current',archive_name:'current.tar.gz',result:{artifact_id:selectedArchive}});
    v.el('file').value = 'current.tar.gz';
    vm.runInContext("pendingSubmission = {kind:'preflight',request_id:'pending',artifact_id:'original'}", v.ctx);
    let payload;
    v.ctx.fetch = async (url, options) => {
      if (options.method === 'POST') {
        payload = JSON.parse(options.body);
        return responseData({job_id:'pending'});
      }
      if (url.endsWith('/status')) return responseData(statusData([]));
      return responseData({id:'pending',kind:'preflight',status:'succeeded',result:{artifact_id:'original'}});
    };
    await v.ctx.submit('preflight', {retry:true});
    assert.equal(payload.artifact_id, 'original');
    assert.equal(payload.archive_name, undefined);
    assert.equal(v.el('file').value, '');
    let confirmation;
    v.ctx.confirm = message => { confirmation = message; return false; };
    await v.el('import').onclick();
    assert.match(confirmation, /迁移包 ID：original/);
    assert.doesNotMatch(confirmation, /current[.]tar[.]gz/);
  });
}
