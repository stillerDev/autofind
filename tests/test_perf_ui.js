const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const src = fs.readFileSync(path.join(__dirname, '..', 'web', 'minimal.js'), 'utf8');
function section(start, end) {
  const a = src.indexOf(start), b = src.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a);
  return src.slice(a, b);
}
test('Enter immediately commits a query and cancels typing debounce, but not IME composition', () => {
  let committed = 0, cleared = 0;
  const handlers = {};
  const field = { value: '', addEventListener(type, cb) { handlers[type] = cb; } };
  const clear = { hidden: true };
  const env = vm.createContext({$: id => id === 'q' ? field : clear, state: {timer: 42, query: ''}, clearTimeout(id) { assert.equal(id, 42); cleared++; }, load() { committed++; }, syncSortChip() {}});
  vm.runInContext(section('$("q").addEventListener("keydown"', '$("clear").addEventListener'), env);
  let prevented = false;
  const event = {key: 'Enter', target: {value:'invoice'}, preventDefault() { prevented = true; }};
  handlers.keydown({...event, isComposing:true});
  assert.equal(committed, 0);
  handlers.keydown(event);
  assert.equal(committed, 1);
  assert.equal(cleared, 1);
  assert.equal(env.state.query, 'invoice');
  assert.equal(prevented, true);
});
test('minimal query defaults to best match, recent view keeps date sort', async () => {
  const urls = [];
  const chip = {textContent: ''};
  const env = vm.createContext({state: {query:'invoice', searchSort:'best', order:'desc', filter:'', seq:0}, searchSuspended:()=>false, clearTimeout(){}, $:()=>chip, t:k=>k, MINIMAL_PAGE_SIZE:48, api:async u=>{urls.push(u); return {hits:[]}}, normalise:()=>[], render(){}});
  vm.runInContext(section('function syncSortChip()', '$("grid-filters").addEventListener'), env);
  vm.runInContext(section('async function load()', 'let lastChange'), env);
  await vm.runInContext('load()', env);
  assert.match(urls[0], /sort=best/);
  assert.equal(chip.textContent, 'sort.best');
  env.state.searchSort='newest';
  await vm.runInContext('load()', env);
  assert.match(urls[1], /sort=newest/);
  env.state.query=''; env.state.order='asc';
  await vm.runInContext('load()', env);
  assert.match(urls[2], /\/api\/recent.*order=asc/);
  assert.equal(chip.textContent, 'minimal.sort.old');
});
