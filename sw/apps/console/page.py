"""The console's page: one HTML document with its style and script, no outside resources."""

# ruff: noqa: E501  (HTML and script, laid out for reading)

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>SoupBinEngine</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #0f141a; --panel: #151b22; --raised: #1c242d; --well: #0b1015;
    --line: #26303b; --line-soft: #1d252e;
    --text: #d7dee6; --muted: #8592a0; --faint: #5d6976;
    --accent: #4ea1d3; --accent-soft: rgba(78, 161, 211, .14);
    --up: #3dbf84; --down: #f2555a; --down-fill: #d6373d;
    --sans: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    --mono: ui-monospace, "SF Mono", "Cascadia Mono", Menlo, Consolas, monospace;
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  html, body { background: var(--bg); }
  body { margin: 0; font: 13px/1.45 var(--sans); color: var(--text); font-variant-numeric: tabular-nums; }

  /* Header: everything that decides whether it is safe to trade, in one line. */
  #bar { position: sticky; top: 0; z-index: 10; display: flex; flex-wrap: wrap; align-items: center;
         gap: 8px 22px; padding: 8px 16px; min-height: 52px; background: var(--panel); border-bottom: 1px solid var(--line); }
  .brand { font-weight: 650; font-size: 14px; letter-spacing: -.01em; padding-right: 22px; border-right: 1px solid var(--line); }
  .stat { display: flex; flex-direction: column; line-height: 1.25; }
  .stat > span { font-size: 11px; color: var(--muted); }
  .stat b { font: 600 13px var(--mono); white-space: nowrap; }
  .dot::before { content: ""; display: inline-block; width: 7px; height: 7px; border-radius: 50%;
                 background: currentColor; margin-right: 6px; vertical-align: 1px; }
  .switches { display: flex; gap: 16px; }
  .switch { display: inline-flex; align-items: center; gap: 7px; color: var(--muted); cursor: pointer; user-select: none; }
  .switch:has(input:checked) { color: var(--text); }
  .switch input { appearance: none; position: relative; width: 28px; height: 16px; margin: 0; cursor: pointer;
                  border-radius: 8px; background: var(--raised); border: 1px solid var(--line); }
  .switch input::after { content: ""; position: absolute; top: 2px; left: 2px; width: 10px; height: 10px;
                         border-radius: 50%; background: var(--muted); transition: left .12s; }
  .switch input:checked { background: var(--accent-soft); border-color: var(--accent); }
  .switch input:checked::after { left: 14px; background: var(--accent); }
  .controls { margin-left: auto; display: flex; align-items: center; gap: 8px; }
  #killed { display: inline-flex; align-items: center; height: 32px; padding: 0 12px; border-radius: 4px;
            border: 2px solid var(--down); color: var(--down); font-weight: 700; letter-spacing: .06em; }
  body.killed #bar { background: #2a1417; border-bottom: 2px solid var(--down-fill); box-shadow: inset 0 3px 0 var(--down-fill); }

  /* Panels */
  main { display: grid; grid-template-columns: repeat(12, minmax(0, 1fr)); gap: 12px; padding: 12px 16px 28px;
         max-width: 1920px; margin: 0 auto; }
  .s12 { grid-column: span 12; } .s7 { grid-column: span 7; } .s5 { grid-column: span 5; }
  .stack { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
  section { display: flex; flex-direction: column; min-width: 0; background: var(--panel);
            border: 1px solid var(--line); border-radius: 6px; }
  section > h2 { display: flex; align-items: baseline; gap: 10px; margin: 0; padding: 8px 12px;
                 font-size: 13px; font-weight: 600; border-bottom: 1px solid var(--line); }
  section > h2 .muted { font-size: 12px; font-weight: 400; }
  .body { padding: 10px 12px 12px; min-width: 0; overflow-x: auto; }
  h3 { margin: 14px 0 4px; font-size: 12px; font-weight: 600; color: var(--muted); }
  .body > h3:first-child, .cols > div > h3:first-child { margin-top: 0; }
  .cols { display: grid; grid-template-columns: repeat(auto-fit, minmax(19rem, 1fr)); gap: 4px 28px; }
  .cols > div, .wide { min-width: 0; overflow-x: auto; }
  .lat { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); gap: 4px 28px; }
  @media (max-width: 900px) { .lat { grid-template-columns: minmax(0, 1fr); } }
  .lat canvas { display: block; width: 100%; height: 230px; background: var(--well); border: 1px solid var(--line-soft); border-radius: 4px; }
  .lat h3 .muted { margin-left: 8px; font-weight: 400; }
  .legend { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; margin: 6px 0 10px; color: var(--muted); font-size: 12px; }
  .legend .sw { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-left: 8px; }
  .legend .sw:first-child { margin-left: 0; }
  .leg0 { background: #4ea1d3; } .leg1 { background: #d9a441; } .leg2 { background: #a98bd9; } .clip { background: #f2555a; }  /* a wide table scrolls, not over its neighbour */
  .scroll { max-height: 22rem; overflow: auto; }
  .scroll th { position: sticky; top: 0; background: var(--panel); z-index: 1; }
  #error { margin: 0; padding: 8px 12px; color: var(--down); background: rgba(242, 85, 90, .08);
           border: 1px solid rgba(242, 85, 90, .4); border-radius: 4px; }
  #error:empty { display: none; }

  /* Tables: numbers right-aligned in a fixed-width face so columns line up digit for digit. */
  table { border-collapse: collapse; width: 100%; }
  td, th { text-align: left; padding: 3px 14px 3px 0; white-space: nowrap; vertical-align: baseline;
           border-bottom: 1px solid var(--line-soft); }
  th { font-size: 12px; font-weight: 500; color: var(--muted); border-bottom-color: var(--line); }
  td:last-child, th:last-child { padding-right: 0; }
  tr:last-child td { border-bottom: 0; }
  td:only-child { white-space: normal; }
  .num { font-family: var(--mono); font-size: 12.5px; text-align: right; }
  th.num { font-family: var(--sans); font-size: 12px; }
  .mono { font-family: var(--mono); font-size: 12.5px; }
  .kv td:first-child { color: var(--muted); }
  .kv td + td { text-align: right; font-family: var(--mono); font-size: 12.5px; white-space: normal; }
  .muted { color: var(--muted); }
  .good { color: var(--up); }
  .bad { color: var(--down); }
  .bid { color: var(--up); } .ask { color: var(--down); }

  /* Order books */
  #books { display: grid; grid-template-columns: repeat(auto-fit, minmax(30rem, 1fr)); gap: 12px; }
  #books > div { min-width: 0; overflow-x: auto; padding: 8px 10px 10px; background: var(--well);
                 border: 1px solid var(--line-soft); border-radius: 4px; }
  #books h3 { display: flex; align-items: center; gap: 8px; margin: 0 0 6px; font-size: 13px; color: var(--text); }
  #books h3 span { font: 600 11px var(--mono); padding: 1px 6px; border: 1px solid currentColor; border-radius: 3px; }
  .ladder td, .ladder th { padding: 1px 10px 1px 0; border-bottom: 0; }
  .ladder td:nth-child(4), .ladder th:nth-child(4) { padding-right: 14px; border-right: 1px solid var(--line); }
  .ladder td:nth-child(5), .ladder th:nth-child(5) { padding-left: 14px; }
  .ladder th.group { text-align: center; color: var(--text); border-right: 0; padding: 0 0 2px; }
  .ladder th.group:first-child { border-right: 1px solid var(--line); }
  canvas { display: block; width: 100%; height: 64px; margin-top: 8px; border-top: 1px solid var(--line-soft); }

  /* Controls */
  input, select, textarea, button { font: inherit; color: inherit; }
  input:not([type=checkbox]), select { height: 26px; padding: 0 8px; background: var(--raised);
                                       border: 1px solid var(--line); border-radius: 4px; }
  input[type=number] { width: 6rem; font-family: var(--mono); }
  #bots input[type=number] { width: 5.5rem; }
  input::placeholder { color: var(--faint); }
  input[type=checkbox] { accent-color: var(--accent); }
  textarea { display: block; width: 100%; padding: 8px 10px; resize: vertical; background: var(--well);
             border: 1px solid var(--line); border-radius: 4px; font: 12px/1.5 var(--mono); }
  button { height: 26px; padding: 0 12px; cursor: pointer; font-weight: 500; white-space: nowrap;
           background: var(--raised); border: 1px solid var(--line); border-radius: 4px; }
  button:hover { background: #232d38; border-color: #3a4756; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #07131c; font-weight: 600; }
  button.primary:hover { background: #66b1de; border-color: #66b1de; }
  button.danger { background: transparent; color: var(--down); border-color: rgba(242, 85, 90, .45); }
  button.danger:hover { background: rgba(242, 85, 90, .1); }
  #kill { height: 32px; padding: 0 24px; background: var(--down-fill); border-color: var(--down-fill);
          color: #fff; font-weight: 700; letter-spacing: .06em; }
  #kill:hover { background: #ea434a; border-color: #ea434a; }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  input:focus-visible, select:focus-visible, textarea:focus-visible { outline-offset: 0; border-color: var(--accent); }
  #kill:focus-visible { outline-color: #fff; }
  .row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 10px; }
  .body > .row:first-child { margin-top: 0; }
  .field { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); }
  .gap { flex: 1; }
  .note { margin: 0 0 8px; color: var(--muted); }
  #counters { margin: 8px 0 0; font-size: 12px; word-spacing: 2px; }
  #r_result { margin-top: 8px; }
  #r_result:empty { display: none; }

  /* Capture */
  .split { display: grid; grid-template-columns: minmax(0, 3fr) minmax(0, 2fr); gap: 12px; margin-top: 10px; }
  #cap_rows tr { cursor: pointer; }
  #cap_rows tr:hover td { background: rgba(255, 255, 255, .025); }
  #cap_rows tr.picked td { background: var(--accent-soft); }
  #cap_rows td.summary { white-space: normal; }
  #cap_detail { padding-left: 12px; border-left: 1px solid var(--line); }
  #cap_detail h3:first-child { margin-top: 0; }
  #cap_detail td:first-child { width: 1%; }
  pre { margin: 10px 0 0; padding: 8px 10px; overflow-x: auto; font: 12px/1.5 var(--mono);
        background: var(--well); border-radius: 4px; }
  .log { max-height: 12rem; overflow-y: auto; font: 12px/1.6 var(--mono); white-space: pre-wrap; }
  .log:empty { display: none; }
  #errors { margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--line); }

  @media (max-width: 980px) {
    .s7, .s5 { grid-column: span 12; }
    .split { grid-template-columns: minmax(0, 1fr); }
    #cap_detail { padding-left: 0; border-left: 0; }
  }
  @media (max-width: 640px) {
    main { padding: 8px; gap: 8px; }
    .brand { border-right: 0; padding-right: 0; }
    .controls { margin-left: 0; }
  }
  @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>
</head>
<body>
<header id="bar">
  <span class="brand">SoupBinEngine</span>
  <div class="stat"><span>Mode</span><b id="mode">-</b></div>
  <div class="stat"><span>Executor</span><b id="executor">-</b></div>
  <div class="stat"><span>Clock (UTC)</span><b id="time">-</b></div>
  <div class="stat"><span>Stream</span><b id="link" class="dot muted">Connecting</b></div>
  <div class="stat"><span>Ports</span><b id="ports_up" class="muted">-</b></div>
  <div class="stat"><span>Watchdog</span><b id="watchdog" class="dot">-</b></div>
  <div class="switches">
    <label class="switch"><input type="checkbox" id="heartbeat_on"> Heartbeat</label>
    <label class="switch"><input type="checkbox" id="strategy_on"> Strategy</label>
  </div>
  <div class="controls">
    <button id="disarm" class="danger">Disarm all</button>
    <button id="unkill" hidden>Clear KILL</button>
    <span id="killed" role="status" hidden>KILLED</span>
    <button id="kill" title="Stop every trigger now">KILL</button>
  </div>
</header>
<main>
<p id="error" class="s12" role="alert"></p>

<section class="s12"><h2>Order books <span class="muted">Host book against the exchange's</span></h2>
  <div class="body"><div id="books"></div></div></section>

<section class="s5"><h2>Sessions</h2><div class="body"><table id="sessions"></table></div></section>
<section class="s7"><h2>Rules <span id="r_source" class="muted"></span></h2>
  <div class="body"><table id="rules"></table><p id="counters" class="mono muted"></p>
  <div class="row"><select id="r_name" aria-label="Rule"></select> <button id="r_rearm">Re-arm</button>
    <label class="field">Credits <input id="r_credits" type="number" min="1" max="255" value="10"></label> <button id="r_topup">Add credits</button>
    <span class="gap"></span><button id="r_rearm_all">Re-arm all</button></div></div></section>

<section class="s5"><h2>Trades</h2><div class="body"><table id="trades"></table></div></section>
<div class="s7 stack">
<section><h2>Send an order</h2>
  <div class="body"><div class="row"><select id="o_from" aria-label="Sender"><option value="player">As a counterparty</option><option value="ours">From our session</option></select>
  <select id="o_book" aria-label="Book"></select> <select id="o_side" aria-label="Side"><option value="S">Sell</option><option value="B">Buy</option></select>
  <label class="field">Quantity <input id="o_qty" type="number" min="1" value="1"></label> <label class="field">Price <input id="o_price" type="number" min="1" value="999"></label>
  <select id="o_tif" aria-label="Time in force"><option value="0">Day</option><option value="3">IOC</option></select>
  <button id="o_send" class="primary">Send</button></div></div></section>
<section><h2>Bots <span class="muted">The other players on the exchange</span></h2><div class="body"><table id="bots"></table></div></section>
<section><h2>Runtime</h2><div class="body">
  <p class="note">Start the runtime again with a new seed or executor. KILL must be clear.</p>
  <div class="row"><label class="field">Seed <input id="seed" type="number" min="0" value="1"></label>
  <label class="field">Executor <select id="reset_executor"><option value="model">Card model</option><option value="host">Host</option><option value="card">Card</option></select></label>
  <button id="reset">Restart runtime</button></div></div></section>
</div>

<section class="s12"><h2>Telemetry <span id="t_label" class="muted"></span></h2>
  <div class="body">
  <div class="cols">
    <div><h3>Card</h3><table id="t_card" class="kv"></table><h3>Order flows</h3><table id="t_flows"></table></div>
    <div><h3>Risk</h3><table id="t_risk" class="kv"></table><h3>Throttle and outstanding orders</h3><table id="t_buckets"></table><h3>Rule credits</h3><table id="t_credits"></table>
      <h3>Disarm events</h3><table id="t_events"></table></div>
    <div><h3>Trigger outcomes</h3><table id="t_triggers" class="kv"></table><h3>Latency</h3><table id="t_latency"></table><p id="t_latency_note" class="note"></p>
      <h3>Participants</h3><table id="t_people"></table><p id="t_people_note" class="note"></p></div>
  </div>
  <h3>Ports</h3><div class="wide"><table id="t_ports"></table></div>
  <h3>Our orders</h3><div class="scroll"><table id="t_orders"></table></div>
  </div>
</section>

<section class="s12"><h2>Order latency <span id="ol_label" class="muted"></span></h2>
  <div class="body">
  <p id="ol_how" class="note"></p>
  <div class="lat" id="ol_plots">
    <div><h3>Each order <span class="muted">The latest 500, oldest on the left, split into legs</span></h3>
      <canvas id="ol_bars" data-h="230" aria-label="Latency of each order"></canvas>
      <div class="legend"><span class="sw leg0"></span>Feed to host <span class="sw leg1"></span>Host decision <span class="sw leg2"></span>Order to wire <span class="sw clip"></span>Above the scale</div></div>
    <div><h3>Spread <span class="muted">Tick-to-trade, all kept orders</span></h3>
      <canvas id="ol_hist" data-h="230" aria-label="Spread of tick-to-trade"></canvas></div>
  </div>
  <table id="ol_table"></table>
  </div>
</section>

<section class="s12"><h2>Capture <span id="cap_status" class="muted"></span></h2>
  <div class="body">
  <div class="row"><select id="c_protocol" aria-label="Protocol"><option value="">All protocols</option><option value="itch">ITCH</option><option value="ouch">OUCH</option><option value="soupbintcp">SoupBinTCP</option><option value="mold">MoldUDP64</option><option value="tcp">TCP</option><option value="udp">UDP</option><option value="arp">ARP</option><option value="other">Other</option></select>
  <select id="c_direction" aria-label="Direction"><option value="">All directions</option><option value="to_card">To card</option><option value="from_card">From card</option><option value="to_host">To host</option></select>
  <select id="c_source" aria-label="Source"><option value="">All sources</option><option value="cable">Cable model</option><option value="host">Host rings</option><option value="wire">Exchange wire</option></select>
  <label class="field">Flow <input id="c_flow" size="14" placeholder="e.g. :4000"></label> <label class="field">Book ID <input id="c_book" type="number" min="0"></label>
  <span class="gap"></span><button id="c_pause">Pause</button> <button id="c_pcap">Download pcap</button></div>
  <div class="split"><div class="scroll"><table id="cap_rows"></table></div><div id="cap_detail" class="scroll"></div></div>
  </div>
</section>

<section class="s7"><h2>Edit rules</h2>
  <div class="body">
  <p class="note">The rule set as JSON. Applying it turns the strategy off.</p>
  <textarea id="r_text" rows="14" spellcheck="false" aria-label="Rule set JSON" placeholder="Load current rules to start from the set on the card, then edit, validate and apply."></textarea>
  <div class="row"><button id="r_load">Load current rules</button> <button id="r_validate">Validate</button> <button id="r_apply" class="primary">Apply</button></div>
  <div id="r_result" class="mono"></div>
  <h3>Global limits</h3><table id="r_globals"><tr><td class="muted">Load current rules to edit the global limits.</td></tr></table>
  <div class="row"><button id="g_apply" class="primary">Apply globals</button></div>
  </div>
</section>
<div class="s5 stack">
<section><h2>Exchange checks</h2><div class="body"><table id="exchange" class="kv"></table></div></section>
<section><h2>Log</h2><div class="body"><div id="actions" class="log"></div><div id="errors" class="log bad"></div></div></section>
</div>
</main>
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
// A header cell takes the alignment of the column under it, so numeric headings sit over their digits.
function alignHeads(table) {
  let i = 0;  // a table may have a group row over its header: the header is the last row of THs
  while (table.rows[i + 1] && table.rows[i + 1].cells.length && table.rows[i + 1].cells[0].tagName === "TH") i++;
  const head = table.rows[i], first = table.rows[i + 1];
  if (!head || !first || !head.cells.length || head.cells[0].tagName !== "TH") return;
  [...head.cells].forEach((th, i) => th.classList.toggle("num", !!first.cells[i] && first.cells[i].classList.contains("num")));
}
const alignAll = () => document.querySelectorAll("table").forEach(alignHeads);
// Display text: the API speaks in lower case and enum names, the page in sentence case.
const cap1 = v => typeof v === "string" && v ? v[0].toUpperCase() + v.slice(1) : v;
const enumName = k => cap1(String(k).toLowerCase().replaceAll("_", " "));
const MODE = {mock: "Mock", netns: "Netns", hw: "Hardware"};
const EXECUTOR = {model: "Card model", host: "Host", card: "Card"};
const SIDE = {B: "Buy", S: "Sell"};
const PROTOCOL = {itch: "ITCH", ouch: "OUCH", soupbintcp: "SoupBinTCP", mold: "MoldUDP64", tcp: "TCP", udp: "UDP", arp: "ARP", other: "Other"};
const KIND = {MarketMaker: "Market maker", Taker: "Taker", Noise: "Noise", Seller: "Seller"};
function linkState(text, cls) { $("link").textContent = text; $("link").className = "dot " + cls; }

function draw(snap) {
  if (!last || last.executor !== snap.executor || last.mode !== snap.mode) {
    const select = $("reset_executor");
    for (const option of select.options) {
      option.disabled = option.value === (snap.mode === "hw" ? "model" : "card");
    }
    select.value = snap.executor;
  }
  last = snap;
  $("mode").textContent = MODE[snap.mode] || snap.mode;
  $("executor").textContent = EXECUTOR[snap.executor] || snap.executor;
  $("time").textContent = seconds(snap.t_ns);
  $("killed").hidden = !snap.killed; $("unkill").hidden = !snap.killed;
  document.body.classList.toggle("killed", !!snap.killed);
  $("watchdog").textContent = snap.watchdog_expired ? "Expired" : "OK";
  $("watchdog").className = "dot " + (snap.watchdog_expired ? "bad" : "good");
  $("strategy_on").checked = snap.strategy; $("heartbeat_on").checked = snap.heartbeat;

  const st = $("sessions"); st.replaceChildren();
  header(st, ["Account", "State", "Connection", "Orders", "Live", "By trigger", "Fills"]);
  for (const s of snap.sessions) {
    const tr = st.insertRow();
    cell(tr, s.username, "mono"); cell(tr, cap1(s.state), s.state === "open" ? "good" : "bad"); cell(tr, s.on_card ? "Card" : "Host");
    for (const v of [s.orders, s.live, s.by_trigger, s.fills]) cell(tr, v, "num");
  }

  const books = $("books"); books.replaceChildren();
  for (const b of snap.books) books.appendChild(bookPanel(b));
  const sel = $("o_book");
  if (sel.options.length !== snap.books.length) {
    sel.replaceChildren(...snap.books.map(b => new Option(b.symbol, b.order_book_id)));
  }

  const tt = $("trades"); tt.replaceChildren();
  header(tt, ["Time", "Book", "Quantity", "Price", "Buyer", "Seller"]);
  const symbol = Object.fromEntries(snap.books.map(b => [b.order_book_id, b.symbol]));
  for (const t of snap.trades.slice().reverse().slice(0, 15)) {
    const tr = tt.insertRow();
    cell(tr, seconds(t.t_ns), "mono"); cell(tr, symbol[t.order_book_id] || t.order_book_id); cell(tr, t.quantity, "num"); cell(tr, t.price, "num");
    cell(tr, t.buyer, t.buyer.startsWith("CARD") ? "good" : ""); cell(tr, t.seller, t.seller.startsWith("CARD") ? "good" : "");
  }

  const rt = $("rules"); rt.replaceChildren();
  header(rt, ["Rule", "Credits", "Triggers", "Committed", "Poisoned", "Not sent, by reason"]);
  for (const r of snap.rules) {
    const tr = rt.insertRow();
    cell(tr, r.name, "mono"); cell(tr, r.credits, "num"); cell(tr, r.triggers, "num"); cell(tr, r.committed, "num"); cell(tr, r.poisoned, "num");
    cell(tr, r.stopped.map(([k, v]) => `${enumName(k)} ${v}`).join(", "), "muted");
  }
  if (!snap.rules.length) cell(rt.insertRow(), "No rules", "muted");
  $("r_source").textContent = snap.rules.length ? (snap.strategy ? "Set by the strategy" : "A fixed set") : "";
  const names = snap.rules.map(r => r.name), pick = $("r_name");
  if ([...pick.options].map(o => o.value).join() !== names.join()) pick.replaceChildren(...names.map(n => new Option(n, n)));
  $("counters").textContent = snap.counters.map(([k, v]) => `${enumName(k)} ${v}`).join("  ·  ");

  drawBots(snap.bots);

  const et = $("exchange"); et.replaceChildren();
  for (const [k, v] of snap.exchange) {
    const tr = et.insertRow(); cell(tr, enumName(k));
    const bad = ["duplicate_tokens", "throttle_breaches", "malformed", "timeouts"].includes(k) && v > 0;
    cell(tr, v, "num" + (bad ? " bad" : ""));
  }
  if (snap.mode !== "hw") { const tr = et.insertRow(); cell(tr, "Frames on the cable model"); cell(tr, snap.frames, "num"); }
  $("actions").replaceChildren(...snap.actions.slice().reverse().map(([t, text]) => {
    const d = document.createElement("div"); d.textContent = `${seconds(t)}  ${cap1(text)}`; return d; }));
  $("errors").replaceChildren(...snap.errors.map(text => { const d = document.createElement("div"); d.textContent = cap1(text); return d; }));
  alignAll();
}

// The bot rows are built once and updated in place: rebuilt on every snapshot, a box being typed
// in would be replaced under the cursor.
const botRows = new Map();
function drawBots(bots) {
  const bt = $("bots");
  if (botRows.size !== bots.length || !bots.every(b => botRows.has(b.name))) {
    bt.replaceChildren(); botRows.clear();
    header(bt, ["Bot", "Type", "On", "Rate (Hz)", "Actions", "Orders", "Fills", "Traded"]);
    for (const b of bots) {
      const tr = bt.insertRow();
      cell(tr, b.name, "mono"); cell(tr, KIND[b.kind] || b.kind);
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
  h.textContent = `${b.symbol} · ${enumName(b.state || "no state")} `;
  const flag = document.createElement("span");
  flag.textContent = b.match ? "Books match" : "MISMATCH"; flag.className = b.match ? "good" : "bad";
  flag.title = b.match ? "The host's book equals the exchange's, level for level" : "The host's book differs from the exchange's";
  h.appendChild(flag); div.appendChild(h);
  const t = document.createElement("table"); t.className = "ladder";
  const group = t.insertRow();
  for (const name of ["Host", "Exchange"]) { const th = document.createElement("th"); th.colSpan = 4; th.textContent = name; th.className = "group"; group.appendChild(th); }
  header(t, ["Bid qty", "Bid", "Ask", "Ask qty", "Bid qty", "Bid", "Ask", "Ask qty"]);
  const rows = Math.max(b.host_bids.length, b.host_asks.length, b.exchange_bids.length, b.exchange_asks.length);
  for (let i = 0; i < rows; i++) {
    const tr = t.insertRow();
    for (const [bids, asks] of [[b.host_bids, b.host_asks], [b.exchange_bids, b.exchange_asks]]) {
      const bid = bids[i], ask = asks[i];  // a level is [price, quantity]
      cell(tr, bid ? bid[1] : "", "num bid"); cell(tr, bid ? bid[0] : "", "num bid");
      cell(tr, ask ? ask[0] : "", "num ask"); cell(tr, ask ? ask[1] : "", "num ask");
    }
  }
  div.appendChild(t);
  const c = document.createElement("canvas"); div.appendChild(c);
  const legend = document.createElement("p"); legend.className = "note";
  legend.textContent = "Host depth: cumulative quantity at each price, bids left, asks right.";
  div.appendChild(legend);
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
  for (const [side, color] of [[B, "rgba(61, 191, 132, .7)"], [A, "rgba(242, 85, 90, .7)"]]) {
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
  for (const [k, v] of pairs) { const tr = t.insertRow(); cell(tr, k); cell(tr, v === null || v === undefined ? "\\u2013" : String(v), typeof v === "number" ? "num" : ""); }
}
function rows(id, cols, items, cls) {
  const t = $(id); t.replaceChildren(); header(t, cols.map(c => c[0]));
  for (const item of items) {
    const tr = t.insertRow();
    for (const [, f] of cols) {
      const v = f(item), kind = [typeof v === "number" ? "num" : "", cls ? cls(item) : ""].join(" ").trim();
      cell(tr, v === null || v === undefined ? "\\u2013" : String(v), kind);
    }
  }
  if (!items.length) cell(t.insertRow(), "None", "muted");
}
const yes = b => b ? "Yes" : "No";
const ns = n => n === null || n === undefined ? "\\u2013" : `${n} ns`;
const us = n => n === null || n === undefined ? "\\u2013" : `${(n / 1000).toFixed(n < 10000 ? 2 : 1)} \\u00b5s`;
const AXIS = 74;  // px left of the bars, for the scale's labels
const LEGS = [["to_host_ns", "#4ea1d3"], ["decide_ns", "#d9a441"], ["to_wire_ns", "#a98bd9"]];

// A canvas at the device's pixel density, with its width taken from the page.
function sized(id) {
  const c = $(id), dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = Number(c.dataset.h);
  if (c._w !== w || c._dpr !== dpr) { c.width = w * dpr; c.height = h * dpr; c._w = w; c._dpr = dpr; }
  const g = c.getContext("2d");
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);
  g.font = "11px ui-monospace, monospace";
  return [g, w, h];
}

function axisY(g, w, h, top, pad, max) {
  g.strokeStyle = "#1d252e"; g.fillStyle = "#5d6976"; g.textAlign = "right"; g.textBaseline = "middle";
  for (let i = 0; i <= 4; i++) {
    const v = max * i / 4, y = h - pad - (h - pad - top) * i / 4;
    g.beginPath(); g.moveTo(AXIS, y); g.lineTo(w - 6, y); g.stroke();
    g.fillText(us(v), AXIS - 4, y);
  }
}

function drawOrderLatency(L, mode, executor) {
  const o = L.orders, S = L.order_ns;
  $("ol_label").textContent = o.length ? `${S.total.count} orders timed` : "";
  $("ol_plots").hidden = $("ol_table").hidden = executor !== "host";
  if (executor !== "host") {
    $("ol_how").textContent = "Only the host executor records the three legs of each order. See Latency above for trigger and wire timings.";
    return;
  }
  $("ol_how").textContent = mode === "netns"
    ? "Measured for each order on the wall clock, the same clock at both ends: from the feed packet reaching the cable model behind the TAP to the order leaving it. The card is that model, so the legs time the host's software, not a card."
    : mode === "hw"
    ? "Measured for each order on the exchange host's clock, the same clock at both ends: from the feed packet's kernel timestamp as it leaves the X520 to the order's kernel timestamp as it arrives back. Feed to host is the fibre, the card's receive path, the DMA ring and the host's poll of it. Host decision is the trigger model deciding on the host. Order to wire is the order session, the card's send path and the fibre."
    : "Modelled time: the lab steps 1 ms at a time, so the legs are whole steps. Each order the host executor sends is timed from its feed packet on the cable to the order on the cable.";
  if (!o.length) $("ol_how").textContent += " No order has been timed yet: only orders the host executor sends are, once the exchange's copy of both frames is in.";
  const top = 10, pad = 20;
  let [g, w, h] = sized("ol_bars");
  const totals = o.map(x => x.total_ns).sort((a, b) => a - b);
  const max = totals.length ? Math.max(1, totals[Math.floor((totals.length - 1) * 0.99)] * 1.2) : 1000;
  axisY(g, w, h, top, pad, max);
  const n = Math.max(o.length, 100), bw = (w - AXIS - 8) / n, yOf = v => (h - pad - top) * v / max;
  o.forEach((x, i) => {
    let base = h - pad, left = AXIS + 2 + (n - o.length + i) * bw;
    for (const [k, colour] of LEGS) {
      const hgt = Math.min(yOf(x[k]), base - top);
      g.fillStyle = colour; g.fillRect(left, base - hgt, Math.max(1, bw - 0.5), hgt);
      base -= hgt;
    }
    if (x.total_ns > max) { g.fillStyle = "#f2555a"; g.fillRect(left, top - 4, Math.max(1, bw - 0.5), 3); }
  });
  g.fillStyle = "#5d6976"; g.textAlign = "left"; g.textBaseline = "alphabetic";
  const first = AXIS + 2 + (n - o.length) * bw;  // under the oldest bar, if clear of "now"
  if (o.length && first < w - 130) g.fillText(new Date(o[0].at_ns / 1e6).toISOString().slice(11, 19) + " UTC", first, h - 5);
  g.textAlign = "right"; g.fillText("now", w - 6, h - 5);

  [g, w, h] = sized("ol_hist");
  const bins = 30, counts = new Array(bins + 1).fill(0);
  for (const v of totals) counts[Math.min(bins, Math.floor(v / max * bins))]++;
  const most = Math.max(1, ...counts), bx = (w - 16) / (bins + 1);
  counts.forEach((c, i) => {
    const hgt = (h - pad - top) * c / most;
    g.fillStyle = i === bins ? "#f2555a" : "#4ea1d3";
    g.fillRect(8 + i * bx, h - pad - hgt, Math.max(1, bx - 1), hgt);
  });
  g.textBaseline = "alphabetic";
  for (const [label, v] of [["median", S.total && S.total.p50], ["p99", S.total && S.total.p99]]) {
    if (v === undefined || v === null) continue;
    const x = 8 + Math.min(bins, v / max * bins) * bx;
    g.strokeStyle = "#d7dee6"; g.setLineDash([3, 3]); g.beginPath(); g.moveTo(x, top); g.lineTo(x, h - pad); g.stroke(); g.setLineDash([]);
    g.fillStyle = "#d7dee6"; g.textAlign = x > w / 2 ? "right" : "left"; g.fillText(`${label} ${us(v)}`, x + (x > w / 2 ? -4 : 4), top + 10 + (label === "p99" ? 14 : 0));
  }
  g.fillStyle = "#5d6976"; g.textAlign = "left"; g.fillText("0", 8, h - 5);
  g.textAlign = "right"; g.fillText(`${us(max)}+`, w - 8, h - 5);

  rows("ol_table", [["Leg", x => x[0]], ["Min", x => us(x[1] && x[1].min)], ["Median", x => us(x[1] && x[1].p50)], ["p99", x => us(x[1] && x[1].p99)],
    ["Max", x => us(x[1] && x[1].max)], ["Orders", x => x[1] ? x[1].count : 0]],
    [["Feed to host", S.to_host], ["Host decision", S.decide], ["Order to wire", S.to_wire], ["Tick-to-trade", S.total]]);
}

function drawTelemetry(t) {
  $("t_label").textContent = t.modelled ? "Card model" : t.executor === "card" ? "Read from the card" : "Hardware NIC, host trigger";
  const c = t.card;
  kv("t_card", [["NIC register map", c.nic.version], ["Trigger block", `${c.trigger.version}, ${c.trigger.cam_entries} rules, ${c.trigger.flows} flows`],
    ["QPLL0 locked", yes(c.pll.qpll0_lock)], ["Transceivers ready", yes(c.pll.tx_done && c.pll.rx_done)],
    ["FPGA temperature", c.sysmon ? `${c.sysmon.temperature_c.toFixed(1)} °C` : "No SYSMON in this bitstream"],
    ["Supplies", c.sysmon ? `VCCINT ${c.sysmon.vccint_v.toFixed(3)} V, VCCAUX ${c.sysmon.vccaux_v.toFixed(3)} V, VCCBRAM ${c.sysmon.vccbram_v.toFixed(3)} V` : "\\u2013"],
    ["PCIe link", c.pcie ? `${c.pcie.address}, ${c.pcie.current_link_speed} x${c.pcie.current_link_width} (${c.pcie.driver || "no driver"})` : "None: registers over JTAG or modelled"]]);
  rows("t_ports", [["Port", p => p.port], ["Link", p => p.up ? "Up" : "Down"], ["Loss of signal", p => yes(p.los)], ["SFP module", p => p.mod_abs ? "Absent" : "Present"],
    ["RX frames", p => p.traffic && p.traffic.rx_frames], ["RX bytes", p => p.traffic && p.traffic.rx_bytes],
    ["RX FCS errors", p => p.traffic && p.traffic.rx_fcs_errors], ["TX frames", p => p.traffic && p.traffic.tx_frames],
    ["TX bytes", p => p.traffic && p.traffic.tx_bytes], ["TX FCS errors", p => p.traffic && p.traffic.tx_fcs_errors],
    ["RX ring drops", p => p.rx_drops], ["RX oversize", p => p.rx_oversize], ["TX rejected", p => p.tx_bad], ["TX slots free", p => p.tx_free], ["RX waiting", p => p.rx_waiting]],
    c.ports, p => p.up ? "" : "bad");
  const up = c.ports.filter(p => p.up).length;
  $("ports_up").textContent = c.ports.length ? `${up}/${c.ports.length} up` : "None";
  $("ports_up").className = "dot " + (c.ports.length && up === c.ports.length ? "good" : "bad");
  rows("t_flows", [["Flow", f => f.flow], ["Session", f => f.session], ["Enabled", f => yes(f.enable)], ["Card owns it", f => yes(f.fpga)], ["Hand-off pending", f => yes(f.pending)]], t.flows);
  const r = t.risk;
  kv("t_risk", [["KILL", r.killed ? "Set" : "Clear"], ["Arm all", yes(r.arm_all)], ["Watchdog", r.watchdog_expired ? "Expired" : "OK"],
    ["Heartbeat age", `${r.watchdog_age_ms.toFixed(0)} ms of ${r.hb_timeout_ms.toFixed(0)} ms`], ["Poison limit reached", yes(r.poison_limited)]]);
  rows("t_buckets", [["Flow", f => f.flow], ["Throttle tokens", f => f.bucket_level], ["Outstanding orders", f => f.outstanding]], r.flows);
  rows("t_credits", [["Rule", x => x.rule], ["Credits", x => x.credits]], r.credits);
  rows("t_events", [["Reason", e => enumName(e.reason)], ["Feed sequence", e => e.sequence], ["Book ID", e => e.order_book_id]], r.events.slice().reverse());
  kv("t_triggers", Object.entries(t.triggers).map(([k, v]) => [enumName(k), v]));
  const L = t.latency;
  rows("t_latency", [["Path", x => x[0]], ["Min", x => ns(x[1] && x[1].min)], ["Median", x => ns(x[1] && x[1].p50)], ["p99", x => ns(x[1] && x[1].p99)],
    ["Max", x => ns(x[1] && x[1].max)], ["Samples", x => x[1] ? x[1].count : 0]],
    [["Feed in to trigger fire", L.fire_ns], ["Feed in to order out", L.order_out_ns], ["Wire tick-to-trade", L.wire_tick_to_trade_ns]]);
  $("t_latency_note").textContent = t.executor === "card"
    ? "Trigger times come from the card's log at 161.13 MHz. Wire times require both packets in the exchange capture."
    : t.mode === "mock" ? "Modelled trigger cycles. The lab steps 1 ms at a time."
    : t.mode === "netns" ? "Modelled trigger cycles. The cable model runs on the wall clock."
    : "The host models the trigger cycles. See Order latency for measured host orders.";
  drawOrderLatency(L, t.mode, t.executor);
  const ex = t.exchange;
  rows("t_people", [["Player", x => x.name], ["Orders", x => x.orders], ["Fills", x => x.fills], ["Traded", x => x.traded]], ex.participants, x => x.ours ? "good" : "");
  const crc = ex.partner_rx_crc_errors, d = ex.daemon;
  const notes = [`Partner RX CRC errors: ${crc.value ?? "\\u2013"} (from ${crc.source}).`];
  if (d) notes.push(d.status
    ? `Exchange daemon at ${d.path}: ${d.status.sessions.length} sessions, ${d.status.feed.packets} feed packets, ${d.status.stats.logins} logins.`
    : `Exchange daemon at ${d.path}: ${d.error}.`);
  $("t_people_note").textContent = notes.join(" ");
  const orders = t.sessions.flatMap(s => s.orders.map(o => ({...o, account: s.username}))).reverse();
  rows("t_orders", [["Account", o => o.account], ["Token", o => o.token], ["Book ID", o => o.order_book_id], ["Side", o => SIDE[o.side] || o.side], ["Quantity", o => o.quantity],
    ["Price", o => o.price], ["Status", o => cap1(o.status)], ["Filled", o => o.filled], ["Sent by", o => o.by_trigger ? "Trigger" : "Host"]], orders);
  alignAll();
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
const GLOBAL_NAMES = {arm_all: "Arm all", hb_timeout: "Heartbeat timeout", bucket_period: "Throttle refill period",
  bucket_burst: "Throttle burst", poison_period: "Poison refill period", poison_burst: "Poison burst",
  max_outstanding: "Max outstanding orders", max_quantity: "Max order quantity", max_notional: "Max order notional",
  disarm_ports: "Disarm on link loss", deadline_margin: "Deadline margin"};
const GLOBAL_TIPS = {hb_timeout: "Cycles; the runtime fills it in when 0", bucket_period: "Cycles per token; 0 is off",
  bucket_burst: "Tokens", poison_period: "Cycles per poisoned frame allowed", poison_burst: "Poisoned frames",
  max_outstanding: "Per flow; 0 is no cap", max_quantity: "Per order; 0 is no limit",
  max_notional: "Quantity times price; 0 is no limit", disarm_ports: "Bit mask of ports", deadline_margin: "Cycles"};

function showProposal(proposal, applied) {
  const d = $("r_result"); d.replaceChildren();
  const line = (text, cls) => { const p = document.createElement("div"); p.textContent = text; if (cls) p.className = cls; d.appendChild(p); };
  if (proposal.problems.length) {
    line(applied ? "Refused:" : "Problems:", "bad");
    for (const p of proposal.problems) line(`${p.rule || "The set"}: ${p.message}`, "bad");
  } else line(applied ? "Applied." : "No problems.", "good");
  for (const c of proposal.changes || []) {
    line(c.change === "changed" ? `${c.rule} ${c.field}: ${JSON.stringify(c.old)} to ${JSON.stringify(c.new)}` : `${c.rule}: ${c.change}`, "mono");
  }
}

function drawGlobals(globals) {
  const t = $("r_globals"); t.replaceChildren();
  for (const [k, v] of Object.entries(globals)) {
    const tr = t.insertRow(); cell(tr, GLOBAL_NAMES[k] || enumName(k));
    const input = document.createElement("input"); input.id = "g_" + k;
    if (typeof v === "boolean") { input.type = "checkbox"; input.checked = v; } else { input.type = "number"; input.min = "0"; input.value = v; }
    tr.insertCell().appendChild(input); cell(tr, GLOBAL_TIPS[k] || "", "muted");
  }
}

function editedRules() {
  try { return JSON.parse($("r_text").value); }
  catch (e) { showProposal({problems: [{rule: "", message: `Not JSON: ${e.message}`}], changes: []}); return null; }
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
  } catch (e) { $("error").textContent = `The console did not answer: ${e.message}`; return null; }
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
      showProposal({problems: [{rule: "", message: `${GLOBAL_NAMES[name] || name} is empty`}], changes: []}, true); return;
    }
    globals[name] = input.type === "checkbox" ? input.checked : Number(input.value);
  }
  if (await rulesCall("PUT", "/api/rules/globals", {globals})) { await loadLive(); showProposal({problems: [], changes: []}, true); }
};
$("r_rearm").onclick = () => post("/api/rules/rearm", {names: [$("r_name").value]});
$("r_rearm_all").onclick = () => post("/api/rules/rearm", {});
$("r_topup").onclick = () => post("/api/rules/topup", {name: $("r_name").value, credits: Number($("r_credits").value)});

// Capture: polled by cursor, so it never holds more than the rows on screen.
const DIRECTION = {to_card: "To card", from_card: "From card", to_host: "To host"};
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
  header(t, ["#", "Time", "Direction", "Protocol", "Bytes", "Summary"]);
  for (const row of cap.rows.slice().reverse()) {
    const tr = t.insertRow();
    if (cap.picked && cap.picked.index === row.index) tr.className = "picked";
    cell(tr, row.index, "num"); cell(tr, seconds(row.time_ns), "mono"); cell(tr, DIRECTION[row.direction] || row.direction);
    cell(tr, PROTOCOL[row.protocol] || row.protocol); cell(tr, row.length, "num"); cell(tr, (row.bad ? "Bad FCS: " : "") + row.summary, row.bad ? "summary bad" : "summary");
    tr.onclick = () => { cap.picked = row; drawCapture(); };
  }
  alignHeads(t);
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
stream.addEventListener("snapshot", e => { $("error").textContent = ""; linkState("Live", "good"); draw(JSON.parse(e.data)); });
stream.onerror = () => { $("error").textContent = "Connection lost. Reconnecting."; linkState("Lost", "bad"); };
</script>
</body>
</html>
"""
