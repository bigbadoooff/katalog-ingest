"""Ordnet Mail-Adressen den Absendern aus Paperless zu (z. B. rechnung@eberle-xyz.de -> Eberle).

Kandidaten sind Absender-Adressen, die ein Wort mit dem Namen des Absenders teilen (in Adresse oder
Anzeigename). Ob eine davon wirklich zu diesem Absender gehört, entscheidet das lokale Modell.
Treffer werden Vorschläge "Adresse --ist--> Absender", bestätigt mit vorschlaege.py oder in der
Oberfläche. Jedes Paar Adresse/Absender wird nur einmal gefragt; nicht gewählte Adressen werden als
verworfen festgehalten und kommen nicht wieder.

Aufruf:
  python worker_adressen.py --trockenlauf   Kandidaten zeigen, Modell nicht fragen
  python worker_adressen.py [--limit N]     höchstens N Absender prüfen
Braucht die Adress-Knoten aus verknuepfe.py.
"""
import os, re, sys, json, argparse, email.utils, requests, psycopg
from fortschritt import melde
from psycopg.types.json import Jsonb

OLLAMA = os.environ["OLLAMA_URL"].rstrip("/")
MODELL = os.environ.get("ADRESSEN_MODELL", "gemma3:12b")
PRUEFER = "worker_adressen"
MAX_KANDIDATEN = 25
# Wörter, die in Adressen und Firmennamen so oft vorkommen, dass sie nichts verbinden
LEER = {"med", "prof", "dipl", "praxis", "gmbh", "und", "der", "die", "das", "von", "für", "the",
        "gmail", "googlemail", "web", "gmx", "online", "yahoo", "hotmail", "outlook", "icloud", "live",
        "mail", "email", "mails", "info", "noreply", "reply", "service", "kontakt", "com", "net", "org",
        "news", "newsletter", "post", "team", "support", "kundenservice", "mailing", "www"}

ap = argparse.ArgumentParser()
ap.add_argument("--limit", type=int, default=0, help="höchstens so viele Absender prüfen (0 = alle)")
ap.add_argument("--trockenlauf", action="store_true", help="Kandidaten zeigen, Modell nicht fragen")
args = ap.parse_args()

def woerter(s):
    return {w for w in re.findall(r"[a-zäöüß0-9]+", (s or "").lower()) if len(w) >= 3 and w not in LEER}

def frage_modell(name, dokumente, kandidaten):
    zeilen = "\n".join(
        f"[{a['id']}] {a['adresse']} | Name: {', '.join(a['namen']) or '-'} | {a['anzahl']} Mails"
        f" | z. B.: {' / '.join(a['betreffs'])}" for a in kandidaten)
    prompt = (
        f"In einem Dokumentenarchiv gibt es den Absender \"{name}\". Dokumente von ihm:\n"
        + "\n".join(f"- {t}" for t in dokumente)
        + "\n\nUnten stehen E-Mail-Adressen aus dem Postfach mit Anzeigename, Anzahl Mails und Beispiel-Betreffs. "
        "Welche Adressen gehören zu genau diesem Absender, also derselben Firma, Behörde, Praxis oder Person? "
        "Ein anderes Unternehmen mit ähnlichem Namen gehört nicht dazu, ebenso wenig ein Shop, Portal oder "
        "Newsletter, der den Namen nur erwähnt. Gib eine leere Liste, wenn keine Adresse sicher passt.\n\n"
        f"ADRESSEN:\n{zeilen}\n\nBegründe zuerst kurz, dann entscheide.")
    schema = {"type": "object",
              "properties": {"begruendung": {"type": "string"},
                             "adressen": {"type": "array",
                                          "items": {"type": "string", "enum": [str(a["id"]) for a in kandidaten]}}},
              "required": ["begruendung", "adressen"]}
    r = requests.post(f"{OLLAMA}/api/chat", json={
        "model": MODELL, "stream": False, "format": schema,
        "options": {"num_ctx": 8192, "temperature": 0},
        "messages": [{"role": "user", "content": prompt}]}, timeout=1800)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])

if not args.trockenlauf:
    try:
        requests.get(OLLAMA, timeout=5)
    except requests.RequestException:
        print("Ollama nicht erreichbar, PC vermutlich aus. Abbruch ohne Änderung.")
        sys.exit(0)

with psycopg.connect(os.environ["DB_DSN"], autocommit=True) as conn:
    cur = conn.cursor()
    # Absender-Adressen mit Anzeigenamen und Beispiel-Betreffs
    adressen = []
    for aid, adr, anzahl, erste, betreffs in cur.execute("""
            SELECT a.id, a.titel, count(*),
                   array_agg(DISTINCT split_part(m.inhalt_auszug, E'\\n', 1)),
                   (array_agg(m.titel ORDER BY m.zeitstempel DESC NULLS LAST))[1:3]
            FROM eintrag a
            JOIN beziehung b ON b.zu_id = a.id AND b.art = 'von'
            JOIN eintrag m ON m.id = b.von_id AND m.typ = 'mail'
            WHERE a.typ = 'adresse'
              AND NOT EXISTS (SELECT 1 FROM beziehung x JOIN eintrag s ON s.id = x.zu_id
                              WHERE x.von_id = a.id AND x.art = 'ist' AND s.typ = 'absender')
            GROUP BY a.id, a.titel""").fetchall():
        namen = []
        for z in erste:
            for n, _ in email.utils.getaddresses([z.removeprefix("Von: ")]):
                if n and n not in namen:
                    namen.append(n)
        adressen.append({"id": aid, "adresse": adr, "anzahl": anzahl, "namen": namen[:3],
                         "betreffs": [b[:80] for b in betreffs if b],
                         "woerter": woerter(adr) | woerter(" ".join(namen))})
    gefragt = {(int(v), int(z)) for v, z in cur.execute("""
        SELECT inhalt->>'von', inhalt->>'zu' FROM vorschlag
        WHERE art = 'beziehung' AND inhalt->>'pruefer' = %s""", (PRUEFER,)).fetchall()}

    arbeit = []
    for sid, name in cur.execute("""
            SELECT id, titel FROM eintrag WHERE quelle = 'katalog' AND typ = 'absender' ORDER BY titel""").fetchall():
        w = woerter(name)
        kand = sorted((a for a in adressen if w & a["woerter"] and (a["id"], sid) not in gefragt),
                      key=lambda a: -a["anzahl"])[:MAX_KANDIDATEN]
        if kand:
            arbeit.append((sid, name, kand))
    print(f"{len(adressen)} Absender-Adressen ohne Zuordnung, {len(arbeit)} Absender mit Kandidaten")
    if args.limit:
        arbeit = arbeit[:args.limit]

    n = 0
    for nr, (sid, name, kand) in enumerate(arbeit):
        melde(nr, len(arbeit))
        if args.trockenlauf:
            print(f"{name}: " + ", ".join(f"{a['adresse']} ({a['anzahl']})" for a in kand))
            continue
        dokumente = [t for (t,) in cur.execute("""
            SELECT d.titel FROM beziehung b JOIN eintrag d ON d.id = b.von_id
            WHERE b.zu_id = %s AND b.art = 'von' AND d.typ = 'dokument'
            ORDER BY d.zeitstempel DESC NULLS LAST LIMIT 5""", (sid,)).fetchall()]
        try:
            e = frage_modell(name, dokumente, kand)
        except Exception as ex:
            print("Fehler bei", name, ":", ex)
            break
        wahl = {int(x) for x in e["adressen"]}
        print(f"{name:<28} -> {', '.join(a['adresse'] for a in kand if a['id'] in wahl) or 'keine'}"
              f"   ({e['begruendung'][:160]})")
        # Auch nicht gewählte Adressen festhalten (verworfen), damit das Paar nicht erneut gefragt wird
        for a in kand:
            cur.execute("""
                INSERT INTO vorschlag (art, inhalt, quell_ids, status) VALUES ('beziehung', %s, %s, %s)
            """, (Jsonb({"von": a["id"], "zu": sid, "art": "ist", "pruefer": PRUEFER, "modell": MODELL,
                         "begruendung": f"{MODELL}: {e['begruendung']}",
                         "von_titel": a["adresse"], "zu_titel": name}),
                  [a["id"], sid], "offen" if a["id"] in wahl else "verworfen"))
        n += len(wahl)
print(f"{n} neue Vorschläge, zum Prüfen: python vorschlaege.py oder in der Oberfläche")
