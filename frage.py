import os, sys, json, datetime, requests, psycopg

OLLAMA = os.environ["OLLAMA_URL"].rstrip("/")
MODELL = os.environ.get("FRAGE_MODELL", "gemma3:12b")
MAX_TREFFER = 6           # Textstellen aus der Suche
NEU_BAND = 0.08           # bei "neueste" ohne Volltexttreffer: Abstand zum besten Vektortreffer
KANDIDATEN = 40           # je Suchart, bevor die Ränge zusammengeführt werden
RRF_K = 60
MAX_VERWANDT = 6
MAX_PERSONEN = 3
MAX_FOTOTAGE = 8
MAX_PERSONEN_DOKUMENTE = 3
ART = {"dokument": "Dokument", "fototag": "Fototag", "person": "Person", "kontakt": "Kontakt", "mail": "Mail",
       "buchung": "Buchung", "vertrag": "Vertrag"}

args = sys.argv[1:]
DEBUG = "--debug" in args
JSON = "--json" in args   # Antwort und Quellen als JSON (für die Oberfläche)
frage = " ".join(a for a in args if a not in ("--debug", "--json"))
if not frage:
    sys.exit("Aufruf: python frage.py [--debug] Deine Frage")

# 1. Das Modell zerlegt die Frage: Suchbegriffe, Personen, Zeitraum, Sortierung.
DATUM = {"type": ["string", "null"], "description": "JJJJ-MM-TT"}
PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "suchbegriffe": {"type": "array", "items": {"type": "string"}},
        "personen": {"type": "array", "items": {"type": "string"}},
        "von": DATUM,
        "bis": DATUM,
        "jahre": {"type": "array", "items": {"type": "integer"}},
        "monate": {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 12}},
        "neueste_zuerst": {"type": "boolean"},
    },
    "required": ["suchbegriffe", "personen", "von", "bis", "jahre", "monate", "neueste_zuerst"],
}
LEER = {"suchbegriffe": [], "personen": [], "von": None, "bis": None, "jahre": [], "monate": [], "neueste_zuerst": False}

def tag(v):
    try:
        return datetime.date.fromisoformat((v or "").strip())
    except ValueError:
        return None

def plane(frage):
    prompt = (
        f"Heute ist der {datetime.date.today().isoformat()}. Bereite die folgende Frage für eine Suche "
        "in privaten Daten vor (Dokumente, Mails, Fototage, Kontakte). Gib zurück:\n"
        "- suchbegriffe: Wörter, Namen, Nummern oder Fachbegriffe aus der Frage, die wörtlich in einer "
        "passenden Stelle stehen könnten. Keine Fragewörter und Füllwörter.\n"
        "- personen: Namen der Personen, um die es in der Frage geht, so wie sie in der Frage stehen.\n"
        "- jahre: die Jahre, auf die sich die Frage bezieht (auch 'letztes Jahr' usw.), sonst leer.\n"
        "- monate: die Monatsnummern, falls die Frage Monate oder eine Jahreszeit nennt, sonst leer.\n"
        "- von, bis: nur für einen genauen Zeitraum mit Tagen (z. B. 'seit dem 3. März'), sonst null.\n"
        "- neueste_zuerst: true, wenn nach dem neuesten, letzten oder aktuellsten gefragt wird.\n\n"
        f"FRAGE: {frage}")
    try:
        r = requests.post(f"{OLLAMA}/api/chat", json={
            "model": MODELL, "stream": False, "format": PLAN_SCHEMA,
            "options": {"num_ctx": 2048, "temperature": 0},
            "messages": [{"role": "user", "content": prompt}]}, timeout=300)
        r.raise_for_status()
        p = {**LEER, **json.loads(r.json()["message"]["content"])}
    except (requests.RequestException, ValueError, KeyError) as e:
        print("Hinweis: Frage konnte nicht zerlegt werden, suche nur nach Ähnlichkeit.", e, file=sys.stderr)
        return dict(LEER)
    # Nur auf Form prüfen, nicht auf Inhalt
    p["suchbegriffe"] = [s.replace('"', " ").strip() for s in p["suchbegriffe"] if str(s).strip()]
    p["personen"] = [s.strip() for s in p["personen"] if str(s).strip()]
    p["von"], p["bis"] = tag(p["von"]), tag(p["bis"])
    if p["von"] and p["bis"] and p["bis"] < p["von"]:
        p["von"], p["bis"] = p["bis"], p["von"]
    p["monate"] = sorted({int(m) for m in p["monate"] if 1 <= int(m) <= 12})
    p["jahre"] = sorted({int(j) for j in p["jahre"] if 1900 <= int(j) <= 2100})
    p["neueste_zuerst"] = bool(p["neueste_zuerst"])
    return p

plan = plane(frage)
if DEBUG:
    print("PLAN:", {k: str(v) if isinstance(v, datetime.date) else v for k, v in plan.items()}, file=sys.stderr)

r = requests.post(f"{OLLAMA}/api/embed",
                  json={"model": "bge-m3", "input": frage}, timeout=120)
r.raise_for_status()
vek = str(r.json()["embeddings"][0])
NEU = plan["neueste_zuerst"]
# Volltext: jeder Begriff als Phrase, die Begriffe mit ODER verbunden
volltext = " or ".join(f'"{s}"' for s in plan["suchbegriffe"])

FILTER = """
    (%(von)s::date IS NULL OR e.zeitstempel >= %(von)s::date)
    AND (%(bis)s::date IS NULL OR e.zeitstempel < %(bis)s::date + 1)
    AND (cardinality(%(jahre)s::int[]) = 0 OR extract(year FROM e.zeitstempel)::int = ANY(%(jahre)s::int[]))
    AND (cardinality(%(monate)s::int[]) = 0 OR extract(month FROM e.zeitstempel)::int = ANY(%(monate)s::int[]))
"""
# 2. Ähnlichkeits- und Volltextsuche, Ränge per Reciprocal Rank Fusion zusammengeführt
SUCHE = f"""
    WITH vek AS (
        SELECT a.id, row_number() OVER (ORDER BY a.embedding <=> %(v)s::vector) AS rang,
               a.embedding <=> %(v)s::vector AS dist, false AS voll
        FROM abschnitt a JOIN eintrag e ON e.id = a.eintrag_id
        WHERE a.embedding IS NOT NULL AND {{filter}}
        ORDER BY a.embedding <=> %(v)s::vector LIMIT %(n)s
    ), voll AS (
        SELECT a.id, row_number() OVER (ORDER BY ts_rank_cd(a.tsv, q) DESC) AS rang,
               NULL::float8 AS dist, true AS voll
        FROM abschnitt a JOIN eintrag e ON e.id = a.eintrag_id,
             websearch_to_tsquery('german', %(q)s) q
        WHERE %(q)s <> '' AND a.tsv @@ q AND {{filter}}
        ORDER BY ts_rank_cd(a.tsv, q) DESC LIMIT %(n)s
    ), punkte AS (
        SELECT id, sum(1.0 / (%(k)s + rang)) AS score, count(*) AS arten,
               min(dist) AS dist, bool_or(voll) AS voll
        FROM (SELECT * FROM vek UNION ALL SELECT * FROM voll) x GROUP BY id
    )
    SELECT e.id, e.titel, e.zeitstempel::date, e.link, a.text, p.score, p.arten,
           row_number() OVER (PARTITION BY e.id ORDER BY p.score DESC) AS rn,
           max(p.score) OVER (PARTITION BY e.id) AS best,
           min(p.dist) OVER (PARTITION BY e.id) AS dist, bool_or(p.voll) OVER (PARTITION BY e.id) AS voll
    FROM punkte p JOIN abschnitt a ON a.id = p.id JOIN eintrag e ON e.id = a.eintrag_id
"""

def zeitfilter(p):
    return p["von"] is not None or p["bis"] is not None or bool(p["jahre"]) or bool(p["monate"])

with psycopg.connect(os.environ["DB_DSN"]) as conn:
    werte = {"v": vek, "q": volltext, "n": KANDIDATEN, "k": RRF_K, "von": plan["von"],
             "bis": plan["bis"], "jahre": plan["jahre"], "monate": plan["monate"]}
    treffer = conn.execute(SUCHE.format(filter=FILTER), werte).fetchall()
    if not treffer and zeitfilter(plan):
        print("Hinweis: im genannten Zeitraum nichts gefunden, suche ohne Zeitraum.", file=sys.stderr)
        treffer = conn.execute(SUCHE.format(filter="TRUE"), werte).fetchall()
    if DEBUG:
        for t in sorted(treffer, key=lambda t: -t[5])[:12]:
            print(f"  {t[5]:.4f} {'V+T' if t[6] == 2 else ' T ' if t[10] and t[6] == 1 else ' V '} [{t[0]}] {t[2] or ''} {t[1]}", file=sys.stderr)

    if NEU:
        # Kandidaten: alle Einträge mit Volltexttreffer, sonst die nahe am besten Vektortreffer.
        # Davon die neuesten zuerst; der neueste bekommt den vollen Text.
        # Bei mehreren Suchbegriffen zählen nur die Einträge, die die meisten davon enthalten.
        je = list({t[0]: t for t in treffer if t[7] == 1}.values())
        beste = [t for t in je if t[10]]
        if len(plan["suchbegriffe"]) > 1 and beste:
            anzahl = dict(conn.execute("""
                SELECT a.eintrag_id, count(DISTINCT w) FROM abschnitt a, unnest(%s::text[]) w
                WHERE a.eintrag_id = ANY(%s) AND a.tsv @@ websearch_to_tsquery('german', '"' || w || '"')
                GROUP BY a.eintrag_id
            """, (plan["suchbegriffe"], [t[0] for t in beste])).fetchall())
            meiste = max(anzahl.values(), default=0)
            beste = [t for t in beste if anzahl.get(t[0], 0) == meiste]
        if not beste and je:
            mind = min(t[9] for t in je if t[9] is not None)
            beste = [t for t in je if t[9] is not None and t[9] <= mind + NEU_BAND]
        beste.sort(key=lambda t: t[2] or datetime.date.min, reverse=True)
        rows = [t[:5] for t in beste[:3]]
        if rows:
            voll, zus = conn.execute("SELECT inhalt_auszug, zusammenfassung FROM eintrag WHERE id = %s",
                                     (rows[0][0],)).fetchone()
            voll = voll or ""
            rows[0] = (*rows[0][:4], f"ZUSAMMENFASSUNG: {zus or '-'}\nAUSZUG: " + voll[:800] + " [...] " + voll[-1500:])
    else:
        rows = [t[:5] for t in sorted((t for t in treffer if t[7] <= 2), key=lambda t: -t[5])[:MAX_TREFFER]]

    # Weitere Dokumente aus denselben Vorgängen wie die Treffer, als Zusammenfassung.
    # Nicht bei Fragen nach dem Neuesten, sonst verdrängen ältere Dokumente den Treffer.
    ids = list(dict.fromkeys(r[0] for r in rows))
    weitere = [] if NEU else [
        (i, t, d, l, z, f"WEITERE DOKUMENTE AUS DEM VORGANG {v} (nur Zusammenfassung)")
        for i, t, d, l, z, v in conn.execute("""
            SELECT DISTINCT ON (d.id) d.id, d.titel, d.zeitstempel::date, d.link,
                   d.zusammenfassung, k.titel
            FROM beziehung b1
            JOIN eintrag k ON k.id = b1.zu_id AND k.typ = 'vorgang'
            JOIN beziehung b2 ON b2.zu_id = k.id AND b2.art = 'gehoert_zu'
            JOIN eintrag d ON d.id = b2.von_id
            WHERE b1.art = 'gehoert_zu' AND b1.von_id = ANY(%s) AND d.id <> ALL(%s)
              AND d.zusammenfassung IS NOT NULL
            ORDER BY d.id LIMIT %s
        """, (ids, ids, MAX_VERWANDT)).fetchall()]

    # 3. Personen, die das Modell in der Frage erkannt hat: ihre Fototage im Zeitraum der Frage
    # (sortiert nach Nähe zur Frage) und die Dokumente, die sie betreffen
    personen = conn.execute("""
        SELECT p.id, p.titel, max(n.id) FROM eintrag p
        LEFT JOIN beziehung b ON b.von_id = p.id AND b.art = 'ist'
        LEFT JOIN eintrag n ON n.id = b.zu_id AND n.quelle = 'katalog' AND n.typ = 'person'
        WHERE p.quelle = 'immich' AND p.typ = 'person' GROUP BY p.id, p.titel
    """).fetchall()
    gefunden = []
    for name in (n.lower() for n in plan["personen"]):
        genau = [p for p in personen if p[1].lower() == name]
        teil = [p for p in personen if name in p[1].lower().split() or p[1].lower().startswith(name + " ")]
        gefunden += [p for p in (genau or teil) if p not in gefunden]
    schon = set(ids) | {w[0] for w in weitere}
    for pid, name, knoten in gefunden[:MAX_PERSONEN]:
        tage = conn.execute(f"""
            SELECT t.id, t.titel, t.zeitstempel::date, t.link, t.inhalt_auszug
            FROM beziehung b JOIN eintrag t ON t.id = b.von_id
            WHERE b.zu_id = %(p)s AND b.art = 'zeigt' AND {FILTER.replace("e.zeitstempel", "t.zeitstempel")}
            ORDER BY t.embedding <=> %(v)s::vector LIMIT %(n)s
        """, {**werte, "p": pid, "n": MAX_FOTOTAGE}).fetchall()
        doks = conn.execute("""
            SELECT d.id, d.titel, d.zeitstempel::date, d.link, d.zusammenfassung
            FROM beziehung b JOIN eintrag d ON d.id = b.von_id
            WHERE b.zu_id = %s AND b.art = 'betrifft'
            ORDER BY d.embedding <=> %s::vector LIMIT %s
        """, (knoten, vek, MAX_PERSONEN_DOKUMENTE)).fetchall() if knoten else []
        weitere += [(*x, f"FOTOTAGE MIT {name.upper()}") for x in tage if x[0] not in schon]
        weitere += [(*x, f"DOKUMENTE ZU {name.upper()} (nur Zusammenfassung)") for x in doks if x[0] not in schon]
        schon |= {x[0] for x in tage + doks}

    typen = dict(conn.execute("SELECT id, typ FROM eintrag WHERE id = ANY(%s)",
                              ([r[0] for r in rows] + [w[0] for w in weitere],)).fetchall())
def stelle(i, eid, t, d, x):
    return f"[{i}] {ART.get(typen.get(eid), 'Eintrag')}: {t}{f' | Datum: {d}' if d else ''}\n{x}"

kontext = "\n\n".join(stelle(i, eid, t, d, x if NEU else x[:900])
                     for i, (eid, t, d, l, x) in enumerate(rows, 1))
abschnitt = None
for i, (eid, t, d, l, x, ueber) in enumerate(weitere, len(rows) + 1):
    if ueber != abschnitt:
        kontext += f"\n\n{ueber}:"
        abschnitt = ueber
    kontext += "\n\n" + stelle(i, eid, t, d, (x or "-")[:600])

prompt = (
    "Du beantwortest Fragen zu privaten Daten: Dokumente, Mails, Fototage (je Tag Orte, Personen und "
    "Bildbeschreibungen) und Kontakte. Nutze ausschließlich die folgenden Textstellen. Steht die "
    "Antwort nicht darin, sag das ehrlich. Bei Fototagen fasse zusammen, was die Bildbeschreibungen "
    "zeigen, wo die Fotos entstanden sind und wer dabei war. Antworte kurz auf Deutsch und nenne "
    "die Nummer der Stelle, auf die du dich stützt.\n\n"
    + ("Gefragt ist nach dem Neuesten. Die Textstellen sind nach Datum sortiert, [1] ist die neueste.\n\n"
       if NEU else "") +
    f"TEXTSTELLEN:\n{kontext}\n\nFRAGE: {frage}")

a = requests.post(f"{OLLAMA}/api/chat", json={
    "model": MODELL, "stream": False,
    "options": {"num_ctx": 8192, "temperature": 0.2},
    "messages": [{"role": "user", "content": prompt}]}, timeout=900)
a.raise_for_status()
antwort = a.json()["message"]["content"]
quellen = {}
for i, (eid, t, d, l, _) in enumerate(rows, 1):
    quellen.setdefault(eid, [[], d, t, l])[0].append(i)
for i, (eid, t, d, l, _, _) in enumerate(weitere, len(rows) + 1):
    quellen.setdefault(eid, [[], d, t, l])[0].append(i)
if JSON:
    print(json.dumps({"antwort": antwort, "plan": {k: str(v) if isinstance(v, datetime.date) else v
                                                   for k, v in plan.items()},
                      "quellen": [{"id": eid, "nrs": nrs, "datum": str(d) if d else None, "titel": t,
                                   "link": l, "typ": typen.get(eid)}
                                  for eid, (nrs, d, t, l) in quellen.items()]}, ensure_ascii=False))
    sys.exit(0)
print(antwort)
print("\nQuellen:")
for nrs, d, t, l in quellen.values():
    print(f"[{','.join(map(str, nrs))}] {f'{d} ' if d else ''}{t}\n    {l}")
