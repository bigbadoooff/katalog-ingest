"use strict";

const TYPEN = {
  dokument: { name: "Dokument", farbe: "#3b6fd4" },
  mail: { name: "Mail", farbe: "#8a5cd0" },
  kontakt: { name: "Kontakt", farbe: "#2e9e6b" },
  person: { name: "Person", farbe: "#e07b39" },
  fototag: { name: "Fototag", farbe: "#c9a227" },
  absender: { name: "Absender", farbe: "#c4485a" },
  vorgang: { name: "Vorgang", farbe: "#3a9fb3" },
  adresse: { name: "Adresse", farbe: "#7d8597" },
  vertrag: { name: "Vertrag", farbe: "#b5651d" },
  buchung: { name: "Buchung", farbe: "#5a8f29" },
};
const typ = (t) => TYPEN[t] || { name: t || "?", farbe: "#8a93a3" };
const QUELLE = { paperless: "Paperless", gmail: "Gmail", immich: "Immich", radicale: "Radicale", katalog: "Katalog", gnucash: "GnuCash" };
const $ = (s) => document.querySelector(s);

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
const markiert = (s) => esc(s).replace(/«/g, "<mark>").replace(/»/g, "</mark>");
const sichererLink = (u) => (/^https?:\/\//i.test(u || "") ? u : null);
const badge = (t) => `<span class="typ" style="background:${typ(t).farbe}">${esc(typ(t).name)}</span>`;
const kurz = (s, n) => (s && s.length > n ? s.slice(0, n - 1) + "…" : s || "");

async function holen(url, opt = {}) {
  const r = await fetch(url, opt);
  const daten = await r.json().catch(() => ({}));
  if (!r.ok && !("ok" in daten)) throw new Error(`HTTP ${r.status}`);
  return daten;
}
const senden = (url, koerper) => holen(url, {
  method: "POST", headers: { "Content-Type": "application/json", "X-Katalog": "1" },
  body: JSON.stringify(koerper || {}),
});

/* ---------- Reiter ---------- */
const geladen = {};
// Reiter ohne Ergebnisliste nutzen die volle Breite; ein Eintrag öffnet sich dort als Seitenleiste
const BREIT = new Set(["vorschlaege", "fristen", "laeufe", "uebersicht"]);
function reiter(name) {
  karte(false);
  document.body.classList.toggle("breit", BREIT.has(name));
  detailZu();
  document.querySelectorAll(".reiter button").forEach((b) => b.classList.toggle("aktiv", b.dataset.reiter === name));
  document.querySelectorAll(".reiterseite").forEach((s) => s.classList.toggle("aktiv", s.id === "r-" + name));
  if (name === "liste" && !geladen.liste) ladeListe();
  if (name === "vorschlaege") ladeVorschlaege();
  if (name === "fristen") ladeFristen();
  if (name === "laeufe") ladeLaeufe();
  if (name === "uebersicht") ladeUebersicht();
  if (name === "suche") $("#q").focus();
  geladen[name] = true;
}
document.querySelectorAll(".reiter button").forEach((b) => b.addEventListener("click", () => {
  reiter(b.dataset.reiter);
  history.replaceState(null, "", "#" + b.dataset.reiter);   // Reiter als Lesezeichen
}));

function typAuswahl(sel) {
  sel.innerHTML = `<option value="">alle Typen</option>` +
    Object.entries(TYPEN).map(([k, v]) => `<option value="${k}">${v.name}</option>`).join("");
}
typAuswahl($("#suchtyp"));
typAuswahl($("#listentyp"));
$("#legende").innerHTML = Object.values(TYPEN)
  .map((v) => `<span><span class="punkt" style="background:${v.farbe}"></span>${v.name}</span>`).join("");

function eintragZeile(e, extra = "") {
  return `<li data-id="${e.id}">
    <div class="titel">${esc(e.titel || "(ohne Titel)")}</div>
    <div class="meta">${badge(e.typ)}${e.datum ? `<span>${esc(e.datum)}</span>` : ""}
      ${e.quelle ? `<span>${esc(QUELLE[e.quelle] || e.quelle)}</span>` : ""}${extra}</div>
    ${e.auszug ? `<div class="auszug">${markiert(e.auszug)}</div>` : ""}
  </li>`;
}
function klickbar(liste) {
  liste.querySelectorAll("li[data-id]").forEach((li) =>
    li.addEventListener("click", () => oeffne(Number(li.dataset.id))));
}
function markiereGewaehlt(id) {
  document.querySelectorAll(".liste li[data-id]").forEach((li) => li.classList.toggle("gewaehlt", Number(li.dataset.id) === id));
}

/* ---------- Suche ---------- */
let suchNr = 0;
async function suche() {
  const q = $("#q").value.trim();
  const nr = ++suchNr;
  if (!q) { $("#treffer").innerHTML = ""; $("#suchhinweis").textContent = ""; return; }
  $("#suchhinweis").textContent = "Suche läuft …";
  try {
    const d = await holen(`/api/suche?q=${encodeURIComponent(q)}&typ=${encodeURIComponent($("#suchtyp").value)}`);
    if (nr !== suchNr) return;
    $("#suchhinweis").textContent = (d.hinweis ? d.hinweis + " · " : "") + `${d.treffer.length} Treffer`;
    $("#treffer").innerHTML = d.treffer.map((e) => eintragZeile(e)).join("");
    klickbar($("#treffer"));
  } catch (err) {
    $("#suchhinweis").innerHTML = `<span class="fehler">Suche fehlgeschlagen: ${esc(err.message)}</span>`;
  }
}
$("#suchform").addEventListener("submit", (ev) => { ev.preventDefault(); suche(); });
$("#suchtyp").addEventListener("change", suche);
let suchTimer;
$("#q").addEventListener("input", () => { clearTimeout(suchTimer); suchTimer = setTimeout(suche, 450); });

/* ---------- Durchblättern ---------- */
let seite = 0;
async function ladeListe() {
  const d = await holen(`/api/liste?typ=${encodeURIComponent($("#listentyp").value)}&seite=${seite}`);
  $("#eintraege").innerHTML = d.eintraege.map((e) =>
    eintragZeile(e, e.beziehungen ? `<span>${e.beziehungen} Beziehungen</span>` : "")).join("");
  klickbar($("#eintraege"));
  $("#zurueck").disabled = seite === 0;
  $("#weiter").disabled = !d.weiter;
  $("#seitennr").textContent = `Seite ${seite + 1}`;
}
$("#listentyp").addEventListener("change", () => { seite = 0; ladeListe(); });
$("#zurueck").addEventListener("click", () => { seite = Math.max(0, seite - 1); ladeListe(); });
$("#weiter").addEventListener("click", () => { seite++; ladeListe(); });

/* ---------- Graph ---------- */
const cy = cytoscape({
  container: $("#graph"),
  wheelSensitivity: 0.25,
  minZoom: 0.15,
  maxZoom: 3,
  style: [
    { selector: "node", style: {
      "background-color": "data(farbe)", label: "data(kurz)", color: getComputedStyle(document.body).color,
      "font-size": 10, "text-valign": "bottom", "text-margin-y": 4, "text-wrap": "wrap", "text-max-width": 130,
      width: "data(groesse)", height: "data(groesse)", "border-width": 0,
      "text-background-color": getComputedStyle(document.body).backgroundColor,
      "text-background-opacity": 0.7, "text-background-padding": 1,
    } },
    { selector: "node.mitte", style: { "border-width": 4, "border-color": "#2f62d0", "font-weight": "bold", "font-size": 12 } },
    { selector: "node.offen", style: { "border-width": 2, "border-style": "dashed", "border-color": "#8a93a3" } },
    { selector: "node:selected", style: { "border-width": 4, "border-color": "#f0a020" } },
    { selector: "edge", style: {
      width: 1.3, "line-color": "#a3abba", "target-arrow-color": "#a3abba", "target-arrow-shape": "triangle",
      "arrow-scale": 0.8, "curve-style": "bezier", label: "data(art)", "font-size": 8, color: "#8a93a3",
      "text-rotation": "autorotate", "text-background-color": getComputedStyle(document.body).backgroundColor,
      "text-background-opacity": 0.8,
    } },
    { selector: "edge.bestaetigt", style: { width: 2.4, "line-color": "#2f62d0", "target-arrow-color": "#2f62d0" } },
  ],
});

function knotenDaten(k) {
  return {
    id: String(k.id), eid: k.id, typ: k.typ, titel: k.titel, farbe: typ(k.typ).farbe,
    kurz: kurz(k.titel, 40), groesse: 18 + Math.min(30, Math.log2(1 + (k.grad || 0)) * 5), grad: k.grad || 0,
  };
}
function fuegeHinzu(d) {
  const neu = [];
  d.knoten.forEach((k) => {
    if (cy.getElementById(String(k.id)).empty()) neu.push({ group: "nodes", data: knotenDaten(k) });
  });
  d.kanten.forEach((k) => {
    const id = `${k.von}-${k.art}-${k.zu}`;
    if (cy.getElementById(id).empty()) {
      neu.push({ group: "edges", data: { id, source: String(k.von), target: String(k.zu), art: k.art },
                 classes: k.ableitung ? "" : "bestaetigt" });
    }
  });
  return cy.add(neu);
}
function anordnen(mitteId) {
  const opts = cy.nodes().length > 60
    ? { name: "concentric", concentric: (n) => (n.id() === mitteId ? 10 : n.degree()), levelWidth: () => 2, minNodeSpacing: 18, animate: false }
    : { name: "cose", animate: false, nodeRepulsion: () => 9000, idealEdgeLength: () => 110, padding: 30 };
  cy.layout(opts).run();
  cy.fit(undefined, 40);
}
async function zeigeGraph(id) {
  const d = await holen(`/api/nachbarn/${id}`);
  cy.elements().remove();
  fuegeHinzu(d);
  cy.nodes().removeClass("mitte");
  cy.getElementById(String(id)).addClass("mitte");
  markiereOffene();
  anordnen(String(id));
  $("#graphinfo").textContent = d.gesamt > d.gezeigt
    ? `${d.gezeigt} von ${d.gesamt} Beziehungen gezeigt (die neuesten). Doppelklick blendet Nachbarn ein.`
    : `${d.gesamt} Beziehungen. Klick öffnet, Doppelklick blendet die Nachbarn ein.`;
}
async function erweitere(id) {
  const d = await holen(`/api/nachbarn/${id}`);
  const vorher = cy.nodes().length;
  fuegeHinzu(d);
  markiereOffene();
  if (cy.nodes().length > vorher) anordnen(String(id));
}
function markiereOffene() {
  cy.nodes().forEach((n) => n.toggleClass("offen", n.data("grad") > n.degree()));
}
cy.on("tap", "node", (ev) => oeffne(ev.target.data("eid"), false));
cy.on("dbltap", "node", (ev) => erweitere(ev.target.data("eid")));
$("#neuordnen").addEventListener("click", () => anordnen(cy.$(".mitte").id()));

/* Karte nur auf Wunsch: ersetzt den Reiterinhalt, wird erst dann berechnet */
function karte(an) {
  const war = document.body.classList.contains("karte");
  document.body.classList.toggle("karte", an);
  if (an && aktuell !== null) {
    cy.resize();
    zeigeGraph(aktuell).catch((err) => ($("#graphinfo").textContent = `Karte nicht ladbar: ${err.message}`));
  }
  if (!an && war) cy.elements().remove();
}
$("#karteaus").addEventListener("click", () => karte(false));

/* Detail als Seitenleiste (volle Breite oder schmaler Bildschirm) */
function detailZu() { document.body.classList.remove("detail-offen"); }
$("#schliessen").addEventListener("click", detailZu);
document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") detailZu(); });
const schmal = window.matchMedia("(max-width: 900px)");
const schmalSetzen = () => document.body.classList.toggle("schmal", schmal.matches);
schmal.addEventListener("change", schmalSetzen);
schmalSetzen();

/* ---------- Detail ---------- */
let aktuell = null;
async function oeffne(id, graphNeu = true) {
  aktuell = id;
  markiereGewaehlt(id);
  document.body.classList.add("detail-offen");
  $("#detail").className = "";
  $("#detail").innerHTML = `<p class="hinweis laeuft">Lade</p>`;
  const mitKarte = graphNeu && document.body.classList.contains("karte");
  try {
    const [e] = await Promise.all([holen(`/api/eintrag/${id}`), mitKarte ? zeigeGraph(id) : null]);
    if (aktuell !== id) return;
    zeigeDetail(e);
    if (!graphNeu) { cy.$(":selected").unselect(); cy.getElementById(String(id)).select(); }
  } catch (err) {
    $("#detail").innerHTML = `<p class="fehler">Konnte Eintrag ${id} nicht laden: ${esc(err.message)}</p>`;
  }
}

const FELDNAMEN = { art: "Art", absender: "Absender", empfaenger: "Empfänger", datum: "Datum", betreff: "Betreff",
  betrag: "Betrag", faellig_am: "Fällig am", nummern: "Nummern", fristen: "Fristen",
  partner: "Partner", intervall: "Intervall", seit: "Seit", zuletzt: "Zuletzt", anzahl: "Zahlungen", aktiv: "Läuft",
  summe_12_monate: "Letzte 12 Monate", konto: "Konto" };
function feldWert(k, v) {
  if (v === null || v === undefined || v === "" || (Array.isArray(v) && !v.length)) return null;
  if ((k === "betrag" || k === "summe_12_monate") && typeof v === "number") return v.toLocaleString("de-DE", { style: "currency", currency: "EUR" });
  if (k === "nummern") return v.map((x) => `${esc(x.bezeichnung)}: <b>${esc(x.wert)}</b>`).join("<br>");
  if (k === "fristen") return v.map((x) => `${esc(x.datum)} – ${esc(x.was)}`).join("<br>");
  if (Array.isArray(v)) return v.map((x) => esc(typeof x === "object" ? JSON.stringify(x) : x)).join(", ");
  if (typeof v === "object") return esc(JSON.stringify(v));
  return esc(v);
}
function eintragLink(x) {
  return `<a class="link" data-id="${x.id}">${esc(kurz(x.titel || "(ohne Titel)", 80))}</a>`;
}

function zeigeDetail(e) {
  const quelle = QUELLE[e.quelle] || e.quelle;
  const link = sichererLink(e.link);
  let h = `<div class="meta">${badge(e.typ)}<span>${esc(quelle)}</span>${e.datum ? `<span>${esc(e.datum)}</span>` : ""}
    ${e.status !== "fertig" ? `<span>Status: ${esc(e.status)}</span>` : ""}</div>
    <h2>${esc(e.titel || "(ohne Titel)")}</h2>
    ${link ? `<a class="oeffnen" href="${esc(link)}" target="_blank" rel="noopener noreferrer">In ${esc(quelle)} öffnen ↗</a>` : ""}
    ${e.beziehungen.length ? `<div><button class="karte-an" type="button">Karte der Beziehungen</button></div>` : ""}`;

  if (e.zusammenfassung) h += `<h3>Zusammenfassung</h3><p>${esc(e.zusammenfassung)}</p>`;

  if (e.felder && typeof e.felder === "object") {
    const zeilen = Object.entries(e.felder)
      .map(([k, v]) => [k, feldWert(k, v)]).filter(([, v]) => v !== null)
      .map(([k, v]) => `<tr><th>${esc(FELDNAMEN[k] || k)}</th><td>${v}</td></tr>`).join("");
    if (zeilen) h += `<h3>Felder</h3><table class="felder">${zeilen}</table>`;
  }
  if (e.tags.length) h += `<h3>Tags</h3><div class="chips">${e.tags.map((t) => `<span class="chip">${esc(t)}</span>`).join("")}</div>`;

  if (e.vorschlaege.length) {
    h += `<h3>Offene Vorschläge</h3><ol class="liste">${e.vorschlaege.map(vorschlagZeile).join("")}</ol>`;
  }

  if (e.beziehungen.length) {
    const gruppen = {};
    e.beziehungen.forEach((b) => {
      const schluessel = (b.richtung === "aus" ? "→ " : "← ") + b.art;
      (gruppen[schluessel] ||= []).push(b);
    });
    h += `<h3>Beziehungen (${e.beziehungen.length})</h3>`;
    for (const [g, liste] of Object.entries(gruppen)) {
      const zeile = (b) => `<div class="bez">${badge(b.typ)}${eintragLink(b)}<span class="meta">${esc(b.datum || "")}${b.ableitung ? "" : " · bestätigt"}</span></div>`;
      h += `<div class="bezgruppe"><div>${esc(g)} (${liste.length})</div>${liste.slice(0, 12).map(zeile).join("")}
        ${liste.length > 12 ? `<details class="mehr"><summary>${liste.length - 12} weitere</summary>${liste.slice(12).map(zeile).join("")}</details>` : ""}</div>`;
    }
  }
  if (e.aehnlich.length) {
    h += `<h3>Ähnlich</h3>${e.aehnlich.map((x) => `<div class="bez">${badge(x.typ)}${eintragLink(x)}<span class="meta">${esc(x.datum || "")}</span></div>`).join("")}`;
  }
  if (e.text) {
    h += `<h3>Text</h3><details ${e.typ === "kontakt" || e.typ === "mail" ? "open" : ""}><summary>anzeigen${e.text_gekuerzt ? " (gekürzt)" : ""}</summary>
      <div class="text">${esc(e.text)}</div></details>`;
  }
  h += `<p class="hinweis">Eintrag ${e.id} · ${esc(e.quelle)}:${esc(kurz(e.quelle_id, 40))}${e.eingebettet ? "" : " · noch nicht eingebettet"}</p>`;
  $("#detail").innerHTML = h;
  $("#detail").querySelectorAll("a.link[data-id]").forEach((a) => a.addEventListener("click", () => oeffne(Number(a.dataset.id))));
  vorschlagKnoepfe($("#detail"));
  const k = $("#detail .karte-an");
  if (k) k.addEventListener("click", () => karte(true));
}

/* ---------- Vorschläge ---------- */
function vorschlagZeile(v) {
  const ZIEL = { geburtstag_immich: "Immich", foto_kontakt: "Radicale", paperless_tags: "Paperless", paperless_recht: "Paperless",
                 grocy_rezept: "Grocy" };
  const schreibtExtern = v.art in ZIEL;
  return `<li class="vorschlag" data-vid="${v.id}" data-extern="${schreibtExtern ? 1 : 0}">
    <div class="titel">${esc(v.kopf)}</div>
    <div class="auszug">${esc(v.grund || "")}</div>
    <div class="meta">#${v.id} · ${esc(v.art)}${schreibtExtern ? " · schreibt in " + ZIEL[v.art] : ""}
      ${v.von ? ` · <a class="link" data-id="${v.von}">von</a>` : ""}${v.zu ? ` · <a class="link" data-id="${v.zu}">zu</a>` : ""}</div>
    ${v.naehrwert ? korrekturFeld(v.naehrwert) : ""}
    <div class="knoepfe"><button class="gut" data-aktion="ja">Übernehmen</button><button class="schlecht" data-aktion="nein">Verwerfen</button></div>
    <div class="ergebnis"></div>
  </li>`;
}
function korrekturFeld(n) {
  const gewichte = Object.entries(n.gramm).map(([e, g]) =>
    `<label>1 ${esc(e)} ≈ <input type="number" min="0.1" max="20000" step="any" data-einheit="${esc(e)}" value="${esc(g)}"> g</label>`).join("");
  return `<details class="korrektur" data-code="${esc(n.bls_code)}"><summary>Korrigieren</summary>
    <input type="search" class="bls-suche" placeholder="BLS durchsuchen, z. B. Gouda oder Eierteigwaren roh" maxlength="100">
    <div class="hinweis bls-hinweis"></div>
    <ul class="bls-treffer"></ul>
    ${gewichte ? `<div class="gewichte">${gewichte}</div>` : ""}
    <button class="korr-speichern">Änderung speichern</button></details>`;
}
function korrekturKnoepfe(li) {
  const k = li.querySelector("details.korrektur");
  if (!k) return;
  const feld = k.querySelector(".bls-suche"), liste = k.querySelector(".bls-treffer");
  let warte;
  feld.addEventListener("input", () => {
    clearTimeout(warte);
    warte = setTimeout(async () => {
      const q = feld.value.trim();
      if (q.length < 2) { liste.innerHTML = ""; return; }
      const d = await holen(`/api/bls?q=${encodeURIComponent(q)}`).catch((e) => ({ treffer: [], hinweis: e.message }));
      if (feld.value.trim() !== q) return;   // inzwischen weitergetippt
      k.querySelector(".bls-hinweis").textContent = d.hinweis || (d.treffer.length ? "" : "Keine Treffer.");
      liste.innerHTML = d.treffer.map((t) => `<li data-code="${esc(t.code)}" class="${t.code === k.dataset.code ? "gewaehlt" : ""}">
        ${esc(t.name)} <span class="hinweis">${t.kcal ?? "?"} kcal, Laktose ${t.laktose ?? "?"} g je 100 g · ${esc(t.code)}</span></li>`).join("");
    }, 300);
  });
  liste.addEventListener("click", (ev) => {
    const t = ev.target.closest("li[data-code]");
    if (!t) return;
    k.dataset.code = t.dataset.code;
    liste.querySelectorAll("li").forEach((x) => x.classList.toggle("gewaehlt", x === t));
  });
  k.querySelector(".korr-speichern").addEventListener("click", async () => {
    const gramm = {};
    k.querySelectorAll("input[data-einheit]").forEach((i) => (gramm[i.dataset.einheit] = i.value));
    const erg = li.querySelector(".ergebnis");
    erg.textContent = "speichert …";
    try {
      const d = await senden(`/api/vorschlag/${li.dataset.vid}/bls`, { code: k.dataset.code, gramm });
      erg.innerHTML = `<span class="${d.ok ? "" : "fehler"}">${esc(d.ausgabe)}</span>`;
      if (d.ok && li.closest("#vorschlagliste")) {
        const v = (await holen("/api/vorschlaege")).vorschlaege.find((x) => String(x.id) === li.dataset.vid);
        if (v) {
          li.querySelector(".titel").textContent = v.kopf;
          li.querySelector(".auszug").textContent = v.grund || "";
        }
      }
    } catch (err) {
      erg.innerHTML = `<span class="fehler">${esc(err.message)}</span>`;
    }
  });
}
function vorschlagKnoepfe(wurzel) {
  wurzel.querySelectorAll("li.vorschlag").forEach((li) => {
    li.querySelectorAll("a.link[data-id]").forEach((a) => a.addEventListener("click", () => oeffne(Number(a.dataset.id))));
    korrekturKnoepfe(li);
    li.querySelectorAll("button[data-aktion]").forEach((b) => b.addEventListener("click", async () => {
      const ja = b.dataset.aktion === "ja";
      const frage = ja
        ? (li.dataset.extern === "1" ? "Übernehmen? Das schreibt in eine Quelle (Immich, Radicale, Paperless oder Grocy)." : "Übernehmen?")
        : "Verwerfen? Der Vorschlag kommt dann nicht wieder.";
      if (!confirm(frage)) return;
      li.querySelectorAll("button").forEach((x) => (x.disabled = true));
      const erg = li.querySelector(".ergebnis");
      erg.textContent = "läuft …";
      try {
        const d = await senden(`/api/vorschlag/${li.dataset.vid}/${b.dataset.aktion}`);
        erg.innerHTML = `<span class="${d.ok ? "" : "fehler"}">${esc(d.ausgabe)}</span>`;
        if (!d.ok) li.querySelectorAll("button").forEach((x) => (x.disabled = false));
        ladeZahlen();
      } catch (err) {
        erg.innerHTML = `<span class="fehler">${esc(err.message)}</span>`;
        li.querySelectorAll("button").forEach((x) => (x.disabled = false));
      }
    }));
  });
}
const ARTNAME = { paperless_tags: "Paperless-Tags", paperless_recht: "Paperless-Rechte", grocy_naehrwert: "Nährwerte",
  grocy_rezept: "Rezepte", beziehung: "Beziehungen", geburtstag_immich: "Geburtstage", foto_kontakt: "Kontaktfotos" };
let vorschlagArt = "";
async function ladeVorschlaege() {
  const d = await holen("/api/vorschlaege");
  const zahl = {};
  d.vorschlaege.forEach((v) => (zahl[v.art] = (zahl[v.art] || 0) + 1));
  if (vorschlagArt && !zahl[vorschlagArt]) vorschlagArt = "";
  const knopf = (art, text, n) =>
    `<button type="button" data-art="${esc(art)}" class="${art === vorschlagArt ? "aktiv" : ""}">${esc(text)} <span class="zahl">${n}</span></button>`;
  $("#vorschlagfilter").innerHTML = Object.keys(zahl).length > 1
    ? knopf("", "Alle", d.vorschlaege.length) + Object.entries(zahl).sort((x, y) => y[1] - x[1])
        .map(([a, n]) => knopf(a, ARTNAME[a] || a, n)).join("") : "";
  $("#vorschlagfilter").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
    vorschlagArt = b.dataset.art;
    ladeVorschlaege();
  }));
  const liste = d.vorschlaege.filter((v) => !vorschlagArt || v.art === vorschlagArt);
  $("#vorschlagliste").innerHTML = liste.length
    ? liste.map(vorschlagZeile).join("") : `<p class="hinweis">Keine offenen Vorschläge.</p>`;
  vorschlagKnoepfe($("#vorschlagliste"));
}

$("#rezeptform").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const url = $("#rezepturl").value.trim();
  if (!url) return;
  const knopf = $("#rezeptknopf");
  knopf.disabled = true;
  $("#rezeptergebnis").innerHTML = `<p class="hinweis laeuft">Rezept wird gelesen, das Modell ordnet die Zutaten zu</p>`;
  try {
    const d = await senden("/api/rezept", { url });
    $("#rezeptergebnis").innerHTML = `<pre class="${d.ok ? "" : "fehler"}">${esc(d.ausgabe)}</pre>`;
    if (d.ok) { $("#rezepturl").value = ""; ladeVorschlaege(); ladeZahlen(); }
  } catch (err) {
    $("#rezeptergebnis").innerHTML = `<p class="fehler">${esc(err.message)}</p>`;
  } finally {
    knopf.disabled = false;
  }
});

/* ---------- Frage ---------- */
$("#frageform").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const text = $("#fragetext").value.trim();
  if (!text) return;
  const knopf = $("#fragen");
  knopf.disabled = true;
  const start = Date.now();
  $("#antwort").innerHTML = `<p class="hinweis laeuft">Das Modell denkt nach</p>`;
  const uhr = setInterval(() => {
    const p = $("#antwort .laeuft");
    if (p) p.dataset.s = p.textContent = `Das Modell denkt nach (${Math.round((Date.now() - start) / 1000)} s)`;
  }, 1000);
  try {
    const d = await senden("/api/frage", { frage: text });
    if (!d.ok) throw new Error(d.fehler || "unbekannter Fehler");
    const nachNr = {};
    d.quellen.forEach((q) => q.nrs.forEach((n) => (nachNr[n] = q.id)));
    const antwort = esc(d.antwort).replace(/\[(\d+(?:\s*,\s*\d+)*)\]|\((\d+(?:\s*,\s*\d+)*)\)/g, (m, a, b) => {
      const nrs = (a || b).split(/\s*,\s*/);
      if (!nrs.every((n) => nachNr[n])) return m;
      return "[" + nrs.map((n) => `<span class="quelle-nr" data-id="${nachNr[n]}">${n}</span>`).join(",") + "]";
    });
    $("#antwort").innerHTML = `<div class="antworttext">${antwort}</div>
      <p class="hinweis">${Math.round((Date.now() - start) / 1000)} s${d.hinweise ? " · " + esc(d.hinweise) : ""}</p>
      <h3 class="hinweis">Quellen</h3><ol class="liste">${d.quellen.map((q) =>
        eintragZeile({ id: q.id, typ: q.typ, titel: `[${q.nrs.join(",")}] ${q.titel}`, datum: q.datum })).join("")}</ol>`;
    $("#antwort").querySelectorAll(".quelle-nr").forEach((s) => s.addEventListener("click", () => oeffne(Number(s.dataset.id))));
    klickbar($("#antwort"));
  } catch (err) {
    $("#antwort").innerHTML = `<p class="fehler">${esc(err.message)}</p>`;
  } finally {
    clearInterval(uhr);
    knopf.disabled = false;
  }
});
$("#fragetext").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) $("#frageform").requestSubmit();
});

/* ---------- Fristen und Übersicht ---------- */
async function ladeFristen() {
  $("#fristen").textContent = "lade …";
  const d = await holen(`/api/fristen?tage=${$("#fristtage").value}`);
  $("#fristen").textContent = d.ausgabe;
}
$("#fristtage").addEventListener("change", ladeFristen);

/* ---------- Läufe ---------- */
const OPTIONSNAMEN = {
  trockenlauf: "nur zählen (Trockenlauf)",
  probe10: "nur 10 Dokumente (Probe)",
  mit_neu: "auch Dokumente mit Tag „Neu“",
  nochmal: "fehlerhafte Einträge erneut versuchen",
};
let laufTimer = null;

function dauer(sek) {
  if (sek == null) return "Restzeit wird berechnet …";
  if (sek < 60) return "noch unter einer Minute";
  const h = Math.floor(sek / 3600), m = Math.round((sek % 3600) / 60);
  return "noch ca. " + (h ? `${h} Std. ${m} Min.` : `${m} Min.`);
}

function zeigeBalken(l, laeuft) {
  const s = l.schritt, f = l.fortschritt;
  let html = "";
  if (s) {
    html += `<div class="balkenzeile"><span>Schritt ${s.nr} von ${s.von}: <b>${esc(s.name)}</b></span></div>
      <progress max="${s.von}" value="${laeuft ? s.nr - 1 : s.von}"></progress>`;
  }
  if (f && laeuft) {
    const p = Math.floor((f.fertig / f.gesamt) * 100);
    html += `<div class="balkenzeile"><span>${f.fertig.toLocaleString("de-DE")} von ${f.gesamt.toLocaleString("de-DE")} (${p} %)</span>
      <span>${dauer(f.rest_sek)}</span></div>
      <progress max="${f.gesamt}" value="${f.fertig}"></progress>`;
  } else if (laeuft && !s) {
    html += `<div class="balkenzeile"><span>läuft … (dieser Schritt meldet keinen Fortschritt)</span></div><progress></progress>`;
  }
  $("#laufbalken").innerHTML = html;
}

function zeigeLauf(l) {
  const laeuft = !!(l && l.laeuft);
  document.querySelectorAll("#laufliste button.starten").forEach((b) => (b.disabled = laeuft || b.dataset.fehlt === "1"));
  if (!l || !l.name) {
    $("#laufkopf").textContent = "";
    $("#laufausgabe").textContent = "";
    $("#laufbalken").innerHTML = "";
    return laeuft;
  }
  const zeit = (s) => (s ? s.slice(11, 16) : "");
  const stand = laeuft ? "läuft …"
    : l.code === 0 ? "fertig" : `beendet mit Fehler (Code ${l.code ?? "–"})`;
  $("#laufkopf").textContent = `${l.titel}${(l.optionen || []).length ? " (" + l.optionen.map((o) => OPTIONSNAMEN[o] || o).join(", ") + ")" : ""}`
    + ` – gestartet ${zeit(l.start)}${l.ende ? ", Ende " + zeit(l.ende) : ""} – ${stand} · Protokoll: ${l.log}`;
  zeigeBalken(l, laeuft);
  const a = $("#laufausgabe");
  const unten = a.scrollTop + a.clientHeight >= a.scrollHeight - 5;
  a.textContent = (l.ausgabe || []).join("\n");
  if (unten) a.scrollTop = a.scrollHeight;
  return laeuft;
}

function beobachteLauf(laeuft) {
  clearTimeout(laufTimer);
  if (laeuft) laufTimer = setTimeout(async () => {
    const d = await holen("/api/laeufe").catch(() => null);
    beobachteLauf(d ? zeigeLauf(d.lauf) : true);
  }, 2000);
}

async function ladeLaeufe() {
  const d = await holen("/api/laeufe");
  let gruppe = null;
  $("#laufliste").innerHTML = d.liste.map((w) => {
    const kopf = w.gruppe !== gruppe ? `<li class="gruppe"><h3>${esc(w.gruppe)}</h3></li>` : "";
    gruppe = w.gruppe;
    const fehlt = (w.fehlt || []).length > 0;
    return `${kopf}
    <li data-name="${esc(w.name)}"><b>${esc(w.titel)}</b> <code>${esc(w.name === "gesamtlauf" ? "nachtlauf.sh" : w.name + ".py")}</code>
      <p class="hinweis">${esc(w.text)}${fehlt ? ` <b>Nicht startbar: Ordner ${esc(w.fehlt.join(", "))} ist in der Oberfläche nicht eingebunden.</b>` : ""}</p>
      <div class="zeile">
        ${w.optionen.map((o) => `<label><input type="checkbox" value="${esc(o)}"> ${esc(OPTIONSNAMEN[o] || o)}</label>`).join("")}
        <button type="button" class="starten haupt" data-fehlt="${fehlt ? 1 : 0}">Starten</button>
      </div></li>`;
  }).join("");
  $("#laufliste").querySelectorAll("button.starten").forEach((b) => b.addEventListener("click", async () => {
    const li = b.closest("li");
    const optionen = [...li.querySelectorAll("input:checked")].map((i) => i.value);
    b.disabled = true;
    const r = await senden(`/api/lauf/${encodeURIComponent(li.dataset.name)}`, { optionen }).catch((e) => ({ ok: false, ausgabe: e.message }));
    if (!r.ok) {
      b.disabled = false;
      $("#laufkopf").textContent = r.ausgabe || "Start nicht möglich";
      return;
    }
    beobachteLauf(zeigeLauf(r.lauf));
  }));
  beobachteLauf(zeigeLauf(d.lauf));
}

async function ladeUebersicht() {
  const d = await holen("/api/uebersicht");
  $("#uebersicht").innerHTML = `
    <table class="zahlen"><tr><th>Typ</th><th>Quelle</th><th>Anzahl</th><th>eingebettet</th><th>offen</th><th>Fehler</th></tr>
    ${d.typen.map((t) => `<tr data-typ="${esc(t.typ)}"><td>${badge(t.typ)}</td><td>${esc(QUELLE[t.quelle] || t.quelle)}</td>
      <td class="n">${t.anzahl.toLocaleString("de-DE")}</td><td class="n">${t.fertig.toLocaleString("de-DE")}</td>
      <td class="n">${t.offen.toLocaleString("de-DE")}</td><td class="n">${t.fehler || ""}</td></tr>`).join("")}</table>
    <table class="zahlen"><tr><th>Beziehung</th><th>Anzahl</th></tr>
    ${d.beziehungen.map((b) => `<tr><td>${esc(b.art)}</td><td class="n">${b.anzahl.toLocaleString("de-DE")}</td></tr>`).join("")}</table>
    <p class="hinweis">„offen“ heißt: noch nicht in Abschnitte zerlegt und eingebettet, also nur eingeschränkt durchsuchbar.</p>`;
}

async function ladeZahlen() {
  try {
    const d = await holen("/api/uebersicht");
    const summe = {};
    d.typen.forEach((t) => (summe[t.typ] = (summe[t.typ] || 0) + t.anzahl));
    $("#kopfzahlen").innerHTML = Object.entries(summe).sort((a, b) => b[1] - a[1])
      .map(([t, n]) => `<span><b>${n.toLocaleString("de-DE")}</b> ${esc(typ(t).name)}</span>`).join("");
    $("#vz").textContent = d.vorschlaege || "";
  } catch { /* Kopfzeile ist nicht wichtig */ }
}

ladeZahlen();
$("#q").focus();

/* Reiter aus der Adresse (#vorschlaege …), erst wenn alles definiert ist */
{
  const start = location.hash.slice(1);
  if (start && document.querySelector(`.reiter button[data-reiter="${CSS.escape(start)}"]`)) reiter(start);
}
