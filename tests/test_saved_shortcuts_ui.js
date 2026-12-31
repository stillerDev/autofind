const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const test=require("node:test"),assert=require("node:assert/strict");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(visible=[],respond=async()=>({saved:[{query:"first"},{query:"second"}]})){
  const q={value:"old"},events={},requests=[];
  const smart={querySelectorAll:()=>visible.map(savedRun=>({dataset:{savedRun}}))};
  let searches=0;
  const ctx=vm.createContext({
    state:{personal:null},$:id=>id==="smart-list"?smart:q,selectedHit:()=>null,copyText(){},
    document:{addEventListener:(type,fn)=>{events[type]=fn;}},
    api:async url=>{requests.push(url);return respond(url);},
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


test("number shortcut runs the exact visible saved-search row, not a reordered server response",async()=>{
  const f=fixture(["visible first","visible second"],async()=>({saved:[{query:"different first"}]}));
  await f.key({code:"Digit1",key:"!"});
  assert.equal(f.q.value,"visible first");
  assert.deepEqual(f.requests,[]);
});
test("startup saved shortcut response cannot replace a later shortcut result",async()=>{
  const pending=[];
  const f=fixture([],()=>new Promise(resolve=>pending.push(resolve)));
  const first=f.key({code:"Digit1",key:"!"}),second=f.key({code:"Digit2",key:"@"});
  pending[1]({saved:[{query:"first"},{query:"second"}]});await second;
  pending[0]({saved:[{query:"first"},{query:"second"}]});await first;
  assert.equal(f.q.value,"second");
  assert.equal(f.searches(),1);
});
test("startup saved shortcut response cannot overwrite a query typed during its request",async()=>{
  let resolve;
  const f=fixture([],()=>new Promise(ok=>{resolve=ok;}));
  const pending=f.key({code:"Digit1",key:"!"});
  f.q.value="new draft";
  resolve({saved:[{query:"old saved"}]});await pending;
  assert.equal(f.q.value,"new draft");
  assert.equal(f.searches(),0);
});
