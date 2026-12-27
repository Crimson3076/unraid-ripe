// Optional interaction check: RIPE_PYTHON=.venv/bin/python RIPE_JSDOM=/path/to/jsdom node tests/test_dashboard_ui.cjs
const fs=require('fs'),path=require('path'),assert=require('assert'),{execFileSync}=require('child_process');
const {JSDOM}=require(process.env.RIPE_JSDOM||'jsdom');
const root=path.resolve(__dirname,'..');
const html=JSON.parse(execFileSync(process.env.RIPE_PYTHON||'python3',['-c',`
import json,tempfile
from pathlib import Path
from fastapi.testclient import TestClient
from ripe.app import create_app
from ripe.config import Runtime
with tempfile.TemporaryDirectory() as temp:
 with TestClient(create_app(Runtime(config_dir=Path(temp),ha_url='',ha_token=None,disable_scheduler=True)),base_url='http://localhost') as client:
  print(json.dumps(client.get('/').text))
`],{cwd:root,encoding:'utf8'}));
const tick=()=>new Promise(resolve=>setTimeout(resolve,20));
const view=(id,name,extra)=>({status:'up_to_date',status_label:'Up to date',reason:'ok',tags:[],pending:[],app:{id,name,source:'docker',profile:{tier:'general'},detected:{},...extra}});
(async()=>{
 const dom=new JSDOM(html,{url:'http://localhost/',runScripts:'outside-only'}),w=dom.window,d=w.document,errors=[];
 w.matchMedia=()=>({matches:false});w.scrollTo=()=>{};w.addEventListener('error',e=>errors.push(e.error));
 const hint='No upstream repository mapping; choose one in the app profile';
 const apps=[view('docker:mapped','Mapped',{upstream_repo:'a/b'}),view('docker:bare','Unmapped <img src=x onerror=alert(1)>',{detected:{mapping_hint:hint}}),view('docker:stale','Stale',{upstream_repo:'a/c',detected:{mapping_hint:hint}}),{...view('docker:rolled','Rolled',{upstream_repo:'a/d'}),rollup:{headline:'New features: Added sensors (+2 more)'}}];
 w.fetch=async url=>{if(url!=='/api/dashboard')throw new Error('Unexpected API: '+url);return {ok:true,json:async()=>({apps,summary:{},timezone:'UTC'})};};
 w.eval(fs.readFileSync(path.join(root,'ripe/static/app.js'),'utf8'));await tick();await tick();
 const cards=[...d.querySelectorAll('.app-card')],hintOf=id=>cards.find(c=>c.getAttribute('href')==='/apps/'+encodeURIComponent(id)).querySelector('.mapping-hint');
 assert.equal(cards.length,4);
 assert.equal(cards.find(c=>c.getAttribute('href')==='/apps/docker%3Arolled').querySelector('.card-reason').textContent,'New features: Added sensors (+2 more)','Overview card shows the rollup headline instead of the generic reason');
 assert.equal(cards.find(c=>c.getAttribute('href')==='/apps/docker%3Amapped').querySelector('.card-reason').textContent,'ok');
 assert.equal(hintOf('docker:mapped'),null,'Mapped app has no hint');
 assert.equal(hintOf('docker:stale'),null,'Hint is hidden once a repo is mapped');
 const el=hintOf('docker:bare');assert(el);
 assert.equal(el.textContent.trim(),'No release notes source. Choose a GitHub repo in the app profile.');
 assert.equal(el.dataset.href,'/apps/docker%3Abare#profile');
 assert.equal(d.querySelector('.app-card img'),null,'Upstream/model text is escaped');
 const opened=[];w.open=(...a)=>opened.push(a[0]);
 el.dispatchEvent(new w.MouseEvent('click',{bubbles:true,cancelable:true,ctrlKey:true}));
 el.dispatchEvent(new w.MouseEvent('auxclick',{bubbles:true,cancelable:true,button:1}));
 assert.deepEqual(opened,['/apps/docker%3Abare#profile','/apps/docker%3Abare#profile'],'Modified and middle clicks open a new tab');
 d.querySelector('[data-filter="needs_mapping"]').click();
 assert.deepEqual([...d.querySelectorAll('.app-card h3')].map(x=>x.textContent),['Unmapped <img src=x onerror=alert(1)>']);
 d.querySelector('[data-filter="all"]').click();
 const many=(status,n)=>Array.from({length:n},(_,i)=>({...view('docker:'+status+i,status+i,{upstream_repo:'x/'+status+i}),status}));
 const hashed={...view('docker:hash','Hashed',{upstream_repo:'a/e'}),status:'recommended_now',rollup:{headline:'Security: '+'a1'.repeat(20)+' fix: mask `cookies`'}};
 apps.splice(0,apps.length,...many('ripe',9),...many('read_first',2),hashed);
 d.dispatchEvent(new w.Event('ripe:poll-finished'));await tick();
 const groups=[...d.querySelectorAll('#app-groups details')];
 assert.deepEqual(groups.map(g=>[g.dataset.section,g.open]),[['recommended_now',true],['read_first',true],['ripe',false]],'Most urgent first; a long later group starts collapsed');
 assert.equal(groups[0].querySelector('.card-reason').textContent,'Security: fix: mask cookies','Commit hashes and backticks are dropped from row text');
 const search=d.querySelector('#app-search');search.value='ripe3';search.dispatchEvent(new w.Event('input',{bubbles:true}));
 assert.deepEqual([...d.querySelectorAll('#app-groups details[open] h3')].map(x=>x.textContent),['ripe3'],'Searching opens the group that holds the match');
 assert.equal(errors.length,0);dom.window.close();
 console.log('Ripe dashboard UI passed: mapping hint for mapped vs unmapped apps, escaping and needs-mapping filter.');
})().catch(error=>{console.error(error);process.exitCode=1;});
