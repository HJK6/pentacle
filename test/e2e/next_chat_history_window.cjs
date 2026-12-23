'use strict';
const fs = require('fs'), path = require('path'), assert = require('assert/strict');
const { headlessChromeArgs } = require('./lib/chrome_launch.cjs');
const root = path.resolve(process.env.PRODUCT_ROOT || path.join(__dirname,'../..'));
const out = path.resolve(process.argv[2] || require('os').tmpdir());
const {chromium} = require(path.join(root,'node_modules/playwright'));
const {startDaemon, targetId} = require(path.join(root,'test/e2e/scenarios/assistant_direct'));
const { installLinkedChatFixture } = require('./lib/next_linked_chat');
async function run(){
  const dir = fs.mkdtempSync(require('os').tmpdir()+'/history-red-');
  const daemon=await startDaemon({artifactsDir:dir});
  const race=process.env.HISTORY_RACE==='1', sparse=process.env.HISTORY_SPARSE==='1' || race, evict=process.env.HISTORY_EVICT==='1';
  daemon.seedWindowedHistory({turns:sparse?240:evict?400:40});
  if (evict) {
    // Leave gaps in the durable sequence while keeping the fixture's next live sequence above it.
    const selected=daemon.events.filter((_event,index)=>index%2===0).slice(0,1199);
    daemon.events.splice(0,daemon.events.length,...selected);
  }
  if (sparse || evict) {
    for (const event of daemon.events) { event.kind='TOOL_RESULT'; event.text='Filtered fixture'; }
    if (sparse) {
      Object.assign(daemon.events[daemon.events.length-1201],{kind:'USER',text:'Just beyond retained boundary'});
      Object.assign(daemon.events[daemon.events.length-1200],{kind:'USER',text:'Retained neighbor'});
    } else {
      Object.assign(daemon.events[0],{kind:'USER',text:'Oldest retained one'});
      Object.assign(daemon.events[1],{kind:'USER',text:'Oldest retained two'});
      Object.assign(daemon.events[2],{kind:'USER',text:'Retained neighbor'});
      daemon.events[0].timestamp='2026-12-02T12:00:00Z';
      daemon.events[1].timestamp='2026-12-01T12:00:00Z'; // Deliberately disagrees with durable order.
    }
    Object.assign(daemon.events.at(-1),{kind:'ASSIST_TEXT',text:'Run finished'});
  }
  const start=daemon.events.length-64;
  for(let i=start;!sparse&&!evict&&i<daemon.events.length;i++){
    const n=i-start;
    daemon.events[i].kind=n===0?'USER':n===63?'ASSIST_TEXT':n%2?'TOOL_USE':'TOOL_RESULT';
    daemon.events[i].text=n===0?'Summarize the run':n===63?'Run finished':'Fixture tool';
  }
  let host,browser,raceTimer;
  try{
    if (race) {
      daemon.setTargetHistoryReplyDelay(100);
      raceTimer=setInterval(()=>{if (daemon.requests.some(r=>r.type==='request_stream_events'&&r.stream_id===targetId&&r.limit===48)) { clearInterval(raceTimer); daemon.appendTarget('Live arrival during final page'); }},5);
    }
    host=await require(path.join(root,'server')).main(['--profile',daemon.configFile,'--bind','127.0.0.1','--port','0']);
    browser=await chromium.launch({ ...(process.env.PENTACLE_TEST_BROWSER ? {executablePath:process.env.PENTACLE_TEST_BROWSER} : {channel:'chrome'}), args:headlessChromeArgs(['--no-sandbox'],{playwright:true}) });
    const width=Number(process.env.HISTORY_TEST_WIDTH || 1440);
    const page=await browser.newPage({viewport:{width,height:width===390?844:900},hasTouch:width===390});
    await page.addInitScript(installLinkedChatFixture);
    const order=process.env.HISTORY_ORDER, spare=process.env.HISTORY_SPARE==='1';
    if (order) await page.addInitScript(({order,spare,id})=>{
      window.historySamples=[]; window.historyPhase='initial';
      const inner=()=>document.querySelector(`.card .thread-inner[data-stream-id="${id}"]`);
      window.historySample=label=>{
        const el=inner(),s=el.parentNode,v=s.getBoundingClientRect(),rows=[...el.querySelectorAll('[data-transcript-key]')];
        const visible=rows.find(row=>{const r=row.getBoundingClientRect();return r.height&&r.top>=v.top&&r.top<v.bottom;});
        if(label==='reader move') window.historyAnchor=visible?.dataset.transcriptKey;
        const anchor=rows.find(row=>row.dataset.transcriptKey===window.historyAnchor);
        window.historySamples.push({label,top:s.scrollTop,gap:s.scrollHeight-s.clientHeight-s.scrollTop,arrow:!el.closest('.card').querySelector('.next-scroll-bottom').hidden,
          key:window.historyAnchor,offset:anchor?anchor.getBoundingClientRect().top-v.top:null,ts:performance.now()});
      };
      window.historyReadUp=()=>{inner().parentNode.scrollBy(0,spare?-150:-400);window.historySample('reader move');};
      document.addEventListener('scroll',event=>{if(window.historyPhase==='first'&&event.target===inner()?.parentNode)window.historySample('native scroll');},true);
      window.WebSocket=class extends WebSocket {
        constructor(...args){super(...args);this.addEventListener('message',event=>{
          if(window.historyPhase!=='armed'||!event.data.includes(spare?'Spare room append':'Live row 101 —'))return;
          window.historyPhase='first'; if(order==='late')window.historyReadUp();
          window.historySample('before live frame');
          setTimeout(()=>{window.historySample('after live frame');window.historyPhase='end';},0);
        });}
      };
    },{order,spare,id:targetId});
    await page.goto(host.url);
    await page.waitForFunction(id => window.__fixtureOpenLinkedChat && window.PentacleChatStore?.getState().sessions.some(row => row.stream_id === id), targetId);
    await page.evaluate(id => window.__fixtureOpenLinkedChat(id), targetId);
    const inner=page.locator('.card .thread-inner[data-stream-id="'+targetId+'"]');
    await inner.getByText('Run finished',{exact:true}).first().waitFor();
    if (sparse || evict) {
      try { await page.waitForFunction(({id,count})=>(window.PentacleChatStore.getState().eventBucketsByStream?.[id]?.events.length || 0)===count,{id:targetId,count:evict?1199:1200},{timeout:20000}); }
      catch (error) {
        const state=await page.evaluate(id=>{const events=window.PentacleChatStore.getState().eventBucketsByStream?.[id]?.events || [];return {count:events.length,first:events[0]?.daemon_seq,last:events.at(-1)?.daemon_seq,min:Math.min(...events.map(e=>e.daemon_seq)),expanded:window.PentacleChatStore.getState().historyExpandedStreamIds,earlier:!!document.querySelector('.chat-card:not([hidden]) .next-history-earlier')};},targetId);
        throw Error(`sparse fill did not reach retention boundary: ${JSON.stringify({state,requests:daemon.requests.filter(r=>r.type==='request_stream_events'&&r.stream_id===targetId).map(r=>({before:r.before_daemon_seq ?? null,limit:r.limit}))})}`);
      }
      await page.waitForTimeout(300);
      const retained=await page.evaluate(id=>({count:window.PentacleChatStore.getState().eventBucketsByStream[id].events.length,expanded:window.PentacleChatStore.getState().historyExpandedStreamIds || []}),targetId);
      assert.equal(retained.count,evict?1199:1200); assert(!retained.expanded.includes(targetId));
      let raceProof;
      if (race) {
        clearInterval(raceTimer);
        const actual=await page.evaluate(id=>window.PentacleChatStore.getState().eventBucketsByStream[id].events.map(e=>e.daemon_seq).sort((a,b)=>a-b),targetId);
        const expected=daemon.events.slice(-1200).map(e=>e.daemon_seq).sort((a,b)=>a-b);
        assert.deepEqual(actual,expected,'a racing live arrival retains a contiguous durable suffix');
        raceProof={actual,expected};
      }
      if (evict) {
        const oldest=daemon.events.slice(0,3).map(e=>e.daemon_seq);
        try { await page.waitForFunction(()=>!document.querySelector('.chat-card:not([hidden]) .next-history-earlier'),null,{timeout:5000}); }
        catch { throw Error(`Earlier remained at known start: ${JSON.stringify({retained,requests:daemon.requests.filter(r=>r.type==='request_stream_events'&&r.stream_id===targetId).map(r=>({before:r.before_daemon_seq ?? null,limit:r.limit})),detail:await page.evaluate(id=>{const d=window.PentacleChatStore.selectSessionDetail(id,{visibleCount:120,includeDraft:false});return {remaining:d?.remainingCount,rows:d?.transcriptItems?.length}},targetId)})}`); }
        assert.equal(await inner.locator('.next-history-earlier').count(),0,'confirmed start hides Earlier');
        daemon.appendTarget('Fill the retained capacity');
        await page.waitForFunction(id=>window.PentacleChatStore.getState().eventBucketsByStream?.[id]?.events.length===1200,targetId);
        assert.equal(await inner.locator('.next-history-earlier').count(),0,'full retention still covers the confirmed start');
        const before=await page.evaluate(id=>window.PentacleChatStore.getState().eventBucketsByStream[id].events.map(e=>e.daemon_seq),targetId);
        daemon.appendTarget('Eviction arrival one'); daemon.appendTarget('Eviction arrival two');
        await page.waitForFunction(id=>window.PentacleChatStore.getState().eventBucketsByStream?.[id]?.events.some(e=>e.text==='Eviction arrival two'),targetId);
        const after=await page.evaluate((id)=>window.PentacleChatStore.getState().eventBucketsByStream[id].events.map(e=>e.daemon_seq),targetId);
        const missing=before.filter(seq=>!after.includes(seq)).sort((a,b)=>a-b);
        assert.deepEqual(missing,oldest.slice(0,2),`live traffic evicts the two oldest retained identities; missing ${JSON.stringify(missing)}`);
        await inner.locator('.next-history-earlier').waitFor();
        const edge=Math.min(...after.filter(Number.isFinite));
        await inner.locator('.next-history-earlier').click();
        await inner.getByText('Oldest retained one',{exact:true}).waitFor();
        assert.equal(daemon.requests.filter(r=>r.type==='request_stream_events'&&r.stream_id===targetId).at(-1).before_daemon_seq,edge);
        const recovered=await page.evaluate(({id,oldest})=>{const seqs=window.PentacleChatStore.getState().eventBucketsByStream[id].events.map(e=>e.daemon_seq).filter(Number.isFinite).sort((a,b)=>a-b);return {tuple:seqs.slice(seqs.indexOf(oldest[0]),seqs.indexOf(oldest[0])+3),counts:oldest.map(seq=>seqs.filter(x=>x===seq).length)};},{id:targetId,oldest});
        assert.deepEqual(recovered.tuple,oldest,'the recovered identities are adjacent in durable order');
        assert.deepEqual(recovered.counts,[1,1,1],'each recovered and adjoining identity occurs once');
        fs.mkdirSync(out,{recursive:true});fs.writeFileSync(path.join(out,'history-evict.json'),JSON.stringify({oldest,missing,cursor:edge,recovered,requests:daemon.requests.filter(r=>r.type==='request_stream_events'&&r.stream_id===targetId).map(r=>({before:r.before_daemon_seq ?? null,limit:r.limit}))},null,2));
        return;
      }
      await inner.locator('.next-history-earlier').click();
      await inner.getByText('Just beyond retained boundary',{exact:true}).waitFor();
      assert.equal(await inner.getByText('Just beyond retained boundary',{exact:true}).count(),1);
      assert.equal(await inner.getByText('Retained neighbor',{exact:true}).count(),1);
      assert(await inner.evaluate(el=>el.textContent.indexOf('Just beyond retained boundary')<el.textContent.indexOf('Retained neighbor')),'recovered row adjoins the retained prefix in order');
      fs.mkdirSync(out,{recursive:true}); fs.writeFileSync(path.join(out,race?'history-race.json':'history-sparse.json'),JSON.stringify({retained,raceProof,requests:daemon.requests.filter(r=>r.type==='request_stream_events'&&r.stream_id===targetId).map(r=>({before:r.before_daemon_seq ?? null,limit:r.limit}))},null,2));
      return;
    }
    await page.waitForFunction(id=>{const el=document.querySelector(`.card .thread-inner[data-stream-id="${id}"]`);if(!el)return false;const rows=[...el.querySelectorAll('[data-transcript-key]')].filter(x=>x.getBoundingClientRect().height);return rows.length && rows.at(-1).getBoundingClientRect().bottom-rows[0].getBoundingClientRect().top>=el.parentElement.clientHeight;},targetId,{timeout:15000});
    const measure=()=>inner.evaluate(el=>{const s=el.parentNode,box=s.getBoundingClientRect(),earlier=el.querySelector('.next-history-earlier');
      return {client:s.clientHeight,scrollHeight:s.scrollHeight,top:s.scrollTop,leadGap:Math.round((el.firstElementChild?.getBoundingClientRect().top||box.top)-box.top),earlier:!!earlier,children:el.childElementCount,rows:el.querySelectorAll('.slot-chat-row').length};});
    const capture={initial:await measure()};
    const requests=()=>daemon.requests.filter(r=>r.type==='request_stream_events'&&r.stream_id===targetId);
    capture.initial.requests=requests().map(r=>({before:r.before_daemon_seq ?? null,limit:r.limit}));
    capture.initial.span=await inner.evaluate(el=>{const rows=[...el.querySelectorAll('[data-transcript-key]')].filter(x=>x.getBoundingClientRect().height);return rows.at(-1).getBoundingClientRect().bottom-rows[0].getBoundingClientRect().top;});
    assert(capture.initial.span>=capture.initial.client,'real content fills the first viewport');
    assert.equal(capture.initial.requests.length,2,'fill stops at the first sufficient page');
    assert.equal(capture.initial.requests[0].before,null);
    assert(Number.isFinite(capture.initial.requests[1].before));
    if (order) {
      const arm=async()=>{
        if(order==='early') { await page.evaluate(()=>window.historyReadUp()); await page.waitForFunction(()=>!document.querySelector('.chat-card:not([hidden]) .next-scroll-bottom').hidden); }
        await page.evaluate(()=>{window.historyPhase='armed';});
      };
      if (spare) {
        await arm(); daemon.appendTarget('Spare room append');
        await inner.getByText('Spare room append',{exact:false}).waitFor({state:'attached'});
      } else {
        daemon.appendTarget('Spare room append');
        await inner.getByText('Spare room append',{exact:false}).waitFor({state:'attached'});
        for(let j=1;j<=100;j++)daemon.appendTarget('Live row '+j+' — '+('multi-line sample text '.repeat(16)));
        await inner.getByText('Live row 100 — ',{exact:false}).waitFor({state:'attached'});
        await page.waitForFunction(id=>{const e=document.querySelector(`.card .thread-inner[data-stream-id="${id}"]`),s=e?.parentNode;return s&&s.scrollHeight-s.clientHeight-s.scrollTop<=2;},targetId);
        await arm(); daemon.appendTarget('Live row 101 — '+('multi-line sample text '.repeat(16)));
        await page.waitForFunction(()=>window.historyPhase==='end');
        for(let j=102;j<=340;j++)daemon.appendTarget('Live row '+j+' — '+('multi-line sample text '.repeat(16)));
        await page.waitForFunction(id=>(window.PentacleChatStore.getState().eventBucketsByStream?.[id]?.events||[]).some(e=>e.text?.startsWith('Live row 340')),targetId);
      }
      await page.waitForFunction(()=>window.historyPhase==='end');
      await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
      await page.evaluate(()=>window.historySample('settled'));
      const samples=await page.evaluate(()=>window.historySamples), first=samples.find(s=>s.label==='reader move'), last=samples.at(-1);
      fs.mkdirSync(out,{recursive:true});fs.writeFileSync(path.join(out,`history-order-${width}-${order}-${spare?'spare':'burst'}.json`),JSON.stringify({width,order,spare,samples},null,2));
      assert(last.arrow && last.offset!==null && Math.abs(last.offset-first.offset)<=2,'visible reader anchor and arrow survive the live frame');
      return;
    }
    await inner.evaluate(el=>el.parentNode.scrollBy(0,-150)); await page.waitForTimeout(100);
    const spareAnchor=await inner.evaluate(el=>{const s=el.parentNode,v=s.getBoundingClientRect(),r=[...el.querySelectorAll('[data-transcript-key]')].find(x=>{const b=x.getBoundingClientRect();return b.height&&b.top>=v.top});return {key:r.dataset.transcriptKey,offset:r.getBoundingClientRect().top-v.top};});
    daemon.appendTarget('Spare room append');
    try { await inner.getByText('Spare room append',{exact:false}).waitFor({timeout:5000}); }
    catch { const after=await measure(); const actual=await inner.evaluate((el,key)=>[...el.querySelectorAll('[data-transcript-key]')].find(x=>x.dataset.transcriptKey===key)?.getBoundingClientRect().top-el.parentNode.getBoundingClientRect().top,spareAnchor.key); throw Error(`spare append not painted: ${JSON.stringify({before:capture.initial,after,anchor:spareAnchor,actual,direction:'up'})}`); }
    const spareOffset=await inner.evaluate((el,key)=>[...el.querySelectorAll('[data-transcript-key]')].find(x=>x.dataset.transcriptKey===key)?.getBoundingClientRect().top-el.parentNode.getBoundingClientRect().top,spareAnchor.key);
    assert(Math.abs(spareOffset-spareAnchor.offset)<=2,'an unpinned append that fits paints without moving the reader');
    await page.locator('.chat-card:not([hidden]) .next-scroll-bottom').click();
    
    const append=async(n,count)=>{for(let j=n;j<n+count;j++){const row=daemon.appendTarget('Live row '+j+' — '+('multi-line sample text '.repeat(16)));}await page.waitForTimeout(300);await page.waitForTimeout(220);};
    // Match the hosted phone geometry where trimming one row would require a negative scrollTop.
    if (process.env.HISTORY_TALL_ROWS === '1') await page.addStyleTag({content:'.chat-card .slot-chat-v3-turn > .slot-chat-row{height:216px}'});
    await append(1,100);
    await inner.getByText('Live row 100 — ',{exact:false}).waitFor({state:'attached'});
    await page.waitForFunction(id=>{const e=document.querySelector(`.card .thread-inner[data-stream-id="${id}"]`),s=e?.parentNode;return s && s.scrollHeight-s.clientHeight-s.scrollTop<=2;},targetId);
    capture.pinned=await measure();
    await inner.evaluate(el=>el.parentNode.scrollBy(0,-400));
    await page.waitForTimeout(100);
    capture.reading=await measure();
    capture.anchor=await inner.evaluate(el=>{const s=el.parentNode,r=s.getBoundingClientRect(), row=[...el.querySelectorAll('[data-transcript-key]')].find(x=>{const b=x.getBoundingClientRect();return b.height && b.top>=r.top && b.top<r.bottom});return {key:row?.dataset.transcriptKey,offset:row?.getBoundingClientRect().top-r.top};});
    for(let n=101;n<341;n+=30)await append(n,30);
    capture.after=await measure();
    capture.afterAnchor=await inner.evaluate((el,key)=>{const s=el.parentNode,row=[...el.querySelectorAll('[data-transcript-key]')].find(x=>x.dataset.transcriptKey===key);return {present:!!row,offset:row?.getBoundingClientRect().top-s.getBoundingClientRect().top};},capture.anchor.key);
    if (process.env.HISTORY_TALL_ROWS === '1') {
      capture.arrowBefore=await page.locator('.chat-card:not([hidden]) .next-scroll-bottom').isVisible();
      fs.mkdirSync(out,{recursive:true}); fs.writeFileSync(path.join(out,`history-tall-${width}.json`),JSON.stringify(capture,null,2));
      assert(capture.arrowBefore && capture.afterAnchor.present && Math.abs(capture.anchor.offset-capture.afterAnchor.offset)<2, 'detached anchor preserved');
      assert(capture.pinned.scrollHeight <= 8*capture.pinned.client+2, 'pinned transcript bounded');
      assert(capture.after.scrollHeight <= 8*capture.after.client+2, 'detached transcript bounded');
      return;
    }
    
    await page.waitForFunction(id => (window.PentacleChatStore.getState().eventBucketsByStream?.[id]?.events || []).some(e=>e.text?.startsWith('Live row 340')), targetId);
    const card=page.locator('.chat-card:not([hidden])').first();
    const arrow=card.locator('.next-scroll-bottom');
    capture.arrowBefore=await arrow.isVisible();
    assert(capture.arrowBefore,`arrow is visible for detached reader: ${JSON.stringify(capture)}`);
    await page.mouse.move(0,0);
    capture.controls=[];
    for (const theme of ['dark','light','cosmic']) {
      await page.evaluate(theme=>{document.documentElement.dataset.theme=theme;},theme);
      const styles=await card.evaluate(el=>{const arrow=el.querySelector('.next-scroll-bottom'),earlier=el.querySelector('.next-history-earlier'),s=el.querySelector('.thread');
        const a=arrow.getBoundingClientRect(), t=s.getBoundingClientRect(), p=document.createElement('i');
        p.style.color='var(--dim)';p.style.background='var(--raised)';el.append(p);const expected=getComputedStyle(p);const dim=expected.color,raised=expected.backgroundColor;p.remove();
        const c=getComputedStyle(earlier), ab=getComputedStyle(arrow);return {label:c.color,fill:c.backgroundColor,dim,raised,arrowFill:ab.backgroundColor,width:a.width,height:a.height,bottomGap:t.bottom-a.bottom,outline:ab.outlineStyle};});
      const rgb=s=>s.match(/\d+/g).slice(0,3).map(Number).map(n=>{const v=n/255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4});
      const luminance=s=>{const c=rgb(s);return .2126*c[0]+.7152*c[1]+.0722*c[2];};
      const values=[luminance(styles.label),luminance(styles.fill)].sort((a,b)=>b-a), contrast=(values[0]+.05)/(values[1]+.05);
      assert(styles.label===styles.dim && styles.fill===styles.raised && styles.arrowFill===styles.raised && contrast>=4.5 && styles.width===32 && styles.height===32 && Math.abs(styles.bottomGap-8)<=1,`history controls at ${theme}: ${JSON.stringify({styles,contrast})}`);
      capture.controls.push({theme,contrast,width:styles.width,height:styles.height,bottomGap:styles.bottomGap});
    }
    await page.evaluate(()=>{document.documentElement.dataset.theme='dark';});
    await page.keyboard.press('Tab'); await arrow.focus(); assert(await arrow.evaluate(el=>getComputedStyle(el).outlineStyle!=='none'),'keyboard focus is visible');
    fs.mkdirSync(out,{recursive:true}); await page.screenshot({path:path.join(out,`history-controls-${width}.png`)});
    if (width===390) await arrow.tap(); else await page.keyboard.press('Enter');
    await page.waitForTimeout(300);
    capture.returned=await measure();
    capture.returned.latest=await inner.getByText('Live row 340 — ',{exact:false}).count();
    capture.returned.arrow=await arrow.isVisible();
    assert(capture.arrowBefore && capture.returned.latest && !capture.returned.arrow && capture.returned.scrollHeight-capture.returned.client-capture.returned.top<=2,'arrow returns to stored latest');
    daemon.appendTarget('Live follow after recovery');
    await inner.getByText('Live follow after recovery',{exact:false}).waitFor();
    assert((await measure()).scrollHeight-(await measure()).client-(await measure()).top<=2,'next append follows at latest');
    await inner.evaluate(el=>{const s=el.parentNode;s.scrollTop=s.scrollHeight-s.clientHeight-80}); await page.waitForTimeout(100);
    await page.waitForFunction(() => { const card=document.querySelector('.chat-card:not([hidden])'), s=card?.querySelector('.thread'), b=card?.querySelector('.next-scroll-bottom'); return s && b && s.scrollHeight-s.clientHeight-s.scrollTop>=80 && !b.hidden; },null,{timeout:5000});
    const at80=await measure();
    assert(await arrow.isVisible(),`arrow appears at an 80 pixel gap: ${JSON.stringify(at80)}`);
    await inner.evaluate(el=>{const s=el.parentNode;s.scrollTop=s.scrollHeight-s.clientHeight-79}); await page.waitForTimeout(100);
    await page.waitForFunction(() => { const card=document.querySelector('.chat-card:not([hidden])'), s=card?.querySelector('.thread'), b=card?.querySelector('.next-scroll-bottom'); return s && b && s.scrollHeight-s.clientHeight-s.scrollTop<80 && b.hidden; },null,{timeout:5000});
    assert(!await arrow.isVisible(),`arrow hides inside the latest band: ${JSON.stringify(await measure())}`);
    await inner.evaluate(el=>{el.parentNode.scrollTop=0}); await page.waitForTimeout(150);
    const beforeClick=await inner.evaluate(el=>[...el.querySelectorAll('[data-transcript-key]')].map(x=>x.dataset.transcriptKey));
    const reqBefore=daemon.requests.filter(r=>r.type==='request_stream_events'&&r.stream_id===targetId).length;
    await page.waitForTimeout(200);
    const reqAfter=daemon.requests.filter(r=>r.type==='request_stream_events'&&r.stream_id===targetId).length;
    assert.equal(reqAfter,reqBefore,'scrolling to top does not request earlier history');
    const anchored=await inner.evaluate(el=>{const s=el.parentNode,v=s.getBoundingClientRect(),r=[...el.querySelectorAll('[data-transcript-key]')].find(x=>{let b=x.getBoundingClientRect();return b.height && b.top>=v.top});return {key:r?.dataset.transcriptKey,offset:r?.getBoundingClientRect().top-v.top};});
    await inner.locator('.next-history-earlier').click(); await page.waitForTimeout(200);
    const afterClick=await inner.evaluate(el=>[...el.querySelectorAll('[data-transcript-key]')].map(x=>x.dataset.transcriptKey));
    capture.expansion={before:beforeClick.length,after:afterClick.length,firstChanged:beforeClick[0]!==afterClick[0]};
    assert(capture.expansion.after>capture.expansion.before && capture.expansion.firstChanged,'Earlier extends history');
    const restored=await inner.evaluate((el,key)=>{const v=el.parentNode.getBoundingClientRect(),r=[...el.querySelectorAll('[data-transcript-key]')].find(x=>x.dataset.transcriptKey===key);return r?.getBoundingClientRect().top-v.top;},anchored.key);
    assert(Math.abs(restored-anchored.offset)<=2,'prepending preserves anchor');
    await inner.locator('.next-history-earlier').click(); await page.waitForTimeout(200);
    const twice=await inner.evaluate(el=>[...el.querySelectorAll('[data-transcript-key]')].map(x=>x.dataset.transcriptKey));
    assert(twice.length>afterClick.length && twice[0]!==afterClick[0],'a second activation extends history again');
    await inner.evaluate(el=>{el.parentNode.scrollTop=0}); await page.waitForTimeout(100);
    const beforeDown=await inner.evaluate((el,key)=>{const row=[...el.querySelectorAll('[data-transcript-key]')].find(x=>x.dataset.transcriptKey===key);return {offset:row?.getBoundingClientRect().top-el.parentNode.getBoundingClientRect().top,height:el.parentNode.scrollHeight,client:el.parentNode.clientHeight};},twice[0]);
    await inner.evaluate(el=>{el.parentNode.scrollTop+=100}); await page.waitForTimeout(100);
    const stillExpanded=await inner.evaluate((el,key)=>!![...el.querySelectorAll('[data-transcript-key]')].find(x=>x.dataset.transcriptKey===key),twice[0]);
    assert(stillExpanded,`small downward movement above normal boundary preserves expansion: ${JSON.stringify({key:twice[0],before:beforeDown,expanded:capture.expansion,after:await measure(),direction:'down'})}`);
    const expandedAnchor=await inner.evaluate(el=>{const s=el.parentNode,v=s.getBoundingClientRect(),r=[...el.querySelectorAll('[data-transcript-key]')].find(x=>{const b=x.getBoundingClientRect();return b.height&&b.top>=v.top});return {key:r.dataset.transcriptKey,offset:r.getBoundingClientRect().top-v.top};});
    daemon.appendTarget('Append while expanded');
    await inner.getByText('Append while expanded',{exact:false}).waitFor({state:'attached'});
    const expandedOffset=await inner.evaluate((el,key)=>[...el.querySelectorAll('[data-transcript-key]')].find(x=>x.dataset.transcriptKey===key)?.getBoundingClientRect().top-el.parentNode.getBoundingClientRect().top,expandedAnchor.key);
    assert(Math.abs(expandedOffset-expandedAnchor.offset)<=2,'live append keeps the expanded reading position');
    await inner.evaluate(el=>{const s=el.parentNode;s.scrollTop=s.scrollHeight-s.clientHeight-200}); await page.waitForTimeout(300);
    const collapsed=await inner.evaluate((el,key)=>!el.querySelector(`[data-transcript-key="${CSS.escape(key)}"]`),twice[0]);
    assert(collapsed,'downward movement inside normal suffix collapses earlier rows');
    await inner.evaluate(el=>{el.parentNode.scrollTop=0}); await page.waitForTimeout(100);
    assert(await inner.evaluate((el,key)=>!el.querySelector(`[data-transcript-key="${CSS.escape(key)}"]`),twice[0]),'scrolling back does not reopen history');
    await inner.locator('.next-history-earlier').click(); await page.waitForTimeout(150);
    await inner.locator('.next-history-earlier').click(); await page.waitForTimeout(150);
    assert(await inner.evaluate((el,key)=>!!el.querySelector(`[data-transcript-key="${CSS.escape(key)}"]`),twice[0]),'Earlier reaches the same rows after collapse');
    await arrow.click(); await page.waitForTimeout(150);
    await inner.evaluate(el=>el.parentNode.scrollBy(0,-400)); await page.waitForTimeout(100);
    for(let i=341;i<581;i++) daemon.appendTarget(`Second burst ${i} — ${'multi-line sample text '.repeat(16)}`);
    await page.waitForFunction(id=>(window.PentacleChatStore.getState().eventBucketsByStream?.[id]?.events || []).some(e=>e.text?.startsWith('Second burst 580')),targetId);
    await inner.evaluate(el=>{const s=el.parentNode;s.scrollTop=s.scrollHeight-s.clientHeight});
    await inner.getByText('Second burst 580 — ',{exact:false}).waitFor({state:'attached'});
    const scrolledReturn=await measure();
    assert(scrolledReturn.scrollHeight-scrolledReturn.client-scrolledReturn.top<=2,'scrolling into the retained latest band recovers deferred arrivals');
    daemon.appendTarget('Follow after scroll recovery');
    await inner.getByText('Follow after scroll recovery',{exact:false}).waitFor();
    capture.scrollReturn=await measure();
    assert(capture.scrollReturn.scrollHeight-capture.scrollReturn.client-capture.scrollReturn.top<=2,'the next append follows after scroll recovery');
    fs.mkdirSync(out,{recursive:true}); fs.writeFileSync(path.join(out,`history-${width}.json`),JSON.stringify(capture,null,2));
    console.log(capture);
    assert(capture.afterAnchor.present && Math.abs(capture.anchor.offset-capture.afterAnchor.offset)<2, 'detached anchor preserved');
    assert(capture.initial.requests.length > 1, 'initial fill fetches older pages');
    assert(capture.pinned.scrollHeight <= 8*capture.pinned.client+2, 'pinned transcript bounded');
    assert(capture.after.scrollHeight <= 8*capture.after.client+2, 'detached transcript bounded');
  }finally{if(raceTimer)clearInterval(raceTimer);await browser?.close();await host?.close();await daemon.stop();}
}
run().catch(e=>{console.error(e.stack || e.message);process.exitCode=1;});
