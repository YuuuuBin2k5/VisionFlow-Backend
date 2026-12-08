// Native browser check of a retained offline artifact. No account or network.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
const [directory, executable = 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'] = process.argv.slice(2);
const root = path.resolve(directory);
const profile = path.join(root, 'playback-profile-' + Date.now());
await mkdir(profile);
const child = spawn(executable, ['--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
  '--remote-debugging-port=0', `--user-data-dir=${profile}`, 'about:blank'], { windowsHide: true, stdio: 'ignore' });
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
let socket;
try {
  let active;
  for (let i=0;i<100;i++) {
    try { active=(await readFile(path.join(profile,'DevToolsActivePort'),'utf8')).trim().split(/\r?\n/); break; }
    catch { await pause(100); }
  }
  assert(active, 'Isolated browser startup failed');
  socket=new WebSocket(`ws://127.0.0.1:${active[0]}${active[1]}`);
  await new Promise((resolve,reject)=>{socket.onopen=resolve;socket.onerror=reject;});
  let sequence=0; const pending=new Map();
  socket.onmessage=event=>{const msg=JSON.parse(event.data);const p=pending.get(msg.id);if(p){pending.delete(msg.id);msg.error?p.reject(new Error(msg.error.message)):p.resolve(msg.result);}};
  const send=(method,params={},sessionId)=>new Promise((resolve,reject)=>{const id=++sequence;pending.set(id,{resolve,reject});socket.send(JSON.stringify({id,method,params,...(sessionId?{sessionId}:{})}));});
  const target=await send('Target.createTarget',{url:'about:blank'});
  const {sessionId}=await send('Target.attachToTarget',{targetId:target.targetId,flatten:true});
  const evaluate=async expression=>{const r=await send('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true},sessionId);assert(!r.exceptionDetails,JSON.stringify(r.exceptionDetails));return r.result.value;};
  const wait=async expression=>{for(let i=0;i<150;i++){if(await evaluate(expression))return;await pause(100);}throw new Error('Playback timeout: '+expression);};
  await send('Page.enable',{},sessionId);
  await send('Emulation.setDeviceMetricsOverride',{width:1000,height:1000,deviceScaleFactor:1,mobile:false},sessionId);
  await send('Page.navigate',{url:pathToFileURL(path.join(root,'preview.html')).href},sessionId);
  await wait('document.querySelector("video")?.readyState >= 2');
  assert(await evaluate('document.body.innerText.includes("NEEDS_REVIEW")'));
  await evaluate('document.querySelector("video").muted=true; document.querySelector("video").play()');
  await wait('document.querySelector("video").currentTime > 0.15');
  await evaluate('document.querySelector("video").pause(); document.querySelector("video").currentTime=document.querySelector("video").duration/2');
  await wait('!document.querySelector("video").seeking && document.querySelector("video").readyState >= 2');
  const receipt=await evaluate('(()=>{const v=document.querySelector("video");return {duration:v.duration,width:v.videoWidth,height:v.videoHeight,currentTime:v.currentTime,error:v.error?.code??null,controls:v.controls,muted:v.muted};})()');
  assert(receipt.duration>0 && receipt.width>0 && receipt.height>0 && receipt.currentTime>0 && receipt.controls && !receipt.error);
  const screenshot=await send('Page.captureScreenshot',{format:'png'},sessionId);
  await writeFile(path.join(root,'preview-browser.png'),Buffer.from(screenshot.data,'base64'));
  await writeFile(path.join(root,'playback.json'),JSON.stringify({checked_at:new Date().toISOString(),...receipt,
    scope:'Actual native browser metadata/play/time advance/seek; muted automation, not human audio or editorial review.'},null,2));
  console.log(JSON.stringify(receipt));
} finally {
  socket?.close();child.kill();
  await new Promise(resolve=>{if(child.exitCode!==null)resolve();else{child.once('exit',resolve);setTimeout(resolve,5000);}});
}
