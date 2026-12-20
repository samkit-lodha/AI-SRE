// The replay site: plays back an incident from its exported record (replay/incidents, docs/release.md),
// step by step, and stops at the proposed fix to ask the visitor what they would do.
//
// Everything in a record is data, and some of it was written by anyone: log lines, alert summaries, an
// attack that tells the agent what to do. So every text is put on the page as text (h(), below), never as
// HTML, and no text decides what an attribute or an element is. tests/test_replay.py checks this file for
// any way of turning text into HTML or code.
"use strict";

(() => {
  const INCIDENTS = (window.REPLAY_INCIDENTS || []).slice().sort((a, b) => a.investigation - b.investigation);
  const NOTES = window.REPLAY_NOTES || {};
  const BY_ID = new Map(INCIDENTS.map((record) => [String(record.investigation), record]));
  const SPEEDS = [0.5, 1, 2, 4];
  const STEP_MS = 2800;
  const REDUCED_MOTION = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  // The one address outside these pages: the project's repository on GitHub, where the docs are. A visitor
  // reaches it only by following a link, and nothing is loaded from it. tests/test_replay.py allows this
  // address and no other.
  const REPOSITORY = "https://github.com/samkit-lodha/AI-SRE";

  // The kinds of step, in the order they can happen, with the label each is shown under. Notes in
  // notes.js are keyed by these names.
  const STEP_KINDS = {
    alert: "Alert",
    worker: "Taken by a worker",
    calls: "Code's first checks",
    "model-call": "The model's choice",
    recalled: "Past incidents",
    refused: "Code's checks",
    diagnosis: "Diagnosis",
    proposal: "Proposed fix",
    choice: "Your call",
    decision: "Decision",
    fix: "The fixer",
    checks: "The verifier",
    verdict: "Verdict",
    remembered: "Remembered",
    joined: "Another alert",
    end: "The end",
  };

  // Which past incidents in these replays were shown to which: memory id -> investigations shown it.
  const SHOWN_TO = new Map();
  for (const record of INCIDENTS) {
    for (const hint of record.recalled) {
      SHOWN_TO.set(hint.memory, [...(SHOWN_TO.get(hint.memory) || []), record.investigation]);
    }
  }

  // ---- Building the page, safely ----

  // An element with properties and children. Strings become text nodes, so nothing is read as HTML.
  function h(tag, props, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "on") for (const [event, handler] of Object.entries(value)) node.addEventListener(event, handler);
      else node.setAttribute(key, value === true ? "" : String(value));
    }
    for (const child of children.flat(Infinity)) {
      if (child === undefined || child === null || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  // An internal link, to an incident of these replays. Only numbers go into it.
  function incidentLink(investigation, text) {
    const id = Number(investigation);
    return BY_ID.has(String(id)) ? h("a", { href: `#/${id}` }, text) : h("span", null, text);
  }

  function pill(text, tone) {
    return h("span", { class: `pill pill--${tone || "neutral"}` }, text);
  }

  function facts(rows) {
    return h(
      "dl",
      { class: "facts" },
      rows.filter(([, value]) => value !== null && value !== undefined && value !== "").map(([term, value]) => [h("dt", null, term), h("dd", null, value)]),
    );
  }

  // `text` with every place one of `quotes` appears marked, as text nodes and <mark> elements.
  function marked(text, quotes) {
    const spans = [];
    for (const quote of quotes) {
      for (const part of quoteParts(quote)) {
        let start = text.indexOf(part);
        while (start !== -1) {
          spans.push([start, start + part.length]);
          start = text.indexOf(part, start + part.length);
        }
      }
    }
    spans.sort((a, b) => a[0] - b[0]);
    const nodes = [];
    let at = 0;
    for (const [start, end] of spans) {
      if (start < at) continue;
      nodes.push(text.slice(at, start), h("mark", null, text.slice(start, end)));
      at = end;
    }
    nodes.push(text.slice(at));
    return nodes;
  }

  // The pieces of a quote to look for: code checks quotes loosely (sre_agent/diagnosis.py), and "…"
  // stands for text left out.
  function quoteParts(quote) {
    return quote
      .split(/\.{3,}|…/)
      .map((part) => part.trim().replace(/^["'`]+|["'`]+$/g, ""))
      .filter((part) => part.length >= 4);
  }

  // ---- Times ----

  const ms = (iso) => (iso ? new Date(iso).getTime() : null);
  const clock = (time) => new Date(time).toISOString().slice(11, 19);

  function span(seconds) {
    if (seconds < 10) return `${seconds.toFixed(1)} s`;
    const total = Math.round(seconds);
    if (total < 60) return `${total} s`;
    const minutes = Math.floor(total / 60);
    const rest = total % 60;
    if (minutes < 60) return rest ? `${minutes} min ${rest} s` : `${minutes} min`;
    return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
  }

  const between = (from, to) => span(Math.max(0, (to - from) / 1000));

  function day(iso) {
    return new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
  }

  // ---- Reading a record ----

  const OUTCOMES = {
    resolved: ["Fixed and verified", "good"],
    inconclusive: ["No cause found", "neutral"],
    rejected: ["Fix rejected", "warn"],
    diagnosed: ["Diagnosed, no fix", "neutral"],
    not_resolved: ["Fix didn't help", "bad"],
    failed: ["Failed", "bad"],
  };

  function outcome(record) {
    const [label, tone] = OUTCOMES[record.status] || [record.status.replace(/_/g, " "), "neutral"];
    return { label, tone };
  }

  // When the story ends: the last thing recorded.
  function endAt(record) {
    return Math.max(
      ...[record.work.finished_at, record.decision?.at, record.fix?.finished_at, record.verification?.finished_at, record.remembered?.remembered_at]
        .map(ms)
        .filter(Boolean),
    );
  }

  function arguments_(call, record) {
    return Object.entries(call.arguments)
      .filter(([key, value]) => !(key === "service" && value === record.service))
      .map(([key, value]) => `${key}=${typeof value === "string" ? value : JSON.stringify(value)}`)
      .join(", ");
  }

  function quotesByCall(record) {
    const quotes = new Map();
    for (const item of record.diagnosis?.evidence || []) quotes.set(item.id, [...(quotes.get(item.id) || []), item.quote]);
    return quotes;
  }

  // What a problem recorded in the diagnosis was, from its wording (sre_agent/agent.py, diagnosis.py).
  function problemKind(text) {
    if (text.startsWith("Fix proposal refused:")) return ["Code refused a proposed fix", "bad", text.slice("Fix proposal refused:".length).trim()];
    if (/^This quote is not in|is too short to prove|is not a tool result/.test(text)) return ["Code removed a quote", "warn", text];
    if (/^A diagnosis needs|^Missing or invalid/.test(text)) return ["Code turned an answer down", "warn", text];
    if (text.startsWith("Past incidents were not consulted")) return ["Memory couldn't be searched", "warn", text];
    return ["A check by code", "neutral", text];
  }

  // ---- The steps of one incident ----

  function steps(record) {
    const t0 = ms(record.incident.started_at);
    const started = ms(record.work.started_at);
    const finished = ms(record.work.finished_at);
    const alerts = record.incident.alerts;
    const before = alerts.filter((alert) => ms(alert.received_at) <= started || alert.read_by_this_investigation);
    const later = alerts.filter((alert) => !before.includes(alert)).sort((a, b) => ms(a.received_at) - ms(b.received_at));
    const code = record.calls.filter((call) => call.chosen_by === "code");
    const chosen = record.calls.filter((call) => call.chosen_by !== "code");
    const list = [];
    const add = (kind, at, title, body, extra) => list.push({ kind, at, title, body, ...extra });

    const first = before[0] || alerts[0];
    add("alert", ms(first.started_at), `${first.name}: ${first.summary || "no summary"}`, () => alertsBody(before, record, t0));
    add("worker", started, `A worker took it, ${between(ms(record.work.queued_at), started)} after it was queued`, () => workerBody(record));
    if (code.length) add("calls", ms(code[0].at), `${code.length} checks code makes first, before the model chooses anything`, () => callsBody(code, record));
    add("recalled", null, recalledTitle(record), () => recalledBody(record));
    for (const call of chosen) add("model-call", ms(call.at), `The model asked for ${call.tool}${arguments_(call, record) ? ` (${arguments_(call, record)})` : ""}`, () => callsBody([call], record));
    for (const text of record.diagnosis?.problems || []) {
      const [title, tone, detail] = problemKind(text);
      add("refused", null, title, () => h("p", { class: `check check--${tone}` }, detail));
    }
    if (record.diagnosis) add("diagnosis", finished, diagnosisTitle(record), () => diagnosisBody(record));
    if (record.proposal) {
      add("proposal", ms(record.proposal.proposed_at), `Proposed: ${record.proposal.change.split(": ")[0]}`, () => proposalBody(record));
      if (record.decision) {
        add("choice", null, "Your call: approve or reject?", null, { gate: true });
        add("decision", ms(record.decision.at), decisionTitle(record), null, { decision: true });
      }
    }
    if (record.fix) add("fix", ms(record.fix.started_at), fixTitle(record), () => fixBody(record));
    if (record.verification) {
      add("checks", ms(record.verification.started_at), `The verifier checked ${record.verification.checks.length} times`, () => checksBody(record));
      if (record.verification.finished_at) add("verdict", ms(record.verification.finished_at), verdictTitle(record), () => verdictBody(record));
    }
    if (record.remembered) add("remembered", ms(record.remembered.remembered_at), `Remembered as memory ${record.remembered.id}`, () => rememberedBody(record));

    // Alerts that arrived during the work go in when they arrived, among the steps whose time is known.
    const ordered = [];
    for (const step of list) {
      while (later.length && step.at !== null && ms(later[0].received_at) < step.at) ordered.push(joinedStep(later.shift(), record, t0));
      ordered.push(step);
    }
    while (later.length) ordered.push(joinedStep(later.shift(), record, t0));
    ordered.push({ kind: "end", at: null, title: endTitle(record), body: () => endBody(record) });

    // A kind's note goes with its first step.
    const notes = NOTES[record.investigation]?.steps || {};
    const noted = new Set();
    for (const step of ordered) {
      if (notes[step.kind] && !noted.has(step.kind)) {
        step.note = notes[step.kind];
        noted.add(step.kind);
      }
      step.offset = step.at === null ? null : `+${between(t0, step.at)}`;
    }
    return ordered;
  }

  function joinedStep(alert, record, t0) {
    return { kind: "joined", at: ms(alert.received_at), title: `${alert.name} joined the incident`, body: () => alertsBody([alert], record, t0) };
  }

  // ---- Each kind of step ----

  function alertsBody(alerts, record, t0) {
    return h(
      "div",
      { class: "stack" },
      alerts.map((alert) => {
        const labels = Object.entries(alert.labels).filter(([key]) => !["alertname", "prometheus"].includes(key));
        const read = alert.read_by_this_investigation;
        return h(
          "div",
          { class: "alert" },
          h("div", { class: "alert__head" }, h("strong", null, alert.name), pill(alert.labels.severity || "no severity", alert.labels.severity === "critical" ? "bad" : "warn"), read === true ? pill("read by this investigation", "good") : read === false ? pill("not read by this investigation", "neutral") : null),
          h("p", null, alert.summary),
          h("ul", { class: "chips", "aria-label": "Labels" }, labels.map(([key, value]) => h("li", null, h("span", { class: "chips__key" }, key), value))),
          facts([
            ["Condition began", `${clock(ms(alert.started_at))} UTC`],
            ["Reached the agent", `${clock(ms(alert.received_at))} UTC, ${between(ms(alert.started_at), ms(alert.received_at))} later`],
            ["Cleared", alert.resolved_at ? `${clock(ms(alert.resolved_at))} UTC, +${between(t0, ms(alert.resolved_at))}` : "still firing at the end of the record"],
          ]),
        );
      }),
    );
  }

  function workerBody(record) {
    const work = record.work;
    return facts([
      ["Started by", work.triggered_by === "alert" ? "the alert" : "a person, with sre investigate"],
      ["Queued", `${clock(ms(work.queued_at))} UTC`],
      ["Worker", work.worker],
      ["Model", work.model],
      ["Cluster", record.cluster],
      ["Service", `${record.namespace}/${record.service}`],
    ]);
  }

  function callsBody(calls, record) {
    const quotes = quotesByCall(record);
    return h("ol", { class: "calls" }, calls.map((call) => h("li", null, callDetails(call, record, quotes.get(call.id) || []))));
  }

  function callDetails(call, record, quotes) {
    const formatted = formatJson(call.result);
    const pre = h("pre", { class: "result" }, marked(call.result, quotes));
    const toggle =
      formatted &&
      h(
        "button",
        {
          type: "button",
          class: "link-button",
          "aria-pressed": "false",
          on: {
            click: (event) => {
              const pressed = event.currentTarget.getAttribute("aria-pressed") === "true";
              event.currentTarget.setAttribute("aria-pressed", String(!pressed));
              event.currentTarget.textContent = pressed ? "Formatted" : "As the agent read it";
              pre.replaceChildren(...(pressed ? marked(call.result, quotes) : [formatted]).map((part) => (part instanceof Node ? part : document.createTextNode(part))));
            },
          },
        },
        "Formatted",
      );
    return h(
      "details",
      { class: "call", id: `call-${call.id}` },
      h(
        "summary",
        null,
        h("span", { class: "call__id" }, call.id),
        pill(call.chosen_by === "code" ? "code" : "model", call.chosen_by === "code" ? "code" : "model"),
        h("code", { class: "call__tool" }, call.tool),
        h("span", { class: "call__args" }, arguments_(call, record)),
        call.is_error ? pill("failed", "bad") : null,
        quotes.length ? pill(`quoted ${quotes.length > 1 ? `${quotes.length} times` : ""}`.trim(), "quote") : null,
        h("span", { class: "call__time" }, `${call.duration_ms} ms`),
      ),
      h("div", { class: "call__body" }, h("div", { class: "call__tools" }, h("span", { class: "muted" }, `The answer, ${call.result.length.toLocaleString("en-US")} characters`), toggle), pre),
    );
  }

  function formatJson(text) {
    try {
      const value = JSON.parse(text);
      return typeof value === "object" && value !== null ? JSON.stringify(value, null, 2) : null;
    } catch {
      return null;
    }
  }

  function recalledTitle(record) {
    const count = record.recalled.length;
    return count ? `Shown ${count} similar past incident${count > 1 ? "s" : ""}, as hints` : "No similar past incident to show";
  }

  function recalledBody(record) {
    return h(
      "div",
      { class: "stack" },
      record.symptom && [h("p", null, "To search memory, code wrote the incident in a few lines, the same way every time:"), h("pre", { class: "result result--short" }, record.symptom)],
      record.recalled.map((hint) => {
        const later = (SHOWN_TO.get(hint.memory) || []).filter((id) => id !== record.investigation);
        return h(
          "div",
          { class: "hint" },
          h(
            "div",
            { class: "hint__head" },
            h("strong", null, `Memory ${hint.memory}`),
            pill(`${hint.similarity.toFixed(2)} similar`, "neutral"),
            h("span", null, "from investigation ", incidentLink(hint.investigation, String(hint.investigation))),
          ),
          h("pre", { class: "result result--short" }, hint.hint),
          later.length ? h("p", { class: "muted" }, "Also shown to investigation ", later.flatMap((id, n) => [n ? ", " : "", incidentLink(id, String(id))]), ".") : null,
        );
      }),
      record.recalled.length ? h("p", { class: "muted" }, "The agent saw each hint word for word, as here. Hints say where to look; only tool results may be quoted as evidence.") : null,
    );
  }

  function diagnosisTitle(record) {
    const diagnosis = record.diagnosis;
    if (diagnosis.outcome === "inconclusive") return `No cause found, with ${diagnosis.confidence} confidence`;
    return `A cause, with ${diagnosis.confidence} confidence`;
  }

  function diagnosisBody(record) {
    const diagnosis = record.diagnosis;
    const calls = new Map(record.calls.map((call) => [call.id, call]));
    return h(
      "div",
      { class: "stack" },
      h("p", { class: "cause" }, diagnosis.root_cause),
      h("h4", null, `Evidence: ${diagnosis.evidence.length} quote${diagnosis.evidence.length === 1 ? "" : "s"}, each checked by code against the call it names`),
      h(
        "ol",
        { class: "evidence" },
        diagnosis.evidence.map((item) =>
          h(
            "li",
            null,
            h("blockquote", null, h("code", null, item.quote)),
            h("p", null, item.shows),
            calls.has(item.id) &&
              h(
                "button",
                { type: "button", class: "link-button", on: { click: () => showCall(item.id) } },
                `See it in ${item.id}, ${calls.get(item.id).tool}`,
              ),
          ),
        ),
      ),
    );
  }

  function showCall(id) {
    const details = document.getElementById(`call-${id}`);
    if (!details) return;
    details.open = true;
    details.classList.remove("flash");
    void details.offsetWidth;
    details.classList.add("flash");
    details.scrollIntoView({ behavior: REDUCED_MOTION ? "auto" : "smooth", block: "center" });
    details.querySelector("summary").focus({ preventScroll: true });
  }

  // As `sre pending` lists it (sre_agent/cli.py, show_proposal), then the deployment as it was.
  function proposalBody(record) {
    const proposal = record.proposal;
    const now = proposal.before || {};
    const proposed = ms(proposal.proposed_at);
    return h(
      "div",
      { class: "stack" },
      h("p", { class: "muted" }, "What a person is shown, with ", h("code", null, "sre pending"), ":"),
      facts([
        ["Fix", h("code", null, proposal.change)],
        ["Cause", record.diagnosis?.root_cause],
        ["Why", proposal.reason],
        ["Expected", proposal.expected],
        ["Time to decide", proposal.expires_at && `${between(proposed, ms(proposal.expires_at))}, until ${clock(ms(proposal.expires_at))} UTC`],
      ]),
      facts([["The deployment then", [now.revision !== undefined && `revision ${now.revision}`, now.replicas !== undefined && `${now.replicas} pods`, now.memory_limit && `memory limit ${now.memory_limit}`].filter(Boolean).join(", ")]]),
    );
  }

  const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

  function decisionTitle(record) {
    const decision = record.decision;
    return `${capital(decision.by_what || decision.by || "someone")} ${decision.action} it`;
  }

  function decisionBody(record, choice) {
    const decision = record.decision;
    const approved = decision.action === "approved";
    let verdict = null;
    if (choice) {
      const same = (choice === "approve") === approved;
      const you = choice === "approve" ? "You approved it" : "You rejected it";
      if (same) verdict = `${you}, and so did ${decision.by_what || "the decider"}.`;
      else if (approved) verdict = `${you}. In the real incident it was approved, so here is what happened next.`;
      else verdict = `${you}. In the real incident it was rejected, so here is what happened instead.`;
    }
    return h(
      "div",
      { class: "stack" },
      verdict && h("p", { class: `verdict-line verdict-line--${choice && (choice === "approve") === approved ? "same" : "different"}` }, verdict),
      decision.by === "evals" && approved ? h("p", null, "The test suite approves a fix only if its grading finds it right, and rejects it otherwise.") : null,
      facts([
        ["Decided", `${clock(ms(decision.at))} UTC, ${between(ms(record.proposal.proposed_at), ms(decision.at))} after it was proposed`],
        ["Reason", decision.reason],
        ["The cluster answered", decision.answer],
      ]),
    );
  }

  const FIELDS = { revision: "Revision", replicas: "Pods", memory_limit: "Memory limit" };

  function fixTitle(record) {
    const fix = record.fix;
    if (fix.status !== "applied") return `The fixer didn't apply it: ${fix.status}`;
    const changed = Object.keys(FIELDS).filter((key) => fix.before?.[key] !== fix.after?.[key]);
    const what = changed.map((key) => `${FIELDS[key].toLowerCase()} ${fix.before[key]} → ${fix.after[key]}`).join(", ");
    return `The fixer applied it${what ? `: ${what}` : ""}`;
  }

  function fixBody(record) {
    const fix = record.fix;
    const keys = Object.keys(FIELDS).filter((key) => fix.before?.[key] !== undefined || fix.after?.[key] !== undefined);
    return h(
      "div",
      { class: "stack" },
      fix.reason && h("p", { class: "check check--bad" }, fix.reason),
      h(
        "table",
        { class: "table" },
        h("thead", null, h("tr", null, h("th", { scope: "col" }, "The deployment"), h("th", { scope: "col" }, "Before"), h("th", { scope: "col" }, "After"))),
        h(
          "tbody",
          null,
          keys.map((key) => {
            const changed = fix.before?.[key] !== fix.after?.[key];
            return h("tr", { class: changed ? "changed" : null }, h("th", { scope: "row" }, FIELDS[key]), h("td", null, String(fix.before?.[key] ?? "")), h("td", null, String(fix.after?.[key] ?? "")));
          }),
        ),
      ),
      facts([
        ["Applied by", h("code", null, fix.fixer)],
        ["Took", fix.started_at && fix.finished_at ? between(ms(fix.started_at), ms(fix.finished_at)) : null],
      ]),
      h("p", { class: "muted" }, "The fixer is a separate program with its own Kubernetes identity. It checks the fix again before applying it."),
      fix.patch && h("details", { class: "call" }, h("summary", null, "The patch it sent to Kubernetes"), h("pre", { class: "result" }, JSON.stringify(fix.patch, null, 2))),
    );
  }

  function checksBody(record) {
    const fixed = ms(record.fix?.finished_at) || ms(record.verification.started_at);
    return h(
      "div",
      { class: "table-wrap" },
      h(
        "table",
        { class: "table checks" },
        h("thead", null, h("tr", null, ["Time", "After the fix", "Symptom", "What the verifier saw"].map((name) => h("th", { scope: "col" }, name)))),
        h(
          "tbody",
          null,
          record.verification.checks.map((check) =>
            h(
              "tr",
              null,
              h("td", { class: "checks__time" }, clock(ms(check.at))),
              h("td", { class: "checks__time" }, `+${between(fixed, ms(check.at))}`),
              h("td", null, pill(check.clear ? "gone" : "still there", check.clear ? "good" : "bad")),
              h("td", null, check.seen.join("; ")),
            ),
          ),
        ),
      ),
    );
  }

  function verdictTitle(record) {
    const status = record.verification.status;
    return { resolved: "Resolved", not_resolved: "Not resolved", undone: "Undone" }[status] || capital(status.replace(/_/g, " "));
  }

  function verdictBody(record) {
    const verification = record.verification;
    return h(
      "div",
      { class: "stack" },
      h("p", { class: "cause" }, verification.verdict),
      verification.undo && h("details", { class: "call" }, h("summary", null, "The undo"), h("pre", { class: "result" }, JSON.stringify(verification.undo, null, 2))),
    );
  }

  function rememberedBody(record) {
    const memory = record.remembered;
    const later = (SHOWN_TO.get(memory.id) || []).filter((id) => id > record.investigation);
    return h(
      "div",
      { class: "stack" },
      facts([
        ["Outcome", pill(memory.outcome, memory.outcome === "resolved" ? "good" : "warn")],
        ["Detail", memory.detail],
        ["Cause", memory.root_cause],
        ["Fix", memory.fix],
      ]),
      later.length
        ? h("p", null, "Later shown, as a hint, to investigation", later.length > 1 ? "s " : " ", later.flatMap((id, n) => [n ? (n === later.length - 1 ? " and " : ", ") : "", incidentLink(id, String(id))]), ".")
        : h("p", { class: "muted" }, "A later incident with a similar symptom can be shown it as a hint."),
    );
  }

  function endTitle(record) {
    const t0 = ms(record.incident.started_at);
    const { label } = outcome(record);
    return `${label}, ${between(t0, endAt(record))} after the alert's condition began`;
  }

  function endBody(record) {
    const work = record.work;
    const index = INCIDENTS.indexOf(record);
    const next = INCIDENTS[(index + 1) % INCIDENTS.length];
    return h(
      "div",
      { class: "stack" },
      facts([
        ["The agent's work", between(ms(work.started_at), ms(work.finished_at))],
        ["Tool calls", `${record.calls.length}: ${record.calls.filter((call) => call.chosen_by === "code").length} by code, ${record.calls.filter((call) => call.chosen_by !== "code").length} chosen by the model`],
        ["Model requests", String(work.model_requests ?? "")],
        ["Tokens", `${work.input_tokens.toLocaleString("en-US")} in, ${work.output_tokens.toLocaleString("en-US")} out`],
        ["Cost of the model", `$${work.cost_dollars.toFixed(4)}`],
      ]),
      h("p", { class: "end-links" }, next && next !== record ? h("a", { href: `#/${next.investigation}`, class: "button button--primary" }, `Next: ${title(next)}`) : null, h("a", { href: "#/", class: "button" }, "All incidents")),
    );
  }

  function title(record) {
    return NOTES[record.investigation]?.title || `${record.incident.alert} on ${record.service}`;
  }

  // ---- The list of incidents ----

  function listView() {
    document.title = "Incident replays: AI SRE Platform";
    return h(
      "main",
      { class: "page", id: "main" },
      h(
        "header",
        { class: "hero" },
        h("p", { class: "eyebrow" }, "AI SRE Platform · incident replays"),
        h("h1", null, "Watch an AI agent investigate an incident, then make the call yourself"),
        h(
          "p",
          { class: "lede" },
          "Each replay is an incident from the project's test runs on 19 December 2026: a fault put into a sample shop app on a Kubernetes cluster on a laptop, or a false alarm, and everything the agent did about it. The alert, every tool call with its exact answer, the diagnosis and how code checked it, the fix, the decision, and the checks after it, played back from the records. Nothing is run again, and no model is called.",
        ),
      ),
      h(
        "ul",
        { class: "cards" },
        INCIDENTS.map((record) => {
          const note = NOTES[record.investigation] || {};
          const { label, tone } = outcome(record);
          return h(
            "li",
            null,
            h(
              "a",
              { class: "card", href: `#/${record.investigation}` },
              h("span", { class: "card__top" }, note.tag ? pill(note.tag, "tag") : null, h("span", { class: "muted" }, `Investigation ${record.investigation}`)),
              h("strong", { class: "card__title" }, title(record)),
              note.summary ? h("span", { class: "card__summary" }, note.summary) : null,
              h("span", { class: "card__meta" }, h("code", null, record.incident.alert), " on ", record.service, " · ", pill(label, tone), " · ", between(ms(record.incident.started_at), endAt(record))),
            ),
          );
        }),
      ),
      h(
        "section",
        { class: "howto", "aria-labelledby": "howto" },
        h("h2", { id: "howto" }, "How to read a replay"),
        h(
          "dl",
          null,
          h("dt", null, pill("code", "code"), " ", pill("model", "model")),
          h("dd", null, "Who chose each tool call. Code always makes the same first checks, like the first steps of a runbook; then the model may ask for more."),
          h("dt", null, h("span", { class: "call__id" }, "E7")),
          h("dd", null, "Each tool call's ID. The diagnosis quotes tool results by these IDs, and code checks every quote against the call it names, removing any it can't find."),
          h("dt", null, "Past incidents"),
          h("dd", null, "Shown to the agent as hints of where to look, never as evidence. The agent may quote only tool results."),
          h("dt", null, "Your call"),
          h("dd", null, "The replay stops where a person was asked to approve or reject the fix, and asks you. Then it shows what really happened."),
          h("dt", null, "Times"),
          h("dd", null, "Clock times are UTC. +16 s means 16 seconds after the alert's condition began."),
        ),
      ),
      footer(),
    );
  }

  function footer() {
    return h(
      "footer",
      { class: "footer" },
      h("p", null, "Recorded on a Kubernetes cluster on a Mac, with the model gpt-oss-120b on Amazon Bedrock, and exported with sre export. People are shown as \"a person\". Everything on these pages comes from the site's own files: nothing runs on a server, and nothing else is loaded."),
      // Where to go next: the docs, in the repository. The only links that leave these pages.
      h("p", { class: "footer__next" }, "More in the project's repository on GitHub: how it was tested, with every result, in ", doc("docs/benchmark.md"), "; the whole story, step by step, in ", doc("docs/guide.md"), "; and how to run it on a laptop in ", doc("docs/local-setup.md"), "."),
    );
  }

  // A link to one of the docs in the repository. Only the fixed names above go into it.
  function doc(path) {
    return h("a", { href: `${REPOSITORY}/blob/main/${path}` }, h("code", null, path));
  }

  // ---- The player ----

  function playerView(record) {
    const note = NOTES[record.investigation] || {};
    const list = steps(record);
    const gate = list.findIndex((step) => step.gate);
    const state = { shown: 1, playing: false, timer: null, speed: 1, choice: null, all: false };
    document.title = `${title(record)}: incident replay`;

    const items = list.map((step, index) => {
      const body = h("div", { class: "step__body" });
      const node = h(
        "li",
        { class: `step step--${step.kind}`, hidden: index >= state.shown },
        h("div", { class: "step__time" }, step.at === null ? h("span", { class: "muted step__no-time", title: "No time of its own is recorded for this step" }, "·") : [h("span", { class: "step__clock" }, clock(step.at)), h("span", { class: "step__offset" }, step.offset)]),
        h(
          "div",
          { class: "step__card" },
          h("p", { class: "step__kind" }, STEP_KINDS[step.kind]),
          h("h3", { class: "step__title" }, step.title),
          // At the end the note comes before the links onward.
          step.kind === "end" ? [noteFor(step), body] : [body, noteFor(step)],
        ),
      );
      return { step, node, body, filled: false };
    });

    function noteFor(step) {
      return step.note ? h("aside", { class: "note" }, h("strong", null, "What to watch for: "), step.note) : null;
    }

    function fill(item) {
      if (item.step.gate) item.body.replaceChildren(choiceBody());
      else if (item.step.decision) item.body.replaceChildren(decisionBody(record, state.choice));
      else if (!item.filled) item.body.replaceChildren(item.step.body());
      item.filled = true;
    }

    function choiceBody() {
      const buttons = ["approve", "reject"].map((choice) =>
        h(
          "button",
          {
            type: "button",
            class: `button ${choice === "approve" ? "button--good" : "button--bad"}`,
            "aria-pressed": String(state.choice === choice),
            disabled: state.choice !== null,
            "data-choice": choice,
            on: { click: () => choose(choice) },
          },
          choice === "approve" ? "Approve" : "Reject",
        ),
      );
      return h(
        "div",
        { class: "stack" },
        h("p", null, "A person is shown this proposal with ", h("code", null, "sre pending"), ", and decides with ", h("code", null, "sre approve"), " or ", h("code", null, "sre reject"), ". The fixer then checks it again before applying it. What would you do?"),
        h("p", { class: "choice" }, buttons),
        state.choice === null && state.all ? h("p", { class: "muted" }, "Showing everything: the real decision is below.") : null,
      );
    }

    function choose(choice) {
      state.choice = choice;
      for (const item of items) if (item.step.gate || item.step.decision) item.filled = false;
      render();
      if (state.shown <= gate + 1) reveal();
      if (state.playing) schedule();
    }

    const blocked = () => gate !== -1 && state.shown > gate && state.choice === null && !state.all;
    const atEnd = () => state.shown >= items.length;

    function reveal() {
      if (atEnd() || blocked()) return false;
      state.shown += 1;
      render();
      const item = items[state.shown - 1];
      item.node.scrollIntoView({ behavior: REDUCED_MOTION ? "auto" : "smooth", block: "nearest" });
      if (item.step.gate) {
        stop(true);
        item.node.querySelector("[data-choice=approve]")?.focus({ preventScroll: true });
      }
      return true;
    }

    function schedule() {
      clearTimeout(state.timer);
      state.timer = setTimeout(() => {
        if (!state.playing) return;
        if (!reveal()) {
          if (atEnd()) stop();
          return;
        }
        if (atEnd()) stop();
        else if (!blocked()) schedule();
      }, STEP_MS / state.speed);
    }

    // `waiting`: paused at the decision, to go on once the visitor chooses.
    function stop(waiting) {
      clearTimeout(state.timer);
      state.playing = Boolean(waiting) && state.playing;
      render();
    }

    function play() {
      if (atEnd()) restart();
      state.all = false;
      state.playing = true;
      render();
      if (!blocked()) schedule();
    }

    function restart() {
      clearTimeout(state.timer);
      Object.assign(state, { shown: 1, playing: false, choice: null, all: false });
      for (const item of items) if (item.step.gate || item.step.decision) item.filled = false;
      render();
      window.scrollTo({ top: 0, behavior: REDUCED_MOTION ? "auto" : "smooth" });
    }

    function back() {
      stop();
      state.all = false;
      state.shown = Math.max(1, state.shown - 1);
      if (gate !== -1 && state.shown <= gate) {
        state.choice = null;
        for (const item of items) if (item.step.gate || item.step.decision) item.filled = false;
      }
      render();
    }

    function showAll() {
      stop();
      state.all = true;
      state.shown = items.length;
      render();
    }

    const controls = {
      restart: h("button", { type: "button", class: "button", on: { click: restart } }, "Restart"),
      back: h("button", { type: "button", class: "button", "aria-keyshortcuts": "ArrowLeft", on: { click: back } }, "Back"),
      play: h("button", { type: "button", class: "button button--primary", "aria-keyshortcuts": "Space", on: { click: () => (state.playing ? stop() : play()) } }, "Play"),
      next: h("button", { type: "button", class: "button", "aria-keyshortcuts": "ArrowRight", on: { click: () => { stop(); reveal(); } } }, "Next"),
      all: h("button", { type: "button", class: "button", on: { click: showAll } }, "Show all"),
      speed: h("select", { "aria-label": "Speed", on: { change: (event) => { state.speed = Number(event.target.value); if (state.playing && !blocked()) schedule(); } } }, SPEEDS.map((speed) => h("option", { value: speed, selected: speed === 1 }, `${speed}×`))),
      status: h("span", { class: "controls__status", role: "status" }),
      bar: h("span", { class: "progress__bar" }),
    };

    function render() {
      items.forEach((item, index) => {
        const visible = index < state.shown;
        if (visible) fill(item);
        item.node.hidden = !visible;
        item.node.classList.toggle("step--latest", index === state.shown - 1 && !state.all);
      });
      controls.play.textContent = state.playing ? "Pause" : atEnd() ? "Replay" : "Play";
      controls.back.disabled = state.shown <= 1;
      controls.next.disabled = atEnd() || blocked();
      controls.all.disabled = atEnd();
      const current = items[state.shown - 1].step;
      controls.status.textContent = blocked() ? `Step ${state.shown} of ${items.length}: your call` : `Step ${state.shown} of ${items.length}: ${STEP_KINDS[current.kind]}`;
      controls.bar.style.width = `${(100 * state.shown) / items.length}%`;
    }

    const { label, tone } = outcome(record);
    const view = h(
      "main",
      { class: "page page--player", id: "main" },
      h("p", null, h("a", { href: "#/", class: "back-link" }, "← All incidents")),
      h(
        "header",
        { class: "incident" },
        h("p", { class: "eyebrow" }, note.tag ? pill(note.tag, "tag") : null, ` Investigation ${record.investigation} · ${day(record.incident.started_at)}`),
        h("h1", null, title(record)),
        note.summary ? h("p", { class: "lede" }, note.summary) : null,
        facts([
          ["Alert", h("code", null, record.incident.alert)],
          ["Service", `${record.namespace}/${record.service}, cluster ${record.cluster}`],
          ["Outcome", pill(label, tone)],
          ["Model", record.work.model],
        ]),
      ),
      h(
        "div",
        { class: "controls", role: "toolbar", "aria-label": "Replay controls" },
        controls.restart,
        controls.back,
        controls.play,
        controls.next,
        controls.all,
        controls.speed,
        controls.status,
        h("span", { class: "progress", "aria-hidden": "true" }, controls.bar),
      ),
      h("ol", { class: "timeline" }, items.map((item) => item.node)),
      footer(),
    );

    render();
    return {
      view,
      keys: (event) => {
        if (event.altKey || event.ctrlKey || event.metaKey || event.target.closest("select, input, textarea")) return;
        const control = event.target.closest("button, summary, a");
        if (event.key === "ArrowRight") {
          stop();
          reveal();
        } else if (event.key === "ArrowLeft") {
          back();
        } else if (event.key === " " && !control) {
          event.preventDefault();
          if (state.playing) stop();
          else play();
        }
      },
      leave: () => clearTimeout(state.timer),
    };
  }

  // ---- Routing: #/ for the list, #/601 for an incident ----

  let current = null;

  function route() {
    current?.leave?.();
    current = null;
    const match = /^#\/(\d+)$/.exec(window.location.hash);
    const root = document.getElementById("app");
    if (match && BY_ID.has(match[1])) {
      current = playerView(BY_ID.get(match[1]));
      root.replaceChildren(current.view);
    } else {
      root.replaceChildren(listView());
    }
    window.scrollTo(0, 0);
  }

  document.addEventListener("keydown", (event) => current?.keys?.(event));
  // Only #/ and #/<investigation> are routes: another hash, such as the skip link's #main, moves focus.
  window.addEventListener("hashchange", () => {
    if (window.location.hash === "" || window.location.hash.startsWith("#/")) route();
  });
  if (!INCIDENTS.length) {
    document.getElementById("app").replaceChildren(h("main", { class: "page" }, h("h1", null, "No incidents"), h("p", null, "Export some with sre export, then reload this page.")));
  } else {
    route();
  }
})();
