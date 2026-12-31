const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const test=require("node:test"),assert=require("node:assert/strict");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(){
  const q={value:"old"},events={},requests=[];
  let searches=0;
  const ctx=vm.createContext({
    $:()=>q,selectedHit:()=>null,copyText(){},
    document:{addEventListener:(type,fn)=>{events[type]=fn;}},
    api:async url=>{requests.push(url);return {saved:[{query:"first"},{query:"second"}]};},
    runSearch(){searches++;}
  });
  const a=source.indexOf('document.addEventListener("keydown", async (event) =>',source.indexOf("// Ctrl+Shift+1..9"));
  const b=source.indexOf("\n  });",a);
  vm.runInContext(source.slice(a,b+6),ctx);
  return {q,requests,searches:()=>searches,key:async event=>{
    let prevented=false;
    await events.keydown({ctrlKey:true,shiftKey:true,preventDefault(){prevented=true;},...event});
    return prevented;
  }};
}
test("Ctrl+Shift+number works when Shift produces punctuation on the number row",async()=>{
  const f=fixture();
  assert.equal(await f.key({code:"Digit1",key:"!"}),true);
  assert.equal(f.q.value,"first");
  assert.equal(f.searches(),1);
  assert.equal(await f.key({code:"Digit2",key:"@"}),true);
  assert.equal(f.q.value,"second");
  assert.equal(f.searches(),2);
});
test("saved shortcut preserves numeric-key fallback and ignores missing modifiers",async()=>{
  const f=fixture();
  assert.equal(await f.key({code:"Numpad2",key:"2"}),true);
  assert.equal(f.q.value,"second");
  assert.equal(await f.key({code:"Digit1",key:"!",ctrlKey:false}),false);
  assert.equal(f.searches(),1);
});
