"""Weboberfläche für den Katalog: suchen, ansehen, durch Beziehungen klicken, Fragen stellen,
Vorschläge annehmen oder verwerfen.

Läuft im Heimnetz ohne Login (bewusste Entscheidung des Architekten). Schreibt selbst nichts:
Fragen laufen über frage.py, Vorschläge über vorschlaege.py, Fristen über fristen.py, jeweils mit
deren eigenen Prüfungen. Worker aus der festen Liste LAEUFE lassen sich von Hand starten, einer zur
Zeit und nie gleichzeitig mit dem Nachtlauf.
"""
import os, re, sys, json, time, fcntl, datetime, threading, subprocess, requests, psycopg
from flask import Flask, jsonify, request, send_from_directory, abort

WURZEL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # ~/katalog-ingest
sys.path.insert(0, WURZEL)

def lade_env(pfad):
    """.env wie docker --env-file lesen (KEY=Wert, ohne Anführungszeichen-Behandlung). Dockge kann
    env_file außerhalb von /opt/stacks nicht prüfen, deshalb liest die Oberfläche die Datei selbst.
    Gesetzte Variablen gelten auch für die aufgerufenen Skripte."""
    if not os.path.exists(pfad):
        return
    for zeile in open(pfad, encoding="utf-8"):
        zeile = zeile.rstrip("\r\n")
        if not zeile.strip() or zeile.lstrip().startswith("#") or "=" not in zeile:
            continue
        k, v = zeile.split("=", 1)
        os.environ.setdefault(k.strip(), v)

lade_env(os.path.join(WURZEL, ".env"))
from vorschlaege import beschreibung   # noqa: E402  gleiche Texte wie auf der Kommandozeile

DSN = os.environ["DB_DSN"]
OLLAMA = os.environ["OLLAMA_URL"].rstrip("/")
PORT = int(os.environ.get("GUI_PORT", "8090"))
KANDIDATEN, RRF_K, TREFFER = 60, 60, 60
VEKTOR_GEWICHT = 0.5   # Bedeutungstreffer zählen halb: bei Namen und Nummern ist der Volltext verlässlicher
MAX_NACHBARN = 40
frage_sperre = threading.Lock()

app = Flask(__name__, static_folder="static", static_url_path="/static")

def db():
    return psycopg.connect(DSN, autocommit=True)

def datum(v):
    return v.isoformat()[:10] if v else None

@app.after_request
def kopfzeilen(r):
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "no-referrer"
    r.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                            "connect-src 'self'; frame-ancestors 'none'")
    return r

def schreibschutz():
    # Ändernde Aufrufe nur aus der eigenen Seite: fremde Webseiten können diesen Kopf nicht setzen
    if request.headers.get("X-Katalog") != "1":
        abort(403)

@app.get("/")
def start():
    return send_from_directory(app.static_folder, "index.html")

@app.get("/api/uebersicht")
def uebersicht():
    with db() as c:
        typen = c.execute("""
            SELECT typ, quelle, count(*), count(*) FILTER (WHERE status = 'fertig'),
                   count(*) FILTER (WHERE status = 'neu' OR status = 'in_arbeit'),
                   count(*) FILTER (WHERE status = 'fehler')
            FROM eintrag GROUP BY 1, 2 ORDER BY 3 DESC""").fetchall()
        vorschlaege = c.execute("SELECT count(*) FROM vorschlag WHERE status = 'offen'").fetchone()[0]
        beziehungen = c.execute("SELECT art, count(*) FROM beziehung GROUP BY 1 ORDER BY 2 DESC").fetchall()
    return jsonify(typen=[dict(typ=t, quelle=q, anzahl=n, fertig=f, offen=o, fehler=e) for t, q, n, f, o, e in typen],
                   vorschlaege=vorschlaege, beziehungen=[dict(art=a, anzahl=n) for a, n in beziehungen])

def einbetten(text):
    try:
        r = requests.post(f"{OLLAMA}/api/embed", json={"model": "bge-m3", "input": text}, timeout=30)
        r.raise_for_status()
        return str(r.json()["embeddings"][0])
    except (requests.RequestException, KeyError, IndexError):
        return None

@app.get("/api/suche")
def suche():
    q = (request.args.get("q") or "").strip()
    typ = request.args.get("typ") or ""
    if not q:
        return jsonify(treffer=[], hinweis="")
    vek = einbetten(q)
    werte = {"q": q, "v": vek, "typ": typ, "n": KANDIDATEN, "k": RRF_K, "m": TREFFER, "wv": VEKTOR_GEWICHT}
    # Je Suchart die besten Abschnitte holen, daraus die Einträge nach ihrem besten Abschnitt reihen
    # und erst diese Ränge per RRF zusammenführen: so zählt ein Eintrag, den beide Sucharten finden,
    # auch wenn sie verschiedene Abschnitte treffen.
    teile = ["""
        SELECT a.id, a.eintrag_id, 't' AS art, row_number() OVER (ORDER BY ts_rank_cd(a.tsv, w) DESC) AS rang
        FROM abschnitt a JOIN eintrag e ON e.id = a.eintrag_id, websearch_to_tsquery('german', %(q)s) w
        WHERE a.tsv @@ w AND (%(typ)s = '' OR e.typ = %(typ)s)
        ORDER BY ts_rank_cd(a.tsv, w) DESC LIMIT %(n)s"""]
    if vek:
        teile.append("""
        SELECT a.id, a.eintrag_id, 'v' AS art, row_number() OVER (ORDER BY a.embedding <=> %(v)s::vector) AS rang
        FROM abschnitt a JOIN eintrag e ON e.id = a.eintrag_id
        WHERE a.embedding IS NOT NULL AND (%(typ)s = '' OR e.typ = %(typ)s)
        ORDER BY a.embedding <=> %(v)s::vector LIMIT %(n)s""")
    sql = f"""
        WITH x AS ({' UNION ALL '.join(f'({t})' for t in teile)}),
        best AS (
            SELECT eintrag_id, art, min(rang) AS r, (array_agg(id ORDER BY rang))[1] AS aid
            FROM x GROUP BY eintrag_id, art),
        gereiht AS (
            SELECT *, row_number() OVER (PARTITION BY art ORDER BY r) AS er FROM best),
        punkte AS (
            SELECT eintrag_id, sum(CASE WHEN art = 't' THEN 1.0 ELSE %(wv)s END / (%(k)s + er)) AS score,
                   (array_agg(aid ORDER BY art = 't' DESC, er))[1] AS aid   -- Auszug bevorzugt aus dem Volltexttreffer
            FROM gereiht GROUP BY eintrag_id)
        SELECT e.id, e.typ, e.quelle, e.titel, e.zeitstempel, p.score,
               ts_headline('german', a.text, websearch_to_tsquery('german', %(q)s),
                           'StartSel=«, StopSel=», MaxFragments=2, MaxWords=25, MinWords=8, FragmentDelimiter= … ')
        FROM punkte p JOIN eintrag e ON e.id = p.eintrag_id JOIN abschnitt a ON a.id = p.aid
        ORDER BY p.score DESC LIMIT %(m)s"""
    with db() as c:
        try:
            c.execute("SET hnsw.iterative_scan = relaxed_order")   # mit Typfilter genug Kandidaten finden
        except psycopg.Error:
            pass
        rows = c.execute(sql, werte).fetchall()
    return jsonify(treffer=[dict(id=i, typ=t, quelle=qu, titel=ti, datum=datum(z), score=round(float(s), 4), auszug=h)
                            for i, t, qu, ti, z, s, h in rows],
                   hinweis="" if vek else "Ollama nicht erreichbar: nur Volltextsuche")

@app.get("/api/liste")
def liste():
    typ = request.args.get("typ") or ""
    seite = max(0, int(request.args.get("seite", 0)))
    with db() as c:
        rows = c.execute("""
            SELECT e.id, e.typ, e.quelle, e.titel, e.zeitstempel,
                   (SELECT count(*) FROM beziehung b WHERE b.von_id = e.id OR b.zu_id = e.id)
            FROM eintrag e WHERE (%s = '' OR e.typ = %s)
            ORDER BY e.zeitstempel DESC NULLS LAST, e.titel LIMIT 51 OFFSET %s
        """, (typ, typ, seite * 50)).fetchall()
    return jsonify(eintraege=[dict(id=i, typ=t, quelle=q, titel=ti, datum=datum(z), beziehungen=n)
                              for i, t, q, ti, z, n in rows[:50]], weiter=len(rows) > 50)

@app.get("/api/eintrag/<int:eid>")
def eintrag(eid):
    with db() as c:
        e = c.execute("""
            SELECT id, quelle, quelle_id, typ, titel, zusammenfassung, left(inhalt_auszug, 12000),
                   length(inhalt_auszug), zeitstempel, link, tags, felder, status, ableitung,
                   embedding IS NOT NULL
            FROM eintrag WHERE id = %s""", (eid,)).fetchone()
        if not e:
            abort(404)
        bez = c.execute("""
            SELECT 'aus', b.art, b.ableitung, b.begruendung, x.id, x.typ, x.titel, x.zeitstempel
            FROM beziehung b JOIN eintrag x ON x.id = b.zu_id WHERE b.von_id = %s
            UNION ALL
            SELECT 'ein', b.art, b.ableitung, b.begruendung, x.id, x.typ, x.titel, x.zeitstempel
            FROM beziehung b JOIN eintrag x ON x.id = b.von_id WHERE b.zu_id = %s
            ORDER BY 2, 8 DESC NULLS LAST LIMIT 1000""", (eid, eid)).fetchall()
        aehnlich = c.execute("""
            SELECT x.id, x.typ, x.titel, x.zeitstempel, x.embedding <=> e.embedding
            FROM eintrag e, eintrag x
            WHERE e.id = %s AND e.embedding IS NOT NULL AND x.embedding IS NOT NULL AND x.id <> e.id
            ORDER BY x.embedding <=> e.embedding LIMIT 10""", (eid,)).fetchall()
        vorschl = c.execute("""
            SELECT id, art, inhalt FROM vorschlag WHERE status = 'offen' AND %s = ANY(quell_ids) ORDER BY id
        """, (eid,)).fetchall()
    (i, quelle, qid, typ, titel, zus, text, laenge, zeit, link, tags, felder, status, abl, emb) = e
    return jsonify(
        id=i, quelle=quelle, quelle_id=qid, typ=typ, titel=titel, zusammenfassung=zus, text=text,
        text_gekuerzt=(laenge or 0) > 12000, datum=datum(zeit), link=link, tags=tags or [], felder=felder,
        status=status, ableitung=abl, eingebettet=emb,
        beziehungen=[dict(richtung=r, art=a, ableitung=ab, begruendung=bg, id=x, typ=t, titel=ti, datum=datum(z))
                     for r, a, ab, bg, x, t, ti, z in bez],
        aehnlich=[dict(id=x, typ=t, titel=ti, datum=datum(z), abstand=round(float(d), 3))
                  for x, t, ti, z, d in aehnlich],
        vorschlaege=[vorschlag_json(v, a, inh) for v, a, inh in vorschl])

@app.get("/api/nachbarn/<int:eid>")
def nachbarn(eid):
    """Knoten und Kanten rund um einen Eintrag, für den Graphen."""
    with db() as c:
        mitte = c.execute("SELECT id, typ, titel, zeitstempel FROM eintrag WHERE id = %s", (eid,)).fetchone()
        if not mitte:
            abort(404)
        kanten = c.execute("""
            (SELECT b.von_id, b.zu_id, b.art, b.ableitung, x.id, x.typ, x.titel, x.zeitstempel
             FROM beziehung b JOIN eintrag x ON x.id = b.zu_id WHERE b.von_id = %(e)s
             ORDER BY x.zeitstempel DESC NULLS LAST LIMIT %(m)s)
            UNION ALL
            (SELECT b.von_id, b.zu_id, b.art, b.ableitung, x.id, x.typ, x.titel, x.zeitstempel
             FROM beziehung b JOIN eintrag x ON x.id = b.von_id WHERE b.zu_id = %(e)s
             ORDER BY x.zeitstempel DESC NULLS LAST LIMIT %(m)s)""", {"e": eid, "m": MAX_NACHBARN}).fetchall()
        gesamt = c.execute("SELECT count(*) FROM beziehung WHERE von_id = %s OR zu_id = %s", (eid, eid)).fetchone()[0]
        ids = list({k[4] for k in kanten} | {eid})
        grad = dict(c.execute("""
            SELECT id, (SELECT count(*) FROM beziehung b WHERE b.von_id = e.id OR b.zu_id = e.id)
            FROM eintrag e WHERE id = ANY(%s)""", (ids,)).fetchall())
    knoten = {mitte[0]: dict(id=mitte[0], typ=mitte[1], titel=mitte[2], datum=datum(mitte[3]), grad=grad.get(mitte[0], 0))}
    for _, _, _, _, x, t, ti, z in kanten:
        knoten[x] = dict(id=x, typ=t, titel=ti, datum=datum(z), grad=grad.get(x, 0))
    return jsonify(knoten=list(knoten.values()),
                   kanten=[dict(von=v, zu=z, art=a, ableitung=ab) for v, z, a, ab, *_ in kanten],
                   gesamt=gesamt, gezeigt=len(kanten))

def vorschlag_json(vid, art, inhalt):
    try:
        kopf, grund = beschreibung(art, inhalt)
    except Exception:
        kopf, grund = art, json.dumps(inhalt, ensure_ascii=False)[:300]
    v = dict(id=vid, art=art, kopf=kopf, grund=grund,
             von=inhalt.get("von") or inhalt.get("eintrag_id"), zu=inhalt.get("zu"))
    if art == "grocy_naehrwert":   # für das Korrekturfeld
        v["naehrwert"] = dict(produkt=inhalt.get("produkt"), bls_code=inhalt.get("bls_code"),
                              gramm=inhalt.get("gramm_je_einheit") or {})
    return v

@app.get("/api/bls")
def bls_suche():
    """BLS-Einträge zum Korrigieren eines Nährwert-Vorschlags: alle Wörter im Namen, rohe und kurze
    Namen zuerst; findet das nichts, die ähnlichsten nach Bedeutung (braucht Ollama)."""
    q = (request.args.get("q") or "").strip()[:100]
    woerter = [w for w in re.split(r"[\s,]+", q) if w][:5]
    if not woerter:
        return jsonify(treffer=[])
    bed = " AND ".join(["name ILIKE %s"] * len(woerter))
    with db() as c:
        rows = c.execute(f"""SELECT code, name, werte->>'ENERCC', werte->>'LACS' FROM bls WHERE {bed}
            ORDER BY (name ILIKE %s) DESC, (name ILIKE '%%roh%%') DESC, left(code, 1) IN ('X', 'Y'), length(name)
            LIMIT 30""", [f"%{w}%" for w in woerter] + [woerter[0] + "%"]).fetchall()
        hinweis = ""
        if len(rows) < 5:
            vek = einbetten(q)
            if vek:
                da = {r[0] for r in rows}
                rows += [r for r in c.execute("""SELECT code, name, werte->>'ENERCC', werte->>'LACS' FROM bls
                    WHERE embedding IS NOT NULL ORDER BY embedding <=> %s::vector LIMIT 15""", (vek,)).fetchall()
                         if r[0] not in da]
            else:
                hinweis = "Ollama nicht erreichbar: nur Namenssuche"
    return jsonify(treffer=[dict(code=k, name=n, kcal=kc and round(float(kc)), laktose=la and float(la))
                            for k, n, kc, la in rows], hinweis=hinweis)

@app.post("/api/vorschlag/<int:vid>/bls")
def vorschlag_bls(vid):
    """Nährwert-Vorschlag korrigieren (BLS-Eintrag, Gramm je Einheit); schreibt vorschlaege.py."""
    schreibschutz()
    d = request.get_json(silent=True) or {}
    code = str(d.get("code") or "")
    if not re.fullmatch(r"[A-Z][0-9]{6}", code):
        return jsonify(ok=False, ausgabe="Kein gültiger BLS-Code.")
    argumente = []
    for e, g in (d.get("gramm") or {}).items():
        try:
            argumente.append(f"{str(e)[:30]}={float(g)}")
        except (TypeError, ValueError):
            return jsonify(ok=False, ausgabe=f"Gewicht für {e} ist keine Zahl.")
    code_r, aus, fehler = skript("vorschlaege.py", "bls", str(vid), code, *argumente)
    return jsonify(ok=code_r == 0, ausgabe=(aus + fehler).strip())

@app.get("/api/vorschlaege")
def vorschlaege():
    with db() as c:
        rows = c.execute("SELECT id, art, inhalt FROM vorschlag WHERE status = 'offen' ORDER BY id").fetchall()
    return jsonify(vorschlaege=[vorschlag_json(*r) for r in rows])

def skript(*argumente, timeout=120):
    r = subprocess.run([sys.executable, "-u", *argumente], cwd=WURZEL, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr

@app.post("/api/vorschlag/<int:vid>/<aktion>")
def vorschlag_entscheiden(vid, aktion):
    schreibschutz()
    if aktion not in ("ja", "nein"):
        abort(400)
    code, aus, fehler = skript("vorschlaege.py", aktion, str(vid))
    return jsonify(ok=code == 0 and "NICHT" not in aus and "nicht gefunden" not in aus,
                   ausgabe=(aus + fehler).strip())

rezept_sperre = threading.Lock()

@app.post("/api/rezept")
def rezept():
    """Rezept-Link einlesen: rezept_import.py legt einen Vorschlag an, in Grocy wird noch nichts geschrieben."""
    schreibschutz()
    url = str((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not re.match(r"^https?://\S+$", url) or len(url) > 2000:
        return jsonify(ok=False, ausgabe="Bitte einen vollständigen http(s)-Link angeben.")
    if not rezept_sperre.acquire(blocking=False):
        return jsonify(ok=False, ausgabe="Es wird gerade schon ein Rezept eingelesen."), 409
    try:
        code, aus, fehler = skript("rezept_import.py", url, timeout=1800)
    except subprocess.TimeoutExpired:
        return jsonify(ok=False, ausgabe="Zeitüberschreitung beim Modell.")
    finally:
        rezept_sperre.release()
    return jsonify(ok=code == 0, ausgabe=(aus + fehler).strip())

@app.get("/api/fristen")
def fristen():
    tage = str(max(1, min(365, int(request.args.get("tage", 30)))))
    zurueck = str(max(0, min(365, int(request.args.get("zurueck", 14)))))
    code, aus, fehler = skript("fristen.py", "--tage", tage, "--zurueck", zurueck)
    return jsonify(ok=code == 0, ausgabe=(aus + fehler).strip())

# ---------- Worker von Hand starten ----------
# Nur diese Skripte, nur mit diesen Optionen. Ihre Ausgabe enthält nur Zahlen.
TROCKEN, PROBE = {"trockenlauf": ["--trockenlauf"]}, {"probe10": ["--limit", "10"]}
KI = " Braucht das lokale Modell, der PC muss an sein."

def lauf_def(gruppe, titel, text, optionen=None, basis=(), braucht=(), befehl=None):
    return {"gruppe": gruppe, "titel": titel, "text": text, "optionen": optionen or {},
            "basis": list(basis), "braucht": list(braucht), "befehl": befehl}

# Reihenfolge wie im Nachtlauf. basis: feste Argumente wie im Nachtlauf, die Option "mit_neu" lässt sie weg.
# braucht: Ordner, die im Container der Oberfläche eingebunden sein müssen.
LAEUFE = {
    "ingest_paperless": lauf_def("Einlesen", "Paperless einlesen", "Dokumente, Tags, Absender und Typen aus Paperless."),
    "ingest_radicale": lauf_def("Einlesen", "Kontakte und Kalender einlesen", "Liest die Radicale-Dateien.",
                               braucht=["/radicale"]),
    "ingest_immich": lauf_def("Einlesen", "Immich einlesen", "Personen und Fototage der letzten 10 Jahre."),
    "ingest_mail": lauf_def("Einlesen", "Mails einlesen", "Neue Mails aus Gmail per IMAP, nur lesend.", TROCKEN),
    "ingest_gnucash": lauf_def("Einlesen", "GnuCash einlesen", "Buchungen aus der GnuCash-Kopie. Ausgabe nur Zahlen.",
                              TROCKEN, braucht=["/finanzen"]),
    "worker_vertraege": lauf_def("KI-Worker", "Verträge aus Buchungen ableiten",
                                "Prüft neue Buchungsgruppen. Ausgabe nur Zahlen." + KI, {**TROCKEN, **PROBE}),
    "worker_abschnitte": lauf_def("KI-Worker", "Abschnitte und Embeddings", "Macht neue Einträge durchsuchbar (bge-m3)."
                                 + KI, {"nochmal": ["--nochmal"]}),
    "worker_zusammenfassung": lauf_def("KI-Worker", "Zusammenfassungen", "Für Dokumente ohne Zusammenfassung." + KI, PROBE),
    "worker_felder": lauf_def("KI-Worker", "Feste Felder", "Art, Absender, Betrag, Nummern, Fristen." + KI,
                             {**PROBE, "mit_neu": []}, basis=["--ohne-tag", "Neu"]),
    "worker_tags": lauf_def("KI-Worker", "Tags einordnen", "Person, Vorgang oder Kategorie." + KI),
    "worker_paperless_tags": lauf_def("KI-Worker", "Tags für Paperless vorschlagen",
                                     "Wählt passende vorhandene Tags. Ergebnis sind Vorschläge, erst „Übernehmen“ "
                                     "schreibt nach Paperless." + KI, {**TROCKEN, **PROBE, "mit_neu": ["--mit-neu"]}),
    "worker_vertragsdokumente": lauf_def("KI-Worker", "Dokumente den Verträgen zuordnen",
                                        "Prüft neue Paare aus Vertrag und Dokument, trägt Treffer direkt ein." + KI,
                                        {**TROCKEN, **PROBE}),
    "worker_adressen": lauf_def("KI-Worker", "Mail-Adressen den Absendern zuordnen", "Ergebnis sind Vorschläge." + KI,
                               {**TROCKEN, **PROBE}),
    "worker_personen": lauf_def("KI-Worker", "Personen-Tags mit Immich abgleichen", "Ergebnis sind Vorschläge." + KI),
    "worker_kontakte": lauf_def("KI-Worker", "Immich-Personen mit Kontakten abgleichen", "Ergebnis sind Vorschläge." + KI,
                               PROBE),
    "verknuepfe": lauf_def("Verknüpfen und Abgleich", "Verknüpfen", "Baut alle berechneten Beziehungen neu.", TROCKEN),
    "sync_geburtstage": lauf_def("Verknüpfen und Abgleich", "Geburtstage Kontakt → Immich", "Ergebnis sind Vorschläge."),
    "sync_fotos": lauf_def("Verknüpfen und Abgleich", "Fotos Immich → Kontakt", "Ergebnis sind Vorschläge.",
                          braucht=["/radicale"]),
    "gesamtlauf": lauf_def("Gesamt", "Gesamtlauf", "Alle Schritte nacheinander wie im Nachtlauf, mit Vorschlägen und "
                          "Fristen am Ende. Dauert je nach Menge lange.", befehl=["bash", "nachtlauf.sh", "--im-container"]),
}
# Dieselbe Sperre wie nachtlauf.sh: nie zwei Läufe gleichzeitig
SPERRE = os.path.join(WURZEL, "logs", ".katalog-lauf.lock")
MAX_ZEILEN = 500
lauf = {"name": None}
lauf_sperre = threading.Lock()

def lauf_json():
    return {**lauf, "ausgabe": list(lauf.get("ausgabe") or [])}

FORTSCHRITT = re.compile(r"^@@fortschritt (\d+) (\d+)$")   # von fortschritt.py, nur Zahlen
SCHRITT = re.compile(r"^=== \d\d:\d\d:\d\d (.+)$")           # Schrittzeilen von nachtlauf.sh

def nachtlauf_schritte():
    text = open(os.path.join(WURZEL, "nachtlauf.sh"), encoding="utf-8").read()
    m = re.search(r'SCHRITTE="\s*\n(.*?)\n"', text, re.S)
    return (m.group(1).split() if m else []) + ["offene Vorschläge", "Fristen"]

def fortschritt_merken(fertig, gesamt, messung):
    """Restzeit aus dem Tempo seit der ersten Meldung dieses Schritts."""
    jetzt = time.monotonic()
    if not messung or messung["gesamt"] != gesamt or fertig < messung["fertig"]:
        messung.clear()
        messung.update(t0=jetzt, f0=fertig)
    messung.update(fertig=fertig, gesamt=gesamt)
    rest = None
    if fertig > messung["f0"]:
        rest = round((jetzt - messung["t0"]) / (fertig - messung["f0"]) * (gesamt - fertig))
    lauf["fortschritt"] = dict(fertig=fertig, gesamt=gesamt, rest_sek=rest)

def lauf_ausfuehren(befehl, fd, log):
    code = None
    schritte = nachtlauf_schritte() if befehl[:2] == ["bash", "nachtlauf.sh"] else None
    messung = {}
    try:
        with open(log, "w", encoding="utf-8") as f:
            proc = subprocess.Popen(befehl, cwd=WURZEL, text=True, env={**os.environ, "KATALOG_FORTSCHRITT": "1"},
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            for zeile in proc.stdout:
                z = zeile.rstrip("\n")
                m = FORTSCHRITT.match(z)
                if m:
                    fortschritt_merken(int(m.group(1)), int(m.group(2)), messung)
                    continue
                f.write(zeile)
                f.flush()
                lauf["ausgabe"].append(z)
                del lauf["ausgabe"][:-MAX_ZEILEN]
                m = SCHRITT.match(z)
                if schritte and m and m.group(1) in schritte:
                    lauf["schritt"] = dict(nr=schritte.index(m.group(1)) + 1, von=len(schritte), name=m.group(1))
                    lauf["fortschritt"] = None
                    messung.clear()
            code = proc.wait()
    except Exception as ex:
        lauf["ausgabe"].append(f"Start fehlgeschlagen: {type(ex).__name__}")
    finally:
        lauf["code"] = code
        lauf["ende"] = datetime.datetime.now().isoformat(timespec="seconds")
        lauf["laeuft"] = False
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

@app.get("/api/laeufe")
def laeufe():
    return jsonify(liste=[dict(name=n, gruppe=l["gruppe"], titel=l["titel"], text=l["text"],
                               optionen=list(l["optionen"]),
                               fehlt=[p for p in l["braucht"] if not os.path.isdir(p)])
                          for n, l in LAEUFE.items()], lauf=lauf_json())

@app.post("/api/lauf/<name>")
def lauf_starten(name):
    schreibschutz()
    if name not in LAEUFE:
        abort(404)
    l = LAEUFE[name]
    fehlt = [p for p in l["braucht"] if not os.path.isdir(p)]
    if fehlt:
        return jsonify(ok=False, ausgabe=f"Im Container der Oberfläche fehlt der Ordner {', '.join(fehlt)} "
                                         "(Mount in der Compose-Datei)."), 409
    gewaehlt = [o for o in (request.get_json(silent=True) or {}).get("optionen") or [] if o in l["optionen"]]
    argumente = ([] if "mit_neu" in gewaehlt else l["basis"]) + [a for o in gewaehlt for a in l["optionen"][o]]
    befehl = l["befehl"] or [sys.executable, "-u", f"{name}.py", *argumente]
    with lauf_sperre:
        if lauf.get("laeuft"):
            return jsonify(ok=False, ausgabe=f"Es läuft schon: {LAEUFE[lauf['name']]['titel']}"), 409
        os.makedirs(os.path.dirname(SPERRE), exist_ok=True)
        fd = os.open(SPERRE, os.O_RDONLY | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return jsonify(ok=False, ausgabe="Der Nachtlauf läuft gerade, bitte später nochmal."), 409
        jetzt = datetime.datetime.now()
        log = os.path.join(WURZEL, "logs", f"gui-{name}-{jetzt:%Y%m%d-%H%M%S}.log")
        lauf.clear()
        lauf.update(name=name, titel=LAEUFE[name]["titel"], optionen=gewaehlt, laeuft=True, code=None,
                    start=jetzt.isoformat(timespec="seconds"), ende=None, ausgabe=[],
                    log=os.path.relpath(log, WURZEL), fortschritt=None, schritt=None)
        threading.Thread(target=lauf_ausfuehren, args=(befehl, fd, log), daemon=True).start()
    return jsonify(ok=True, lauf=lauf_json())

@app.post("/api/frage")
def frage():
    schreibschutz()
    text = ((request.get_json(silent=True) or {}).get("frage") or "").strip()
    if not text:
        abort(400)
    if not frage_sperre.acquire(blocking=False):
        return jsonify(ok=False, fehler="Es läuft schon eine Frage, das Modell beantwortet eine nach der anderen."), 409
    try:
        code, aus, fehler = skript("frage.py", "--json", text, timeout=1200)
    except subprocess.TimeoutExpired:
        return jsonify(ok=False, fehler="Zeitüberschreitung: das Modell hat nicht rechtzeitig geantwortet."), 504
    finally:
        frage_sperre.release()
    if code != 0:
        return jsonify(ok=False, fehler=(fehler or aus).strip()[-1500:]), 502
    try:
        return jsonify(ok=True, **json.loads(aus.strip().splitlines()[-1]), hinweise=fehler.strip())
    except (ValueError, IndexError):
        return jsonify(ok=False, fehler="Unerwartete Ausgabe von frage.py: " + aus[-500:]), 502

if __name__ == "__main__":
    from waitress import serve
    print(f"Katalog-Oberfläche auf Port {PORT}")
    serve(app, host="0.0.0.0", port=PORT, threads=8)
