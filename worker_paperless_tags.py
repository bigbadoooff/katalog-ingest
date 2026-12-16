"""Schlägt für Paperless-Dokumente weitere Tags vor, ausgewählt vom lokalen Modell.

Rahmen: Angeboten werden nur Tags, die es in Paperless schon gibt (ohne Posteingangs-Tags), jeweils
mit ihrer Einordnung aus worker_tags.py und Beispieltiteln. Welche davon zu einem Dokument passen,
entscheidet das Modell. Pro Dokument entsteht höchstens ein Vorschlag "paperless_tags"; erst
"vorschlaege.py ja" bzw. "Übernehmen" in der Oberfläche fügt die Tags in Paperless hinzu (nur
hinzufügen, nie entfernen). Jedes Dokument wird einmal gefragt (Tabelle tag_pruefung).

Aufruf:
  python worker_paperless_tags.py                 neue Dokumente prüfen, Dokumente mit Tag "Neu" auslassen
  python worker_paperless_tags.py --mit-neu       auch Dokumente mit Tag "Neu" prüfen
  python worker_paperless_tags.py --trockenlauf   nur zählen
  python worker_paperless_tags.py --limit N       höchstens N Dokumente
  python worker_paperless_tags.py --neu-pruefen   alle Dokumente erneut fragen
"""
import os, sys, json, time, argparse, requests, psycopg
from fortschritt import melde
from psycopg.types.json import Jsonb

OLLAMA = os.environ["OLLAMA_URL"].rstrip("/")
URL = os.environ["PAPERLESS_URL"].rstrip("/")
H = {"Authorization": f"Token {os.environ['PAPERLESS_TOKEN']}"}
MODELL = os.environ.get("PAPERLESS_TAGS_MODELL", "gemma3:12b")
TAG_NEU = "Neu"
BEISPIELE, TEXT_ZEICHEN = 2, 2000
MAX_FEHLER_FOLGE = 3
KLASSE = {"person": "Person: nur wenn das Dokument diese Person betrifft",
          "vorgang": "Vorgang: nur wenn das Dokument zu genau diesem Vorgang gehört",
          "kategorie": "Kategorie"}

ap = argparse.ArgumentParser()
ap.add_argument("--trockenlauf", action="store_true")
ap.add_argument("--mit-neu", action="store_true")
ap.add_argument("--limit", type=int, default=0)
ap.add_argument("--neu-pruefen", action="store_true")
args = ap.parse_args()

def paperless_tags():
    url, out = f"{URL}/api/tags/?page_size=100", []
    while url:
        r = requests.get(url, headers=H, timeout=30)
        r.raise_for_status()
        d = r.json()
        out += d["results"]
        url = d["next"]
        if url and url.startswith("http://") and URL.startswith("http://localhost"):
            url = URL + url[url.index("/api/"):]
    return out

def frage_modell(dok, angebot):
    zeilen = "\n".join(f"- {t['name']} ({t['klasse']}){' – z. B. ' + ' / '.join(t['beispiele']) if t['beispiele'] else ''}"
                       for t in angebot)
    prompt = (
        "Ein privates Dokumentenarchiv ordnet Dokumente mit Tags. Prüfe, welche der unten aufgeführten Tags "
        "zusätzlich zu diesem Dokument passen. Nimm einen Tag nur, wenn er eindeutig zutrifft; ein Personen-Tag "
        "nur, wenn das Dokument diese Person betrifft. Eine leere Liste ist eine gute Antwort, wenn nichts "
        "sicher passt.\n\n"
        f"DOKUMENT\nTitel: {dok['titel']}\nDatum: {dok['datum'] or '-'}\nAbsender: {dok['absender'] or '-'}\n"
        f"Art: {dok['art'] or '-'}\nHat schon die Tags: {', '.join(dok['tags']) or 'keine'}\n"
        f"Zusammenfassung: {dok['zusammenfassung'] or '-'}\nText (Anfang):\n{dok['text'][:TEXT_ZEICHEN]}\n\n"
        f"MÖGLICHE TAGS (Name, Art, Beispiel-Dokumente):\n{zeilen}\n\nBegründe zuerst kurz, dann entscheide.")
    schema = {"type": "object",
              "properties": {"begruendung": {"type": "string"},
                             "tags": {"type": "array", "items": {"type": "string",
                                                                 "enum": [t["name"] for t in angebot]}}},
              "required": ["begruendung", "tags"]}
    r = requests.post(f"{OLLAMA}/api/chat", json={
        "model": MODELL, "stream": False, "format": schema,
        "options": {"num_ctx": 8192, "temperature": 0},
        "messages": [{"role": "user", "content": prompt}]}, timeout=1800)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])

with psycopg.connect(os.environ["DB_DSN"], autocommit=True) as conn:
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS tag_pruefung (
        dokument_id bigint PRIMARY KEY REFERENCES eintrag(id) ON DELETE CASCADE,
        tags text[], modell text, geprueft_am timestamptz DEFAULT now())""")
    if args.neu_pruefen and not args.trockenlauf:
        print(f"{cur.execute('DELETE FROM tag_pruefung').rowcount} Prüfungen verworfen")

    alle_tags = [t for t in paperless_tags() if not t.get("is_inbox_tag") and t["name"] != TAG_NEU]
    klassen = dict(cur.execute("SELECT tag, klasse FROM tag_klasse").fetchall())
    beispiele = {}
    for tag, titel in cur.execute("""
            SELECT t, titel FROM (
                SELECT u.t, e.titel, row_number() OVER (PARTITION BY u.t ORDER BY e.zeitstempel DESC NULLS LAST) AS nr
                FROM eintrag e CROSS JOIN LATERAL unnest(e.tags) AS u(t)
                WHERE e.quelle = 'paperless' AND e.typ = 'dokument') x
            WHERE nr <= %s""", (BEISPIELE,)).fetchall():
        beispiele.setdefault(tag, []).append((titel or "")[:60])
    tagliste = [{"name": t["name"], "klasse": KLASSE.get(klassen.get(t["name"]), "Kategorie"),
                 "beispiele": beispiele.get(t["name"], [])} for t in sorted(alle_tags, key=lambda t: t["name"].lower())]

    dokumente = []
    for eid, qid, titel, z, text, tags, datum in cur.execute("""
            SELECT e.id, e.quelle_id, e.titel, e.zusammenfassung, e.inhalt_auszug, e.tags, e.zeitstempel::date
            FROM eintrag e
            WHERE e.quelle = 'paperless' AND e.typ = 'dokument'
              AND NOT EXISTS (SELECT 1 FROM tag_pruefung p WHERE p.dokument_id = e.id)
            ORDER BY e.zeitstempel DESC NULLS LAST""").fetchall():
        tags = tags or []
        if TAG_NEU in tags and not args.mit_neu:
            continue
        dokumente.append({"id": eid, "paperless_id": int(qid), "titel": titel or "", "zusammenfassung": z or "",
                          "text": text or "", "datum": datum,
                          "absender": ", ".join(t[4:] for t in tags if t.startswith("von:")),
                          "art": ", ".join(t[4:] for t in tags if t.startswith("art:")),
                          "tags": [t for t in tags if not t.startswith(("von:", "art:"))]})
    print(f"{len(tagliste)} Tags in Paperless, {len(dokumente)} Dokumente noch nicht geprüft"
          + ("" if args.mit_neu else f" (ohne Tag {TAG_NEU})"))
    if args.trockenlauf or not dokumente or not tagliste:
        sys.exit(0)
    try:
        requests.get(OLLAMA, timeout=5)
    except requests.RequestException:
        print("Ollama nicht erreichbar, PC vermutlich aus. Abbruch ohne Änderung.")
        sys.exit(0)

    geprueft, vorschlaege, fehler_folge = 0, 0, 0
    if args.limit:
        dokumente = dokumente[:args.limit]
    for nr, dok in enumerate(dokumente):
        melde(nr, len(dokumente))
        angebot = [t for t in tagliste if t["name"] not in dok["tags"]]
        e = None
        for versuch in (1, 2):
            try:
                e = frage_modell(dok, angebot)
                break
            except Exception as ex:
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
        wahl = [t for t in dict.fromkeys(e["tags"]) if t not in dok["tags"]]
        cur.execute("INSERT INTO tag_pruefung (dokument_id, tags, modell) VALUES (%s, %s, %s) "
                    "ON CONFLICT (dokument_id) DO UPDATE SET tags = EXCLUDED.tags, modell = EXCLUDED.modell, "
                    "geprueft_am = now()", (dok["id"], wahl, MODELL))
        geprueft += 1
        print(f"{dok['titel'][:50]:<50} -> {', '.join(wahl) or 'nichts'}")
        if wahl:
            # Ein älterer, noch offener Vorschlag zum selben Dokument wird durch den neuen ersetzt
            cur.execute("""UPDATE vorschlag SET status = 'verworfen' WHERE art = 'paperless_tags'
                           AND status = 'offen' AND (inhalt->>'eintrag_id')::bigint = %s""", (dok["id"],))
            cur.execute("""INSERT INTO vorschlag (art, inhalt, quell_ids) VALUES ('paperless_tags', %s, %s)""",
                        (Jsonb({"paperless_id": dok["paperless_id"], "eintrag_id": dok["id"], "titel": dok["titel"],
                                "tags": wahl, "modell": MODELL, "begruendung": f"{MODELL}: {e['begruendung']}"}),
                         [dok["id"]]))
            vorschlaege += 1
print(f"{geprueft} Dokumente geprüft, {vorschlaege} neue Vorschläge "
      "(zum Prüfen: Reiter Vorschläge oder python vorschlaege.py)")
