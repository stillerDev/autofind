const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

test("clearing a classic search resets the visible folder filter and stale suggestions",()=>{
  const q={value:"report",focus(){}},folder={value:"C:/fixture"};
  const state={kind:"docs",folder:folder.value,since:"2026-01-01"};
  let handler,suggestionsOpen=true,searched=0;
  const ctx=vm.createContext({
    q,state,$:id=>id==="folder"?folder:{addEventListener(_,fn){handler=fn;}},
    paintSince(){},paintKindChips(){},runSearch(){searched++;},closeSuggest(){suggestionsOpen=false;}
  });
  const a=source.indexOf('$("clear").addEventListener("click"');
  vm.runInContext(source.slice(a,source.indexOf('$("save-btn").addEventListener',a)),ctx);
  handler();
  assert.equal(q.value,"");
  assert.equal(folder.value,"");
  assert.deepEqual(state,{kind:"",folder:"",since:""});
  assert.equal(suggestionsOpen,false);
  assert.equal(searched,1);
});
