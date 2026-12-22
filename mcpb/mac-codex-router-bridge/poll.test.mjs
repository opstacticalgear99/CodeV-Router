import {test} from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import {readFileSync} from 'node:fs';

test('long turn, upstream timeout, reconnect, replay and expiry', async t => {
  t.mock.timers.enable({apis:['setTimeout','setInterval','Date'],now:1});
  let stream, attempts=0, resume;
  const fetch = async (_url, init) => {
    attempts++;
    resume=init.headers['Last-Event-ID'];
    if(attempts>1 && attempts<9) throw Error('offline');
    return new Response(new ReadableStream({start(controller){stream=controller;}}));
  };
  const sandbox=vm.createContext({setTimeout,clearTimeout,setInterval,clearInterval,Date,
    AbortController,TextDecoder,process:{env:{}},fetch});
  const source=readFileSync(new URL('server.js',import.meta.url),'utf8');
  vm.runInContext(source.slice(source.indexOf('const ROUTER_BASE'),source.indexOf('const rl =')),sandbox);
  const evaluate=code=>vm.runInContext(code,sandbox);
  const poll=()=>evaluate("handleCodexPoll({session_id:'s',turn_id:'t'})");
  const emit=(id,type,data)=>stream.enqueue(new TextEncoder().encode(
    'id: '+id+'\ndata: '+JSON.stringify({turn_id:'t',type,data})+'\n\n'));
  const flush=()=>new Promise(resolve=>setImmediate(resolve));
  evaluate("const entry=newEntry('s','t'); turns.set('s:t',entry); runTurn(entry)");
  await flush();
  for(let i=0;i<6;i++){
    const pending=poll();t.mock.timers.tick(45000);
    assert.match((await pending).text,/status: running/);
  }
  emit(1,'error',{message:'Mac-CodeX 响应超时（240 秒），请重试'});
  await flush();
  assert.match((await poll()).text,/status: retryable/);
  stream.close();await flush();
  for(let i=0;i<8;i++){t.mock.timers.tick(15000);await flush();}
  assert.equal(attempts,9);
  assert.equal(resume,'1');
  emit(2,'message.delta',{text:'mock result'});emit(3,'done',{status:'completed'});
  await flush();
  assert.match((await poll()).text,/mock result/);
  t.mock.timers.tick(31*60000);
  assert.match((await poll()).text,/mock result/);
  t.mock.timers.tick(71*60000);
  await assert.rejects(poll(),/已过期/);
});
