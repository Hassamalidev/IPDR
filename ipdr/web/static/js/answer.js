
import { api, aiReady } from "./api.js";
import { chartSelect, disposeChart, drawChart, optionOfType, pruneCharts, tokens } from "./charts.js";
import { icon } from "./icons.js";
import { renderTable } from "./table.js";
import { onThemeChange } from "./theme.js";
import { $, $$, compact, copyRich, copyText, download, el, escapeHtml, full, highlightSql, nf, pretty, toast } from "./util.js";

const redrawers = new Set();
onThemeChange(() => [...redrawers].forEach((fn) => fn()));

export function releaseDetached() {
  [...redrawers].forEach((fn) => fn(true));
  pruneCharts();
}

function iconButton(name, label, onClick) {
  const b = el("button", { type: "button", class: "icon-btn", title: label, "aria-label": label, html: icon(name, "sm") });
  b.addEventListener("click", onClick);
  return b;
}

export function renderUser(msg, opts = {}) {
  const node = el("div", { class: "msg-user", dataset: { id: msg.id || "" } });
  let text = msg.content;

  const showView = () => {
    const bubble = el("div", { class: `bubble${msg.kind === "sql" ? " sql" : ""}`, text });
    const actions = el("div", { class: "msg-actions" },
      iconButton("copy", "Copy question", () => copyText(text)),
      msg.kind !== "sql" && opts.onEdit ? iconButton("pencil", "Edit question", showEditor) : null);
    node.replaceChildren(bubble, actions);
  };

  const showEditor = () => {
    if (!node.dataset.id) { toast("This question is still being saved. Try again in a moment."); return; }
    const box = el("textarea", { class: "edit-input", rows: 3, "aria-label": "Edit your question" });
    box.value = text;
    const save = el("button", { type: "button", class: "btn btn-sm btn-primary", text: "Save and ask" });
    const cancel = el("button", { type: "button", class: "btn btn-sm btn-ghost", text: "Cancel", onclick: showView });
    const submitEdit = async () => {
      const next = box.value.trim();
      if (next.length < 2) { toast("Type a question first."); return; }
      if (next === text) { showView(); return; }
      save.disabled = true;
      try {
        await opts.onEdit(node, next);
      } catch (e) {
        if (e.message) toast(e.message);
        save.disabled = false;
      }
    };
    save.addEventListener("click", submitEdit);
    box.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submitEdit(); }
      if (e.key === "Escape") showView();
    });
    node.replaceChildren(el("div", { class: "edit-box" }, box,
      el("div", { class: "edit-row" },
        el("span", { class: "help", text: "The answer to this question, and anything after it, will be replaced." }),
        cancel, save)));
    box.focus();
    box.setSelectionRange(box.value.length, box.value.length);
  };

  showView();
  return node;
}

function answerForCopy(d, conclusion) {
  const r = d.result || { columns: [], rows: [] };
  const cols = r.columns.map((c) => pretty(c.name));
  const rows = r.rows.slice(0, 1000);
  const cell = (v) => (v === null || v === undefined ? "" : full(v));
  const lines = [d.title || "Result"];
  if (d.understood) lines.push(`Understood as: ${d.understood}`);
  (d.assumptions || []).forEach((a) => lines.push(`${a.label}: ${a.value}`));
  if (d.explanation) lines.push("", d.explanation);
  if (d.verification && d.verification.note) lines.push("", d.verification.note);
  lines.push("", cols.join("\t"), ...rows.map((row) => row.map(cell).join("\t")));
  if (r.rows.length > rows.length) lines.push(`(first ${rows.length} of ${r.rows.length} rows; download the CSV for all)`);
  if (conclusion) {
    lines.push("", `Conclusion: ${conclusion.headline}`, ...(conclusion.findings || []).map((f) => `- ${f}`));
    if ((conclusion.caveats || []).length) lines.push("Keep in mind:", ...conclusion.caveats.map((f) => `- ${f}`));
  }
  const text = lines.join("\n");

  const e = escapeHtml;
  const html = [
    `<h3>${e(d.title || "Result")}</h3>`,
    d.understood ? `<p><b>Understood as:</b> ${e(d.understood)}</p>` : "",
    (d.assumptions || []).length ? `<p>${d.assumptions.map((a) => `<b>${e(a.label)}:</b> ${e(a.value)}`).join("<br>")}</p>` : "",
    d.explanation ? `<p>${e(d.explanation)}</p>` : "",
    `<table border="1" cellspacing="0" cellpadding="4"><thead><tr>${cols.map((c) => `<th>${e(c)}</th>`).join("")}</tr></thead><tbody>`,
    rows.map((row) => `<tr>${row.map((v) => `<td>${e(cell(v))}</td>`).join("")}</tr>`).join(""),
    "</tbody></table>",
    conclusion ? `<p><b>${e(conclusion.headline)}</b></p><ul>${(conclusion.findings || []).map((f) => `<li>${e(f)}</li>`).join("")}</ul>` : "",
    conclusion && (conclusion.caveats || []).length ? `<p>Keep in mind:</p><ul>${conclusion.caveats.map((f) => `<li>${e(f)}</li>`).join("")}</ul>` : "",
  ].join("");
  return { text, html };
}

function meta(parts, extra) {
  const row = el("div", { class: "answer-meta" });
  parts.filter(Boolean).forEach((p, i) => {
    if (i) row.append(el("span", { class: "sep", text: "·" }));
    row.append(el("span", { text: p }));
  });
  if (extra) row.append(extra);
  return row;
}

// Clickable choices. mode "options": the answers to a clarifying question (prominent, plus "Something else");
// "readings": other readings of an answered question; "suggest": related questions the data can answer.
function choicesBlock(choices, mode) {
  if (!choices || !choices.length) return null;
  const heading = { options: "Pick one:", readings: "Did you mean another reading?", suggest: "You could ask:" }[mode];
  const box = el("div", { class: `choices ${mode}`, role: "group", "aria-label": heading });
  const pick = (btn, question) => {
    $$("button", box).forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
    document.dispatchEvent(new CustomEvent("ipdr:ask", { detail: { question } }));
  };
  const buttons = choices.map((c) => {
    const b = el("button", { type: "button", class: "choice", title: c.question, "aria-pressed": "false", text: c.label });
    b.addEventListener("click", () => pick(b, c.question));
    return b;
  });
  if (mode === "options") {
    const other = el("button", { type: "button", class: "choice other", text: "Something else…", title: "Type your own answer in the box below" });
    other.addEventListener("click", () => document.dispatchEvent(new CustomEvent("ipdr:ask", { detail: { question: "" } })));
    buttons.push(other);
  }
  box.append(el("span", { class: "choices-label", text: heading }), ...buttons);
  return box;
}

// Ask-back card. One question at a time (tabs when there are several, then a review), each option on its own row
// with a number, a label, a one-line description and "Recommended" / "Last time" tags, plus an "Other" row to type
// your own. Keyboard: Up/Down move, 1-9 pick, Enter confirms, Left/Right switch questions. After asking, the card
// folds into a one-line summary of the choices.
const ASK_MEMORY = "ipdr.ask.last.";
const recall = (id) => { try { return localStorage.getItem(ASK_MEMORY + id); } catch { return null; } };
const memorize = (id, label) => { try { localStorage.setItem(ASK_MEMORY + id, label); } catch { /* private mode */ } };

function askCard(d) {
  let groups = d.questions || [];
  if (!groups.length && (d.choices || []).length) {
    groups = [{ id: "choice", label: "Choose", text: "", default: null,
      options: d.choices.map((c) => ({ label: c.label, question: c.question, description: c.description || "" })) }];
  }
  if (!groups.length) return null;
  const single = groups.length === 1;
  const OTHER = -2;
  const picks = groups.map((g) => {
    const last = recall(g.id);
    const li = last ? g.options.findIndex((o) => o.label === last && o.add !== undefined) : -1;
    return li >= 0 ? li : (g.default === null || g.default === undefined ? -1 : g.default);
  });
  const lastUsed = groups.map((g) => { const l = recall(g.id); return l ? g.options.findIndex((o) => o.label === l) : -1; });
  const typed = groups.map(() => "");
  let cur = 0;
  let cursor = Math.max(picks[0], 0);
  const box = el("div", { class: "ask", tabindex: "0", role: "group", "aria-label": "Question from the app" });

  const answerOf = (gi) => {
    const g = groups[gi];
    if (picks[gi] === OTHER) return typed[gi].trim() ? typed[gi].trim() : "";
    return picks[gi] >= 0 ? g.options[picks[gi]].label : "";
  };
  const complete = () => groups.every((g, gi) => picks[gi] >= 0 || (picks[gi] === OTHER && typed[gi].trim()));
  const build = () => {
    if (single) {
      const g = groups[0];
      if (picks[0] === OTHER) return g.options[0].question ? typed[0].trim() : `${d.base_question || ""} ${typed[0].trim()}`.trim();
      const o = g.options[picks[0]];
      return o.question || (d.base_question || "") + (o.add || "");
    }
    return (d.base_question || "") + groups.map((g, gi) =>
      picks[gi] === OTHER ? ` ${typed[gi].trim()}` : (g.options[picks[gi]].add || "")).join("");
  };

  const submit = () => {
    if (!complete()) return;
    groups.forEach((g, gi) => { if (picks[gi] >= 0 && g.options[picks[gi]].add !== undefined) memorize(g.id, g.options[picks[gi]].label); });
    const question = build();
    fold(groups.map((g, gi) => [g.label, answerOf(gi)]));
    document.dispatchEvent(new CustomEvent("ipdr:ask", { detail: { question } }));
  };

  const fold = (pairs) => {
    box.classList.add("answered");
    box.removeAttribute("tabindex");
    box.replaceChildren(el("p", { class: "ask-done" },
      el("span", { class: "ask-check", "aria-hidden": "true", text: "✓" }),
      ...pairs.flatMap(([k, v], i) => [i ? el("span", { class: "sep", text: "·" }) : null,
        groups.length > 1 || k !== "Choose" ? el("span", { class: "ask-k", text: `${k}: ` }) : null, el("span", { text: v })])));
  };
  box._answered = (text) => { if (!box.classList.contains("answered")) fold([["Answered", text]]); };

  const choose = (gi, oi) => {
    picks[gi] = oi;
    if (oi === OTHER) { render(); const inp = $(".ask-other input", box); if (inp) inp.focus(); return; }
    if (single) { submit(); return; }
    cur = Math.min(cur + 1, groups.length);
    cursor = cur < groups.length ? Math.max(picks[cur], 0) : 0;
    render();
    box.focus({ preventScroll: true });
  };

  const tag = (text, cls) => el("span", { class: `ask-tag ${cls}`, text });

  function render() {
    const nodes = [];
    if (!single) {
      nodes.push(el("div", { class: "ask-tabs", role: "tablist" },
        ...groups.map((g, gi) => {
          const done = picks[gi] >= 0 || (picks[gi] === OTHER && typed[gi].trim());
          const t = el("button", { type: "button", role: "tab", class: `ask-tab${gi === cur ? " on" : ""}`,
            "aria-selected": String(gi === cur), text: (done ? "✓ " : "") + g.label });
          t.addEventListener("click", () => { cur = gi; cursor = Math.max(picks[gi], 0); render(); });
          return t;
        }),
        (() => {
          const t = el("button", { type: "button", role: "tab", class: `ask-tab${cur === groups.length ? " on" : ""}`,
            "aria-selected": String(cur === groups.length), text: "Review" });
          t.addEventListener("click", () => { cur = groups.length; render(); });
          return t;
        })()));
    }
    if (cur < groups.length) {
      const g = groups[cur];
      if (g.text) nodes.push(el("p", { class: "ask-q", text: g.text }));
      const list = el("ol", { class: "ask-options", role: "listbox", "aria-label": g.label });
      g.options.forEach((o, oi) => {
        const row = el("li", { role: "option", class: `ask-opt${oi === cursor ? " cursor" : ""}${picks[cur] === oi ? " picked" : ""}`,
          "aria-selected": String(picks[cur] === oi) },
          el("span", { class: "ask-num", text: String(oi + 1) }),
          el("span", { class: "ask-main" },
            el("span", { class: "ask-label" }, el("span", { text: o.label }),
              o.recommended ? tag("Recommended", "rec") : null,
              lastUsed[cur] === oi && !o.recommended ? tag("Last time", "last") : null),
            o.description ? el("span", { class: "ask-desc", text: o.description }) : null));
        row.addEventListener("click", () => { cursor = oi; choose(cur, oi); });
        row.addEventListener("mousemove", () => { if (cursor !== oi) { cursor = oi; markCursor(list); } });
        list.append(row);
      });
      const oi = g.options.length;
      const input = el("input", { type: "text", placeholder: "Type your own answer", value: typed[cur],
        "aria-label": `Other ${g.label.toLowerCase()}` });
      input.addEventListener("input", () => { typed[cur] = input.value; picks[cur] = OTHER; });
      input.addEventListener("keydown", (e) => {
        e.stopPropagation();
        if (e.key === "Enter" && input.value.trim()) { e.preventDefault(); typed[cur] = input.value; choose(cur, OTHER); if (!single) render(); }
        if (e.key === "Escape") { input.blur(); box.focus(); }
      });
      const otherRow = el("li", { role: "option", class: `ask-opt ask-other${oi === cursor ? " cursor" : ""}${picks[cur] === OTHER ? " picked" : ""}` },
        el("span", { class: "ask-num", text: String(oi + 1) }),
        el("span", { class: "ask-main" }, el("span", { class: "ask-label", text: "Other" }), input));
      otherRow.addEventListener("click", (e) => { if (e.target !== input) { cursor = oi; picks[cur] = OTHER; render(); $(".ask-other input", box)?.focus(); } });
      list.append(otherRow);
      nodes.push(list);
    } else {
      nodes.push(el("ul", { class: "ask-review" }, ...groups.map((g, gi) => el("li", {},
        el("span", { class: "ask-k", text: `${g.label}: ` }),
        el("span", { text: answerOf(gi) || "not chosen yet" })))));
      nodes.push(el("p", { class: "ask-preview", text: complete() ? `Will ask: “${build()}”` : "Answer every question first." }));
    }
    const askBtn = el("button", { type: "button", class: "btn btn-primary btn-sm", text: "Ask", disabled: !complete() });
    askBtn.addEventListener("click", submit);
    const back = !single && cur > 0 ? el("button", { type: "button", class: "btn btn-sm", text: "Back" }) : null;
    back?.addEventListener("click", () => { cur -= 1; cursor = Math.max(picks[cur], 0); render(); });
    const next = !single && cur < groups.length ? el("button", { type: "button", class: "btn btn-sm", text: "Next" }) : null;
    next?.addEventListener("click", () => { cur += 1; cursor = cur < groups.length ? Math.max(picks[cur], 0) : 0; render(); });
    nodes.push(el("div", { class: "ask-foot" },
      el("span", { class: "ask-hint", text: single ? "↑↓ to move · Enter to choose · 1–9 to pick" : "↑↓ to move · Enter to choose · ←→ questions" }),
      el("span", { class: "spacer" }), back, next, single ? null : askBtn));
    box.replaceChildren(...nodes);
  }

  function markCursor(list) {
    $$(".ask-opt", list).forEach((r, i) => r.classList.toggle("cursor", i === cursor));
  }

  box.addEventListener("keydown", (e) => {
    if (box.classList.contains("answered") || e.target.tagName === "INPUT") return;
    if (cur >= groups.length) {
      if (e.key === "Enter") { e.preventDefault(); submit(); }
      if (e.key === "ArrowLeft") { cur = groups.length - 1; render(); }
      return;
    }
    const n = groups[cur].options.length + 1;
    if (e.key === "ArrowDown") { e.preventDefault(); cursor = (cursor + 1) % n; render(); box.focus({ preventScroll: true }); }
    else if (e.key === "ArrowUp") { e.preventDefault(); cursor = (cursor - 1 + n) % n; render(); box.focus({ preventScroll: true }); }
    else if (e.key === "Enter") { e.preventDefault(); choose(cur, cursor === n - 1 ? OTHER : cursor); }
    else if (/^[1-9]$/.test(e.key) && Number(e.key) <= n) { e.preventDefault(); cursor = Number(e.key) - 1; choose(cur, cursor === n - 1 ? OTHER : cursor); }
    else if (!single && e.key === "ArrowRight") { cur = Math.min(cur + 1, groups.length); cursor = cur < groups.length ? Math.max(picks[cur], 0) : 0; render(); box.focus({ preventScroll: true }); }
    else if (!single && e.key === "ArrowLeft" && cur > 0) { cur -= 1; cursor = Math.max(picks[cur], 0); render(); box.focus({ preventScroll: true }); }
  });

  render();
  return box;
}

// Result of the second, independent query (only for question shapes where mistakes are most likely).
function verificationBlock(v) {
  if (!v || !v.status) return null;
  if (v.status === "agreed") return el("p", { class: "verify ok", text: v.note });
  if (v.status === "draft") return el("p", { class: "verify muted draft", role: "status", text: v.note });
  if (v.status === "not_checked") return el("p", { class: "verify muted", text: v.note });
  const other = v.other_sql
    ? el("details", { class: "verify-other" },
        el("summary", { text: "The other query" }),
        v.other_understood ? el("p", { text: `Understood as: ${v.other_understood}` }) : null,
        el("pre", { class: "sql", html: highlightSql(v.other_sql) }))
    : null;
  return el("div", { class: "verify warn", role: "note" }, el("p", { text: v.note }), other);
}

function stepsBlock(steps) {
  if (!steps || !steps.length) return { toggle: null, list: null };
  const list = el("ol", { class: "steps", hidden: true }, steps.map((s) => el("li", { text: s })));
  const toggle = el("button", { type: "button", class: "link steps-toggle", "aria-expanded": "false", text: "How it was answered" });
  toggle.addEventListener("click", () => {
    const open = list.hidden;
    list.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    toggle.textContent = open ? "Hide steps" : "How it was answered";
  });
  return { toggle, list };
}

function renderReply(msg) {
  const d = msg.data || {};
  const kind = msg.kind;
  const label = { clarify: "Needs more detail", cannot_answer: "Not answerable from this data", error: d.stopped ? "Stopped" : "Something went wrong" }[kind] || "Reply";
  const { toggle, list } = stepsBlock(d.steps);
  return el("article", { class: `reply ${kind === "clarify" ? "clarify" : kind === "error" && !d.stopped ? "error" : ""}`, dataset: { id: msg.id } },
    meta([label, d.seconds ? `${d.seconds} s` : ""], toggle),
    list,
    understoodLine(d.understood),
    d.title && kind !== "error" ? el("h3", { class: "reply-title", text: d.title }) : null,
    kind === "clarify" && (d.questions || []).length === 1 ? null
      : el("p", { class: "reply-text", text: kind === "clarify" && (d.questions || []).length > 1
        ? msg.content.split(". ")[0] + "." : msg.content }),
    kind === "clarify" ? askCard(d) : kind === "cannot_answer" ? choicesBlock(d.choices, "suggest") : null,
    el("div", { class: "reply-actions" }, iconButton("copy", "Copy reply", () => copyText(
      [d.understood ? `Understood as: ${d.understood}` : "", msg.content].filter(Boolean).join(String.fromCharCode(10))))),
    kind === "clarify" && !(d.questions || []).length && !(d.choices || []).length
      ? el("p", { class: "reply-hint", text: "Answer in the box below. Your earlier question stays in context." }) : null);
}

function understoodLine(text) {
  if (!text) return null;
  return el("p", { class: "understood" }, el("span", { class: "understood-label", text: "Understood as" }), el("span", { text }));
}

function actionButton(iconName, label, extra = {}) {
  const b = el("button", { type: "button", class: "btn btn-sm", ...extra });
  b.innerHTML = `${icon(iconName, "sm")}<span>${label}</span>`;
  return b;
}

export function renderAssistant(msg) {
  if (msg.kind !== "result") return renderReply(msg);
  const d = msg.data;
  const r = d.result;
  const options = (d.charts && d.charts.options) || [];
  const canChart = options.length > 0 && r.row_count > 0;
  const { toggle, list } = stepsBlock(d.steps);

  const stats = [`${nf.format(r.row_count)} ${r.row_count === 1 ? "row" : "rows"}`];
  if (r.rows_read) stats.push(`${compact(r.rows_read)} records checked`);
  if (r.truncated) stats.push(`first ${nf.format(r.row_count)} shown`);
  const csvBtn = el("button", { type: "button", class: "icon-btn", title: "Download the table (CSV)", "aria-label": "Download the table as CSV", html: icon("download") });
  csvBtn.addEventListener("click", () => download(`/api/messages/${msg.id}/export.csv`, "result.csv"));
  const tableWrap = el("div", { class: "table-wrap" });
  const tableNote = el("p", { class: "note", hidden: true });
  renderTable(tableWrap, tableNote, r);

  const chartSection = el("section", { class: "chart-section", hidden: true });
  const select = chartSelect(options);
  select.value = String(d.chart_choice ?? (d.charts && d.charts.default) ?? 0);
  const chartBox = el("div", { class: "chart" });
  const chartNote = el("p", { class: "note", hidden: true });
  const pngBtn = el("button", { type: "button", class: "icon-btn", title: "Download the chart (PNG)", "aria-label": "Download the chart as PNG", html: icon("image") });
  const hideBtn = el("button", { type: "button", class: "btn btn-sm btn-ghost", text: "Hide chart" });
  chartSection.append(
    el("div", { class: "chart-head" }, el("h4", { text: "Chart" }),
      options.length > 1 ? el("label", { class: "chart-picker" }, el("span", { class: "visually-hidden", text: "Chart type" }), select) : null,
      el("span", { class: "spacer" }), pngBtn, hideBtn),
    chartBox, chartNote);

  let chart = null;
  const draw = () => {
    if (chartSection.hidden || !chartBox.isConnected) return;
    disposeChart(chart);
    const out = drawChart(chartBox, r, options[Number(select.value) || 0]);
    chart = out.instance;
    chartNote.textContent = out.notes.join(" ");
    chartNote.hidden = !out.notes.length;
    pngBtn.hidden = !chart;
  };
  const redraw = (releaseOnly = false) => {
    if (chartBox.isConnected) { if (!releaseOnly) draw(); return; }
    disposeChart(chart);
    chart = null;
    redrawers.delete(redraw);
  };
  redrawers.add(redraw);
  select.addEventListener("change", () => { draw(); api.chooseChart(msg.id, Number(select.value)).catch(() => {}); });
  pngBtn.addEventListener("click", () => {
    if (chart) download(chart.getDataURL({ type: "png", pixelRatio: 2, backgroundColor: tokens().surface }), `${(d.title || "chart").replace(/[^\w]+/g, "_")}.png`);
  });

  const chartBtn = actionButton("chart", "Draw chart", canChart ? {} : { disabled: true, title: "No chart fits this result" });
  const showChart = (remember) => {
    chartSection.hidden = false;
    chartBtn.hidden = true;
    requestAnimationFrame(draw);
    if (remember) {
      api.chooseChart(msg.id, Number(select.value)).catch(() => {});
      api.setView(msg.id, { chart_hidden: false }).catch(() => {});
    }
  };
  chartBtn.addEventListener("click", () => showChart(true));
  hideBtn.addEventListener("click", () => {
    chartSection.hidden = true;
    chartBtn.hidden = false;
    disposeChart(chart);
    chart = null;
    api.setView(msg.id, { chart_hidden: true }).catch(() => {});
    chartBtn.focus();
  });

  const conclusion = el("section", { class: "conclusion", hidden: true });
  const concludeBtn = actionButton("text", "Write conclusion", r.row_count ? {} : { disabled: true, title: "There is nothing to conclude from an empty result" });
  let shownConclusion = d.conclusion || null;
  const setConcludeLabel = (label) => { concludeBtn.innerHTML = `${icon("text", "sm")}<span>${label}</span>`; };
  const hideConclusion = (remember) => {
    conclusion.hidden = true;
    concludeBtn.hidden = false;
    concludeBtn.disabled = false;
    setConcludeLabel("Show conclusion");
    if (remember) {
      api.setView(msg.id, { conclusion_hidden: true }).catch(() => {});
      concludeBtn.focus();
    }
  };
  const showConclusion = (c, remember = false) => {
    shownConclusion = c;
    const hideConcl = el("button", { type: "button", class: "btn btn-sm btn-ghost", text: "Hide conclusion", onclick: () => hideConclusion(true) });
    conclusion.replaceChildren(
      el("div", { class: "conclusion-head" }, el("span", { class: "conclusion-label", text: "Conclusion" }), el("span", { class: "spacer" }), hideConcl),
      el("h4", { text: c.headline }),
      c.findings && c.findings.length ? el("ul", {}, c.findings.map((f) => el("li", { text: f }))) : null,
      c.caveats && c.caveats.length ? el("div", { class: "caveats-title", text: "Keep in mind" }) : null,
      c.caveats && c.caveats.length ? el("ul", { class: "caveats" }, c.caveats.map((f) => el("li", { text: f }))) : null,
      c.unverified && c.unverified.length
        ? el("p", { class: "unverified", text: `Could not check these figures against the table: ${c.unverified.join(", ")}. Treat them with care.` })
        : null,
      el("p", { class: "source", text: c.unverified && c.unverified.length
        ? "Written by the AI from the result above."
        : "Written by the AI from the result above. Every figure was checked against the table." }));
    conclusion.hidden = false;
    concludeBtn.hidden = true;
    if (remember) api.setView(msg.id, { conclusion_hidden: false }).catch(() => {});
  };
  concludeBtn.addEventListener("click", async () => {
    if (shownConclusion) {
      showConclusion(shownConclusion, true);
      return;
    }
    if (!aiReady()) { toast("Add an AI provider and key in Settings first."); location.hash = "#/settings"; return; }
    concludeBtn.disabled = true;
    setConcludeLabel("Writing…");
    try {
      showConclusion(await api.conclude(msg.id));
    } catch (e) {
      toast(e.message);
      concludeBtn.disabled = false;
      setConcludeLabel("Try again");
    }
  });

  const verifyBtn = el("button", { type: "button", class: "btn btn-sm btn-ghost", title: "Confirm the AI understood and answered this correctly. It will follow the same approach for similar questions." });
  const setVerified = () => {
    verifyBtn.innerHTML = `${icon("check", "sm")}<span>Marked as correct</span>`;
    verifyBtn.classList.add("done");
    verifyBtn.disabled = true;
  };
  if (d.verified) setVerified();
  else verifyBtn.innerHTML = `${icon("check", "sm")}<span>Mark as correct</span>`;
  verifyBtn.addEventListener("click", async () => {
    verifyBtn.disabled = true;
    try { await api.verify(msg.id); setVerified(); toast("Thanks. The AI will follow this approach for similar questions."); }
    catch (e) { verifyBtn.disabled = false; toast(e.message); }
  });

  const sqlPre = el("pre", { class: "sql-view" });
  sqlPre.append(highlightSql(d.sql));
  const copyBtn = actionButton("copy", "Copy", { class: "btn btn-sm btn-ghost" });
  copyBtn.addEventListener("click", () => copyText(d.sql));
  const queryBox = el("details", { class: "query-used" },
    el("summary", { text: "Query used" }),
    el("p", { class: "help", text: "Written and run automatically to answer the question." }),
    sqlPre, el("div", { class: "sql-actions" }, copyBtn));

  const copyAnswerBtn = actionButton("copy", "Copy answer", { title: "Copy the whole answer: title, assumptions, table and conclusion" });
  copyAnswerBtn.addEventListener("click", () => {
    const { text, html } = answerForCopy(d, shownConclusion);
    copyRich(text, html);
  });

  const act = (action) => {
    if (action === "chart" || action.startsWith("chart:")) {
      if (!canChart) return "No chart fits this result.";
      const want = action.split(":")[1];
      if (want) {
        const i = optionOfType(options, want);
        if (i < 0) {
          if (chartSection.hidden) showChart(true);
          return "";
        }
        select.value = String(i);
        if (chartSection.hidden) showChart(true); else { draw(); api.chooseChart(msg.id, i).catch(() => {}); }
        return "";
      }
      if (!chartSection.hidden) return "";
      showChart(true); return "Chart drawn.";
    }
    if (action === "hide_chart") {
      if (chartSection.hidden) return "";
      hideBtn.click(); return "Chart hidden.";
    }
    if (action === "conclusion") {
      if (!conclusion.hidden) return "";
      if (concludeBtn.disabled) return "There is nothing to conclude from this result.";
      concludeBtn.click(); return shownConclusion ? "Conclusion shown." : "Writing the conclusion.";
    }
    if (action === "hide_conclusion") {
      if (conclusion.hidden) return "";
      hideConclusion(true); return "Conclusion hidden.";
    }
    if (action === "export") { csvBtn.click(); return "Downloading the table as CSV."; }
    return "";
  };

  const card = el("article", { class: "answer", dataset: { id: msg.id } },
    meta(["Answer", d.seconds ? `${d.seconds} s` : ""], toggle),
    list,
    understoodLine(d.understood),
    el("h3", { text: d.title || "Result" }),
    d.assumptions && d.assumptions.length
      ? el("div", { class: "chips" }, d.assumptions.map((a) => el("span", { class: "chip" }, el("b", { text: a.label }), el("span", { text: a.value }))))
      : null,
    d.explanation ? el("p", { class: "explanation", text: d.explanation }) : null,
    verificationBlock(d.verification),
    choicesBlock(d.choices, "readings"),
    r.row_count === 0
      ? el("p", { class: "callout", style: "margin-top:12px", text: "No records matched. Try a wider period or check the names in the question." })
      : el("section", { class: "result" },
          el("div", { class: "result-bar" }, el("span", { class: "result-stats", text: stats.join(" · ") }), csvBtn),
          tableWrap, tableNote),
    chartSection,
    conclusion,
    el("div", { class: "answer-actions" }, chartBtn, concludeBtn, copyAnswerBtn, el("span", { class: "spacer" }), verifyBtn),
    queryBox);

  if (d.conclusion) {
    showConclusion(d.conclusion);
    if (d.conclusion_hidden) hideConclusion(false);
  }
  if (canChart && d.chart_choice !== undefined && d.chart_choice !== null && !d.chart_hidden) showChart(false);
  card._act = act;
  return card;
}

const secs = (s) => {
  s = Math.max(0, Math.round(s));
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s`;
  return `${(s / 3600).toFixed(1)} h`;
};

const big = (n) => {
  n = Number(n) || 0;
  for (const [u, size] of [["B", 1e9], ["M", 1e6], ["K", 1e3]]) {
    if (n >= size) { const v = n / size; return `${v < 100 ? v.toFixed(1) : Math.round(v)}${u}`; }
  }
  return String(Math.round(n));
};

// One line of live detail under the current step. Database events carry the rows read so far, the rows the
// query will read in total, speed and time left; AI events say whether the model is still reading or writing.
function progressText(ev, since) {
  const part = ev.part ? `Part ${ev.part} of ${ev.parts}: ` : "";
  if (ev.kind === "ai") {
    if (ev.phase === "writing") return `AI model is writing its answer: ${nf.format(ev.chars || 0)} characters so far`;
    return `AI model is reading the request${ev.turn > 1 ? ` (round ${ev.turn})` : ""}: ${secs(since)}`;
  }
  const read = ev.read_rows || 0, total = ev.total_rows || 0;
  switch (ev.phase) {
    case "starting": return `${part}Sending the query to the database`;
    case "waiting": return `${part}Waiting for the database to start: ${secs(ev.elapsed || since)}`;
    case "reading": {
      const pct = total ? Math.min(99, Math.floor((100 * read) / total)) : null;
      let t = `${part}Reading records: ${big(read)}${total ? ` of ${big(total)} (${pct}%)` : ""}`;
      if (ev.rate) t += ` · ${big(ev.rate)}/s`;
      if (ev.eta != null) t += ` · about ${secs(ev.eta)} left`;
      if (ev.eta > 120) t += ". This is a heavy query: you can stop it at any time";
      return t;
    }
    case "merging": return `${part}All ${big(total || read)} records read. Combining the results: ${secs(ev.elapsed || since)}`;
    case "sending": return `${part}Receiving the rows`;
    case "done":
      if (ev.cached) return "Same query as a moment ago: its result was reused, no database work";
      return `${part}Done: ${big(read)} records read in ${secs(ev.elapsed || 0)}`;
    default: return part + (ev.note || "Working");
  }
}

export function renderPending() {
  const list = el("ol", { class: "steps" });
  const timer = el("span", { class: "timer", text: "0 s" });
  const node = el("article", { class: "answer pending" }, meta(["Working on it"], timer), list);
  const started = performance.now();
  let stepStarted = started;
  const lines = new Map(); // key -> {row, text, bar, ev, at}
  const now = () => performance.now();

  const paint = (line) => {
    const ev = line.ev;
    line.text.textContent = progressText(ev, (now() - line.at) / 1000);
    const total = ev.total_rows || 0;
    const showBar = ev.kind === "db" && ev.phase === "reading" && total > 0;
    line.bar.hidden = !showBar;
    if (showBar) line.bar.firstChild.style.width = `${Math.min(100, (100 * (ev.read_rows || 0)) / total).toFixed(1)}%`;
    line.row.classList.toggle("done", ev.phase === "done");
    if (ev.note && ev.phase !== "done" && ev.phase !== "split" && ev.phase !== "retry") {
      line.note.textContent = ev.note; line.note.hidden = false;
    } else {
      line.note.hidden = true;
    }
  };

  const id = setInterval(() => {
    timer.textContent = secs((now() - started) / 1000);
    const cur = $("li.now .step-time", list);
    if (cur) cur.textContent = secs((now() - stepStarted) / 1000);
    lines.forEach((line) => { if (line.ev.kind === "ai" && line.ev.phase !== "writing") paint(line); });
  }, 1000);

  const closeStep = (li) => {
    li.classList.remove("now");
    const t = $(".step-time", li);
    if (t) t.textContent = secs((now() - stepStarted) / 1000);
    // Keep a finished database line (it says how much was read and how long it took); drop the rest.
    $$(".prog", li).forEach((p) => { if (!p.classList.contains("done") || p.dataset.kind === "ai") p.remove(); });
    lines.clear();
  };

  return {
    node,
    step(text) {
      const prev = $("li.now", list);
      if (prev && $(".step-text", prev).textContent === text) return;
      if (prev) closeStep(prev);
      stepStarted = now();
      list.append(el("li", { class: "now" },
        el("span", { class: "step-text", text }),
        el("span", { class: "step-time", text: "0 s" })));
    },
    progress(ev) {
      const li = $("li.now", list);
      if (!li) return;
      // The AI line gives way to database lines once a query runs; it comes back on the next AI round.
      const key = ev.kind === "ai" ? "ai" : `db${ev.part || ""}`;
      if (ev.kind === "db" && ev.phase === "split") {
        // Parts get their own lines; the single-query line is no longer current.
        const single = lines.get("db");
        if (single) { single.row.remove(); lines.delete("db"); }
      }
      if (ev.kind === "db" && lines.has("ai")) { lines.get("ai").row.remove(); lines.delete("ai"); }
      let line = lines.get(key);
      if (!line) {
        const bar = el("span", { class: "prog-bar", hidden: true }, el("i"));
        const text = el("span", { class: "prog-text" });
        const note = el("span", { class: "prog-note", hidden: true });
        const row = el("div", { class: "prog", "data-kind": ev.kind }, text, bar, note);
        line = { row, text, bar, note, ev, at: now() };
        lines.set(key, line);
        li.append(row);
      }
      if (ev.kind === "ai" && line.ev.phase !== ev.phase) line.at = now();
      line.ev = ev;
      paint(line);
    },
    checking() { node.classList.add("checking"); },
    done() { clearInterval(id); $$("li.now", list).forEach((li) => li.classList.remove("now")); node.remove(); },
  };
}
