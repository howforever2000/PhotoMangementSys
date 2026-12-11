const path=require("path"),{pathToFileURL}=require("url");
const {chromium}=require(path.join(__dirname,"../../node_modules/playwright"));
(async()=>{
const b=await chromium.launch();const c=await b.newContext({viewport:{width:1440,height:900}});const p=await c.newPage();
await p.goto(pathToFileURL(path.join(__dirname,"page.html")).href+"?page=scan&shell=a&theme=light",{waitUntil:"load"});
await p.waitForFunction(()=>window.__PAGE_READY__&&window.__PAGE_READY__.implemented);
await p.waitForTimeout(200);
const r=await p.evaluate(()=>{
 const info=e=>{const b=e.getBoundingClientRect();return {cls:e.className,h:Math.round(b.height)};};
 const q=s=>document.querySelector(s);
 return {
  pipeline:info(q(".pipeline-card")),
  pipelineKids:[...q(".pipeline-card").children].map(info),
  quality:info(q(".quality-card")),
  qualityKids:[...q(".quality-card").children].map(info),
  rows:[...document.querySelectorAll(".pipeline-card .task-row")].map(info),
  rowKids:[...document.querySelectorAll(".pipeline-card .task-row")].map(e=>[...e.children].map(info)),
 };
});
console.log(JSON.stringify(r,null,1));
await b.close();})();
