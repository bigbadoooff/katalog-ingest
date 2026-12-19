"""Schlägt für jedes Grocy-Produkt einen BLS-Eintrag und das Gewicht je Einheit vor (Vorschlag
"grocy_naehrwert").

Rahmen: Die Vorauswahl (ähnlichste BLS-Namen per bge-m3 plus Namen, die mit dem Produktwort
beginnen) baut das Skript. Welcher Eintrag das eingekaufte Produkt beschreibt und wie viel 1 Stück,
1 EL … davon wiegt, entscheidet das lokale Modell, mit Begründung. "Übernehmen" speichert die
Zuordnung nur im Katalog (Tabelle grocy_produkt_bls); in Grocy wird hier nichts geschrieben.

Übersprungen werden Produkte, die schon zugeordnet sind oder einen Vorschlag haben (auch einen
verworfenen). Grocy wird nur gelesen.

Aufruf:  python bls_zuordnung.py [--trockenlauf] [--nur NAME]
"""
import os, re, sys, argparse, requests, psycopg
from rezept_import import frage, einbetten, GROCY

# feste Gewichte; alle anderen Einheiten schätzt das Modell je Produkt
FEST = {"g": 1, "kg": 1000, "pfund": 500}
# Nährstoffe, die der Vorschlag zur Kontrolle zeigt (EuroFIR-Codes aus bls_komponente)
KURZ = ["ENERCC", "PROT625", "FAT", "CHO", "FIBT", "LACS", "NACL"]

def grocy(objekt):
    r = requests.get(f"{GROCY}/objects/{objekt}", timeout=30)
    r.raise_for_status()
    return r.json()

def kern(name):
    return re.sub(r"\(.*?\)", "", name).strip() or name

# BLS-Codes X und Y sind zubereitete Gerichte (Zwiebelsuppe, Lasagnette …); Grocy-Produkte sind Zutaten
OHNE_GERICHTE = "left(code, 1) NOT IN ('X', 'Y')"

def fachbegriffe(produkte, kontext):
    """Schritt 1 (Modell): Unter welchen Bezeichnungen steht das Produkt in einer Nährwerttabelle?
    Grocy-Namen wie "Käse (gerieben)" oder "Lasagneblätter" sind dort "Gouda …" bzw. "Eierteigwaren roh";
    ohne diese Begriffe findet die Ähnlichkeitssuche sie nicht. Mehrere Produkte je Aufruf."""
    aus = []
    for s in range(0, len(produkte), 15):
        teil = produkte[s:s + 15]
        keys = [str(i + 1) for i in range(len(teil))]
        schema = {"type": "object", "required": keys, "properties": {k: {
            "type": "object", "required": ["begriffe"], "properties": {
                "begriffe": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 3}}}
            for k in keys}}
        zeilen = "\n".join(f"{k}. {p['name']}" + (f" (in Rezepten: {'; '.join(kontext[p['id']])})"
                                                  if kontext.get(p["id"]) else "") for k, p in zip(keys, teil))
        prompt = f"""Das sind Produkte aus einem Haushaltsvorrat. Nenne für jedes 1 bis 3 Bezeichnungen, unter denen
es in einer deutschen Nährwerttabelle (Bundeslebensmittelschlüssel) steht: sachlich, allgemein, im Zustand wie
eingekauft. Beispiele: Möhren -> „Karotte roh“; Spaghetti -> „Teigwaren eifrei, roh“; Bergkäse am Stück ->
„Bergkäse“, „Hartkäse“; Sahne -> „Schlagsahne 30 % Fett“; Putenbrust -> „Pute Brust, roh“.

{zeilen}"""
        antwort = frage(prompt, schema)
        aus += [[b.strip() for b in antwort.get(k, {}).get("begriffe", []) if b.strip()][:3] for k in keys]
    return aus

def kandidaten(cur, name, vektoren):
    """Ähnlichste BLS-Einträge zum Produktnamen und zu den Fachbegriffen, dazu Einträge, die das
    Produktwort enthalten."""
    aus = []
    for i, v in enumerate(vektoren):
        aus += cur.execute(f"SELECT code, name FROM bls WHERE embedding IS NOT NULL AND {OHNE_GERICHTE} "
                           "ORDER BY embedding <=> %s::vector LIMIT %s", (str(v), 8 if i == 0 else 6)).fetchall()
    for wort in kern(name).split()[:2]:
        stamm = re.sub(r"(en|n|e|s)$", "", wort) if len(wort) > 4 else wort
        # "roh" und kurze Namen zuerst: eingekauft wird meist das rohe, unverarbeitete Lebensmittel
        aus += cur.execute(f"SELECT code, name FROM bls WHERE name ILIKE %s AND {OHNE_GERICHTE} "
                           "ORDER BY (name ILIKE '%%roh%%') DESC, length(name) LIMIT 6",
                           ("%" + stamm + "%",)).fetchall()
    gesehen, liste = set(), []
    for c, n in aus:
        if c not in gesehen:
            gesehen.add(c)
            liste.append((c, n))
    return liste

def waehle(produkt, gruppe, kand, einheiten, kontext):
    optionen = ["KEIN"] + [f"{c} {n}" for c, n in kand]
    schema = {"type": "object", "required": ["begruendung", "bls", "gewicht_begruendung", "gramm"],
              "properties": {
                  "begruendung": {"type": "string"},
                  "bls": {"type": "string", "enum": optionen},
                  "gewicht_begruendung": {"type": "string"},
                  "gramm": {"type": "object", "required": einheiten,
                            "properties": {e: {"type": "number"} for e in einheiten}}}}
    liste = "\n".join(f"- {o}" for o in optionen[1:])
    zusatz = ("\nIn Rezepten steht dazu: " + "; ".join(kontext) + "\n") if kontext else ""
    prompt = f"""Ein Haushalt führt in Grocy das Produkt „{produkt}“{f' (Gruppe {gruppe})' if gruppe else ''}.
{zusatz}Wähle aus der Nährwertdatenbank (Bundeslebensmittelschlüssel) den Eintrag, der dieses Produkt so beschreibt,
wie man es einkauft und in Rezepten verwendet: bei Gemüse, Obst, Fleisch, Fisch meist die Variante „roh“,
bei Fertigprodukten (Nudeln, Brühe, Käse, Wurst) das Produkt selbst, ungekocht. Achte auf die Art des
Lebensmittels, nicht nur auf ähnliche Wörter: Käsekrainer ist Wurst, kein Käse; Tomatenmark ist keine Tomate.
Passt keiner wirklich, antworte KEIN.

Einträge:
{liste}

Schätze außerdem, wie viele Gramm EINE Einheit dieses Produkts wiegt, für diese Einheiten: {', '.join(einheiten)}.
Beispiele: 1 Stück Zwiebel ≈ 80 g, 1 EL Öl ≈ 10 g, 1 TL Salz ≈ 5 g, 1 Bund Petersilie ≈ 30 g, 1 Zehe Knoblauch ≈ 4 g,
1 ml Milch ≈ 1 g. „Stück“ und „Pack“ meinen bei loser Ware ein Stück (eine Zwiebel, ein Apfel), bei abgepackter
Ware die ganze übliche Packung im deutschen Supermarkt (Milch 1000 g, Butter 250 g, Nudeln 500 g, Joghurt 150 g).
Erst kurz begründen, dann wählen."""
    return frage(prompt, schema)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trockenlauf", action="store_true")
    ap.add_argument("--nur", help="nur Produkte, deren Name eins davon enthält (kommagetrennt)")
    args = ap.parse_args()
    try:
        requests.get(os.environ["OLLAMA_URL"], timeout=5)
    except requests.RequestException:
        sys.exit("Das lokale Modell ist nicht erreichbar (PC aus?).")
    from psycopg.types.json import Jsonb
    produkte = grocy("products")
    qus = {q["id"]: q["name"] for q in grocy("quantity_units")}
    gruppen = {g["id"]: g["name"] for g in grocy("product_groups")}
    rezept_einheiten, kontext = {}, {}
    for p in grocy("recipes_pos"):
        rezept_einheiten.setdefault(p["product_id"], set()).add(p["qu_id"])
        if p.get("note") and p["note"] not in kontext.setdefault(p["product_id"], []):
            kontext[p["product_id"]].append(p["note"])

    with psycopg.connect(os.environ["DB_DSN"], autocommit=True) as conn, conn.cursor() as cur:
        if not cur.execute("SELECT count(*) FROM bls WHERE embedding IS NOT NULL").fetchone()[0]:
            sys.exit("BLS fehlt oder hat keine Embeddings: erst bls_import.py")
        erledigt = {r[0] for r in cur.execute(
            "SELECT produkt_id FROM grocy_produkt_bls UNION "
            "SELECT (inhalt->>'produkt_id')::int FROM vorschlag WHERE art = 'grocy_naehrwert'")}
        namen = dict(cur.execute("SELECT code, name FROM bls_komponente WHERE code = ANY(%s)", (KURZ,)).fetchall())
        nur = [n.strip().casefold() for n in (args.nur or "").split(",") if n.strip()]
        offen = [p for p in produkte if p["id"] not in erledigt
                 and (not nur or any(n in p["name"].casefold() for n in nur))]
        if not offen:
            print("Alle Produkte sind zugeordnet oder haben einen Vorschlag.")
            return
        # gebündelt: Fachbegriffe (Modell), alle Embeddings, dann die Einzelfragen (Modell); sonst lädt
        # Ollama bei jedem Produkt beide Modelle neu
        begriffe = fachbegriffe(offen, kontext)
        texte = [[kern(p["name"])] + b for p, b in zip(offen, begriffe)]
        flach = [t for ts in texte for t in ts]
        vflach = []
        for s in range(0, len(flach), 64):
            vflach += einbetten(flach[s:s + 64])
        auswahl, pos = [], 0
        for p, ts in zip(offen, texte):
            auswahl.append(kandidaten(cur, p["name"], vflach[pos:pos + len(ts)]))
            pos += len(ts)
        neu = kein = 0
        for p, kand, fb in zip(offen, auswahl, begriffe):
            ids = {p["qu_id_stock"], p["qu_id_purchase"]} | rezept_einheiten.get(p["id"], set())
            einheiten = sorted({qus[i] for i in ids if i in qus and qus[i].casefold() not in FEST})
            w = waehle(p["name"], gruppen.get(p.get("product_group_id")), kand, einheiten,
                       kontext.get(p["id"], []))
            gramm = {e: round(float(w["gramm"].get(e) or 0), 1) for e in einheiten}
            if w["bls"] == "KEIN":
                kein += 1
                print(f"{p['name']}  [{' / '.join(fb)}]: kein passender BLS-Eintrag ({w['begruendung'][:150]})")
                continue
            code = w["bls"].split(" ", 1)[0]
            bname, werte = cur.execute("SELECT name, werte FROM bls WHERE code = %s", (code,)).fetchone()
            inhalt = {"produkt_id": p["id"], "produkt": p["name"], "bls_code": code, "bls_name": bname,
                      "begruendung": w["begruendung"].strip(), "gramm_je_einheit": gramm,
                      "gewicht_begruendung": w["gewicht_begruendung"].strip(),
                      "kurz": {namen.get(c, c): werte.get(c) for c in KURZ}, "modell": os.environ.get("REZEPT_MODELL", "gemma3:12b")}
            print(f"{p['name']}  [{' / '.join(fb)}]  →  {bname}  ({', '.join(f'1 {e} ≈ {g:g} g' for e, g in gramm.items()) or 'nur Gramm'})", flush=True)
            if not args.trockenlauf:
                cur.execute("INSERT INTO vorschlag (art, inhalt) VALUES ('grocy_naehrwert', %s)", (Jsonb(inhalt),))
                neu += 1
        print(f"\n{neu} Vorschläge angelegt, {kein} ohne passenden Eintrag"
              + (" (Trockenlauf: nichts angelegt)" if args.trockenlauf else ""))

if __name__ == "__main__":
    main()
