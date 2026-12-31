const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const test=require("node:test"),assert=require("node:assert/strict");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(now=new Date(2026,0,20).getTime()){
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
  assert.equal(compile("notes after 10 january 2026"),"notes modified:>=2026-01-10");
  assert.equal(compile("notes since 2026-01-10"),"notes modified:>=2026-01-10");
});
test("absolute before selects older dates in both supported date forms",()=>{
  const compile=fixture();
  assert.equal(compile("notes before 10 january 2026"),"notes modified:<2026-01-10");
  assert.equal(compile("notes before 2026-01-10"),"notes modified:<2026-01-10");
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


test("date-like substrings inside filenames and ordinary words are not rewritten",()=>{
  const compile=fixture();
  for(const name of ["report_2026-01-10.txt","invoice-2026-01-10.pdf","yesterday-notes","todayish","10 marching orders"]){
    assert.equal(compile(name),name);
  }
  assert.equal(compile("report_2026-01-10.txt yesterday"),"report_2026-01-10.txt modified:1d..2d");
});
test("invalid calendar dates are not silently rolled into another month",()=>{
  const compile=fixture();
  for(const query of ["notes after 31 february 2025","notes before 2025-02-29","notes after 0 january 2026"]){
    assert.equal(compile(query),query);
  }
  assert.match(compile("notes after 29 february 2024"),/^notes modified:>=2024-02-29$/);
});


test("absolute bare date produces a stable calendar-day filter instead of previous-day duration",()=>{
  const compile=fixture();
  assert.equal(compile("notes 10 january 2026"),"notes modified:2026-01-10");
  assert.equal(compile("notes 2026-01-10"),"notes modified:2026-01-10");
  const later=fixture(new Date(2026,1,20).getTime());
  assert.equal(later("notes 2026-01-10"),compile("notes 2026-01-10"));
  assert.equal(later("notes after 10 january 2026"),compile("notes after 10 january 2026"));
});


test("explicit time and path filters are authoritative regardless of key case or since alias",()=>{
  const compile=fixture();
  for(const query of ['Modified:>30d today','SINCE:>30d yesterday','IN:"C:\\Fixture" today','PATH:"C:\\Fixture" yesterday']){
    assert.equal(compile(query),query);
  }
});
test("filter-looking text inside a literal phrase does not suppress adjacent date intent",()=>{
  const compile=fixture();
  assert.equal(compile('"literal modified:old" today'),'"literal modified:old" modified:<1d');
});
