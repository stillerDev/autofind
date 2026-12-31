const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const web=path.join(__dirname,"..","web");
const data=fs.readFileSync(path.join(web,"app-user-data.js"),"utf8");
const app=fs.readFileSync(path.join(web,"app.js"),"utf8");
test("saved custom file types appear as usable search chips",()=>{
  const chips=[],searched=[];
  const menu={querySelectorAll:()=>[],appendChild:chip=>chips.push(chip)};
  const ctx=vm.createContext({
    $:()=>null,document:{querySelector:selector=>selector===".menu"?menu:null,createElement:()=>({dataset:{},addEventListener(_type,fn){this.click=fn;}})},
    state:{types:[{id:"fixture",name:"Fixture images",masks:["*.png"]}],kind:""},
    paintKindChips(){},runSearch:()=>searched.push(ctx.state.kind)
  });
  vm.runInContext(data.slice(data.indexOf("function paintCustomChips("),data.indexOf("/* ------------------------------------------------------------ dups drawer */")),ctx);
  vm.runInContext("paintCustomChips()",ctx);
  assert.equal(chips.length,1);
  assert.equal(chips[0].textContent,"Fixture images");
  chips[0].click();
  assert.deepEqual(searched,["custom:fixture"]);
});
