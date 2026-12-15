"""The console's page: one HTML document with its style and script, no outside resources."""

# ruff: noqa: E501, RUF001  (HTML and script, laid out for reading; dashes are placeholders)

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SoupBinEngine console</title>
<style>
  body { font: 14px system-ui, sans-serif; margin: 1rem auto; max-width: 90rem; padding: 0 1rem; color: #222; }
  h1 { font-size: 1.2rem; margin: 0 0 .5rem; }
  section { border: 1px solid #ccc; border-radius: 6px; padding: .6rem .9rem; margin: .7rem 0; }
  h2 { font-size: 1rem; margin: 0 0 .4rem; }
  h3 { font-size: .9rem; margin: .4rem 0 .2rem; }
  table { border-collapse: collapse; }
  td, th { text-align: left; padding: .1rem 1rem .1rem 0; }
  th { color: #666; font-weight: normal; }
  .num { font-family: ui-monospace, monospace; text-align: right; }
  .mono { font-family: ui-monospace, monospace; }
  .muted { color: #888; }
  .bad, #error { color: #a00; }
  .good { color: #070; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(26rem, 1fr)); gap: 0 1rem; }
  #bar { position: sticky; top: 0; background: #fff; z-index: 1; display: flex; flex-wrap: wrap;
         gap: .3rem 1.2rem; align-items: center; border-bottom: 1px solid #ccc; padding: .5rem 0; }
  #bar span b { font-weight: 600; }
  #kill { background: #b00; color: #fff; border: 0; border-radius: 4px; padding: .45rem 1.1rem;
          font-weight: 700; font-size: 1rem; cursor: pointer; }
  #killed { background: #b00; color: #fff; padding: .15rem .5rem; border-radius: 3px; font-weight: 700; }
  .ladder td { padding: 0 .6rem 0 0; }
  .bid { color: #036; } .ask { color: #803; }
  canvas { width: 100%; height: 90px; border: 1px solid #eee; }
  input[type=number] { width: 6rem; }
  label { margin-right: .8rem; }
  .log { max-height: 12rem; overflow-y: auto; font-family: ui-monospace, monospace; font-size: 12px; }
</style>
</head>
<body>
<h1>SoupBinEngine console</h1>
<div id="bar">
  <button id="kill" title="Stops every trigger now">KILL</button>
  <span id="killed" hidden>KILLED</span>
  <button id="unkill" hidden>Clear KILL…</button>
  <button id="disarm">Disarm all</button>
  <span>mode <b id="mode">–</b></span>
  <span>rules run on <b id="executor">–</b></span>
  <span>time <b id="time" class="mono">–</b></span>
  <span>watchdog <b id="watchdog">–</b></span>
  <span>heartbeats <b id="heartbeats" class="mono">–</b></span>
  <span>strategy <b id="strategy">–</b></span>
  <span>link <b id="link">–</b></span>
</div>
<p id="error"></p>
<section><h2>Sessions</h2><table id="sessions"></table></section>
<section><h2>Order books</h2><p class="muted">The host's copy, from the feed the card mirrors, next to the exchange's own.
  The match flag compares every level.</p><div id="books" class="grid"></div></section>
<div class="grid">
<section><h2>Trades</h2><table id="trades"></table></section>
<section><h2>Rules</h2><table id="rules"></table>
  <h3>Trigger outcomes</h3><table id="counters"></table></section>
</div>
<section><h2>Simulator</h2>
  <div class="grid">
  <div><h3>Bots</h3><table id="bots"></table>
    <h3>Restart</h3><p>seed <input id="seed" type="number" min="0" value="1">
    rules on <select id="reset_executor"><option value="model">card model</option><option value="host">host executor</option></select>
    <button id="reset">Restart</button></p></div>
  <div><h3>The other player</h3>
    <p class="muted">An order typed at the exchange, as a trader on the X520 side would send it.</p>
    <p><select id="p_book"></select> <select id="p_side"><option value="S">sell</option><option value="B">buy</option></select>
    qty <input id="p_qty" type="number" min="1" value="1"> price <input id="p_price" type="number" min="1" value="999">
    <select id="p_tif"><option value="0">day</option><option value="3">IOC</option></select>
    <button id="p_send">Send</button></p>
    <h3>Our session</h3>
    <p><select id="o_book"></select> <select id="o_side"><option value="B">buy</option><option value="S">sell</option></select>
    qty <input id="o_qty" type="number" min="1" value="1"> price <input id="o_price" type="number" min="1" value="990">
    <button id="o_send">Send</button></p>
    <h3>Switches</h3>
    <p><label><input type="checkbox" id="strategy_on"> strategy (BBO lifter)</label>
    <label><input type="checkbox" id="heartbeat_on"> heartbeat</label></p></div>
  </div>
</section>
<div class="grid">
<section><h2>Exchange checks</h2><table id="exchange"></table></section>
<section><h2>Console log</h2><div id="actions" class="log"></div><div id="errors" class="log bad"></div></section>
</div>
<script>
"use strict";
const token = new URLSearchParams(location.search).get("token") || sessionStorage.getItem("token") || "";
sessionStorage.setItem("token", token);  // a reload in this tab keeps working
history.replaceState(null, "", location.pathname);  // keep the token out of the history and the address bar
const $ = id => document.getElementById(id);
let last = null;

async function post(path, body) {
  const r = await fetch(path, {method: "POST", headers: {"X-Token": token, "Content-Type": "application/json"},
                               body: JSON.stringify(body || {})});
  const answer = await r.json().catch(() => ({error: r.statusText}));
  $("error").textContent = r.ok ? "" : (answer.error || r.statusText);
  return r.ok ? answer : null;
}

function cell(tr, text, cls) { const td = tr.insertCell(); td.textContent = text; if (cls) td.className = cls; return td; }
function header(table, names) { const tr = table.insertRow(); for (const n of names) { const th = document.createElement("th"); th.textContent = n; tr.appendChild(th); } }
function seconds(ns) { const t = ns / 1e9; const d = new Date(t * 1000); return d.toISOString().substring(11, 23); }

function draw(snap) {
  last = snap;
  $("mode").textContent = snap.mode;
  $("executor").textContent = {model: "card model", host: "host executor", card: "card"}[snap.executor] || snap.executor;
  $("time").textContent = seconds(snap.t_ns);
  $("killed").hidden = !snap.killed; $("unkill").hidden = !snap.killed;
  $("watchdog").textContent = snap.watchdog_expired ? "EXPIRED" : "ok";
  $("watchdog").className = snap.watchdog_expired ? "bad" : "good";
  $("heartbeats").textContent = snap.heartbeats + (snap.heartbeat ? "" : " (off)");
  $("strategy").textContent = snap.strategy ? "on" : "off";
  $("strategy_on").checked = snap.strategy; $("heartbeat_on").checked = snap.heartbeat;
  const up = snap.sessions.every(s => s.state === "open");
  $("link").textContent = up ? "sessions open" : "session down"; $("link").className = up ? "good" : "bad";

  const st = $("sessions"); st.replaceChildren();
  header(st, ["partition", "account", "state", "connection", "orders", "live", "card fired", "fills", "heartbeats"]);
  for (const s of snap.sessions) {
    const tr = st.insertRow();
    for (const v of [s.partition, s.username, s.state, s.on_card ? "on the card" : "on the host", s.orders, s.live, s.by_trigger, s.fills, s.heartbeats_sent]) cell(tr, v);
  }

  const books = $("books"); books.replaceChildren();
  for (const b of snap.books) books.appendChild(bookPanel(b));
  for (const id of ["p_book", "o_book"]) {
    const sel = $(id);
    if (sel.options.length !== snap.books.length) {
      sel.replaceChildren(...snap.books.map(b => new Option(`${b.symbol} (${b.order_book_id})`, b.order_book_id)));
    }
  }

  const tt = $("trades"); tt.replaceChildren();
  header(tt, ["time", "book", "qty", "price", "buyer", "seller"]);
  for (const t of snap.trades.slice().reverse().slice(0, 15)) {
    const tr = tt.insertRow();
    cell(tr, seconds(t.t_ns), "mono"); cell(tr, t.order_book_id); cell(tr, t.quantity, "num"); cell(tr, t.price, "num");
    cell(tr, t.buyer, t.buyer.startsWith("CARD") ? "good" : ""); cell(tr, t.seller, t.seller.startsWith("CARD") ? "good" : "");
  }

  const rt = $("rules"); rt.replaceChildren();
  header(rt, ["rule", "credits", "triggers", "committed", "poisoned", "held by"]);
  for (const r of snap.rules) {
    const tr = rt.insertRow();
    cell(tr, r.name, "mono"); cell(tr, r.credits, "num"); cell(tr, r.triggers, "num"); cell(tr, r.committed, "num"); cell(tr, r.poisoned, "num");
    cell(tr, r.stopped.map(([k, v]) => `${k} ${v}`).join(", "), "muted");
  }
  if (!snap.rules.length) cell(rt.insertRow(), "no rules on the block", "muted");
  const ct = $("counters"); ct.replaceChildren();
  for (const [k, v] of snap.counters) { const tr = ct.insertRow(); cell(tr, k, "mono"); cell(tr, v, "num"); }

  drawBots(snap.bots);

  const et = $("exchange"); et.replaceChildren();
  for (const [k, v] of snap.exchange) {
    const tr = et.insertRow(); cell(tr, k.replaceAll("_", " "));
    const bad = ["duplicate_tokens", "throttle_breaches", "malformed", "timeouts"].includes(k) && v > 0;
    cell(tr, v, "num" + (bad ? " bad" : ""));
  }
  { const tr = et.insertRow(); cell(tr, "frames on the cable"); cell(tr, snap.frames, "num"); }
  $("actions").replaceChildren(...snap.actions.slice().reverse().map(([t, text]) => {
    const d = document.createElement("div"); d.textContent = `${seconds(t)}  ${text}`; return d; }));
  $("errors").replaceChildren(...snap.errors.map(text => { const d = document.createElement("div"); d.textContent = text; return d; }));
}

// The bot rows are built once and updated in place: rebuilt on every snapshot, a box being typed
// in would be replaced under the cursor.
const botRows = new Map();
function drawBots(bots) {
  const bt = $("bots");
  if (botRows.size !== bots.length || !bots.every(b => botRows.has(b.name))) {
    bt.replaceChildren(); botRows.clear();
    header(bt, ["bot", "kind", "on", "rate (Hz)", "actions", "orders", "fills", "traded"]);
    for (const b of bots) {
      const tr = bt.insertRow();
      cell(tr, b.name, "mono"); cell(tr, b.kind);
      const on = document.createElement("input"); on.type = "checkbox";
      on.onchange = () => post("/api/bot", {name: b.name, enabled: on.checked});
      tr.insertCell().appendChild(on);
      const rate = document.createElement("input"); rate.type = "number"; rate.min = "0.01"; rate.max = "1000"; rate.step = "any";
      rate.onchange = () => post("/api/bot", {name: b.name, rate_hz: Number(rate.value)});
      tr.insertCell().appendChild(rate);
      const counts = [cell(tr, "", "num"), cell(tr, "", "num"), cell(tr, "", "num"), cell(tr, "", "num")];
      botRows.set(b.name, {on, rate, counts});
    }
  }
  for (const b of bots) {
    const row = botRows.get(b.name);
    if (document.activeElement !== row.on) row.on.checked = b.enabled;
    if (document.activeElement !== row.rate) row.rate.value = b.rate_hz;
    [b.actions, b.orders, b.fills, b.traded].forEach((v, i) => { row.counts[i].textContent = v; });
  }
}

function bookPanel(b) {
  const div = document.createElement("div");
  const h = document.createElement("h3");
  h.textContent = `${b.symbol} (${b.order_book_id}) ${b.state || ""} `;
  const flag = document.createElement("span");
  flag.textContent = b.match ? "host = exchange" : "MISMATCH"; flag.className = b.match ? "good" : "bad";
  h.appendChild(flag); div.appendChild(h);
  const t = document.createElement("table"); t.className = "ladder";
  header(t, ["host bid", "", "host ask", "", "exch bid", "", "exch ask", ""]);
  const rows = Math.max(b.host_bids.length, b.host_asks.length, b.exchange_bids.length, b.exchange_asks.length);
  for (let i = 0; i < rows; i++) {
    const tr = t.insertRow();
    for (const [side, cls] of [[b.host_bids, "bid"], [b.host_asks, "ask"], [b.exchange_bids, "bid"], [b.exchange_asks, "ask"]]) {
      const lv = side[i];
      cell(tr, lv ? lv[1] : "", "num " + cls); cell(tr, lv ? lv[0] : "", "num " + cls);
    }
  }
  div.appendChild(t);
  const c = document.createElement("canvas"); div.appendChild(c);
  requestAnimationFrame(() => depthChart(c, b.host_bids, b.host_asks));
  return div;
}

function depthChart(c, bids, asks) {
  const w = c.width = c.clientWidth, h = c.height = c.clientHeight, g = c.getContext("2d");
  const cum = side => { let s = 0; return side.map(([p, q]) => [p, s += q]); };
  const B = cum(bids), A = cum(asks), all = B.concat(A);
  if (!all.length) return;
  const lo = Math.min(...all.map(x => x[0])) - 1, hi = Math.max(...all.map(x => x[0])) + 1;
  const top = Math.max(...all.map(x => x[1]));
  const x = p => (p - lo) / (hi - lo) * w, y = q => h - q / top * (h - 4);
  for (const [side, color] of [[B, "#369"], [A, "#a36"]]) {
    g.fillStyle = color;
    for (const [p, q] of side) g.fillRect(x(p) - 3, y(q), 6, h - y(q));
  }
}

$("kill").onclick = () => post("/api/kill");
$("disarm").onclick = () => { if (confirm("Take every rule's credits?")) post("/api/disarm"); };
$("unkill").onclick = () => {
  const typed = prompt("Type CLEAR KILL to let the triggers fire again.");
  if (typed !== null) post("/api/unkill", {confirm: typed});
};
$("strategy_on").onchange = e => post("/api/strategy", {on: e.target.checked});
$("heartbeat_on").onchange = e => post("/api/heartbeat", {on: e.target.checked});
$("reset").onclick = () => post("/api/reset", {seed: Number($("seed").value), executor: $("reset_executor").value});
function order(prefix) {
  return {order_book_id: Number($(prefix + "book").value), side: $(prefix + "side").value,
          quantity: Number($(prefix + "qty").value), price: Number($(prefix + "price").value)};
}
$("p_send").onclick = () => post("/api/player_order", {...order("p_"), time_in_force: Number($("p_tif").value)});
$("o_send").onclick = () => {
  const book = last && last.books.find(b => b.order_book_id === Number($("o_book").value));
  const partition = book ? book.partition : 0;
  post("/api/order", {...order("o_"), partition});
};

const stream = new EventSource("/api/stream?token=" + encodeURIComponent(token));
stream.addEventListener("snapshot", e => { $("error").textContent = ""; draw(JSON.parse(e.data)); });
stream.onerror = () => { $("error").textContent = "connection lost; reconnecting…"; };
</script>
</body>
</html>
"""
