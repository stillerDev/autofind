const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const test=require("node:test"),assert=require("node:assert/strict");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(){
  // A local midnight with no DST transition between the fixture dates.
  const now=new Date(2026,0,20).getTime();
  class FixedDate extends Date{
    constructor(...args){super(...(args.length?args:[now]));}
    static now(){return now;}
  }
  const ctx=vm.createContext({Date:FixedDate});
  const a=source.indexOf("const FILTER_TOKEN_RE");
  vm.runInContext(source.slice(a,source.indexOf("function numberedCode(",a)),ctx);
  return query=>{
    ctx.input=query;
    return vm.runInContext("naturalDateCompile(input)",ctx).query;
  };
}
test("absolute after and since select newer dates, not older dates",()=>{
  const compile=fixture();
  assert.equal(compile("notes after 10 january 2026"),"notes modified:<10d");
  assert.equal(compile("notes since 2026-01-10"),"notes modified:<10d");
});
test("absolute before selects older dates in both supported date forms",()=>{
  const compile=fixture();
  assert.equal(compile("notes before 10 january 2026"),"notes modified:>10d");
  assert.equal(compile("notes before 2026-01-10"),"notes modified:>10d");
});


test("quoted and negated date-looking text stays literal",()=>{
  const compile=fixture();
  for(const query of ['"yesterday  meeting"','-"last week" notes','-yesterday notes','tag:"after 10 january 2026"']){
    assert.equal(compile(query),query);
  }
});
test("date conversion outside quoted text preserves exact quoted whitespace and filter values",()=>{
  const compile=fixture();
  assert.equal(compile('"yesterday  meeting" today'),'"yesterday  meeting" modified:<1d');
  assert.equal(compile('tag:"last  week" today'),'tag:"last  week" modified:<1d');
});
