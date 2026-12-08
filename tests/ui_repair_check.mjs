// Browser-level check for the index repair UI. Drives the real index.html +
// app.js served by the running gunicorn app, with fetch bridged to Node's
// fetch so the same code paths as a real browser execute.
import { JSDOM } from "jsdom";

const BASE = process.env.BASE_URL || "http://127.0.0.1:8000";
const results = [];
function check(name, cond, extra) {
  results.push({ name, ok: !!cond, extra: extra || "" });
  if (!cond) { console.error("FAIL:", name, extra || ""); }
}

const html = await (await fetch(BASE + "/")).text();
const dom = new JSDOM(html, {
  url: BASE + "/",
  runScripts: "outside-only",
  pretendToBeVisual: true,
});
const { window } = dom;
// Bridge fetch: app.js only uses .ok/.status/.json() on the response.
window.fetch = (url, opts) => fetch(new URL(url, BASE).href, opts);
window.scrollTo = () => {};
window.HTMLElement.prototype.scrollIntoView = function () {};

const scriptText = await (await fetch(BASE + "/static/app.js")).text();
window.eval(scriptText);
const doc = window.document;

// --- load the index_missing_rows sample through the same UI path -----------
const sampleBtn = doc.querySelector('[data-sample="index_missing_rows"]');
check("sample button for index_missing_rows exists", sampleBtn);
sampleBtn.click();
await new Promise((r) => setTimeout(r, 800));

const commitItems = doc.querySelectorAll(".commit-item");
const repairBtns = doc.querySelectorAll(".repair-entry");
check("commit cards rendered", commitItems.length === 2, `got ${commitItems.length}`);
check("each commit has a separate repair button (no nested buttons)",
  repairBtns.length === 2 && doc.querySelectorAll(".commit-row").length === 2);
check("no button nested inside another button",
  doc.querySelectorAll("button button").length === 0);

// --- open repair for commit #2 ----------------------------------------------
const repair2 = doc.querySelector('.repair-entry[data-repair-seq="2"]');
repair2.click();
await new Promise((r) => setTimeout(r, 800));
const card = doc.getElementById("repair-card");
check("repair card becomes visible", card.hidden === false);
const diagText = doc.getElementById("repair-diagnosis").textContent;
check("diagnosis lists the integrity issue",
  diagText.includes("row 18 missing from index idx_inspection_time"));
check("diagnosis shows index path loses a row", diagText.includes("少 1 行"));
check("diagnosis shows NOT INDEXED full scan rows", diagText.includes("18 行"));
check("diagnosis shows PK and columns", diagText.includes("id") && diagText.includes("issue_note"));
check("plain recovered download link is offered in repair head",
  doc.querySelector("#repair-head a").href.includes("/download/2"));

// --- run the repair ----------------------------------------------------------
doc.getElementById("repair-run-btn").click();
await new Promise((r) => setTimeout(r, 1500));
const resultText = doc.getElementById("repair-result").textContent;
check("repair result says all gates passed", resultText.includes("通过全部放行检查"));
for (const g of ["integrity", "index_defs", "table_shape", "scan_identity"]) {
  check("gate rendered: " + g, resultText.includes(g));
}
const repairedLink = doc.querySelector('#repair-result a.btn-primary');
check("repaired download link rendered",
  repairedLink && repairedLink.href.includes("repaired-download/2"));
const plainLinks = [...doc.querySelectorAll('#repair-result a.link-btn')]
  .map((a) => a.href).filter((h) => h.includes("/download/2"));
check("old recovered library link still present in result", plainLinks.length === 1);

// --- table_unreadable case: failure path ------------------------------------
const badBtn = doc.querySelector('[data-sample="table_unreadable"]');
badBtn.click();
await new Promise((r) => setTimeout(r, 800));
doc.querySelector('.repair-entry[data-repair-seq="2"]').click();
await new Promise((r) => setTimeout(r, 800));
const badDiag = doc.getElementById("repair-diagnosis").textContent;
check("unreadable table shows malformed reason", badDiag.includes("malformed"));
check("unreadable table shows read-failure banner", badDiag.includes("巡检表读不全"));
doc.getElementById("repair-run-btn").click();
await new Promise((r) => setTimeout(r, 1500));
const badResult = doc.getElementById("repair-result").textContent;
check("failed repair shows failure banner", badResult.includes("检修失败"));
check("failed repair keeps old-library download",
  [...doc.querySelectorAll('#repair-result a')].some((a) => a.href.includes("/download/2")));
check("failed repair offers no repaired-download link",
  ![...doc.querySelectorAll('#repair-result a')].some((a) => a.href.includes("repaired-download")));

// --- preview still works alongside repair -----------------------------------
doc.querySelector('[data-sample="index_missing_rows"]').click();
await new Promise((r) => setTimeout(r, 800));
doc.querySelector('.commit-item[data-seq="2"]').click();
await new Promise((r) => setTimeout(r, 800));
check("preview table still renders 18 rows",
  doc.querySelectorAll("#preview-table tbody tr").length === 18);
check("preview download button remains the plain recovered link",
  doc.getElementById("download-btn").href.includes("/download/2"));

const failed = results.filter((r) => !r.ok);
for (const r of results) console.log((r.ok ? "PASS" : "FAIL") + " - " + r.name);
console.log(`\nUI CHECK: ${results.length - failed.length}/${results.length} passed`);
process.exit(failed.length ? 1 : 0);
