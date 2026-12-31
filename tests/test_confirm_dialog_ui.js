const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const web=path.join(__dirname,"..","web");
const source=fs.readFileSync(path.join(web,"app-user-data.js"),"utf8");

function fixture(){
  const classes=new Set(),focus=[];
  const dialog={hidden:true,classList:{add:k=>classes.add(k),remove:k=>classes.delete(k)}};
  const yes={},no={focus(){focus.push("cancel");}},origin={isConnected:true,focus(){focus.push("origin");}};
  const nodes={"confirm":dialog,"confirm-yes":yes,"confirm-no":no,"confirm-text":{}};
  let actions=0;
  const ctx=vm.createContext({$:id=>nodes[id],document:{activeElement:origin},action:()=>actions++});
  const a=source.indexOf("function openConfirm(");
  vm.runInContext(source.slice(a,source.indexOf("async function deleteIds(",a)),ctx);
  return {ctx,dialog,yes,no,focus,actions:()=>actions,open:()=>vm.runInContext('openConfirm("test",action)',ctx)};
}
test("a confirmation callback is single-use and cannot run once the dialog is cancelled",async()=>{
  const f=fixture();f.open();
  const queued=f.yes.onclick;
  f.no.onclick();
  await queued();
  assert.equal(f.actions(),0);
  assert.equal(f.dialog.hidden,true);
  f.open();
  const confirmed=f.yes.onclick;
  await confirmed();await confirmed();
  assert.equal(f.actions(),1);
});
test("confirmation dialog is removed from keyboard flow while closed and focuses cancel on open",()=>{
  const f=fixture();f.open();
  assert.equal(f.dialog.hidden,false);
  assert.deepEqual(f.focus,["cancel"]);
  f.no.onclick();
  assert.equal(f.dialog.hidden,true);
  assert.deepEqual(f.focus,["cancel","origin"]);
  const html=fs.readFileSync(path.join(web,"index.html"),"utf8");
  assert.match(html,/<div class="modal" id="confirm"[^>]*\bhidden\b/);
});

test("a superseded confirmation cannot activate the earlier callback",async()=>{
  const f=fixture();f.open();
  const earlier=f.yes.onclick;
  let later=0;
  f.ctx.next=()=>later++;
  vm.runInContext('openConfirm("next",next)',f.ctx);
  await earlier();
  assert.equal(f.actions(),0);
  assert.equal(f.dialog.hidden,false);
  await f.yes.onclick();
  assert.equal(later,1);
});
