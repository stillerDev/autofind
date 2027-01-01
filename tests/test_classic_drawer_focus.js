const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const web=path.join(__dirname,"..","web");
const app=fs.readFileSync(path.join(web,"app.js"),"utf8");
const personal=fs.readFileSync(path.join(web,"app-user-data.js"),"utf8");
const html=fs.readFileSync(path.join(web,"index.html"),"utf8");

function fixture(){
  const nodes={},doc={activeElement:null};
  const get=id=>nodes[id]??={
    inert:["panel","dups-drawer"].includes(id),
    attributes:{},classes:new Set(),isConnected:true,
    classList:{
      contains(name){return nodes[id].classes.has(name);},
      toggle(name,enabled){if(enabled)nodes[id].classes.add(name);else nodes[id].classes.delete(name);}
    },
    setAttribute(name,value){this.attributes[name]=value;},
    focus(){doc.activeElement=this;},
    contains(node){return node===nodes[id+"-close"]||(id==="dups-drawer"&&node===nodes["dups-close"]);}
  };
  const ctx=vm.createContext({
    $:get,document:doc,state:{dupStream:null,dupCache:{},dupMode:"images"},
    updateActionButtons(){},setDrawerTab(){},loadDuplicates(){}
  });
  vm.runInContext(app.slice(app.indexOf("function setPanel("),app.indexOf("function setDrawerTab(")),ctx);
  vm.runInContext(personal.slice(personal.indexOf("function setDups("),personal.indexOf("function paintDupMode(")),ctx);
  return {ctx,get,doc};
}

for(const [id,close,method] of [["panel","panel-close","setPanel"],["dups-drawer","dups-close","setDups"]]){
  test("closed "+id+" drawer is inert and restores connected opener",()=>{
    const f=fixture(),drawer=f.get(id),origin=f.get("origin");
    f.get(close);origin.focus();
    f.ctx[method](true);
    assert.equal(drawer.inert,false);
    assert.equal(drawer.attributes["aria-hidden"],"false");
    assert.equal(f.doc.activeElement,f.get(close));
    f.ctx[method](false);
    assert.equal(drawer.inert,true);
    assert.equal(drawer.attributes["aria-hidden"],"true");
    assert.equal(f.doc.activeElement,origin);
    assert.match(html,new RegExp('<aside[^>]*id="'+id+'"[^>]*\\binert\\b'));
  });
}

test("shared scrim stays visible while either drawer is open",()=>{
  const f=fixture(),scrim=f.get("scrim");
  f.ctx.setPanel(true);assert.equal(scrim.classes.has("show"),true);
  f.ctx.setDups(true);assert.equal(scrim.classes.has("show"),true);
  f.ctx.setDups(false);assert.equal(scrim.classes.has("show"),true);
  f.ctx.setPanel(false);assert.equal(scrim.classes.has("show"),false);
  f.ctx.setDups(true);assert.equal(scrim.classes.has("show"),true);
  f.ctx.setPanel(true);assert.equal(scrim.classes.has("show"),true);
  f.ctx.setPanel(false);assert.equal(scrim.classes.has("show"),true);
  f.ctx.setDups(false);assert.equal(scrim.classes.has("show"),false);
});
