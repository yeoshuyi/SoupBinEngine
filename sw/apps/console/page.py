"""The console's page: one HTML document with its style and script, no outside resources."""

# ruff: noqa: E501  (HTML and script, laid out for reading)

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SoupBinEngine</title>
<style>
  body { font: 14px system-ui, sans-serif; margin: 1rem auto; max-width: 90rem; padding: 0 1rem; color: #222; }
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
  .scroll { max-height: 22rem; overflow-y: auto; }
  #cap_rows tr { cursor: pointer; } #cap_rows tr.picked { background: #e8eef8; }
  #cap_rows td { white-space: nowrap; } #cap_rows td.summary { white-space: normal; }
  pre { font-size: 12px; margin: .3rem 0; }
  textarea { width: 100%; font: 12px ui-monospace, monospace; box-sizing: border-box; }
  .log { max-height: 12rem; overflow-y: auto; font-family: ui-monospace, monospace; font-size: 12px; }
</style>
</head>
<body>
<div id="bar">
  <button id="kill" title="Stop every trigger now">KILL</button>
  <span id="killed" hidden>KILLED</span>
  <button id="unkill" hidden>Clear KILL</button>
  <button id="disarm">Disarm all</button>
  <span><b id="mode">-</b>, rules on <b id="executor">-</b></span>
  <span class="mono" id="time">-</span>
  <span>watchdog <b id="watchdog">-</b></span>
  <label><input type="checkbox" id="strategy_on"> strategy</label>
  <label><input type="checkbox" id="heartbeat_on"> heartbeat</label>
</div>
<p id="error"></p>
<section><h2>Order books: host and exchange</h2><div id="books" class="grid"></div></section>
<div class="grid">
<section><h2>Trades</h2><table id="trades"></table></section>
<section><h2>Sessions</h2><table id="sessions"></table>
  <h2>Rules <span id="r_source" class="muted"></span></h2><table id="rules"></table><p id="counters" class="mono muted"></p>
  <p><select id="r_name"></select> <button id="r_rearm">Re-arm</button>
  <input id="r_credits" type="number" min="1" max="255" value="10"> <button id="r_topup">Top up</button>
  <button id="r_rearm_all">Re-arm all</button></p></section>
</div>
<div class="grid">
<section><h2>Send an order</h2>
  <p><select id="o_from"><option value="player">as the other player</option><option value="ours">from our session</option></select>
  <select id="o_book"></select> <select id="o_side"><option value="S">sell</option><option value="B">buy</option></select>
  qty <input id="o_qty" type="number" min="1" value="1"> price <input id="o_price" type="number" min="1" value="999">
  <select id="o_tif"><option value="0">day</option><option value="3">IOC</option></select>
  <button id="o_send">Send</button></p></section>
<section><h2>Bots</h2><table id="bots"></table>
  <p>seed <input id="seed" type="number" min="0" value="1">
  rules on <select id="reset_executor"><option value="model">card model</option><option value="host">host</option></select>
  <button id="reset">Restart</button></p></section>
</div>
<section><h2>Telemetry <span id="t_label" class="muted"></span></h2>
  <div class="grid">
    <div><h3>Card</h3><table id="t_card"></table><h3>Ports</h3><table id="t_ports"></table><h3>Flows</h3><table id="t_flows"></table></div>
    <div><h3>Risk</h3><table id="t_risk"></table><h3>Buckets</h3><table id="t_buckets"></table><h3>Credits</h3><table id="t_credits"></table>
      <h3>Disarm events</h3><table id="t_events"></table></div>
    <div><h3>Trigger outcomes</h3><table id="t_triggers"></table><h3>Latency</h3><table id="t_latency"></table>
      <h3>Participants</h3><table id="t_people"></table></div>
  </div>
  <h3>Our orders</h3><div class="scroll"><table id="t_orders"></table></div>
</section>
<section><h2>Edit rules</h2>
  <p class="muted">The rule set as JSON. Applying it turns the strategy off.</p>
  <textarea id="r_text" rows="14" spellcheck="false"></textarea>
  <p><button id="r_load">Load live</button> <button id="r_validate">Validate</button> <button id="r_apply">Apply</button></p>
  <div id="r_result"></div>
  <h3>Globals</h3><table id="r_globals"></table>
  <p><button id="g_apply">Apply globals</button></p>
</section>
<section><h2>Capture</h2>
  <p><select id="c_protocol"><option value="">any protocol</option><option>itch</option><option>ouch</option><option>soupbintcp</option><option>mold</option><option>tcp</option><option>udp</option><option>arp</option><option>other</option></select>
  <select id="c_direction"><option value="">any direction</option><option value="to_card">to card</option><option value="from_card">from card</option><option value="to_host">to host</option></select>
  <select id="c_source"><option value="">every source</option><option value="cable">cable</option><option value="host">host</option><option value="wire">exchange wire</option></select>
  flow <input id="c_flow" size="14" placeholder="e.g. :4000"> book <input id="c_book" type="number" min="0">
  <button id="c_pause">Pause</button> <button id="c_pcap">Download pcap</button> <span id="cap_status" class="muted"></span></p>
  <div class="grid"><div class="scroll"><table id="cap_rows"></table></div><div id="cap_detail" class="scroll"></div></div>
</section>
<div class="grid">
<section><h2>Exchange checks</h2><table id="exchange"></table></section>
<section><h2>Log</h2><div id="actions" class="log"></div><div id="errors" class="log bad"></div></section>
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
  $("executor").textContent = {model: "card model", host: "host", card: "card"}[snap.executor] || snap.executor;
  $("time").textContent = seconds(snap.t_ns);
  $("killed").hidden = !snap.killed; $("unkill").hidden = !snap.killed;
  $("watchdog").textContent = snap.watchdog_expired ? "expired" : "ok";
  $("watchdog").className = snap.watchdog_expired ? "bad" : "good";
  $("strategy_on").checked = snap.strategy; $("heartbeat_on").checked = snap.heartbeat;

  const st = $("sessions"); st.replaceChildren();
  header(st, ["account", "state", "runs on", "orders", "live", "fired", "fills"]);
  for (const s of snap.sessions) {
    const tr = st.insertRow();
    cell(tr, s.username, "mono"); cell(tr, s.state, s.state === "open" ? "good" : "bad"); cell(tr, s.on_card ? "card" : "host");
    for (const v of [s.orders, s.live, s.by_trigger, s.fills]) cell(tr, v, "num");
  }

  const books = $("books"); books.replaceChildren();
  for (const b of snap.books) books.appendChild(bookPanel(b));
  const sel = $("o_book");
  if (sel.options.length !== snap.books.length) {
    sel.replaceChildren(...snap.books.map(b => new Option(b.symbol, b.order_book_id)));
  }

  const tt = $("trades"); tt.replaceChildren();
  header(tt, ["time", "book", "qty", "price", "buyer", "seller"]);
  const symbol = Object.fromEntries(snap.books.map(b => [b.order_book_id, b.symbol]));
  for (const t of snap.trades.slice().reverse().slice(0, 15)) {
    const tr = tt.insertRow();
    cell(tr, seconds(t.t_ns), "mono"); cell(tr, symbol[t.order_book_id] || t.order_book_id); cell(tr, t.quantity, "num"); cell(tr, t.price, "num");
    cell(tr, t.buyer, t.buyer.startsWith("CARD") ? "good" : ""); cell(tr, t.seller, t.seller.startsWith("CARD") ? "good" : "");
  }

  const rt = $("rules"); rt.replaceChildren();
  header(rt, ["rule", "credits", "triggers", "committed", "poisoned", "held by"]);
  for (const r of snap.rules) {
    const tr = rt.insertRow();
    cell(tr, r.name, "mono"); cell(tr, r.credits, "num"); cell(tr, r.triggers, "num"); cell(tr, r.committed, "num"); cell(tr, r.poisoned, "num");
    cell(tr, r.stopped.map(([k, v]) => `${k} ${v}`).join(", "), "muted");
  }
  if (!snap.rules.length) cell(rt.insertRow(), "no rules", "muted");
  $("r_source").textContent = snap.rules.length ? (snap.strategy ? "(set by the strategy)" : "(a fixed set)") : "";
  const names = snap.rules.map(r => r.name), pick = $("r_name");
  if ([...pick.options].map(o => o.value).join() !== names.join()) pick.replaceChildren(...names.map(n => new Option(n, n)));
  $("counters").textContent = snap.counters.map(([k, v]) => `${k} ${v}`).join("   ");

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
  h.textContent = `${b.symbol} ${(b.state || "").toLowerCase()} `;
  const flag = document.createElement("span");
  flag.textContent = b.match ? "match" : "MISMATCH"; flag.className = b.match ? "good" : "bad";
  h.appendChild(flag); div.appendChild(h);
  const t = document.createElement("table"); t.className = "ladder";
  header(t, ["host bid", "", "ask", "", "exchange bid", "", "ask", ""]);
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
$("disarm").onclick = () => { if (confirm("Disarm every rule?")) post("/api/disarm"); };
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
$("o_send").onclick = () => {
  const o = {...order("o_"), time_in_force: Number($("o_tif").value)};
  if ($("o_from").value === "player") return post("/api/player_order", o);
  const book = last && last.books.find(b => b.order_book_id === o.order_book_id);
  return post("/api/order", {...o, partition: book ? book.partition : 0});
};

// Telemetry: polled while the page is shown.
function kv(id, pairs) {
  const t = $(id); t.replaceChildren();
  for (const [k, v] of pairs) { const tr = t.insertRow(); cell(tr, k); cell(tr, v === null || v === undefined ? "-" : String(v), typeof v === "number" ? "num" : ""); }
}
function rows(id, cols, items, cls) {
  const t = $(id); t.replaceChildren(); header(t, cols.map(c => c[0]));
  for (const item of items) { const tr = t.insertRow(); for (const [, f] of cols) { const v = f(item); cell(tr, v === null || v === undefined ? "-" : String(v), cls ? cls(item) : ""); } }
  if (!items.length) cell(t.insertRow(), "none", "muted");
}
const yes = b => b ? "yes" : "no";
const us = n => n === null || n === undefined ? "-" : `${n} ns`;

function drawTelemetry(t) {
  $("t_label").textContent = t.modelled ? "(mock mode: the card and its timing are modelled)" : "";
  const c = t.card;
  kv("t_card", [["NIC registers", c.nic.version], ["trigger", `${c.trigger.version}, ${c.trigger.cam_entries} rules, ${c.trigger.flows} flows`],
    ["QPLL0 lock", yes(c.pll.qpll0_lock)], ["transceivers", yes(c.pll.tx_done && c.pll.rx_done)],
    ["FPGA", c.sysmon ? `${c.sysmon.temperature_c.toFixed(1)} °C` : "no SYSMON on this bitstream"],
    ["supplies", c.sysmon ? `VCCINT ${c.sysmon.vccint_v.toFixed(3)} V, VCCAUX ${c.sysmon.vccaux_v.toFixed(3)} V, VCCBRAM ${c.sysmon.vccbram_v.toFixed(3)} V` : "-"],
    ["PCIe", c.pcie ? `${c.pcie.address} ${c.pcie.current_link_speed} x${c.pcie.current_link_width} (${c.pcie.driver || "no driver"})` : "-"]]);
  rows("t_ports", [["port", p => p.port], ["up", p => yes(p.up)], ["LOS", p => yes(p.los)], ["module", p => p.mod_abs ? "absent" : "in"],
    ["rx frames", p => p.traffic && p.traffic.rx_frames], ["rx bytes", p => p.traffic && p.traffic.rx_bytes],
    ["rx FCS errors", p => p.traffic && p.traffic.rx_fcs_errors], ["tx frames", p => p.traffic && p.traffic.tx_frames],
    ["tx bytes", p => p.traffic && p.traffic.tx_bytes], ["tx bad FCS", p => p.traffic && p.traffic.tx_fcs_errors],
    ["rx drops", p => p.rx_drops], ["oversize", p => p.rx_oversize], ["tx bad", p => p.tx_bad], ["tx free", p => p.tx_free], ["rx waiting", p => p.rx_waiting]],
    c.ports, p => p.up ? "" : "bad");
  rows("t_flows", [["flow", f => f.flow], ["session", f => f.session], ["on", f => yes(f.enable)], ["card owns", f => yes(f.fpga)], ["pending", f => yes(f.pending)]], t.flows);
  const r = t.risk;
  kv("t_risk", [["KILL", r.killed ? "SET" : "clear"], ["arm all", yes(r.arm_all)], ["watchdog", r.watchdog_expired ? "expired" : "ok"],
    ["since the last kick", `${r.watchdog_age_ms.toFixed(0)} ms of ${r.hb_timeout_ms.toFixed(0)} ms`], ["poison limiter ran dry", yes(r.poison_limited)]]);
  rows("t_buckets", [["flow", f => f.flow], ["bucket", f => f.bucket_level], ["outstanding", f => f.outstanding]], r.flows);
  rows("t_credits", [["rule", x => x.rule], ["credits", x => x.credits]], r.credits);
  rows("t_events", [["reason", e => e.reason], ["sequence", e => e.sequence], ["book", e => e.order_book_id]], r.events.slice().reverse());
  kv("t_triggers", Object.entries(t.triggers));
  const L = t.latency, spread = s => s ? `${us(s.min)} / ${us(s.p50)} / ${us(s.p99)} / ${us(s.max)} (${s.count})` : "-";
  kv("t_latency", [["min / median / p99 / max", ""], ["ingress to fire", spread(L.fire_ns)], ["ingress to order out", spread(L.order_out_ns)],
    ["wire tick-to-trade", spread(L.wire_tick_to_trade_ns)], ["", L.modelled ? "modelled: the lab steps 1 ms at a time" : "measured"]]);
  const ex = t.exchange;
  rows("t_people", [["player", x => x.name], ["orders", x => x.orders], ["fills", x => x.fills], ["traded", x => x.traded]], ex.participants, x => x.ours ? "good" : "");
  $("t_people").insertRow().appendChild(document.createElement("td")).textContent = `partner rx CRC errors: ${ex.partner_rx_crc_errors.value ?? "-"} (${ex.partner_rx_crc_errors.source})`;
  const d = ex.daemon;
  if (d) {
    const st = d.status;
    $("t_people").insertRow().appendChild(document.createElement("td")).textContent = st
      ? `daemon ${d.path}: ${st.sessions.length} sessions, ${st.feed.packets} feed packets, ${st.stats.logins} logins`
      : `daemon ${d.path}: ${d.error}`;
  }
  const orders = t.sessions.flatMap(s => s.orders.map(o => ({...o, account: s.username}))).reverse();
  rows("t_orders", [["account", o => o.account], ["token", o => o.token], ["book", o => o.order_book_id], ["side", o => o.side], ["qty", o => o.quantity],
    ["price", o => o.price], ["status", o => o.status], ["filled", o => o.filled], ["by", o => o.by_trigger ? "trigger" : "host"]], orders);
}

let telemetryBusy = false;
async function pollTelemetry() {
  if (document.hidden || telemetryBusy) return;
  telemetryBusy = true;
  try {
    const r = await fetch("/api/telemetry", {headers: {"X-Token": token}});
    if (r.ok) drawTelemetry(await r.json());
  } catch (e) { /* the stream's own error line says the console is gone */ }
  finally { telemetryBusy = false; }
}
setInterval(pollTelemetry, 1000);
pollTelemetry();

// Rules editor: the live set is loaded on request, so typing is never overwritten.
const GLOBAL_TIPS = {hb_timeout: "cycles; the runtime fills it when 0", bucket_period: "cycles per token; 0 is off",
  poison_period: "cycles per poison", max_outstanding: "per flow; 0 is no cap", max_quantity: "per order; 0 is no limit",
  max_notional: "quantity times price; 0 is no limit", disarm_ports: "bit mask", deadline_margin: "cycles"};

function showProposal(proposal, applied) {
  const d = $("r_result"); d.replaceChildren();
  const line = (text, cls) => { const p = document.createElement("div"); p.textContent = text; if (cls) p.className = cls; d.appendChild(p); };
  if (proposal.problems.length) {
    line(applied ? "Refused:" : "Problems:", "bad");
    for (const p of proposal.problems) line(`${p.rule || "the set"}: ${p.message}`, "bad");
  } else line(applied ? "Applied." : "No problems.", "good");
  for (const c of proposal.changes || []) {
    line(c.change === "changed" ? `${c.rule} ${c.field}: ${JSON.stringify(c.old)} to ${JSON.stringify(c.new)}` : `${c.rule}: ${c.change}`, "mono");
  }
}

function drawGlobals(globals) {
  const t = $("r_globals"); t.replaceChildren();
  for (const [k, v] of Object.entries(globals)) {
    const tr = t.insertRow(); cell(tr, k.replaceAll("_", " "));
    const input = document.createElement("input"); input.id = "g_" + k;
    if (typeof v === "boolean") { input.type = "checkbox"; input.checked = v; } else { input.type = "number"; input.min = "0"; input.value = v; }
    tr.insertCell().appendChild(input); cell(tr, GLOBAL_TIPS[k] || "", "muted");
  }
}

function editedRules() {
  try { return JSON.parse($("r_text").value); }
  catch (e) { showProposal({problems: [{rule: "", message: `not JSON: ${e.message}`}], changes: []}); return null; }
}

// One request of the editor's: the answer, or null after showing what went wrong.
async function rulesCall(method, path, body) {
  try {
    const init = {method, headers: {"X-Token": token, "Content-Type": "application/json"}};
    if (body !== undefined) init.body = JSON.stringify(body);
    const r = await fetch(path, init);
    const answer = await r.json().catch(() => ({error: r.statusText}));
    if (answer.problems) { showProposal({problems: answer.problems, changes: []}, true); return null; }
    if (!r.ok) { $("error").textContent = answer.error || r.statusText; return null; }
    $("error").textContent = "";
    return answer;
  } catch (e) { $("error").textContent = `the console did not answer: ${e.message}`; return null; }
}

async function loadLive() {
  const view = await rulesCall("GET", "/api/rules");
  if (!view) return false;
  const rules = view.rules || {rules: [], globals: {}};
  $("r_text").value = JSON.stringify(rules, null, 2);
  drawGlobals(rules.globals);
  return true;
}

$("r_load").onclick = async () => { if (await loadLive()) $("r_result").replaceChildren(); };
$("r_validate").onclick = async () => {
  const rules = editedRules(); if (!rules) return;
  const answer = await rulesCall("POST", "/api/rules/validate", {rules});
  if (answer) showProposal(answer.result, false);
};
$("r_apply").onclick = async () => {
  const rules = editedRules(); if (!rules) return;
  if (!confirm("Apply this rule set? The strategy turns off.")) return;
  if (await rulesCall("PUT", "/api/rules", {rules})) { await loadLive(); showProposal({problems: [], changes: []}, true); }
};
$("g_apply").onclick = async () => {
  const globals = {};
  for (const input of $("r_globals").querySelectorAll("input")) {
    const name = input.id.substring(2);
    if (input.type !== "checkbox" && input.value.trim() === "") {
      showProposal({problems: [{rule: "", message: `globals: ${name} is empty`}], changes: []}, true); return;
    }
    globals[name] = input.type === "checkbox" ? input.checked : Number(input.value);
  }
  if (await rulesCall("PUT", "/api/rules/globals", {globals})) { await loadLive(); showProposal({problems: [], changes: []}, true); }
};
$("r_rearm").onclick = () => post("/api/rules/rearm", {names: [$("r_name").value]});
$("r_rearm_all").onclick = () => post("/api/rules/rearm", {});
$("r_topup").onclick = () => post("/api/rules/topup", {name: $("r_name").value, credits: Number($("r_credits").value)});

// Capture: polled by cursor, so it never holds more than the rows on screen.
const DIRECTION = {to_card: "to card", from_card: "from card", to_host: "to host"};
const CAP_ROWS = 300;
const cap = {after: null, rows: [], picked: null, paused: false, busy: false, filter: 0};

function capQuery() {
  const q = new URLSearchParams();
  for (const k of ["protocol", "direction", "source", "flow", "book"]) { const v = $("c_" + k).value.trim(); if (v) q.set(k, v); }
  return q;
}

async function capFetch(path, q) {
  const r = await fetch(`${path}?${q}`, {headers: {"X-Token": token}});
  if (r.ok) return r;
  const answer = await r.json().catch(() => ({error: r.statusText}));
  $("cap_status").textContent = answer.error || r.statusText;
  return null;
}

async function capPoll() {
  if (cap.paused || cap.busy || document.hidden) return;
  cap.busy = true;
  const filter = cap.filter;
  try {
    const q = capQuery(); q.set("limit", CAP_ROWS);
    if (cap.after !== null) q.set("after", cap.after);
    const r = await capFetch("/api/capture", q);
    if (!r) return;
    const data = await r.json();
    if (filter !== cap.filter) return;  // asked for under filters changed since
    const lastIndex = data.rows.length ? data.rows[data.rows.length - 1].index : 0;
    // Fewer than asked for means nothing else up to `total` matched.
    cap.after = data.rows.length < CAP_ROWS ? Math.max(lastIndex, data.total) : lastIndex;
    cap.rows = cap.rows.concat(data.rows).slice(-CAP_ROWS);
    $("cap_status").textContent = `${data.total} frames`;
    drawCapture();
  } finally { cap.busy = false; }
}

function drawCapture() {
  const t = $("cap_rows"); t.replaceChildren();
  header(t, ["#", "time", "direction", "protocol", "bytes", "summary"]);
  for (const row of cap.rows.slice().reverse()) {
    const tr = t.insertRow();
    if (cap.picked && cap.picked.index === row.index) tr.className = "picked";
    cell(tr, row.index, "num"); cell(tr, seconds(row.time_ns), "mono"); cell(tr, DIRECTION[row.direction] || row.direction);
    cell(tr, row.protocol); cell(tr, row.length, "num"); cell(tr, (row.bad ? "bad FCS: " : "") + row.summary, row.bad ? "summary bad" : "summary");
    tr.onclick = () => { cap.picked = row; drawCapture(); };
  }
  drawDetail(cap.picked);
}

function drawDetail(row) {
  const d = $("cap_detail"); d.replaceChildren();
  if (!row) { const p = document.createElement("p"); p.className = "muted"; p.textContent = "Pick a row to see its layers and bytes."; d.appendChild(p); return; }
  for (const layer of row.layers) {
    const h = document.createElement("h3"); h.textContent = layer.name; d.appendChild(h);
    const t = document.createElement("table");
    for (const [k, v] of layer.fields) { const tr = t.insertRow(); cell(tr, k, "muted"); cell(tr, v, "mono"); }
    d.appendChild(t);
  }
  const pre = document.createElement("pre"); const lines = [];
  for (let i = 0; i < row.hex.length; i += 32) {
    const chunk = row.hex.substring(i, i + 32).match(/../g);
    const ascii = chunk.map(b => { const c = parseInt(b, 16); return c >= 32 && c < 127 ? String.fromCharCode(c) : "."; }).join("");
    lines.push(`${(i / 2).toString(16).padStart(4, "0")}  ${chunk.join(" ").padEnd(47)}  ${ascii}`);
  }
  pre.textContent = lines.join("\\n"); d.appendChild(pre);
}

function capRestart() { cap.filter++; cap.after = null; cap.rows = []; cap.picked = null; drawCapture(); capPoll(); }
for (const k of ["protocol", "direction", "source"]) $("c_" + k).onchange = capRestart;
for (const k of ["flow", "book"]) $("c_" + k).onchange = capRestart;
$("c_pause").onclick = () => { cap.paused = !cap.paused; $("c_pause").textContent = cap.paused ? "Resume" : "Pause"; if (!cap.paused) capPoll(); };
$("c_pcap").onclick = async () => {
  const r = await capFetch("/api/capture.pcap", capQuery());
  if (!r) return;
  const a = document.createElement("a");
  a.href = URL.createObjectURL(await r.blob()); a.download = "capture.pcap"; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
};
setInterval(capPoll, 500);
capPoll();

const stream = new EventSource("/api/stream?token=" + encodeURIComponent(token));
stream.addEventListener("snapshot", e => { $("error").textContent = ""; draw(JSON.parse(e.data)); });
stream.onerror = () => { $("error").textContent = "Connection lost. Reconnecting."; };
</script>
</body>
</html>
"""
