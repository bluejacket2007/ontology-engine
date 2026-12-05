"use strict";
/* Ontology engine · India. Vanilla JS, no build step. All data is rendered as text, never as HTML. */

const SVGNS = "http://www.w3.org/2000/svg";
const main = document.getElementById("main");

const state = {
  session: null,
  ontology: null,
  facets: null,
  parents: {},
  role: null,
  route: null,
};

const DATASET_TAGS = {
  ofac_sdn: "OFAC", un_sc: "UN", in_mha_banned: "MHA", in_nia_wanted: "NIA", in_nse_debarred: "NSE",
  in_sansad: "Sansad", resolutions: "Match", analyst: "Analyst", in_reference: "Ref",
};
const KIND_LABELS = {
  sanctions: "Sanctions", terrorist_designation: "Terrorist designation", unlawful_association: "Unlawful association",
  wanted: "Wanted", debarment: "Debarred", regulatory_warning: "Regulatory warning",
};
// Relationship names as people read them: [from the source's side, from the target's side].
const REL_LABELS = {
  HAS_IDENTIFIER: ["Identifiers", "Held by"], HOLDS_ACCOUNT: ["Accounts and UPI IDs", "Held by"],
  DESIGNATED_UNDER: ["Listed under", "Listed"], LOCATED_IN: ["Located in", "Contains"],
  HAS_ADDRESS: ["Addresses", "Address of"], MEMBER_OF: ["Member of", "Members"], LEADER_OF: ["Leader of", "Leaders"],
  HOLDS_POSITION: ["Positions held", "Holders"], ACCUSED_IN: ["Accused in", "Accused"],
  CASE_SUBJECT: ["Subjects", "In case"], CASE_EVIDENCE: ["Evidence", "Evidence in case"],
  REPORTED_IN: ["Reported in", "Subjects"], FILED_BY: ["Filed by", "Reports filed"],
  TRANSFERRED_TO: ["Sent to", "Received from"], DERIVED_FROM: ["Contains", "Contained in"],
  REGISTERED_IN: ["Registered in", "Registered here"], BRANCH_OF: ["Branch of", "Branches"],
  ACCOUNT_AT: ["Account at", "Accounts"], OWNS: ["Owns", "Owned by"], FAMILY_OF: ["Family", "Family"],
  ASSOCIATE_OF: ["Associates", "Associates"], LINKED_TO: ["Linked to", "Linked from"], BORN_IN: ["Born in", "Birthplace of"],
  NATIONAL_OF: ["Nationality", "Nationals"], DIRECTOR_OF: ["Director of", "Directors"],
  LINKED_ACCOUNT: ["Pays into", "UPI IDs"], OPERATES: ["Operates", "Operated by"], ACTS_FOR: ["Acts for", "Represented by"],
  BENEFICIAL_OWNER_OF: ["Beneficial owner of", "Beneficial owners"], COMMUNICATES_WITH: ["Communicates with", "Communicates with"],
  FUNDED: ["Funded", "Funded by"], SUBSIDIARY_OF: ["Subsidiary of", "Subsidiaries"], BASED_IN: ["Based in", "Based here"],
  OPERATES_IN: ["Operates in", "Operating here"], OCCURRED_AT: ["Occurred at", "Events here"],
  PARTICIPATED_IN: ["Took part in", "Participants"], CLAIMED_RESPONSIBILITY: ["Claimed", "Claimed by"],
};
const FAMILIES = [
  ["SanctionsProgram", "list"], ["Agent", "agent"], ["Identifier", "identifier"], ["FinancialInstrument", "money"],
  ["Location", "place"], ["Event", "event"], ["Case", "event"],
];
const inr = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 });

// --- Helpers ------------------------------------------------------------------

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  return fill(el, attrs, children);
}
function s(tag, attrs, ...children) {
  const el = document.createElementNS(SVGNS, tag);
  return fill(el, attrs, children);
}
function fill(el, attrs, children) {
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}
const human = (text) => String(text).replace(/_/g, " ").toLowerCase().replace(/^./, (c) => c.toUpperCase());
const relLabel = (rel, dir) => (REL_LABELS[rel] || [human(rel), human(rel) + " (from)"])[dir === "out" ? 0 : 1];
const objHref = (id) => "#/object/" + encodeURIComponent(id);
const datasetMarkings = (d) => ((state.session && state.session.datasets[d]) || {}).markings || [];
const markChip = (m) => h("span", { class: "chip mark", title: `Marked ${m}: only users holding ${m} see this` }, m);
const datasetLabel = (d) => DATASET_TAGS[d] || (d.startsWith("analyst+") ? "Analyst" : d);
const datasetChips = (datasets) => (datasets || []).map((d) => h("span", { class: "chip src", title: d },
  datasetLabel(d), datasetMarkings(d).map((m) => h("span", { class: "chip-mark", title: `Marked ${m}` }, m))));
const idChips = (ids) => (ids || []).map((id) => h("span", { class: "chip mono" }, id));
const rankOf = (role) => (state.session ? state.session.roles.indexOf(role) : -1);
const can = (minRole) => rankOf(state.role) >= rankOf(minRole);

function isA(type, parent) {
  let current = type;
  while (current) {
    if (current === parent) return true;
    current = state.parents[current];
  }
  return false;
}
function family(type) {
  const found = FAMILIES.find(([root]) => isA(type, root));
  return found ? found[1] : "other";
}
function dateRange(from, to) {
  if (!from && !to) return "";
  if (from && to) return `${from} to ${to}`;
  return from ? `since ${from}` : `until ${to}`;
}
function money(amount, currency) {
  const n = Number(amount);
  if (Number.isNaN(n)) return amount;
  return (currency || "INR") === "INR" ? "₹" + inr.format(n) : `${inr.format(n)} ${currency}`;
}
function clear(el) { while (el.firstChild) el.firstChild.remove(); }
function render(...nodes) { clear(main); main.append(...nodes.flat(Infinity).filter((n) => n !== null && n !== undefined && n !== false)); }

let toastTimer;
function toast(message, isError = false) {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.className = "toast show" + (isError ? " error" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = "toast"; }, isError ? 7000 : 4000);
}

async function api(path, options = {}) {
  const headers = { Accept: "application/json" };
  const hasBody = options.body !== undefined;
  if (hasBody) headers["Content-Type"] = "application/json";
  const response = await fetch("/api/" + path, {
    method: options.method || (hasBody ? "POST" : "GET"), headers,
    body: hasBody ? JSON.stringify(options.body) : undefined, credentials: "same-origin",
  });
  const data = await response.json().catch(() => ({ error: "The server sent an answer that is not JSON." }));
  if (response.status === 401 && path !== "login") {
    state.session = null;
    showSignIn("Your session has ended. Sign in again.");
  }
  if (!response.ok) {
    const error = new Error(data.error || response.statusText);
    error.problems = data.problems || [];
    error.run = data.run;
    throw error;
  }
  return data;
}

function errorBlock(error) {
  return h("div", { class: "form-error" }, error.message,
    error.problems && error.problems.length ? h("ul", null, error.problems.map((p) => h("li", null, p))) : null);
}

// --- Session ---------------------------------------------------------------------

async function loadSession() {
  const session = await api("session");
  if (!session.signed_in) {
    showSignIn(null, session.sign_in_ready);
    return false;
  }
  state.session = session;
  state.role = session.role;
  state.facets = null;
  state.ontology = await api("ontology");
  for (const type of state.ontology.types) state.parents[type.name] = type.parent;
  document.body.classList.remove("signed-out");
  const who = document.getElementById("who");
  clear(who);
  who.append(
    h("span", { class: "who-name" }, session.user),
    h("span", { class: "role-tag" }, session.role || ""),
    h("span", { class: "who-marks", title: "Markings you hold: data marked with others is hidden from you" },
      session.markings.length ? session.markings.map(markChip) : h("span", { class: "faint-bar" }, "no markings")),
    h("button", { class: "btn small", type: "button", onclick: signOut }, "Sign out"));
  return true;
}

async function signOut() {
  try { await api("logout", { body: {} }); } catch (_error) { /* signed out either way */ }
  state.session = null;
  showSignIn("You are signed out.");
}

function showSignIn(message, ready = true) {
  document.body.classList.add("signed-out");
  clear(document.getElementById("who"));
  const name = h("input", { id: "si-name", type: "text", autocomplete: "username", required: true, spellcheck: "false" });
  const password = h("input", { id: "si-password", type: "password", autocomplete: "current-password", required: true });
  const errors = h("div", { role: "alert" });
  const submit = h("button", { class: "btn primary", type: "submit" }, "Sign in");
  const form = h("form", { class: "signin", onsubmit: async (event) => {
    event.preventDefault();
    clear(errors);
    submit.disabled = true;
    try {
      await api("login", { body: { name: name.value.trim(), password: password.value } });
      password.value = "";
      if (await loadSession()) route();
    } catch (error) {
      errors.append(errorBlock(error));
      password.value = "";
      password.focus();
    } finally { submit.disabled = false; }
  } },
  h("div", { class: "eyebrow" }, "Ontology engine · India"),
  h("h1", null, "Sign in"),
  message ? h("p", { class: "signin-note" }, message) : null,
  ready ? null : h("div", { class: "form-error" }, "No one can sign in yet. An admin sets a password on the command line first: ",
    h("code", null, "py -m ontology_engine passwd NAME")),
  errors,
  h("div", { class: "field" }, h("label", { for: "si-name" }, "Name"), name),
  h("div", { class: "field" }, h("label", { for: "si-password" }, "Password"), password),
  submit,
  h("p", { class: "signin-note faint" }, "What you can see depends on the markings you hold. Every action is recorded under your name."));
  render(form);
  name.focus();
}

// --- Router ------------------------------------------------------------------------

const VIEWS = { explore: viewExplore, object: viewObject, alerts: viewAlerts, cases: viewCases, matches: viewMatches,
  sets: viewSets, audit: viewAudit, ontology: viewOntology };

function parseHash() {
  const raw = location.hash.replace(/^#\/?/, "");
  const [path, query] = raw.split("?");
  const parts = path.split("/").filter(Boolean).map(decodeURIComponent);
  return { view: parts[0] || "explore", arg: parts[1], params: new URLSearchParams(query || "") };
}

async function route() {
  if (!state.session) return;
  const current = parseHash();
  state.route = current;
  for (const link of document.querySelectorAll(".rail a")) {
    if (link.dataset.nav === current.view || (current.view === "object" && link.dataset.nav === "explore")) {
      link.setAttribute("aria-current", "page");
    } else link.removeAttribute("aria-current");
  }
  const view = VIEWS[current.view] || viewExplore;
  try {
    await view(current.arg, current.params);
  } catch (error) {
    render(h("div", { class: "empty" }, h("h1", null, "That did not load"), errorBlock(error)));
  }
}

function go(view, params) {
  const query = params && [...params].length ? "?" + params.toString() : "";
  location.hash = `#/${view}${query}`;
}

// --- Explore -------------------------------------------------------------------------

const STARTS = [
  ["datasets=in_mha_banned", "India's UAPA lists", "Terrorist organisations, individual terrorists and unlawful associations notified by MHA"],
  ["list_kinds=wanted", "Wanted", "NIA Most Wanted, with the case each person is wanted in"],
  ["type=Company&list_kinds=debarment", "Debarred companies", "Companies barred from the securities market by SEBI and the exchanges"],
  ["type=Person&datasets=in_sansad", "Members of Parliament and relatives", "Politically exposed persons and their close family"],
  ["type=Person&exposed=1", "One link from a listed object", "People connected directly to anyone on a list"],
  ["type=Case", "Cases", "Investigations opened by analysts"],
];

async function viewExplore(_arg, params) {
  if (!state.facets) state.facets = await api("facets");
  const facets = state.facets;
  document.getElementById("q").value = params.get("q") || "";
  const active = (key, value) => (params.get(key) || "").split(",").includes(value);
  const toggle = (key, value, multi) => {
    const next = new URLSearchParams(params);
    let values = (next.get(key) || "").split(",").filter(Boolean);
    if (values.includes(value)) values = values.filter((v) => v !== value);
    else values = multi ? [...values, value] : [value];
    if (values.length) next.set(key, values.join(",")); else next.delete(key);
    go("explore", next);
  };
  const setParam = (key, value) => {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value); else next.delete(key);
    go("explore", next);
  };

  const interesting = Object.entries(facets.types).filter(([type]) => !isA(type, "Location") || type === "Address").slice(0, 16);
  const filters = h("aside", { class: "filters", "aria-label": "Filters" },
    h("fieldset", null, h("legend", { class: "eyebrow" }, "Type"),
      interesting.map(([type, count]) => h("button", {
        type: "button", class: "filter-opt", "aria-pressed": String(active("type", type)),
        onclick: () => toggle("type", type, false),
      }, h("span", null, type), h("span", { class: "count" }, count.toLocaleString("en-IN"))))),
    h("fieldset", null, h("legend", { class: "eyebrow" }, "On a list"),
      Object.entries(facets.list_kinds).map(([kind, count]) => h("button", {
        type: "button", class: "filter-opt", "aria-pressed": String(active("list_kinds", kind)),
        onclick: () => toggle("list_kinds", kind, true),
      }, h("span", null, KIND_LABELS[kind] || human(kind)), h("span", { class: "count" }, count.toLocaleString("en-IN"))))),
    h("fieldset", null, h("legend", { class: "eyebrow" }, "Source"),
      facets.datasets.map((d) => h("button", {
        type: "button", class: "filter-opt", title: d.title, "aria-pressed": String(active("datasets", d.id)),
        onclick: () => toggle("datasets", d.id, true),
      }, h("span", null, DATASET_TAGS[d.id] ? `${DATASET_TAGS[d.id]}` : d.id, " ", h("span", { class: "faint" }, shortTitle(d))),
      h("span", { class: "count" }, d.count.toLocaleString("en-IN"))))),
    (facets.patterns || []).length ? h("fieldset", null, h("legend", { class: "eyebrow" }, "Transaction pattern"),
      facets.patterns.map((p) => h("button", {
        type: "button", class: "filter-opt", "aria-pressed": String(active("patterns", p.name)),
        onclick: () => toggle("patterns", p.name, true),
      }, h("span", null, p.title), h("span", { class: "count" }, p.count.toLocaleString("en-IN"))))) : null,
    h("fieldset", null, h("legend", { class: "eyebrow" }, "Indian state or UT"),
      selectEl(["", "Any"], facets.states.map((st) => [st.code, st.name]), params.get("state") || "",
        (value) => setParam("state", value), "Indian state or union territory")),
    h("fieldset", null, h("legend", { class: "eyebrow" }, "Distance from a listed object"),
      selectEl(["", "Any"], [["0", "Listed itself"], ["1", "Within 1 link"], ["2", "Within 2 links"], ["3", "Within 3 links"]],
        params.get("exposed") || "", (value) => setParam("exposed", value), "Distance from a listed object")),
  );

  const section = h("section", { "aria-live": "polite" });
  render(h("div", { class: "page-head" }, h("div", null, h("div", { class: "eyebrow" }, "Object Explorer"),
    h("h1", null, params.get("q") ? `“${params.get("q")}”` : "Explore"))), h("div", { class: "explore" }, filters, section));

  const query = new URLSearchParams(params);
  if (![...query].length) {
    section.append(h("p", { class: "empty" },
      "Search by name, PAN, GSTIN, UPI ID or mobile number in the bar above, or start from one of these."),
      h("div", { class: "starts" }, STARTS.map(([q, title, text]) =>
        h("a", { class: "start", href: "#/explore?" + q }, h("strong", null, title), h("span", null, text)))));
    return;
  }
  section.append(h("p", { class: "loading" }, "Searching…"));
  query.set("limit", "150");
  const found = await api("search?" + query.toString());
  clear(section);
  const head = h("div", { class: "results-head" },
    h("span", { class: "muted" }, found.count > found.items.length
      ? `Showing ${found.items.length.toLocaleString("en-IN")} of ${found.count.toLocaleString("en-IN")}`
      : `${found.count.toLocaleString("en-IN")} object${found.count === 1 ? "" : "s"}`),
    can("analyst") ? saveSetForm(params) : null);
  section.append(head);
  if (!found.items.length) {
    section.append(h("p", { class: "empty" }, "Nothing matches. Remove a filter, or check the spelling: names match even with small differences."));
    return;
  }
  section.append(resultList(found.items));
}

function shortTitle(dataset) {
  return dataset.title.length > 34 ? dataset.title.slice(0, 32) + "…" : dataset.title;
}

function selectEl(blank, options, value, onchange, label) {
  const select = h("select", { "aria-label": label, onchange: () => onchange(select.value) },
    h("option", { value: blank[0] }, blank[1]), options.map(([v, text]) => h("option", { value: v }, text)));
  select.value = value;
  return select;
}

function resultList(items) {
  return h("ul", { class: "results" }, items.map((item) => h("li", { class: "result" },
    h("div", { class: "r-title" }, h("a", { href: objHref(item.id) }, item.caption || item.id)),
    h("div", { class: "r-meta" }, h("span", { class: "chip type" }, item.schema), idChips(item.ids || [item.id]),
      item.via ? h("span", { class: "faint" }, `via “${item.via}”`) : null),
    h("div", { class: "r-side" }, (item.kinds || []).map((k) => h("span", { class: "mini-stamp " + k }, KIND_LABELS[k] || k)),
      item.score !== undefined ? h("span", { class: "score" }, item.score.toFixed(2)) : null))));
}

function definitionFrom(params) {
  const definition = {};
  for (const [key, value] of params) {
    if (key === "q") definition.search = value;
    else if (key === "list_kinds" || key === "datasets" || key === "patterns") definition[key] = value.split(",");
    else if (key === "exposed") definition.exposed = Number(value);
    else definition[key] = value;
  }
  return definition;
}

function saveSetForm(params) {
  const input = h("input", { type: "text", placeholder: "Name this set", "aria-label": "Object set or rule name", maxlength: "80" });
  const watch = async () => {
    if (!input.value.trim()) { toast("Name the rule first.", true); input.focus(); return; }
    try {
      const result = await api("rules", { body: { name: input.value, definition: definitionFrom(params), from_now: false } });
      toast(`Watching: “${result.saved}” raises an alert for each object that enters this search. It runs after every load.`);
      input.value = "";
    } catch (error) { toast(error.message, true); }
  };
  const form = h("form", { class: "save-set", onsubmit: async (event) => {
    event.preventDefault();
    try {
      await api("sets", { body: { name: input.value, definition: definitionFrom(params) } });
      toast(`Saved the object set “${input.value}”`);
      input.value = "";
    } catch (error) { toast(error.message, true); }
  } }, input, h("button", { class: "btn", type: "submit" }, "Save as object set"),
  h("button", { class: "btn", type: "button", onclick: watch, title: "Raise an alert whenever a new object matches this search" }, "Watch"));
  return form;
}

// --- Object page ------------------------------------------------------------------------

async function viewObject(id) {
  render(h("p", { class: "loading" }, "Opening the file…"));
  const record = await api("object/" + encodeURIComponent(id));
  const tab = h("div", { class: "file-tab" }, record.type_chain.slice().reverse().slice(1).join(" › "));
  const stamps = record.stamps.length ? h("div", { class: "stamps", "aria-label": "Lists" }, record.stamps.map(stamp)) : null;
  const notes = [];
  if (!record.current) notes.push("No source asserts this object any more. It is kept for history.");
  if (record.hub) notes.push(`A hub with ${record.degree.toLocaleString("en-IN")} links. Searches reach it but do not travel through it; links below come from the graph, without their sources.`);
  if ((record.merges || []).length) {
    const deciders = [...new Set(record.merges.flatMap((m) => m.props.decided_by || []))];
    notes.push(`One entity across ${record.ids.length} records, merged by confirmed matches (${deciders.join(", ") || "unknown"}). Facts and links below combine all of them.`);
  }
  const file = h("section", { class: "file" }, tab,
    h("h1", null, record.caption || record.id),
    h("div", { class: "file-ids" }, idChips(record.ids), (record.markings || []).map(markChip)),
    stamps, notes.map((n) => h("p", { class: "file-note" }, n)),
    record.actions.length ? actionMenu(record) : null);

  const left = h("div", null, factsSheet(record), linksSheet(record), graphSheet(record));
  const order = ["risk_score", "case_summary", "transaction_patterns", "exposure", "pep_status", "identifier_checks", "shared_identifiers"];
  const fns = record.functions.slice().sort((a, b) => order.indexOf(a.name) - order.indexOf(b.name));
  const right = h("div", null, fns.map((fn) => functionSheet(fn, record)));
  render(file, h("div", { class: "object-cols" }, left, right));
}

function stamp(item) {
  const authority = item.authority || "";
  const date = item.active ? (item.since ? `Listed ${item.since}` : "") : `Ended ${item.until || ""}`;
  return h("div", { class: `stamp ${item.list_kind}${item.active ? "" : " lapsed"}`, title: item.notes.join("; ") || item.name },
    h("span", { class: "s-authority" }, authority),
    h("span", { class: "s-program" }, item.name),
    date ? h("span", { class: "s-date" }, date) : null);
}

const ID_PROPS = new Set(["value", "address", "account_number", "iban", "ifsc", "case_number", "program_code", "iso_code",
  "gst_code", "external_id", "industry_code", "reference", "swift_bic", "bank_code"]);
const SKIP_PROPS = new Set(["external_id"]);

function factsSheet(record) {
  const byProp = new Map();
  for (const value of record.values) {
    if (SKIP_PROPS.has(value.prop)) continue;
    if (!byProp.has(value.prop)) byProp.set(value.prop, []);
    byProp.get(value.prop).push(value);
  }
  const multiSource = new Set(record.values.flatMap((v) => v.datasets)).size > 1;
  const rows = [...byProp.entries()].map(([prop, values]) => {
    const info = record.property_info[prop] || {};
    const fact = (v) => h("div", { class: "fact" + (v.current ? "" : " stale") },
      h("span", { class: "fact-value" + (ID_PROPS.has(prop) ? " idv" : "") }, prop === "amount" ? money(v.value) : v.value),
      multiSource || record.hub ? datasetChips(v.datasets) : null,
      v.confidence < 1 ? h("span", { class: "chip" }, `confidence ${v.confidence.toFixed(2)}`) : null,
      v.current ? null : h("span", { class: "faint" }, "no longer in source"));
    const shown = values.length > 8 ? values.slice(0, 6) : values;
    return h("tr", null, h("th", { scope: "row", title: info.description || "" }, human(prop)),
      h("td", null, shown.map(fact),
        values.length > shown.length ? h("details", { class: "more" }, h("summary", null, `${values.length - shown.length} more`),
          values.slice(shown.length).map(fact)) : null));
  });
  const external = record.values.filter((v) => v.prop === "external_id");
  const sources = (record.sources || []).map((src) =>
    h("li", null, h("span", { class: "chip src" }, DATASET_TAGS[src.dataset] || src.dataset), " record ",
      h("span", { class: "mono" }, src.record_id || "–"), record.ids.length > 1 ? ` (${src.record})` : "",
      h("span", { class: "faint" }, `, first seen ${src.first_seen.slice(0, 10)}, last seen ${src.last_seen.slice(0, 10)}`)));
  return h("section", { class: "sheet" },
    h("div", { class: "sheet-head" }, h("h2", null, "Facts"), h("p", null, multiSource ? "Each fact is tagged with the sources that state it." : "")),
    rows.length ? h("table", { class: "facts" }, h("tbody", null, rows)) : h("p", { class: "muted" }, "No properties recorded."),
    sources.length ? h("div", { class: "link-group" }, h("h3", null, "Sources"), h("ul", { class: "links" }, sources)) : null,
    external.length ? h("details", { class: "link-group" }, h("summary", null, `Ids elsewhere (${external.length})`),
      h("p", { class: "mono faint" }, external.map((v) => v.value).join(" · "))) : null);
}

function linkDetail(link) {
  const bits = [];
  const props = link.props || {};
  if (props.amount) bits.push(money(props.amount[0], (props.currency || [])[0]));
  for (const key of ["role", "relation", "status", "channel", "percentage", "basis", "reason"]) {
    if (props[key]) bits.push(`${key === "percentage" ? props[key][0] + "%" : props[key].join(", ")}`);
  }
  const range = dateRange(link.valid_from, link.valid_to);
  if (range) bits.push(range);
  if (link.confidence < 1) bits.push(`confidence ${link.confidence.toFixed(2)}`);
  if (!link.current) bits.push("no longer in source");
  return bits.join(" · ");
}

function linksSheet(record) {
  const groups = new Map();
  for (const link of record.links) {
    if (link.schema === "SAME_AS") continue;
    const key = `${link.schema}|${link.direction}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(link);
  }
  const multiSource = new Set(record.links.flatMap((l) => l.datasets)).size > 1;
  const sections = [...groups.entries()].map(([key, links]) => {
    const [schema, direction] = key.split("|");
    const total = (record.link_counts || {})[key] || links.length;
    return h("div", { class: "link-group" },
      h("h3", null, relLabel(schema, direction), h("span", { class: "count" }, total.toLocaleString("en-IN"))),
      h("ul", { class: "links" }, links.map((link) => h("li", null,
        h("a", { href: objHref(link.other_id) }, link.other_caption || link.other_id),
        h("span", { class: "chip type" }, link.other_schema),
        linkDetail(link) ? h("span", { class: "detail" }, linkDetail(link)) : null,
        multiSource ? datasetChips(link.datasets) : null,
        (link.props.notes || []).length ? h("span", { class: "detail faint" }, `“${link.props.notes[0]}”`) : null))),
      total > links.length ? h("div", { class: "more" }, `Showing ${links.length} of ${total.toLocaleString("en-IN")}`) : null);
  });
  return h("section", { class: "sheet" }, h("div", { class: "sheet-head" }, h("h2", null, "Links")),
    sections.length ? sections : h("p", { class: "muted" }, "No links."));
}

// --- Neighbourhood graph -----------------------------------------------------------------

function graphSheet(record) {
  const wrap = h("div", { class: "graph-wrap" }, h("p", { class: "loading" }, "Drawing the neighbourhood…"));
  const sheet = h("section", { class: "sheet" }, h("div", { class: "sheet-head" }, h("h2", null, "Neighbourhood"),
    h("p", null, "One link out. Red rings mark listed objects; dashed lines are uncertain links. Select a node to open it.")), wrap);
  api(`object/${encodeURIComponent(record.id)}/neighbors?limit=60`).then((data) => {
    clear(wrap);
    wrap.append(drawGraph(data), legend(data));
  }).catch((error) => { clear(wrap); wrap.append(errorBlock(error)); });
  return sheet;
}

function layout(nodes, edges, width, height) {
  const index = new Map(nodes.map((n, i) => [n.id, i]));
  nodes.forEach((node, i) => {
    const angle = (2 * Math.PI * i) / Math.max(1, nodes.length - 1);
    node.x = node.centre ? width / 2 : width / 2 + Math.cos(angle) * width * 0.32;
    node.y = node.centre ? height / 2 : height / 2 + Math.sin(angle) * height * 0.36;
    node.vx = 0; node.vy = 0;
  });
  const rest = nodes.length < 14 ? 150 : 95;  // spring length: spread small neighbourhoods out
  const springs = edges.map((e) => [index.get(e.source), index.get(e.target)]).filter(([a, b]) => a !== undefined && b !== undefined);
  for (let step = 0; step < 260; step += 1) {
    const heat = 1 - step / 260;
    for (let i = 0; i < nodes.length; i += 1) {
      for (let j = i + 1; j < nodes.length; j += 1) {
        const a = nodes[i], b = nodes[j];
        let dx = a.x - b.x, dy = a.y - b.y;
        const d2 = Math.max(dx * dx + dy * dy, 30);
        const force = 2600 / d2;
        const d = Math.sqrt(d2);
        dx /= d; dy /= d;
        a.vx += dx * force; a.vy += dy * force; b.vx -= dx * force; b.vy -= dy * force;
      }
    }
    for (const [i, j] of springs) {
      const a = nodes[i], b = nodes[j];
      const dx = b.x - a.x, dy = b.y - a.y;
      const d = Math.max(Math.sqrt(dx * dx + dy * dy), 1);
      const force = (d - rest) * 0.025;
      a.vx += (dx / d) * force; a.vy += (dy / d) * force; b.vx -= (dx / d) * force; b.vy -= (dy / d) * force;
    }
    for (const node of nodes) {
      if (node.centre) { node.x = width / 2; node.y = height / 2; continue; }
      node.vx += (width / 2 - node.x) * 0.004; node.vy += (height / 2 - node.y) * 0.004;
      node.x += Math.max(-12, Math.min(12, node.vx)) * heat;
      node.y += Math.max(-12, Math.min(12, node.vy)) * heat;
      node.vx *= 0.5; node.vy *= 0.5;
      node.x = Math.max(18, Math.min(width - 18, node.x));
      node.y = Math.max(16, Math.min(height - 16, node.y));
    }
  }
}

function drawGraph(data) {
  const width = 640, height = 420;
  layout(data.nodes, data.edges, width, height);
  const byId = new Map(data.nodes.map((n) => [n.id, n]));
  const svg = s("svg", { class: "graph", viewBox: `0 0 ${width} ${height}`, role: "img",
    "aria-label": `Graph of ${data.nodes.length - 1} neighbouring objects` });
  for (const edge of data.edges) {
    const a = byId.get(edge.source), b = byId.get(edge.target);
    if (!a || !b) continue;
    svg.append(s("line", { x1: a.x, y1: a.y, x2: b.x, y2: b.y, class: edge.confidence < 1 ? "weak" : "" },
      s("title", null, `${a.caption} ${edge.edge} ${b.caption}`)));
  }
  const labelAll = data.nodes.length <= 24;
  for (const node of data.nodes) {
    const r = node.centre ? 10 : 6;
    const group = s("g", { tabindex: node.centre ? null : "0", role: node.centre ? null : "link",
      "aria-label": node.centre ? null : `${node.caption}, ${node.schema}` });
    group.append(s("circle", { cx: node.x, cy: node.y, r, class: "fam-" + family(node.schema) },
      s("title", null, `${node.caption} · ${node.schema}`)));
    if (node.listed) group.append(s("circle", { cx: node.x, cy: node.y, r: r + 4, class: "listed-ring" }));
    if (node.centre || node.listed || labelAll) {
      const label = (node.caption || node.id).length > 26 ? (node.caption || node.id).slice(0, 25) + "…" : node.caption || node.id;
      group.append(s("text", { x: node.x + r + 4, y: node.y + 4, class: node.centre ? "centre" : "" }, label));
    }
    if (!node.centre) {
      const open = () => { location.hash = objHref(node.id); };
      group.addEventListener("click", open);
      group.addEventListener("keydown", (event) => { if (event.key === "Enter") open(); });
    }
    svg.append(group);
  }
  return svg;
}

function legend(data) {
  const names = { agent: "People and organizations", identifier: "Identifiers", money: "Accounts and wallets",
    place: "Places", event: "Cases, reports and events", list: "Lists", other: "Other" };
  const present = new Set(data.nodes.map((n) => family(n.schema)));
  return h("div", { class: "legend" }, [...present].map((f) => h("span", null, h("i", { class: "fam-" + f }), names[f])),
    data.total > data.nodes.length - 1 ? h("span", null, `Showing ${data.nodes.length - 1} of ${data.total.toLocaleString("en-IN")} neighbours`) : null);
}

// --- Functions --------------------------------------------------------------------------

const FUNCTION_TITLES = { risk_score: "Risk score", exposure: "Exposure to listed objects", pep_status: "PEP status",
  shared_identifiers: "Shared identifiers", identifier_checks: "Identifier checks", case_summary: "Case summary",
  transaction_patterns: "Transactions and patterns" };

function functionSheet(fn, record) {
  const body = h("div", null, h("p", { class: "loading" }, "Running…"));
  const sheet = h("section", { class: "sheet" }, h("div", { class: "sheet-head" },
    h("div", null, h("h2", null, FUNCTION_TITLES[fn.name] || human(fn.name)), h("p", null, fn.description)),
    h("span", { class: "eyebrow" }, "function")), body);
  api(`fn/${fn.name}/${encodeURIComponent(record.id)}`).then((result) => {
    clear(body);
    const renderer = RENDERERS[fn.name];
    body.append(renderer ? renderer(result, record) : h("pre", { class: "json" }, JSON.stringify(result, null, 2)));
  }).catch((error) => { clear(body); body.append(errorBlock(error)); });
  return sheet;
}

function pathLine(path, startCaption) {
  return h("div", { class: "path" }, h("span", null, startCaption), path.map((step) => [
    h("span", { class: "edge" }, step.forward ? `—${step.edge}→` : `←${step.edge}—`),
    h("a", { href: objHref(step.id) }, step.caption)]));
}

const PATTERN_TITLES = {
  structuring: "Amounts just under a threshold", fan_in: "Many senders", fan_out: "Many receivers",
  pass_through: "Money in and straight out", round_trip: "Money that comes back", npo_to_business: "Non-profit paying businesses",
};

const RENDERERS = {
  transaction_patterns(result) {
    if (!result.totals) return h("p", { class: "muted" }, "No transfers you can see involve this object or its holder.");
    const t = result.totals;
    const partyLinks = (party) => party.map((p, i) => [i ? ", " : "", h("a", { href: objHref(p.id) }, p.caption)]);
    const transferRow = (x) => h("li", null, h("span", { class: "mono" }, x.date || "?"), " ",
      h("a", { href: objHref(x.from.id) }, x.from.caption), " → ", h("a", { href: objHref(x.to.id) }, x.to.caption), " ",
      h("strong", null, x.amount !== null ? money(x.amount, x.currency) : "?"),
      x.channel ? h("span", { class: "chip" }, x.channel.toUpperCase()) : null);
    return h("div", { class: "flows" },
      h("p", null, "Money of ", partyLinks(result.party),
        result.instruments.length ? h("span", { class: "faint" }, ` across ${result.instruments.length} account(s) and UPI ID(s)`) : null),
      h("div", { class: "flow-totals" },
        h("div", null, h("span", { class: "eyebrow" }, "In"), h("strong", null, money(t.in)), h("span", { class: "faint" }, ` ${t.transfers_in} transfer(s)`)),
        h("div", null, h("span", { class: "eyebrow" }, "Out"), h("strong", null, money(t.out)), h("span", { class: "faint" }, ` ${t.transfers_out} transfer(s)`)),
        h("div", null, h("span", { class: "eyebrow" }, "Dates"), h("span", { class: "mono" }, t.first === t.last ? (t.first || "?") : `${t.first} to ${t.last}`))),
      result.findings.length ? h("ul", { class: "patterns" }, result.findings.map((f) => h("li", null,
        h("div", null, h("span", { class: "pill pattern" }, f.title), " ", h("span", { class: "faint" }, `+${f.points}`)),
        h("p", null, f.summary),
        h("details", null, h("summary", null, `${f.transfers.length} transfer(s)`), h("ul", { class: "transfers" }, f.transfers.map(transferRow))))))
        : h("p", { class: "muted" }, "No pattern found in these transfers."),
      result.counterparties.length ? [h("h3", null, "Main counterparties"), h("table", { class: "facts" }, h("tbody", null,
        result.counterparties.map((c) => h("tr", null, h("th", { scope: "row" }, partyLinks(c.party)),
          h("td", null, [c.in ? `in ${money(c.in)}` : null, c.out ? `out ${money(c.out)}` : null].filter(Boolean).join(" · "),
            h("span", { class: "faint" }, ` (${c.count})`))))))] : null);
  },
  risk_score(result) {
    return h("div", { class: "band-" + result.band },
      h("div", { class: "risk-row" }, h("span", { class: "risk-num" }, result.score), h("span", { class: "risk-band" }, result.band)),
      h("div", { class: "risk-track", "aria-hidden": "true" }, (() => {
        const mark = h("span", { class: "risk-mark" });
        mark.style.left = `calc(${result.score}% - 1px)`;
        return mark;
      })()),
      h("ul", { class: "reasons" }, result.reasons.map((r) => h("li", null, r))));
  },
  exposure(result, record) {
    if (!result.length) return h("p", { class: "muted" }, "No listed object within 3 links.");
    return h("ul", { class: "hits" }, result.map((hit) => h("li", null,
      h("div", null, h("a", { href: objHref(hit.id) }, hit.caption), " ",
        hit.kinds.map((k) => h("span", { class: "mini-stamp " + k }, KIND_LABELS[k] || k)), " ",
        h("span", { class: "faint" }, hit.distance === 0 ? "this object" : `${hit.distance} link${hit.distance > 1 ? "s" : ""} · confidence ${hit.confidence.toFixed(2)}`)),
      hit.distance ? pathLine(hit.path, record.caption) : null)));
  },
  pep_status(result) {
    const verdict = result.pep ? "Politically exposed person" : result.rca ? "Relative or close associate of a PEP" : "Not a PEP on current data";
    return h("div", null, h("p", null, h("strong", null, verdict)),
      result.positions.length ? h("ul", { class: "links" }, result.positions.map((p) => h("li", null,
        h("a", { href: objHref(p.id) }, p.position), h("span", { class: "detail" }, [dateRange(p.from, p.to), p.status].filter(Boolean).join(" · "))))) : null,
      result.pep_relatives.length ? [h("h3", null, "Relatives in public office"), h("ul", { class: "links" }, result.pep_relatives.map((r) =>
        h("li", null, h("a", { href: objHref(r.id) }, r.caption), h("span", { class: "detail" }, r.positions.join(", ")))))] : null);
  },
  shared_identifiers(result) {
    if (!result.length) return h("p", { class: "muted" }, "No identifier or street address is shared with another record.");
    return h("ul", { class: "hits" }, result.map((item) => h("li", null,
      h("div", null, h("span", { class: "chip type" }, item.schema), " ", h("a", { class: "mono", href: objHref(item.id) }, item.caption),
        h("span", { class: "faint" }, ` · also used by ${item.count}`)),
      h("ul", { class: "links" }, item.others.map((o) => h("li", null, h("a", { href: objHref(o.id) }, o.caption),
        h("span", { class: "chip type" }, o.schema), o.kinds.map((k) => h("span", { class: "mini-stamp " + k }, KIND_LABELS[k] || k))))))));
  },
  identifier_checks(result) {
    if (!result.length) return h("p", { class: "muted" }, "No problems found with this record's Indian identifiers.");
    return h("ul", { class: "findings" }, result.map((f) => h("li", { class: f.severity },
      h("strong", null, f.check), " — ", f.message)));
  },
  case_summary(result) {
    return h("div", null,
      h("p", null, h("span", { class: "pill " + result.status }, result.status), " ", h("span", { class: "pill " + result.priority }, `${result.priority} priority`)),
      h("h3", null, "Subjects by risk"),
      result.subjects.length ? h("ul", { class: "links" }, result.subjects.map((sub) => h("li", null,
        h("a", { href: objHref(sub.id) }, sub.caption), h("span", { class: "chip type" }, sub.schema),
        sub.risk ? h("span", { class: "score" }, `${sub.risk.score} · ${sub.risk.band}`) : null))) : h("p", { class: "muted" }, "No subjects yet."),
      result.evidence.length ? [h("h3", null, "Evidence"), h("ul", { class: "links" }, result.evidence.map((e) =>
        h("li", null, h("a", { href: objHref(e.id) }, e.caption), h("span", { class: "chip type" }, e.schema))))] : null,
      h("h3", null, "History"),
      h("ul", { class: "links" }, result.history.map((run) => h("li", null,
        h("span", { class: "mono faint" }, run.submitted_at.slice(0, 16).replace("T", " ")), " ", run.run_by, " · ",
        actionTitle(run.action), " ", h("span", { class: "pill " + run.status }, run.status)))));
  },
};

// --- Actions ----------------------------------------------------------------------------

function actionTitle(name) {
  if (name === "revert") return "Revert";
  const action = state.ontology.actions.find((a) => a.name === name);
  return action ? action.title : name;
}

function actionMenu(record) {
  return h("div", { class: "file-actions" }, h("div", { class: "eyebrow" }, "Actions"),
    h("div", { class: "action-list" }, record.actions.map((a) => h("button", {
      class: "btn small", type: "button", disabled: !can(a.min_role),
      title: can(a.min_role) ? "" : `Needs the ${a.min_role} role`,
      onclick: () => openAction(a.name, { [a.param]: { id: record.id, caption: record.caption } }),
    }, a.title))));
}

function closeDrawer() {
  const drawer = document.getElementById("drawer");
  drawer.hidden = true;
  clear(drawer);
}
document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeDrawer(); });

function openAction(name, prefill = {}) {
  const action = state.ontology.actions.find((a) => a.name === name);
  const drawer = document.getElementById("drawer");
  clear(drawer);
  const readers = {};
  const fields = action.parameters.map((param) => {
    const id = `p-${param.name}`;
    let control;
    if (param.type === "object") {
      const picker = objectPicker(param, prefill[param.name]);
      readers[param.name] = picker.read;
      control = picker.el;
    } else if (["enum", "relationship", "entity_type"].includes(param.type)) {
      control = h("select", { id }, param.required ? null : h("option", { value: "" }, "—"),
        param.values.map((v) => h("option", { value: v }, param.type === "enum" ? human(v) : v)));
      if (param.default !== null && param.default !== undefined) control.value = String(param.default);
      readers[param.name] = () => control.value;
    } else if (param.type === "text") {
      control = h("textarea", { id, required: param.required });
      readers[param.name] = () => control.value;
    } else {
      const kind = { number: "number", date: "date" }[param.type] || "text";
      const isId = ["pan", "gstin", "cin", "ifsc", "upi"].includes(param.type);
      control = h("input", { id, type: kind, step: kind === "number" ? "any" : null, required: param.required,
        class: isId ? "idv" : null, value: param.default ?? (kind === "date" && param.required ? new Date().toISOString().slice(0, 10) : null) });
      readers[param.name] = () => control.value;
    }
    return h("div", { class: "field" },
      h("label", { for: param.type === "object" ? null : id }, human(param.name), param.required ? h("span", { class: "req" }, " *") : null),
      control, param.description ? h("small", null, param.description) : null);
  });
  const errors = h("div");
  const allowed = can(action.min_role);
  const extra = state.session.markings.filter((m) => !(action.markings || []).includes(m));
  const markBoxes = extra.map((m) => h("input", { type: "checkbox", value: m, id: `mk-${m}` }));
  const marking = h("fieldset", { class: "field marking" },
    h("legend", null, "Markings"),
    h("small", null, (action.markings || []).length
      ? `What this writes is marked ${action.markings.join(", ")}, plus the markings of every object it touches.`
      : "What this writes carries the markings of every object it touches. Add more to narrow who sees it."),
    markBoxes.length ? h("div", { class: "mark-boxes" }, markBoxes.map((box) => h("label", { for: box.id }, box, " ", markChip(box.value)))) : null);
  const submit = h("button", { class: "btn primary", type: "submit", form: "action-form", disabled: !allowed }, action.title);
  const form = h("form", { id: "action-form", onsubmit: async (event) => {
    event.preventDefault();
    clear(errors);
    const params = {};
    for (const [key, read] of Object.entries(readers)) {
      const value = read();
      if (value !== "" && value !== null && value !== undefined) params[key] = value;
    }
    submit.disabled = true;
    try {
      const markings = markBoxes.filter((box) => box.checked).map((box) => box.value);
      const result = await api(`actions/${name}`, { body: { params, markings } });
      closeDrawer();
      toast(result.message);
      state.facets = null;
      if (result.created && result.created.length && ["open-case", "create-entity", "record-report", "escalate-alert"].includes(name)) {
        location.hash = objHref(result.created[0]);
      } else route();
    } catch (error) {
      errors.append(errorBlock(error));
      submit.disabled = false;
    }
  } }, errors, fields, marking);
  drawer.append(
    h("div", { class: "drawer-head" }, h("div", { class: "eyebrow" }, "Action"), h("h2", { id: "drawer-title" }, action.title),
      action.description ? h("p", null, action.description) : null),
    form,
    h("div", { class: "drawer-foot" },
      h("span", { class: "note" }, allowed ? `Recorded in the audit log as ${state.session.user}` : `Needs the ${action.min_role} role; you are ${state.role || "not a user"}`),
      h("button", { class: "btn", type: "button", onclick: closeDrawer }, "Cancel"), submit));
  drawer.hidden = false;
  const first = form.querySelector("input:not([type=hidden]), select, textarea");
  if (first) first.focus();
}

function objectPicker(param, preset) {
  let chosen = preset || null;
  const types = param.object_type || [];
  const chosenBox = h("div", { class: "picker-chosen" });
  const input = h("input", { type: "text", placeholder: `Search ${types.join(" or ") || "objects"} by name or id`,
    "aria-label": human(param.name), autocomplete: "off" });
  const list = h("ul", { class: "picker-list", hidden: true });
  const showChosen = () => {
    clear(chosenBox);
    if (chosen) {
      chosenBox.append(h("strong", null, chosen.caption || chosen.id), h("span", { class: "chip mono" }, chosen.id),
        h("button", { class: "btn small", type: "button", onclick: () => { chosen = null; showChosen(); input.focus(); } }, "Change"));
      input.hidden = true;
    } else input.hidden = false;
  };
  let timer;
  input.addEventListener("input", () => {
    clearTimeout(timer);
    const text = input.value.trim();
    if (text.length < 2) { list.hidden = true; return; }
    timer = setTimeout(async () => {
      const typeParam = types.length === 1 ? `&type=${encodeURIComponent(types[0])}` : "";
      try {
        const found = await api(`search?q=${encodeURIComponent(text)}${typeParam}&limit=12`);
        const items = found.items.filter((item) => !types.length || types.some((t) => isA(item.schema, t)));
        clear(list);
        list.append(...(items.length ? items.map((item) => h("li", null, h("button", { type: "button", onclick: () => {
          chosen = { id: item.id, caption: item.caption }; list.hidden = true; input.value = ""; showChosen();
        } }, item.caption, " ", h("span", { class: "chip type" }, item.schema)))) : [h("li", { class: "faint" }, "No match")]));
        list.hidden = false;
      } catch (error) { toast(error.message, true); }
    }, 220);
  });
  showChosen();
  return { el: h("div", { class: "picker" }, chosenBox, input, list), read: () => (chosen ? chosen.id : "") };
}

// --- Alerts --------------------------------------------------------------------------------

function describeDefinition(definition) {
  return Object.entries(definition).map(([key, value]) => {
    if (key === "exposed") return `within ${value} link(s) of a listed object`;
    if (key === "patterns") return `showing ${value.map((p) => (PATTERN_TITLES[p] || p).toLowerCase()).join(" or ")}`;
    if (key === "set") return `object set “${value}”`;
    if (key === "search") return `named like “${value}”`;
    if (Array.isArray(value)) return `${human(key)}: ${value.join(", ")}`;
    if (typeof value === "object") return `${human(key)}: ${JSON.stringify(value)}`;
    return `${human(key)}: ${value}`;
  }).join("; ");
}

async function viewAlerts(_arg, params) {
  const status = params.get("status") || "open";
  render(h("p", { class: "loading" }, "Loading alerts…"));
  const [alerts, ruleList] = await Promise.all([api(`alerts?status=${status}`), api("rules")]);
  const tabs = h("div", { class: "tabs", role: "tablist" }, ["open", "dismissed", "escalated", "all"].map((st) =>
    h("a", { class: "btn small", role: "tab", "aria-selected": String(st === status), href: `#/alerts?status=${st}` }, human(st))));
  const runAll = async () => {
    try { toast((await api("run-rules", { body: {} })).message); route(); } catch (error) { toast(error.message, true); }
  };
  const head = h("div", { class: "page-head" },
    h("div", null, h("div", { class: "eyebrow" }, "Automate"), h("h1", null, "Alerts"),
      h("p", null, "Rules watch a search and raise an alert for each object that newly matches. They run as their owner, after every load. Dismiss an alert with a reason, or escalate it to a case.")),
    h("div", { class: "head-buttons" },
      h("button", { class: "btn", type: "button", disabled: !can("supervisor"), title: can("supervisor") ? "" : "Needs the supervisor role", onclick: runAll }, "Run all rules"),
      h("button", { class: "btn primary", type: "button", disabled: !can("analyst"), onclick: () => openAction("raise-alert") }, "Raise an alert")));
  const inbox = alerts.length ? h("div", { class: "table-wrap" }, h("table", { class: "table alerts" },
    h("thead", null, h("tr", null, ["Severity", "About", "Why", "Rule", "Raised", ""].map((c) => h("th", null, c)))),
    h("tbody", null, alerts.map((a) => h("tr", null,
      h("td", null, h("span", { class: "pill " + (a.severity || "") }, a.severity || "?"),
        a.risk_score !== null && a.risk_score !== undefined ? h("div", { class: "faint mono" }, `risk ${a.risk_score}`) : null),
      h("td", null, a.subject ? h("a", { href: objHref(a.subject.id) }, a.subject.caption) : "?",
        a.subject ? h("div", { class: "faint" }, h("span", { class: "chip type" }, a.subject.schema), " ", (a.markings || []).map(markChip)) : null),
      h("td", { class: "why" }, (a.reasons || []).filter((r) => !r.startsWith("Entered the set") && !r.startsWith("Risk score")).slice(0, 4).map((r) => h("div", null, r)),
        a.decision_note ? h("div", { class: "faint" }, `${human(a.status)} by ${a.decided_by}: ${a.decision_note}`) : null),
      h("td", null, a.rule || "", h("div", null, h("a", { class: "mono faint", href: objHref(a.id) }, a.id))),
      h("td", { class: "mono" }, a.raised_date || "", h("div", { class: "faint" }, a.raised_by || "")),
      h("td", null, a.status === "open" ? h("div", { class: "row-buttons" },
        h("button", { class: "btn small", type: "button", disabled: !can("analyst"),
          onclick: () => openAction("dismiss-alert", { alert: { id: a.id, caption: a.caption } }) }, "Dismiss"),
        h("button", { class: "btn small", type: "button", disabled: !can("analyst"),
          onclick: () => openAction("escalate-alert", { alert: { id: a.id, caption: a.caption } }) }, "Escalate"))
        : h("span", { class: "pill " + a.status }, a.status))))))) :
    h("p", { class: "empty" }, status === "open" ? "No open alerts. Rules raise them when new objects match what they watch." : `No ${status} alerts.`);

  const ruleAction = async (rule, path, body = {}) => {
    try {
      const result = await api(`rules/${encodeURIComponent(rule.name)}/${path}`, { body });
      if (path === "run") toast(`${rule.name}: ${result.members} in the set, ${result.entered} new, ${result.alerts} alert(s) raised.`);
      else toast(`${rule.name}: ${result.done}d.`);
      route();
    } catch (error) { toast(error.message, true); }
  };
  const rulesSheet = h("section", { class: "sheet rules" }, h("h2", null, "Rules"),
    ruleList.length ? h("div", { class: "table-wrap" }, h("table", { class: "table" },
      h("thead", null, h("tr", null, ["Rule", "Watches", "Owner", "Last run", "Open", ""].map((c) => h("th", null, c)))),
      h("tbody", null, ruleList.map((rule) => h("tr", { class: rule.enabled ? "" : "disabled" },
        h("td", null, h("strong", null, rule.name), rule.description ? h("div", { class: "faint" }, rule.description) : null,
          rule.enabled ? null : h("span", { class: "pill closed" }, "disabled")),
        h("td", null, describeDefinition(rule.definition),
          h("div", { class: "faint" }, [rule.min_risk !== null ? `risk ≥ ${rule.min_risk}` : null, `severity ${rule.severity}`, `max ${rule.max_alerts} a run`].filter(Boolean).join(" · "))),
        h("td", null, rule.owner),
        h("td", null, rule.last_run ? [h("div", { class: "mono" }, rule.last_run.slice(0, 16).replace("T", " ")),
          h("div", { class: "faint" }, rule.last.hidden ? "details need the owner's markings" :
            rule.last.status === "ok" ? `${rule.last.members} in the set, ${rule.last.alerts} raised` : `${rule.last.status}: ${rule.last.reason || ""}`)] : "never"),
        h("td", null, String(rule.open_alerts)),
        h("td", null, rule.may_manage ? h("div", { class: "row-buttons" },
          h("button", { class: "btn small", type: "button", onclick: () => ruleAction(rule, "run") }, "Run"),
          h("button", { class: "btn small", type: "button", onclick: () => ruleAction(rule, rule.enabled ? "disable" : "enable") },
            rule.enabled ? "Disable" : "Enable")) : null)))))) :
      h("p", { class: "empty" }, "No rules yet. In Explore, search or filter, name it, and choose Watch. Or on the command line: rules add NAME type=Person exposed=2 --min-risk 40"));
  render(head, tabs, inbox, rulesSheet);
}

// --- Cases ---------------------------------------------------------------------------------

async function viewCases() {
  render(h("p", { class: "loading" }, "Loading cases…"));
  const cases = await api("cases");
  const head = h("div", { class: "page-head" },
    h("div", null, h("div", { class: "eyebrow" }, "Work"), h("h1", null, "Cases"),
      h("p", null, "Investigations analysts have opened. Everything done to a case is an action, so its history is in the audit log.")),
    h("button", { class: "btn primary", type: "button", disabled: !can("analyst"), onclick: () => openAction("open-case") }, "Open a case"));
  if (!cases.length) {
    render(head, h("p", { class: "empty" }, "No cases yet. Open one here, or from any person's or organization's page."));
    return;
  }
  render(head, h("table", { class: "table" },
    h("thead", null, h("tr", null, ["Case", "Status", "Priority", "Lead agency", "Subjects", "Opened"].map((c) => h("th", null, c)))),
    h("tbody", null, cases.map((c) => h("tr", null,
      h("td", null, h("a", { href: objHref(c.id) }, c.caption)),
      h("td", null, h("span", { class: "pill " + (c.status || "") }, c.status || "?")),
      h("td", null, h("span", { class: "pill " + (c.priority || "") }, c.priority || "?")),
      h("td", null, c.agency || "–"),
      h("td", null, String(c.subjects)),
      h("td", null, [c.opened_date, c.opened_by].filter(Boolean).join(" by ")))))));
}

// --- Match review --------------------------------------------------------------------------

async function viewMatches(_arg, params) {
  const status = params.get("status") || "pending";
  render(h("p", { class: "loading" }, "Loading proposals…"));
  const rows = await api(`matches?status=${status}&limit=200`);
  const tabs = h("div", { class: "tabs", role: "tablist" }, ["pending", "confirmed", "rejected"].map((st) =>
    h("a", { class: "btn small", role: "tab", "aria-selected": String(st === status), href: `#/matches?status=${st}` }, human(st))));
  const decide = async (row, confirm) => {
    try {
      const result = await api(`actions/${confirm ? "confirm-match" : "reject-match"}`, { body: { params: { left: row.left_id, right: row.right_id } } });
      toast(result.message);
      route();
    } catch (error) { toast(error.message, true); }
  };
  render(h("div", { class: "page-head" }, h("div", null, h("div", { class: "eyebrow" }, "Entity resolution"),
    h("h1", null, "Match review"),
    h("p", null, "Records the matcher thinks describe the same entity. Nothing merges until a supervisor confirms."))),
  tabs,
  rows.length ? rows.map((row) => h("article", { class: "proposal" },
    h("div", { class: "p-score" }, row.score.toFixed(2)),
    h("div", null,
      h("div", { class: "p-pair" },
        h("div", null, h("a", { href: objHref(row.left_id) }, row.left.caption), " ", h("span", { class: "chip type" }, row.left.schema), " ", h("span", { class: "chip mono" }, row.left_id)),
        h("div", null, "≈ ", h("a", { href: objHref(row.right_id) }, row.right.caption), " ", h("span", { class: "chip type" }, row.right.schema), " ", h("span", { class: "chip mono" }, row.right_id))),
      h("ul", { class: "p-evidence" }, row.evidence.map((e) => h("li", null, e))),
      row.decided_by ? h("p", { class: "faint" }, `${human(row.status)} by ${row.decided_by} on ${(row.decided_at || "").slice(0, 10)}`) : null),
    h("div", { class: "p-actions" },
      row.status !== "confirmed" ? h("button", { class: "btn small primary", type: "button", disabled: !can("supervisor"), onclick: () => decide(row, true) }, "Confirm match") : null,
      row.status !== "rejected" ? h("button", { class: "btn small danger", type: "button", disabled: !can("supervisor"), onclick: () => decide(row, false) }, "Reject") : null)))
    : h("p", { class: "empty" }, status === "pending" ? "No proposals waiting. Run propose-matches after loading a new list." : `No ${status} proposals.`));
}

// --- Object sets ---------------------------------------------------------------------------

async function viewSets(name) {
  if (name) {
    render(h("p", { class: "loading" }, "Evaluating the set…"));
    const set = await api("sets/" + encodeURIComponent(name));
    const chips = Object.entries(set.definition).map(([k, v]) => h("span", { class: "chip" }, `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`));
    render(h("div", { class: "page-head" }, h("div", null, h("div", { class: "eyebrow" }, "Object set"), h("h1", null, set.name),
      h("p", null, `${set.count.toLocaleString("en-IN")} objects now. Saved by ${set.created_by}; re-evaluated each time you open it.`),
      h("div", { class: "file-ids" }, chips)),
    h("button", { class: "btn danger", type: "button", disabled: !can("analyst"), onclick: async () => {
      await api("sets/" + encodeURIComponent(name), { method: "DELETE" });
      toast(`Deleted the object set “${name}”`);
      location.hash = "#/sets";
    } }, "Delete set")), resultList(set.items));
    return;
  }
  const sets = await api("sets");
  render(h("div", { class: "page-head" }, h("div", null, h("div", { class: "eyebrow" }, "Saved queries"), h("h1", null, "Object sets"),
    h("p", null, "Named filters that follow the data. Save one from any search in Explore."))),
  sets.length ? h("table", { class: "table" }, h("thead", null, h("tr", null, ["Set", "Filters", "Saved by"].map((c) => h("th", null, c)))),
    h("tbody", null, sets.map((set) => h("tr", null, h("td", null, h("a", { href: "#/sets/" + encodeURIComponent(set.name) }, set.name)),
      h("td", { class: "mono" }, JSON.stringify(set.definition)), h("td", null, set.created_by))))) :
    h("p", { class: "empty" }, "No saved sets yet. Search or filter in Explore, then choose Save as object set."));
}

// --- Audit log -----------------------------------------------------------------------------

async function viewAudit() {
  render(h("p", { class: "loading" }, "Loading the audit log…"));
  const rows = await api("audit?limit=300");
  const revert = async (run) => {
    try {
      const result = await api(`audit/${run.id}/revert`, { body: {} });
      toast(result.message);
      route();
    } catch (error) { toast(error.message, true); }
  };
  const revertible = (run) => run.status === "applied" && run.action !== "revert" &&
    (state.ontology.actions.find((a) => a.name === run.action) || {}).revertible !== false;
  const paramView = (params) => h("div", { class: "kv" }, Object.entries(params).map(([k, v]) => h("span", null, h("b", null, k + " "),
    /^(analyst-|mha-|nia-|nse-|sansad-|ofac-|un-|run-)/.test(String(v)) ? h("a", { class: "mono", href: objHref(v) }, String(v)) : String(v))));
  render(h("div", { class: "page-head" }, h("div", null, h("div", { class: "eyebrow" }, "Accountability"), h("h1", null, "Audit log"),
    h("p", null, "Every action submitted, including rejected ones, with who ran it and the reason it was refused. Runs whose data is marked with markings you do not hold are not shown. Aadhaar numbers are never logged."))),
  rows.length ? h("table", { class: "table" },
    h("thead", null, h("tr", null, ["When", "Who", "Action", "Parameters", "Result", ""].map((c) => h("th", null, c)))),
    h("tbody", null, rows.map((run) => h("tr", null,
      h("td", { class: "mono" }, run.submitted_at.slice(0, 19).replace("T", " ")),
      h("td", null, run.run_by, h("div", { class: "faint" }, run.role || "")),
      h("td", null, actionTitle(run.action), h("div", { class: "mono faint" }, run.id), (run.markings || []).map(markChip)),
      h("td", null, paramView(run.params)),
      h("td", null, h("span", { class: "pill " + run.status }, run.status), run.message ? h("div", { class: run.status === "rejected" ? "" : "faint" }, run.message) : null,
        run.reverted_by ? h("div", { class: "faint" }, `by ${run.reverted_by}`) : null),
      h("td", null, revertible(run) ? h("button", { class: "btn small", type: "button", disabled: !can("supervisor"),
        title: can("supervisor") ? "" : "Needs the supervisor role", onclick: () => revert(run) }, "Revert") : null))))) :
    h("p", { class: "empty" }, "No actions yet. Open a case or add an identifier from an object's page to start the log."));
}

// --- Ontology ------------------------------------------------------------------------------

async function viewOntology() {
  const o = state.ontology;
  const children = (parent) => o.types.filter((t) => t.parent === parent);
  const tree = (parent) => {
    const kids = children(parent);
    if (!kids.length) return null;
    return h("ul", null, kids.map((t) => h("li", null,
      h("span", { class: "t-name" + (t.abstract ? " abstract" : ""), title: t.description }, t.name),
      t.count ? h("span", { class: "faint mono" }, ` ${t.count.toLocaleString("en-IN")}`) : null,
      t.pass_through ? null : h("span", { class: "chip", title: "Searches reach it but do not travel through it" }, "hub"),
      t.description ? h("div", { class: "faint" }, t.description) : null,
      tree(t.name))));
  };
  render(h("div", { class: "page-head" }, h("div", null, h("div", { class: "eyebrow" }, `Ontology ${o.version}`), h("h1", null, "Ontology"),
    h("p", null, "The types, links, actions and functions everything here is checked against. Defined in ontology.yaml and actions.yaml."))),
  h("div", { class: "onto-cols" },
    h("div", null,
      h("section", { class: "sheet" }, h("h2", null, "Object types"), h("div", { class: "tree" }, tree(null))),
      h("section", { class: "sheet" }, h("h2", null, "Value types"), h("dl", { class: "def" },
        Object.entries(o.value_types).map(([name, text]) => [h("dt", { class: "mono" }, name), h("dd", null, text)])))),
    h("div", null,
      h("section", { class: "sheet" }, h("h2", null, "Action types"), h("dl", { class: "def" }, o.actions.map((a) => [
        h("dt", null, a.title, " ", h("span", { class: "chip" }, a.min_role), " ", h("span", { class: "chip mono" }, a.name)),
        h("dd", null, a.description || "", h("div", { class: "mono" }, a.parameters.map((p) => p.name + (p.required ? "*" : "")).join(", ")))]))),
      h("section", { class: "sheet" }, h("h2", null, "Functions"), h("dl", { class: "def" }, o.functions.map((f) => [
        h("dt", { class: "mono" }, f.name), h("dd", null, f.description, f.applies_to.length ? ` On: ${f.applies_to.join(", ")}.` : " Used by actions.")]))),
      h("section", { class: "sheet" }, h("h2", null, "Link types"), h("table", { class: "facts" }, h("tbody", null,
        o.relationships.map((r) => h("tr", null, h("th", { scope: "row", title: r.description }, r.name),
          h("td", null, `${r.source.join(", ")} → ${r.target.join(", ")}${r.symmetric ? " (both ways)" : ""}`)))))),
      h("section", { class: "sheet" }, h("h2", null, "Roles"), h("dl", { class: "def" }, o.roles.map((r) => [
        h("dt", null, r.name), h("dd", null, r.description)]))),
      h("section", { class: "sheet" }, h("h2", null, "Markings"),
        h("p", { class: "faint" }, "A dataset carries markings; you see it only if you hold every one. Admins grant them on the command line."),
        h("dl", { class: "def" }, (o.markings || []).map((m) => [
          h("dt", null, markChip(m.name), " ", state.session.markings.includes(m.name) ? h("span", { class: "chip" }, "you hold it") : null),
          h("dd", null, m.description)]))))));
}

// --- Start ----------------------------------------------------------------------------------

document.getElementById("search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const q = document.getElementById("q").value.trim();
  const current = parseHash();
  const params = current.view === "explore" ? new URLSearchParams(current.params) : new URLSearchParams();
  if (q) params.set("q", q); else params.delete("q");
  go("explore", params);
});
window.addEventListener("hashchange", route);
loadSession().then((signedIn) => { if (signedIn) route(); })
  .catch((error) => render(h("div", { class: "empty" }, h("h1", null, "The server did not answer"), errorBlock(error))));
