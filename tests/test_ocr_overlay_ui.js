const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const web = path.join(__dirname,"..","web");
const app = fs.readFileSync(path.join(web,"app.js"),"utf8");
const preview = fs.readFileSync(path.join(web,"app-preview.js"),"utf8");
function deferred() { let resolve; const promise = new Promise(ok=>resolve=ok); return {promise,resolve}; }
const boxes={width:10,height:10,boxes:[{text:"alpha",x:0,y:0,w:1,h:1},{text:"beta",x:1,y:0,w:1,h:1}]};
function fixture() {
  const requests=[], holder={innerHTML:""};
  let click;
  const body={querySelector:()=>holder,addEventListener:(_type,fn)=>click=fn};
  const ctx=vm.createContext({
    $:id=>id==="preview-body"?body:{classList:{add(){},remove(){}}},
    state:{query:"",previewId:7,previewSeq:1},
    esc:String,t:key=>key,fmtSize:String,fmtDate:String,notesEditor:()=>"",
    ocrWords:String,hideHoverPreview(){},loadNoteInto(){},QUICKLOOK_PREVIEW_CHARS:200,
    api:url=>{
      if(url.startsWith("/api/preview")) return Promise.resolve({name:"image",path:"fixture",exists:true,image:{thumb:"fixture",ocr:"alpha beta"}});
      const p=deferred();requests.push({...p,url});return p.promise;
    }
  });
  vm.runInContext(preview.slice(preview.indexOf("function paintBoxesInto("),preview.indexOf("/* ---------------------------------------------------------------- similar")),ctx);
  vm.runInContext(app.slice(app.indexOf("  // OCR word click"),app.indexOf("  // History rows in the drawer.")),ctx);
  return {ctx,requests,holder,word:term=>click({target:{closest:()=>({dataset:{ocrWord:term}})}})};
}
test("a late OCR word response cannot replace the last clicked word",async()=>{
  const f=fixture();const first=f.word("alpha"),second=f.word("beta");
  f.requests[1].resolve(boxes);await second;
  f.requests[0].resolve(boxes);await first;
  assert.match(f.holder.innerHTML,/ocr-box hot" title="beta"/);
  assert.doesNotMatch(f.holder.innerHTML,/ocr-box hot" title="alpha"/);
});
test("initial preview OCR boxes cannot clear a later word highlight",async()=>{
  const f=fixture();
  await vm.runInContext("openPreview(7)",f.ctx);
  const clicked=f.word("alpha");
  f.requests[1].resolve(boxes);await clicked;
  f.requests[0].resolve(boxes);await new Promise(resolve=>setImmediate(resolve));
  assert.match(f.holder.innerHTML,/ocr-box hot" title="alpha"/);
});


test("initial OCR overlay opts into search parsing but clicked word remains literal",async()=>{
  const f=fixture();f.ctx.state.query="ocr:alpha type:image";
  await vm.runInContext("openPreview(7)",f.ctx);
  const clicked=f.word("ocr:alpha");
  const initialUrl=new URL(f.requests[0].url,"http://fixture.invalid");
  const clickedUrl=new URL(f.requests[1].url,"http://fixture.invalid");
  f.requests[0].resolve(boxes);f.requests[1].resolve(boxes);
  await clicked;
  assert.equal(initialUrl.searchParams.get("mode"),"search");
  assert.equal(initialUrl.searchParams.get("q"),"ocr:alpha type:image");
  assert.equal(clickedUrl.searchParams.get("mode"),null);
  assert.equal(clickedUrl.searchParams.get("q"),"ocr:alpha");
});
