"""Ordnet Paperless-Dokumente den Verträgen aus GnuCash zu (Dokument --beleg--> Vertrag).

Rahmen: Kandidaten für einen Vertrag sind Dokumente, deren Absender oder Titel ein Wort mit Partner oder
Bezeichnung des Vertrags teilt, oder deren Nummern (Vertrags-, Kunden-, Versicherungsnummer aus
worker_felder.py) in den Buchungstexten des Vertrags vorkommen. Welche davon wirklich zu diesem Vertrag
gehören, entscheidet das lokale Modell. Die Entscheidungen stehen in der Tabelle vertrag_dokument, jedes
Paar Vertrag/Dokument wird nur einmal gefragt. Zuordnungen werden direkt eingetragen (Wunsch des Users),
verknuepfe.py baut die Beziehungen daraus jede Nacht neu.
Die Ausgabe enthält nur Zahlen, keine Namen oder Beträge.

Aufruf:
  python worker_vertragsdokumente.py                 neue Paare prüfen
  python worker_vertragsdokumente.py --trockenlauf   nur Kandidaten zählen
  python worker_vertragsdokumente.py --limit N       höchstens N Verträge fragen
  python worker_vertragsdokumente.py --neu-pruefen   alle Entscheidungen des Modells verwerfen und neu fragen
  python worker_vertragsdokumente.py --loesen DOKUMENT VERTRAG
                                                     falsche Zuordnung entfernen (Katalog-IDs), bleibt entfernt
"""
import os, re, sys, json, time, argparse, requests, psycopg
from fortschritt import melde

OLLAMA = os.environ["OLLAMA_URL"].rstrip("/")
MODELL = os.environ.get("VERTRAGSDOKUMENTE_MODELL", "gemma3:12b")
MAX_KANDIDATEN = 25
MAX_FEHLER_FOLGE = 3
# Wörter, die in Firmennamen und Titeln so oft vorkommen, dass sie nichts verbinden
LEER = {"gmbh", "und", "der", "die", "das", "von", "für", "mit", "the", "kg", "ohg", "mbh", "ltd", "inc",
        "online", "service", "deutschland", "germany", "bank", "versicherung", "vertrag", "rechnung",
        "beitrag", "abo", "monatlich", "jährlich", "vierteljährlich", "halbjährlich"}

ap = argparse.ArgumentParser()
ap.add_argument("--trockenlauf", action="store_true")
ap.add_argument("--limit", type=int, default=0)
ap.add_argument("--neu-pruefen", action="store_true")
ap.add_argument("--loesen", nargs=2, type=int, metavar=("DOKUMENT", "VERTRAG"))
args = ap.parse_args()

def woerter(s):
    return {w for w in re.findall(r"[a-zäöüß0-9]+", (s or "").lower()) if len(w) >= 3 and w not in LEER}

def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())

def frage_modell(v, kand):
    zahlungen = [z for z in (v["text"] or "").split("\n") if z.startswith("- ")][:3]
    zeilen = "\n".join(
        f"[{d['id']}] {d['datum'] or 'ohne Datum'} | Art: {d['art'] or '-'} | Absender: {d['absender'] or '-'}"
        f" | {d['titel']}" + (f" | Nummern: {d['nummern']}" if d["nummern"] else "")
        + (f"\n    {d['zusammenfassung'][:250]}" if d["zusammenfassung"] else "") for d in kand)
    f = v["felder"]
    prompt = (
        "Aus den Kontobuchungen eines Haushalts wurde dieser laufende Vertrag erkannt:\n"
        f"Bezeichnung: {v['titel']}\nPartner: {f.get('partner')}\nArt: {f.get('art')}\n"
        f"Intervall: {f.get('intervall')}, zuletzt {f.get('betrag')} Euro\n"
        f"Zahlungen von {f.get('seit')} bis {f.get('zuletzt')}, läuft noch: {f.get('aktiv')}\n"
        "Beispiele für Buchungstexte:\n" + "\n".join(zahlungen) +
        "\n\nUnten stehen Dokumente aus dem Archiv. Welche gehören zu genau diesem Vertrag? Dazu zählen "
        "Vertrag, Police, Antrag, Bestätigung, Beitrags- oder Preisänderung, Rechnung, Abrechnung, "
        "Kündigung und Schriftverkehr dazu. Ein Dokument desselben Partners zu einem anderen Vertrag "
        "(z. B. andere Versicherung, anderes Konto, anderer Zähler) gehört nicht dazu. Gib eine leere "
        "Liste, wenn keines sicher passt.\n\n"
        f"DOKUMENTE:\n{zeilen}\n\nBegründe zuerst kurz, dann entscheide.")
    schema = {"type": "object",
              "properties": {"begruendung": {"type": "string"},
                             "dokumente": {"type": "array",
                                           "items": {"type": "string", "enum": [str(d["id"]) for d in kand]}}},
              "required": ["begruendung", "dokumente"]}
    r = requests.post(f"{OLLAMA}/api/chat", json={
        "model": MODELL, "stream": False, "format": schema,
        "options": {"num_ctx": 8192, "temperature": 0},
        "messages": [{"role": "user", "content": prompt}]}, timeout=1800)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])

with psycopg.connect(os.environ["DB_DSN"], autocommit=True) as conn:
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS vertrag_dokument (
        vertrag text NOT NULL, dokument_id bigint NOT NULL REFERENCES eintrag(id) ON DELETE CASCADE,
        gehoert boolean NOT NULL, begruendung text, modell text, manuell boolean NOT NULL DEFAULT false,
        geprueft_am timestamptz DEFAULT now(), PRIMARY KEY (vertrag, dokument_id))""")

    if args.loesen:
        dok, vid = args.loesen
        r = cur.execute("SELECT quelle_id FROM eintrag WHERE id = %s AND quelle = 'gnucash' AND typ = 'vertrag'",
                        (vid,)).fetchone()
        if not r:
            sys.exit(f"Eintrag {vid} ist kein Vertrag.")
        cur.execute("""INSERT INTO vertrag_dokument (vertrag, dokument_id, gehoert, begruendung, manuell)
                       VALUES (%s, %s, false, 'von Hand gelöst', true)
                       ON CONFLICT (vertrag, dokument_id) DO UPDATE SET gehoert = false, manuell = true,
                           begruendung = 'von Hand gelöst', geprueft_am = now()""", (r[0], dok))
        n = cur.execute("DELETE FROM beziehung WHERE von_id = %s AND zu_id = %s AND art = 'beleg'",
                        (dok, vid)).rowcount
        print(f"Zuordnung gelöst ({n} Beziehung entfernt), wird nicht erneut gefragt.")
        sys.exit(0)

    if args.neu_pruefen and not args.trockenlauf:
        print(f"{cur.execute('DELETE FROM vertrag_dokument WHERE NOT manuell').rowcount} Entscheidungen verworfen")

    vertraege = [{"id": i, "qid": q, "titel": t, "text": x, "felder": f or {},
                  "woerter": woerter(t) | woerter((f or {}).get("partner")), "text_norm": norm(x)}
                 for i, q, t, x, f in cur.execute("""
                     SELECT id, quelle_id, titel, inhalt_auszug, felder FROM eintrag
                     WHERE quelle = 'gnucash' AND typ = 'vertrag'""").fetchall()]
    dokumente = []
    for i, t, z, tags, f, datum in cur.execute("""
            SELECT id, titel, zusammenfassung, tags, felder, zeitstempel::date FROM eintrag
            WHERE quelle = 'paperless' AND typ = 'dokument'""").fetchall():
        tags = tags or []
        absender = ", ".join(x[4:] for x in tags if x.startswith("von:"))
        nummern = [n for n in ((f or {}).get("nummern") or []) if isinstance(n, dict)]
        dokumente.append({"id": i, "titel": t or "", "zusammenfassung": z or "", "datum": datum,
                          "absender": absender, "art": ", ".join(x[4:] for x in tags if x.startswith("art:")),
                          "nummern": ", ".join(f"{n.get('bezeichnung')} {n.get('wert')}" for n in nummern),
                          "w_absender": woerter(absender), "w_titel": woerter(t),
                          "nummern_norm": {x for x in (norm(n.get("wert")) for n in nummern) if len(x) >= 5}})
    gefragt = set(cur.execute("SELECT vertrag, dokument_id FROM vertrag_dokument").fetchall())

    arbeit = []
    for v in vertraege:
        bewertet = []
        for d in dokumente:
            if (v["qid"], d["id"]) in gefragt:
                continue
            punkte = (2 * len(v["woerter"] & d["w_absender"]) + len(v["woerter"] & d["w_titel"])
                      + (5 if any(n in v["text_norm"] for n in d["nummern_norm"]) else 0))
            if punkte:
                bewertet.append((punkte, d["datum"] or "", d))
        bewertet.sort(key=lambda x: (x[0], str(x[1])), reverse=True)
        if bewertet:
            arbeit.append((v, [d for *_, d in bewertet[:MAX_KANDIDATEN]]))
    print(f"{len(vertraege)} Verträge, {len(dokumente)} Dokumente, "
          f"{len(arbeit)} Verträge mit ungeprüften Kandidaten ({sum(len(k) for _, k in arbeit)} Paare)")
    if args.trockenlauf or not arbeit:
        sys.exit(0)
    try:
        requests.get(OLLAMA, timeout=5)
    except requests.RequestException:
        print("Ollama nicht erreichbar, PC vermutlich aus. Abbruch ohne Änderung.")
        sys.exit(0)

    geprueft, zugeordnet, fehler_folge = 0, 0, 0
    if args.limit:
        arbeit = arbeit[:args.limit]
    for nr, (v, kand) in enumerate(arbeit):
        melde(nr, len(arbeit))
        e = None
        for versuch in (1, 2):
            try:
                e = frage_modell(v, kand)
                break
            except Exception as ex:
                # Nur Fehlerart und Statuscode ausgeben: die Meldung könnte Vertragsdaten enthalten
                code = getattr(getattr(ex, "response", None), "status_code", "")
                print(f"Fehler beim Modell ({type(ex).__name__} {code}), Versuch {versuch}")
                if isinstance(ex, (requests.ConnectionError, requests.Timeout)):
                    break
                time.sleep(30)
        if e is None:
            fehler_folge += 1
            if fehler_folge >= MAX_FEHLER_FOLGE:
                print(f"{fehler_folge} Fehler in Folge, Abbruch; der Rest folgt im nächsten Lauf.")
                break
            continue
        fehler_folge = 0
        wahl = {int(x) for x in e["dokumente"]}
        begr = f"{MODELL}: {e['begruendung']}"
        for d in kand:
            cur.execute("""INSERT INTO vertrag_dokument (vertrag, dokument_id, gehoert, begruendung, modell)
                           VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                        (v["qid"], d["id"], d["id"] in wahl, begr, MODELL))
            if d["id"] in wahl:
                cur.execute("""INSERT INTO beziehung (von_id, zu_id, art, ableitung, begruendung)
                               VALUES (%s, %s, 'beleg', true, %s) ON CONFLICT DO NOTHING""",
                            (d["id"], v["id"], begr))
        geprueft += 1
        zugeordnet += len(wahl)
print(f"{geprueft} Verträge geprüft, {zugeordnet} Dokumente zugeordnet")
