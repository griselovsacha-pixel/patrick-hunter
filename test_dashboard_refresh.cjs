const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(__dirname + "/admin.js", "utf8");
const start = source.indexOf("let dashboardLoadPending");
const end = source.indexOf("function renderAll()", start);
const block = source.slice(start, end);
function fixture() {
  let now = 1000, calls = 0, resolve;
  let error = "";
  const ctx = vm.createContext({
    Date: class extends Date { static now() { return now; } },
    document: {hidden: false}, dashboardData: null,
    fetch: async (url) => {
      assert.equal(url, "/api/admin/overview");
      calls++;
      return new Promise(r => { resolve=r; });
    },
    $: () => ({classList:{add(){},remove(){}},textContent:""}),
    hideError(){}, showError(e){error=e;}, showContent(){}, renderAll(){},
    loadAccountsInfo: async()=>true, renderAccounts(){}, renderAccountsTable(){},
    console: {error(){}}
  });
  vm.runInContext(block,ctx);
  return {ctx,advance(n){now+=n;},calls:()=>calls,
    ok(){resolve({ok:true,status:200,json:async()=>({})});},
    fail(){resolve({ok:false,status:503,json:async()=>({detail:"unavailable"})});},
    error:()=>error, pending:()=>vm.runInContext("dashboardLoadPending",ctx),
    async settle(){await new Promise(setImmediate);}};
}
test("hidden tab makes no requests; first visible opens",async()=>{
 const f=fixture();f.ctx.document.hidden=true;f.ctx.refreshVisibleDashboard();assert.equal(f.calls(),0);
 f.ctx.document.hidden=false;f.ctx.refreshVisibleDashboard();assert.equal(f.calls(),1);f.ok();await f.settle();assert.equal(f.pending(),false);
});
test("idle visible tab has no scheduled reload",async()=>{
 const f=fixture();f.ctx.refreshVisibleDashboard();f.ok();await f.settle();f.advance(600000);
 assert.equal(f.calls(),1);assert.doesNotMatch(source,/setInterval\(\s*(?:loadDashboard|refreshVisibleDashboard)\b/);
});
test("hidden tab stays idle and refreshes when shown again",async()=>{
 const f=fixture();f.ctx.refreshVisibleDashboard();f.ok();await f.settle();f.advance(600000);f.ctx.document.hidden=true;f.ctx.refreshVisibleDashboard();assert.equal(f.calls(),1);
 f.ctx.document.hidden=false;f.ctx.refreshVisibleDashboard();assert.equal(f.calls(),2);f.ok();await f.settle();
});
test("manual update remains available and overlapping updates deduplicate",async()=>{
 const f=fixture();f.ctx.refreshVisibleDashboard();f.ctx.loadDashboard();assert.equal(f.calls(),1);f.ok();await f.settle();
 f.ctx.loadDashboard();assert.equal(f.calls(),2);f.ok();await f.settle();
});
test("error releases pending state without automatic retry loop",async()=>{
 const f=fixture();f.ctx.refreshVisibleDashboard();f.fail();await f.settle();assert.equal(f.error(),"unavailable");
 assert.equal(f.pending(),false);assert.equal(f.calls(),1);
 f.ctx.loadDashboard();assert.equal(f.calls(),2);f.ok();await f.settle();
});
test("DOM hooks preserve explicit refresh and use visibility-aware timer",()=>{
 assert.match(source, /"refresh-btn"\)\.addEventListener\(\s*"click",\s*loadDashboard/);
 assert.match(source,/document\.addEventListener\("visibilitychange", refreshVisibleDashboard\)/);
 assert.doesNotMatch(source,/setInterval\(\s*(?:loadDashboard|refreshVisibleDashboard)\b/);
});
