"use strict";
const byId = id => document.getElementById(id);
const login = byId("login"), search = byId("search"), detail = byId("detail");
const views = {
  postings: ["Transaction", "Operation", "Reference", "Debit", "Posted"],
  holds: ["Hold", "Status", "Reference", "Remaining", "Reserved"],
  failures: ["Event", "Type", "Last error", "Attempts", "Failed"]
};
let tenant, token, snapshot, view = "postings", query = "", sequence = 0;
function node(tag, text) {
  const el = document.createElement(tag);
  el.textContent = text;
  return el;
}
function error(message) {
  byId("error").textContent = message;
  byId("error").hidden = !message;
}
function showDetails(row) {
  byId("title").textContent = views[view][0] + " details";
  const fields = byId("fields");
  fields.replaceChildren();
  for (const [name, value] of Object.entries(row)) {
    if (value == null) continue;
    if (name === "entries") {
      for (const leg of value) {
        fields.append(node("dt", leg.side + " · " + leg.currency + " " + leg.amount), node("dd", leg.account));
      }
    } else fields.append(node("dt", name.replaceAll("_", " ")), node("dd", value));
  }
  detail.showModal();
}
function render() {
  const {counts, held} = snapshot;
  byId("runtime").textContent = Object.entries(snapshot.workers).map(([name, worker]) =>
    name + " · " + (worker.healthy ? "healthy" : "stale or missing")).join(" / ") +
    " / Oldest queued event " + snapshot.oldest_pending_seconds + "s / Longest database lock wait " +
    snapshot.longest_lock_wait_seconds + "s";
  const drift = byId("drift");
  drift.hidden = !counts.drift;
  drift.replaceChildren(node("strong", counts.drift + " balance discrepancies · oldest 25 shown"),
    ...snapshot.alerts.map(a => node("p", a.account_id + " · " + a.currency +
      " · ledger " + a.ledger_balance + " · cached " + (a.cached_balance ?? "missing"))));
  const reserved = Object.entries(held).map(([c,n]) => c + " " + n).join(" · ");
  const cards = [["Journal postings", counts.posted, "All time"],
    ["Open holds", counts.reserved, reserved || "No funds held"],
    ["Queued events", counts.queued, "Awaiting delivery"],
    ["Failed events", counts.failed, counts.failed ? "Review deliveries" : "No failures"]];
  byId("metrics").replaceChildren(...cards.map(([title, count, note]) => {
    const card = node("article", title), value = node("b", count.toLocaleString());
    if (!count) value.className = "zero";
    card.append(value, node("small", note));
    return card;
  }));
  document.querySelectorAll("[data-view]").forEach(btn => btn.setAttribute("aria-pressed", btn.dataset.view === view));
  const header = document.createElement("tr");
  header.append(...views[view].map(title => node("th", title)));
  byId("columns").replaceChildren(header);
  byId("rows").replaceChildren();
  const rows = snapshot[view];
  for (const row of rows) {
    const tr = document.createElement("tr"), td = document.createElement("td");
    const button = node("button", row.id.slice(0,8) + "…" + row.id.slice(-4));
    button.title = row.id;
    button.onclick = () => showDetails(row);
    td.append(button);
    const money = row.entries ? row.entries.filter(e => e.side === "DEBIT").map(e => e.currency + " " + e.amount).join(" + ")
      : row.currency ? row.currency + " " + row.remaining_amount : row.attempts;
    tr.append(td, node("td", row.operation || row.status || row.kind), node("td", row.reference || row.error || "—"),
      node("td", money), node("td", new Date(row.time).toLocaleString()));
    byId("rows").append(tr);
  }
  byId("summary").textContent = (query ? 'Matches for “' + query + '”' : view === "holds" ? "Open holds" : "Recent activity") +
    " · " + rows.length + " shown · Up to 25 per tab";
  byId("clear").hidden = !query;
  byId("empty").hidden = rows.length > 0;
  byId("empty").textContent = query ? "No matches in this tab." : "No records to show.";
}
function reset() {
  sequence++;
  token = snapshot = null;
  if (detail.open) detail.close();
  byId("dashboard").hidden = byId("identity").hidden = true;
  login.hidden = false;
  for (const id of ["fields","metrics","runtime","drift","rows","summary","tenant"]) byId(id).replaceChildren();
  search.reset();
  query = "";
  view = "postings";
}
async function refresh(term = query) {
  const request = ++sequence;
  error("");
  try {
    const res = await fetch("/api/v1/operations?" + new URLSearchParams({q:term}), {
      headers: {"X-Tenant-ID":tenant, Authorization:"Bearer " + token}, cache:"no-store"
    });
    if (request !== sequence) return;
    if ([401,403].includes(res.status)) {
      reset();
      return error("An active operator account is required. Please sign in again.");
    }
    if (!res.ok) throw Error();
    const next = await res.json();
    if (request !== sequence) return;
    snapshot = next;
    query = term;
    login.hidden = true;
    byId("dashboard").hidden = byId("identity").hidden = false;
    byId("tenant").textContent = tenant;
    byId("updated").textContent = "Updated " + new Date().toLocaleTimeString();
    render();
  } catch {
    if (request === sequence) {
      if (!snapshot) reset();
      error("Could not refresh. Check the connection and try again.");
    }
  }
}
login.onsubmit = async event => {
  event.preventDefault();
  const fields = new FormData(login);
  tenant = fields.get("tenant").trim();
  login.elements.password.value = "";
  login.querySelector("button").disabled = true;
  try {
    const res = await fetch("/api/v1/auth/login", {
      method:"POST",headers:{"Content-Type":"application/json","X-Tenant-ID":tenant},
      body:JSON.stringify({email:fields.get("email"),password:fields.get("password")})
    });
    if (!res.ok) return error("Sign-in failed. Check your tenant and credentials.");
    token = (await res.json()).access_token;
    await refresh("");
  } catch { error("Unable to reach the server."); }
  finally { login.querySelector("button").disabled = false; }
};
search.onsubmit = event => { event.preventDefault(); refresh(search.elements.q.value.trim()); };
byId("clear").onclick = () => { search.reset(); refresh(""); };
byId("refresh").onclick = () => refresh();
byId("close").onclick = () => detail.close();
document.querySelectorAll("[data-view]").forEach(btn => btn.onclick = () => {view = btn.dataset.view; render();});
byId("logout").onclick = async () => {
  const headers = {"X-Tenant-ID":tenant, Authorization:"Bearer " + token};
  reset();
  error("");
  try {
    const res = await fetch("/api/v1/auth/logout",{method:"POST",headers});
    if (!res.ok) throw Error();
  } catch { error("Signed out locally. Server revocation could not be confirmed."); }
};
window.addEventListener("pagehide",reset);
