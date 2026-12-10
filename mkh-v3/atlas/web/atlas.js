const $ = (id) => document.getElementById(id);
const count = new Intl.NumberFormat("en");
const labels = {complete: "Complete", partial: "Partial", blocked: "Blocked", metadata_only: "Metadata only"};
const pageSize = 12;
const filters = {pillar: "", category: "", query: "", institution: "", status: "", sort: "title", page: 0};
let data;
let opener;

function element(tag, text, attrs = {}) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  return node;
}

function action(text, handler, attrs = {}) {
  const button = element("button", text, {type: "button", ...attrs});
  button.addEventListener("click", handler);
  return button;
}

function anchor(text, url) {
  let href;
  try { href = new URL(url, location.origin); } catch { return null; }
  if (href.protocol !== "https:" && href.origin !== location.origin) return null;
  return element("a", text, {href: href.href, target: "_blank", rel: "noopener noreferrer"});
}

function normalize(value) {
  return String(value ?? "").normalize("NFKD").replace(/\p{Diacritic}/gu, "").toLowerCase();
}

function sourceInstitutions(source) {
  return [...new Set([source.publisher, ...(source.institutions ?? []).map(item => item.name)].filter(Boolean))];
}

function rowYear(s) {
  return s.anchor?.publication_date || "";
}

function integrationStatus(source) {
  return source.audit?.outcome ?? source.status;
}

function statusBadge(status) {
  return element("span", labels[status] ?? status, {class: "badge " + status});
}

function refresh() {
  filters.page = 0;
  renderPillars();
  renderResults();
}

function renderOverview() {
  $("source-total").textContent = count.format(data.sources.length);
  $("audit-date").textContent = "Source audit " + formatDate(data.audit_date);
  for (const [status, label] of Object.entries(labels)) {
    const total = data.sources.filter(s => integrationStatus(s) === status).length;
    if (total) {
      const segment = element("span", null, {class: status});
      segment.style.flexGrow = total;
      $("status-bar").append(segment);
    }
    const legend = element("span");
    legend.append(element("i", null, {class: status, "aria-hidden": "true"}), element("b", count.format(total)), " " + label);
    $("status-legend").append(legend);
  }
}

function renderPillars() {
  const grid = $("pillars");
  grid.replaceChildren();
  for (const pillar of data.pillars) {
    const categories = data.categories.filter(c => c.pillar === pillar.id);
    const total = data.sources.filter(s => categories.some(c => s.categories?.includes(c.id))).length;
    const card = action(null, () => {
      filters.pillar = filters.pillar === pillar.id ? "" : pillar.id;
      filters.category = "";
      refresh();
      grid.querySelector(`[data-pillar="${pillar.id}"]`).focus({preventScroll: true});
    }, {class: "pillar", "aria-pressed": String(filters.pillar === pillar.id), "data-pillar": pillar.id});
    card.append(element("span", pillar.label, {class: "pillar-name"}),
      element("span", `${count.format(total)} published ${total === 1 ? "entry" : "entries"}`, {class: "pillar-count"}),
      element("span", `${categories.length} categories`, {class: "pillar-cat"}));
    grid.append(card);
  }
  $("all-pillars").disabled = !filters.pillar;
  $("category-panel").hidden = !filters.pillar;
  const categories = $("categories");
  categories.replaceChildren();
  if (!filters.pillar) return;
  const pillar = data.pillars.find(p => p.id === filters.pillar);
  $("category-title").textContent = pillar.label + " categories";
  for (const category of data.categories.filter(c => c.pillar === filters.pillar)) {
    const total = data.sources.filter(s => s.categories?.includes(category.id)).length;
    const button = action(category.label, () => {
      filters.category = filters.category === category.id ? "" : category.id;
      refresh();
      categories.querySelector(`[data-category="${category.id}"]`).focus({preventScroll: true});
    }, {class: "category", "aria-pressed": String(filters.category === category.id), "data-category": category.id});
    button.append(element("b", count.format(total)));
    categories.append(button);
  }
}

function sourceSearchText(source) {
  const categories = data.categories.filter(c => source.categories?.includes(c.id)).map(c => c.label);
  return normalize([source.title, source.id, ...sourceInstitutions(source), source.description, source.geography,
    source.period, source.release, ...categories, ...(source.document_types ?? []).map(x => x.label),
    ...source.components.flatMap(t => [t.title, ...Object.values(t.headers)])].join(" "));
}

function formatDate(date) {
  if (!date || !/^\d{4}(-\d{2}){0,2}$/.test(date)) return date ?? "";
  if (date.length === 4) return date;
  const stamp = new Date(date.length === 7 ? date + "-01" : date);
  if (Number.isNaN(stamp.getTime())) return date;
  return new Intl.DateTimeFormat("en-GB", {
    month: "short", year: "numeric", ...(date.length === 10 ? {day: "numeric"} : {}), timeZone: "UTC",
  }).format(stamp);
}

function renderResults() {
  const tokens = normalize(filters.query).split(/\s+/).filter(Boolean);
  const allowed = data.categories.filter(c => c.pillar === filters.pillar).map(c => c.id);
  const matched = data.sources.filter(source =>
    (!filters.pillar || allowed.some(c => source.categories?.includes(c))) &&
    (!filters.category || source.categories?.includes(filters.category)) &&
    (!filters.status || integrationStatus(source) === filters.status) &&
    (!filters.institution || sourceInstitutions(source).includes(filters.institution)) &&
    tokens.every(word => source.searchText.includes(word)),
  );
  if (filters.sort === "date") matched.sort((a, b) => rowYear(b).localeCompare(rowYear(a)) || a.title.localeCompare(b.title));
  const pages = Math.ceil(matched.length / pageSize);
  const start = filters.page * pageSize;
  $("result-count").textContent = `${count.format(matched.length)} of ${count.format(data.sources.length)} published entries`;
  $("empty").hidden = matched.length > 0;
  $("page-label").textContent = pages ? `Page ${filters.page + 1} of ${pages}` : "No pages";
  $("prev").disabled = filters.page === 0;
  $("next").disabled = filters.page + 1 >= pages;
  const rows = $("rows");
  rows.replaceChildren();
  for (const s of matched.slice(start, start + pageSize)) {
    const row = element("tr");
    const title = element("td");
    const url = new URL(location.href);
    url.searchParams.set("source", s.id);
    url.hash = "catalogue";
    const link = element("a", s.title, {class: "source-button", href: url});
    link.addEventListener("click", (event) => {
      if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      event.preventDefault();
      openDetail(s, link);
    });
    title.append(link, element("span", s.id, {class: "row-meta"}));
    const edition = element("td", formatDate(s.anchor?.publication_date) || s.release);
    if (s.anchor?.publication_date && s.anchor.edition && s.anchor.edition !== s.anchor.publication_date) {
      edition.append(element("span", s.anchor.edition, {class: "row-meta"}));
    }
    const state = element("td");
    state.append(statusBadge(integrationStatus(s)));
    row.append(title, element("td", s.publisher || "Not recorded"), edition, state);
    rows.append(row);
  }
}

function list(parent, items) {
  if (!items.length) return;
  const ul = element("ul");
  ul.append(...items.map(item => element("li", item)));
  parent.append(ul);
}

function addSection(parent, title) {
  const section = element("section", null, {class: "detail-section"});
  section.append(element("h3", title));
  parent.append(section);
  return section;
}

function metadataEntry(list, label, value) {
  if (!value) return;
  const pair = element("div");
  pair.append(element("dt", label), element("dd", value));
  list.append(pair);
}

async function jsonResponse(path) {
  const response = await fetch(path, {headers: {Accept: "application/json"}});
  if (!response.ok) throw new Error("Request failed");
  return response.json();
}

function browseSections(section, source) {
  const controls = element("div");
  const results = element("div");
  const path = "/api/atlas/" + encodeURIComponent(source.id) + "/sections";
  const note = element("p", "", {role: "status"});
  let offset = 0;
  async function page() {
    controls.replaceChildren();
    results.replaceChildren();
    note.textContent = "Loading sections…";
    try {
      const batch = await jsonResponse(path + "?offset=" + offset);
      note.textContent = `Showing ${offset + 1}–${offset + batch.sections.length} of ${count.format(batch.matching_sections)} sections`;
      for (const item of batch.sections) {
        const block = element("details");
        const label = [item.locator, item.path?.at(-1)].filter(Boolean).join(" · ");
        const text = element("div");
        block.append(element("summary", label), text);
        block.addEventListener("toggle", async () => {
          if (!block.open || text.childNodes.length) return;
          async function read(next = 0) {
            const params = new URLSearchParams({locator: item.locator, offset: next});
            try {
              const passage = await jsonResponse(path + "?" + params);
              text.append(element("p", passage.text, {class: "passage"}));
              if (passage.next_offset) {
                text.append(action("Read more", (event) => {
                  event.currentTarget.remove();
                  read(passage.next_offset);
                }, {class: "small-button"}));
              } else {
                const sourceLink = anchor("Publisher location", passage.url);
                if (sourceLink) text.append(sourceLink);
              }
            } catch {
              text.append(element("p", "This section is temporarily unavailable."));
            }
          }
          await read();
        });
        results.append(block);
      }
      if (offset) controls.append(action("Previous sections", () => { offset -= 16; page(); }, {class: "small-button"}));
      if (batch.next_offset !== null) controls.append(action("Next sections", () => { offset = batch.next_offset; page(); }, {class: "small-button"}));
    } catch {
      note.textContent = "Sections are temporarily unavailable.";
      controls.append(action("Retry", page, {class: "small-button"}));
    }
  }
  section.append(action("Browse published text", (event) => {
    event.currentTarget.remove();
    section.append(note, results, controls);
    page();
  }, {class: "small-button"}));
}

function openDetail(source, trigger) {
  opener = trigger;
  const panel = $("detail-body");
  panel.replaceChildren(statusBadge(integrationStatus(source)), element("h2", source.title, {id: "source-title"}));
  if (source.description) panel.append(element("p", source.description, {class: "detail-description"}));
  const meta = element("dl", null, {class: "detail-meta"});
  metadataEntry(meta, "Publisher", source.publisher);
  metadataEntry(meta, "Publication date", formatDate(source.anchor?.publication_date) || "Not recorded");
  metadataEntry(meta, "Reference period", source.period);
  metadataEntry(meta, "Geography", source.geography);
  metadataEntry(meta, "Published version", source.release);
  metadataEntry(meta, "Registry ID", source.id);
  metadataEntry(meta, "Categories", data.categories.filter(c => source.categories?.includes(c.id)).map(c => c.label).join(" · "));
  metadataEntry(meta, "Classification", source.classification_basis || "Classification pending");
  panel.append(meta);
  const links = element("div", null, {class: "detail-links"});
  const publisher = anchor("Open publisher source ↗", source.url);
  if (publisher) links.append(publisher);
  if (source.original_download) links.append(anchor("Download registered original ↓", "/api/sources/" + encodeURIComponent(source.id) + "/original"));
  if (source.reuse_url) {
    const terms = anchor("Reuse terms ↗", source.reuse_url);
    if (terms) links.append(terms);
  }
  panel.append(links);

  const coverage = addSection(panel, "Integration and verification");
  if (source.audit) {
    if (source.audit.blocker_category) {
      coverage.append(element("p", source.audit.blocker_category, {class: "blocker-heading"}));
    }
    if (source.audit.next_action) {
      coverage.append(element("h4", "Next action"), element("p", source.audit.next_action));
    }
    coverage.append(element("p", source.audit.original_check));
    list(coverage, [...source.audit.checks, ...(source.audit.details ?? [])]);
    if (!source.audit.next_action && source.audit.next_needed) coverage.append(element("p", source.audit.next_needed));
  } else {
    coverage.append(element("p", "An audit for this published version has yet to be recorded."));
  }
  if (source.coverage_scope) coverage.append(element("p", source.coverage_scope));
  list(coverage, source.limitations);
  list(coverage, source.attachments.map(a => a.name + " · " + a.status.replaceAll("_", " ")));
  if (source.license) coverage.append(element("p", source.license));

  const contents = addSection(panel, "Published contents");
  if (source.sections) {
    contents.append(element("p", `${count.format(source.sections)} indexed sections${source.pages ? " · " + count.format(source.pages) + " original PDF pages" : ""}`));
    browseSections(contents, source);
  }
  for (const table of source.components) {
    const component = element("details");
    component.append(element("summary", `${table.title} · ${count.format(table.rows)} rows${table.type === "projection" ? " · legacy projection" : ""}`));
    const fields = Object.entries(table.headers).map(([key, value]) => value || key);
    if (fields.length) component.append(element("p", fields.join(" · "), {class: "fields"}));
    if (table.verification?.method) component.append(element("p", table.verification?.method));
    if (table.verification?.continuation_pages) component.append(element("p",
      `${count.format(table.verification.physical_pages_checked)} original pages checked · ${count.format(table.verification?.continuation_pages)} continuation pages integrated`));
    contents.append(component);
  }
  if (!source.sections && !source.components.length) contents.append(element("p", "No searchable text or tables are published."));

  const edition = addSection(panel, "Edition record");
  const versions = element("dl", null, {class: "detail-meta"});
  metadataEntry(versions, "Round 3 source", source.logical_source_id);
  metadataEntry(versions, "Round 3 edition", source.anchor?.id);
  metadataEntry(versions, "Original format", source.anchor?.format);
  metadataEntry(versions, "SHA-256", source.original.sha256);
  edition.append(versions);
  if (source.compatible_releases?.length) {
    edition.append(element("p", "Earlier V3.1 version labels"));
    list(edition, source.compatible_releases);
  }
  if (source.related_editions?.length) {
    edition.append(element("p", "Related editions recorded in Round 3"));
    list(edition, source.related_editions.map(r => [r.title, formatDate(r.publication_date), r.id].filter(Boolean).join(" · ")));
  }
  if (source.institutions?.length) {
    const institutions = addSection(panel, "Institutions recorded in Round 3");
    list(institutions, source.institutions.map(i => i.name + (i.role ? " · " + i.role : "")));
  }
  const url = new URL(location.href);
  url.searchParams.set("source", source.id);
  history.replaceState(null, "", url);
  $("source-detail").showModal();
  $("source-detail").scrollTop = 0;
  $("close-detail").focus();
}

function reset() {
  Object.assign(filters, {pillar: "", category: "", query: "", institution: "", status: "", sort: "title"});
  $("filters").reset();
  refresh();
}

async function load() {
  $("load-error").hidden = true;
  try {
    data = await jsonResponse("/api/atlas");
    data.sources.forEach(s => { s.searchText = sourceSearchText(s); });
    renderOverview();
    const institutions = [...new Set(data.sources.flatMap(sourceInstitutions))].sort((a, b) => a.localeCompare(b));
    $("institution").append(...institutions.map(name => element("option", name, {value: name})));
    $("integration-filter").append(...Object.entries(labels).map(([key, title]) => element("option", title, {value: key})));
    renderPillars();
    renderResults();
    const query = new URLSearchParams(location.search);
    const selected = data.sources.find(s => s.id === query.get("source"));
    if (selected) openDetail(selected);
  } catch {
    $("load-error").hidden = false;
    $("result-count").textContent = "Catalogue unavailable";
  } finally {
    $("atlas-body").setAttribute("aria-busy", "false");
  }
}

$("close-detail").addEventListener("click", () => $("source-detail").close());
$("source-detail").addEventListener("close", () => {
  const url = new URL(location.href);
  url.searchParams.delete("source");
  history.replaceState(null, "", url);
  opener?.focus({preventScroll: true});
});
$("all-pillars").addEventListener("click", () => {
  filters.pillar = "";
  filters.category = "";
  refresh();
  $("pillars").querySelector("button")?.focus({preventScroll: true});
});
$("reset").addEventListener("click", reset);
$("retry").addEventListener("click", load);
$("filters").addEventListener("submit", event => event.preventDefault());
for (const [id, key, event] of [
  ["search", "query", "input"], ["institution", "institution", "change"],
  ["integration-filter", "status", "change"], ["sort", "sort", "change"],
]) {
  $(id).addEventListener(event, () => {
    filters[key] = $(id).value;
    filters.page = 0;
    if (data) renderResults();
  });
}
$("prev").addEventListener("click", () => { filters.page--; renderResults(); });
$("next").addEventListener("click", () => { filters.page++; renderResults(); });
load();
