'use strict';
const fs=require('node:fs');
const path=require('node:path');
const http=require('node:http');
const { fork } = require('node:child_process');
const { once } = require('node:events');
const {drop,forgeDashboardDrops}=require('../../fixtures/model_library.cjs');

const operator='forge-operator@example.test', general='forge-general@example.test';
const origin='https://fixture.example.test';
const tailnetArgs=(login,binding=false)=>['--auth','tailscale','--origin',origin,'--allow-login',login,
  ...(binding ? ['--operator-login',login] : [])];
const proxy=(login=operator)=>({'tailscale-user-login':login,'x-forwarded-proto':'https',
  'x-forwarded-for':'100.64.8.4',origin});

function writeFixture(root) {
  const source=path.join(root,'drop'), library=path.join(root,'models');
  const profile=path.join(root,'profile.js');
  fs.writeFileSync(profile,"module.exports={features:{mic:false},chatStream:{localHost:'fixture',hosts:['local']}};\n");
  drop(source,{edit:s=>{
    s.views[0].parts[0].color='#828182';
    s.views.push({...structuredClone(s.views[0]),id:'opposite',title:'Opposite',camera:{turn:140,tilt:20}});
  }});
  return {source,library,profile};
}
async function writeForgeDashboardFixture(root) {
  const fixture = writeFixture(root);
  fixture.design = path.join(root, 'design-library');
  fs.mkdirSync(fixture.design);
  const drops = forgeDashboardDrops(path.join(root, 'forge-drops'));
  const { createLibrary } = require('../../../lib/model_library.cjs');
  const library = createLibrary(fixture.library);
  for (const source of [drops.primary, ...drops.additional]) {
    const result = await library.publish(source);
    if (!result.ok) throw new Error('Forge fixture publish failed: ' + JSON.stringify(result));
  }
  return {
    ...fixture,
    async revise(title) {
      drops.model.title = title;
      fs.writeFileSync(path.join(drops.primary, 'model.json'), JSON.stringify(drops.model));
      const result = await library.publish(drops.primary);
      if (!result.ok) throw new Error('Forge fixture revision failed: ' + JSON.stringify(result));
    },
  };
}
function request(port, url, {headers={},method='GET',body}={}) {
  return new Promise((resolve,reject)=>{
    const req=http.request({hostname:'127.0.0.1',port,path:url,headers,method},res=>{
      const chunks=[];
      res.on('data',x=>chunks.push(x));
      res.on('end',()=>resolve({status:res.statusCode,headers:res.headers,body:Buffer.concat(chunks)}));
      res.on('error',reject);
    });
    req.setTimeout(5000,()=>req.destroy(new Error('Fixture HTTP timeout')));
    req.on('error',reject);
    req.end(body);
  });
}
async function withHost(fixture,flags,fn) {
  const {main}=require('../../../server/index.js');
  const env={ PENTACLE_MODEL_LIBRARY_ROOT:fixture.library, PENTACLE_DESIGN_LIBRARY_ROOT:fixture.design };
  const saved=Object.fromEntries(Object.keys(env).map(k=>[k,process.env[k]]));
  for (const [k,v] of Object.entries(env)) {
    if (v === undefined) delete process.env[k]; else process.env[k]=v;
  }
  let host;
  const listeners = Object.fromEntries(['SIGINT','SIGTERM'].map(signal=>[signal,process.listeners(signal)]));
  try {
    try { host=await main(['--port','0','--profile',fixture.profile,...flags]); }
    finally {
      for (const [signal,previous] of Object.entries(listeners)) {
        for (const listener of process.listeners(signal)) if (!previous.includes(listener)) process.removeListener(signal,listener);
      }
    }
    return await fn(host);
  } finally {
    try { if (host) await host.close(); }
    finally {
      for (const [k,v] of Object.entries(saved)) {
        if (v === undefined) delete process.env[k]; else process.env[k]=v;
      }
    }
  }
}
async function withIsolatedHost(fixture, flags, fn) {
  // The web server owns a process-wide chat client. An in-process fixture
  // would destroy the full gate's chat connection on close.
  const env = { ...process.env, PENTACLE_MODEL_LIBRARY_ROOT: fixture.library };
  if (fixture.design) env.PENTACLE_DESIGN_LIBRARY_ROOT = fixture.design;
  else delete env.PENTACLE_DESIGN_LIBRARY_ROOT;
  const child = fork(path.join(__dirname, 'model_library_fixture_host.cjs'),
    ['--port', '0', '--profile', fixture.profile, ...flags],
    { env, windowsHide: true, stdio: ['ignore', 'inherit', 'inherit', 'ipc'] });
  const exited = new Promise(resolve => {
    child.once('exit', (code, signal) => resolve({ code, signal }));
    child.once('error', error => resolve({ code: null, signal: error.message }));
  });
  let ready = false;
  try {
    const message = once(child, 'message', { signal: AbortSignal.timeout(15_000) }).then(([message]) => message);
    const hello = await Promise.race([message, exited.then(({ code, signal }) => {
      throw new Error('Model library fixture host exited before starting: ' + (signal || code));
    })]);
    if (hello.error) throw new Error(hello.error);
    if (!Number.isInteger(hello.port)) throw new Error('Model library fixture host did not send a port');
    ready = true;
    return await fn({ port: hello.port });
  } finally {
    if (child.connected) child.disconnect();
    const deadline = setTimeout(() => child.kill('SIGKILL'), 5000);
    const { code, signal } = await exited;
    clearTimeout(deadline);
    if (ready && code !== 0) throw new Error('Model library fixture host cleanup failed: ' + (signal || code));
  }
}
module.exports={operator,general,origin,proxy,tailnetArgs,writeFixture,writeForgeDashboardFixture,request,withHost,withIsolatedHost};
