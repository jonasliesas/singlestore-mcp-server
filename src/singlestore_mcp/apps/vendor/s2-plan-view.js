/* S2Plan: a query plan as an operator tree, and the tuning findings, shared by Query History and the SQL Editor.
 *
 *   S2Plan.tree(tree)              -> HTMLElement   EXPLAIN JSON / PROFILE JSON as the server's slim tree
 *                                                   (query_history._tree: {kind, operators, missing_histograms, warnings})
 *   S2Plan.recCard(rec, actions)   -> HTMLElement   one finding {severity, title, detail, sql?}; actions(sql) -> buttons
 *
 * Plain DOM through S2.h (shared.js), looked up when called: this script runs before the page's modules.
 * Its styles (the qh-* classes both pages use) are added to the page once.
 */
(function () {
  "use strict";
  const CSS = `
  .qh-ptree { font-size: 12px; margin-top: 6px; overflow-x: auto; }
  .qh-ptree ul { list-style: none; margin: 0; padding-left: 16px; border-left: 1px dashed var(--s2-border-2); }
  .qh-ptree > ul { padding-left: 0; border-left: 0; }
  .qh-ptree li { margin: 3px 0; }
  .qh-op { display: inline-flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; padding: 3px 8px; border: 1px solid var(--s2-border-2);
    border-radius: var(--s2-radius-sm); background: var(--s2-bg); max-width: 100%; }
  .qh-op.warn { border-color: var(--s2-warn); background: var(--s2-warn-bg, var(--s2-bg)); }
  .qh-op.crit { border-color: var(--s2-err); background: var(--s2-err-bg, var(--s2-bg)); }
  .qh-op .ic { width: 16px; text-align: center; color: var(--s2-text-2); }
  .qh-op .nm { font-weight: var(--font-weight-semibold, 600); }
  .qh-op .tb { font-family: var(--s2-mono); color: var(--s2-info); }
  .qh-op .kv { color: var(--s2-text-2); font-variant-numeric: tabular-nums; }
  .qh-op .cond { font-family: var(--s2-mono); color: var(--s2-text-3); font-size: 11px; word-break: break-word; }
  .qh-op .heat { display: inline-block; width: 46px; height: 5px; border-radius: 3px; background: var(--s2-bg-3); overflow: hidden; align-self: center; }
  .qh-op .heat > span { display: block; height: 100%; background: var(--s2-info); }
  .qh-op.diff { outline: 2px solid var(--s2-info); outline-offset: 1px; }
  .qh-flag { display: block; width: 100%; font-size: 11px; }
  .qh-flag.warn { color: var(--s2-warn); }
  .qh-flag.crit { color: var(--s2-err); }
  .qh-planbar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 12px; }
  .qh-planbar h2 { margin: 0; }
  .qh-rec { border: 1px solid var(--s2-border-2); border-left-width: 4px; border-radius: var(--s2-radius-sm); padding: 8px 10px; margin-top: 8px; }
  .qh-rec.high { border-left-color: var(--s2-err); }
  .qh-rec.medium { border-left-color: var(--s2-warn); }
  .qh-rec.info { border-left-color: var(--s2-info); }
  .qh-rec.ok { border-left-color: var(--s2-ok); }
  .qh-rec.low { border-left-color: var(--s2-border); }
  .qh-rec .t { display: flex; align-items: center; gap: 6px; font-weight: var(--font-weight-semibold, 600); font-size: var(--s2-fs-sm, 13px); }
  .qh-rec p { margin: 4px 0 0; font-size: var(--s2-fs-xs); color: var(--s2-text-2); line-height: 1.5; }
  .qh-rec pre { margin: 6px 0 0; }
  .qh-claude { margin-top: 10px; border: 1px solid var(--s2-border-2); border-radius: var(--s2-radius-sm); padding: 8px 10px; background: var(--s2-bg-2); }
  .qh-claude .who { font-weight: var(--font-weight-semibold, 600); font-size: var(--s2-fs-xs); margin-bottom: 4px; }
  .qh-claude .txt { white-space: pre-wrap; font-size: var(--s2-fs-xs); line-height: 1.55; }
  .qh-claude pre { margin: 6px 0; }
`;
  if (!document.getElementById("s2-plan-css")) {
    const style = document.createElement("style");
    style.id = "s2-plan-css";
    style.textContent = CSS;
    (document.head || document.documentElement).append(style);
  }

  const OP_ICONS = [
    [/^(ColumnStoreScan|ColumnStoreScanByKey|TableScan)$/, "▤"], [/^Index/, "⌕"], [/Filter/, "⧩"],
    [/Join|HashTableProbe/, "⋈"], [/HashTableBuild/, "#"], [/GroupBy|Aggregate/, "Σ"], [/Sort|Top|OrderedUnion/, "⇅"],
    [/^Gather/, "⇡"], [/^Broadcast/, "⇶"], [/Repartition|Shuffle/, "⇄"], [/^Insert|^Update|^Delete/, "✎"],
    [/Project/, "▸"], [/Union/, "∪"], [/GeneratedTable|TableFunc/, "ƒ"],
  ];
  const opIcon = (op) => (OP_ICONS.find(([re]) => re.test(op)) ?? [null, "•"])[1];
  const num = (v) => (v == null || v === "" ? null : Number(v));

  function opNode(n, scale, profiled) {
    const { h, fmt } = globalThis.S2;
    const flags = n.flags ?? [];
    const level = flags.some((f) => f[0] === "crit") ? "crit" : flags.length ? "warn" : "";
    const m = n.m ?? {};
    const facts = [];
    if (profiled) {
      if (m.actual_row_count != null) facts.push(`${fmt.number(m.actual_row_count)} rows`);
      if (m.actual_total_time != null) facts.push(`${fmt.number(m.actual_total_time)} ms`);
      if (m.memory_usage) facts.push(fmt.bytes(m.memory_usage));
      if (m.segments_scanned != null) facts.push(`segments ${fmt.number(m.segments_scanned)} read / ${fmt.number(m.segments_skipped ?? 0)} skipped`);
      if (m.network_traffic) facts.push(`${fmt.bytes(m.network_traffic)} sent`);
    }
    if (n.est_rows != null) facts.push(`est. ${fmt.number(num(n.est_rows))} rows`);
    if (n.est_table_rows != null) facts.push(`table ${fmt.number(num(n.est_table_rows))} rows${n.est_filtered != null ? ` → ${fmt.number(num(n.est_filtered))} after filter` : ""}`);
    if (n.local_est_rows != null) facts.push(`join est. ${fmt.number(num(n.local_est_rows))} rows`);
    if (n.est_select_cost != null) facts.push(`cost ${fmt.number(num(n.est_select_cost))}`);
    if (n.type) facts.push(n.type);
    if (n.shard_key) facts.push(`on (${n.shard_key.join(", ")})`);
    if (n.index && /SORT KEY|KEY/.test(n.index)) facts.push(n.index.includes("__UNORDERED") ? "no sort key" : n.index);
    if (n.table_type) facts.push(n.table_type);
    const weight = profiled ? (m.actual_total_time ?? 0) : Math.log10(1 + (num(n.est_rows) ?? num(n.est_table_rows) ?? 0));
    const detail = [...(n.condition ?? []), ...(n.groups ? [`group by ${n.groups.join(", ")}`] : []), ...(n.order ? [`order by ${n.order.join(", ")}`] : [])];
    const box = h("div", { class: `qh-op ${level}${n.diff ? " diff" : ""}`,
      title: [n.diff ? "Not in all the compared plans" : "", n.query ? `Runs on the leaves: ${n.query}` : ""].filter(Boolean).join(" · ") },
      h("span", { class: "ic", "aria-hidden": "true" }, opIcon(n.op)),
      h("span", { class: "nm" }, n.subselect ? `${n.op} (subquery)` : n.op),
      n.table ? h("span", { class: "tb" }, `${n.db ? `${n.db}.` : ""}${n.table}${n.alias && n.alias !== n.table ? ` ${n.alias}` : ""}`) : null,
      scale > 0 ? h("span", { class: "heat", title: profiled ? "Share of the slowest operator's time" : "Rows (log scale)" },
        h("span", { style: { width: `${Math.max(2, Math.min(100, (weight / scale) * 100))}%` } })) : null,
      facts.length ? h("span", { class: "kv" }, facts.join(" · ")) : null,
      detail.length ? h("span", { class: "cond" }, detail.join(" · ").slice(0, 300)) : null,
      flags.map(([lvl, text]) => h("span", { class: `qh-flag ${lvl}` }, `${lvl === "crit" ? "✖" : "▲"} ${text}`)));
    return h("li", {}, box, n.inputs?.length ? h("ul", {}, n.inputs.map((c) => opNode(c, scale, profiled))) : null);
  }

  function tree(t) {
    const { h } = globalThis.S2;
    const profiled = t.kind === "profile";
    let scale = 0;
    const walk = (n) => {
      scale = Math.max(scale, profiled ? (n.m?.actual_total_time ?? 0) : Math.log10(1 + (num(n.est_rows) ?? num(n.est_table_rows) ?? 0)));
      (n.inputs ?? []).forEach(walk);
    };
    t.operators.forEach(walk);
    const flagged = [];
    const collect = (n) => { (n.flags ?? []).forEach((f) => flagged.push([f[0], `${n.op}${n.table ? ` ${n.table}` : ""}: ${f[1]}`])); (n.inputs ?? []).forEach(collect); };
    t.operators.forEach(collect);
    return h("div", {},
      flagged.length ? h("div", { class: "s2-small", style: { margin: "6px 0" } }, h("strong", {}, `${flagged.length} expensive part${flagged.length === 1 ? "" : "s"}: `),
        flagged.slice(0, 6).map(([, x]) => x).join(" · ")) : h("div", { class: "s2-small s2-faint", style: { margin: "6px 0" } }, "Nothing stands out in this plan."),
      t.missing_histograms?.length ? h("div", { class: "s2-small", style: { marginBottom: "4px" } }, "No histograms on: ",
        t.missing_histograms.map((x) => `${x.database}.${x.table} (${x.columns.join(", ")})`).join("; ")) : null,
      t.warnings?.length ? h("div", { class: "s2-small", style: { marginBottom: "4px" } }, h("strong", {}, "Warnings: "), t.warnings.join(" · ")) : null,
      h("div", { class: "qh-ptree" }, h("ul", {}, t.operators.map((n) => opNode(n, scale, profiled)))),
      h("div", { class: "s2-small s2-faint", style: { marginTop: "4px" } }, profiled
        ? "Read top-down: each operator gets its rows from the ones indented under it. Bars: time, relative to the slowest operator."
        : "Read top-down: each operator gets its rows from the ones indented under it. Bars: estimated rows (log scale). Hover an operator that runs on the leaves for its SQL."));
  }

  function recCard(rec, actions) {
    const { h } = globalThis.S2;
    return h("div", { class: `qh-rec ${rec.severity}` },
      h("div", { class: "t" }, h("span", { class: `s2-badge ${rec.severity === "high" ? "err" : rec.severity === "medium" ? "warn" : "info"}` },
        rec.severity === "high" ? "High" : rec.severity === "medium" ? "Medium" : "Info"), rec.title),
      h("p", {}, rec.detail),
      rec.sql ? h("div", {}, h("pre", { class: "s2-pre" }, rec.sql), ...(actions ? actions(rec.sql) : [])) : null);
  }

  globalThis.S2Plan = { tree, recCard, opIcon };
})();
