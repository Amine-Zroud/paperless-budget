"use strict";
/* Groceries: supermarket e-receipts of the month with their articles */

const GR_CHAINS = { lidl: "Lidl", colruyt: "Colruyt", delhaize: "Delhaize" };
const GR = { open: new Set() };

function grStatus(r) {
  const label = { linked: r.verified ? __("✓ in budget") : __("in budget · articles unverified"), pending_upload: __("waiting for upload"),
    uploaded: __("Paperless is processing"), pending_update: __("waiting for amount"), unrecognised: __("not recognised"),
    duplicate: __("duplicate – ignored"), error: __("failed") }[r.status] || r.status;
  const warn = r.status !== "linked" || !r.verified;
  return `<span class="pill ${warn ? "warn" : ""}" title="${esc([r.error, ...r.warnings].filter(Boolean).join(" · "))}">${esc(label)}</span>`;
}
function grItems(r) {
  const qty = (i) => (i.qty != null ? `${fmtN(i.qty, Number.isInteger(i.qty) ? 0 : 3)}${i.is_weight ? " kg" : " ×"}${i.unit_price != null ? ` ${fmt(i.unit_price)}` : ""}` : "");
  return r.items.length ? `<table class="etable"><tbody>${r.items.map((i) => `<tr><td>${esc(i.name)}</td><td class="muted small">${esc(qty(i))}</td>
      <td class="num small">${i.discount ? __("discount {amount}", {amount: fmt(-i.discount)}) : ""}</td><td class="num">${fmt(i.amount)}</td></tr>`).join("")}</tbody></table>`
    : `<span class="muted small">${__("No articles read.")}</span>`;
}

async function renderGroceries() {
  const d = await api(`/api/receipts?month=${S.month}`);
  const chains = Object.entries(d.chains);
  const total = chains.reduce((a, [, c]) => a + c.total, 0), saved = chains.reduce((a, [, c]) => a + c.discount, 0);
  const count = chains.reduce((a, [, c]) => a + c.count, 0);
  const kpi = (label, value, sub) => `<div class="kpi"><div class="kpi-label">${esc(label)}</div><div class="kpi-value">${value}</div><div class="kpi-sub">${esc(sub)}</div></div>`;
  $("#grKpis").innerHTML = kpi(__("Supermarkets this month"), fmt(total),
    __("{n} receipt|{n} receipts", {n: count}) + (saved ? ` · ${__("{amount} saved", {amount: fmt(saved)})}` : "")) +
    chains.map(([k, c]) => kpi(GR_CHAINS[k], fmt(c.total), __("{n} receipt|{n} receipts", {n: c.count}))).join("");
  $("#grEmpty").hidden = d.receipts.length > 0;
  $("#grBody").innerHTML = d.receipts.length ? d.receipts.map((r) => `<tr data-gr="${r.id}">
      <td>${fmtDate(r.date)}${r.time ? `<div class="muted small">${esc(r.time)}</div>` : ""}</td>
      <td>${esc(GR_CHAINS[r.chain] || r.chain)}</td><td>${esc(r.store || "")}</td>
      <td class="num"><button class="linkbtn" data-gritems>${GR.open.has(r.id) ? "▾" : "▸"} ${r.items.length}</button></td>
      <td class="num">${r.total != null ? fmt(r.total) : "–"}</td><td>${grStatus(r)}</td>
      <td>${r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">${__("Receipt ↗")}</a>` : ""}</td></tr>
      <tr class="gr-items" ${GR.open.has(r.id) ? "" : "hidden"}><td></td><td colspan="6">${grItems(r)}</td></tr>`).join("")
    : `<tr><td colspan="7" class="muted small">${__("No receipts in {month}.", {month: esc(monthLabel(S.month))})}</td></tr>`;
  $("#grArticles").innerHTML = d.articles.length ? d.articles.map((a) => `<tr><td>${esc(a.name)}</td><td class="num">${a.times}×</td><td class="num">${fmt(a.amount)}</td></tr>`).join("")
    : `<tr><td colspan="3" class="muted small">–</td></tr>`;
}
$("#grBody").addEventListener("click", (e) => {
  const b = e.target.closest("[data-gritems]"); if (!b) return;
  const tr = b.closest("[data-gr]"), id = Number(tr.dataset.gr), row = tr.nextElementSibling;
  row.hidden = !row.hidden;
  GR.open[row.hidden ? "delete" : "add"](id);
  b.textContent = b.textContent.replace(/^./, row.hidden ? "▸" : "▾");
});
