"""Leitet aus den GnuCash-Buchungen im Katalog Verträge ab (typ 'vertrag').

Rahmen: Buchungen mit demselben Gegenkonto und derselben Beschreibung (ohne Ziffern und Satzzeichen) bilden
eine Gruppe. Gruppen mit mindestens 3 Buchungen in 3 verschiedenen Monaten sind Kandidaten.
Ob ein Kandidat ein Vertrag ist, wie er heißt, mit wem er besteht, welche Art und welches Intervall,
entscheidet das lokale Modell. Jede Gruppe wird nur einmal gefragt (Tabelle vertrag_pruefung);
Zahlen wie letzte Zahlung und Anzahl werden bei jedem Lauf neu berechnet, auch wenn der PC aus ist.
Die Ausgabe enthält nur Zahlen, keine Namen oder Beträge.

Aufruf:
  python worker_vertraege.py                 neue Kandidaten prüfen und Verträge aktualisieren
  python worker_vertraege.py --trockenlauf   nur Kandidaten zählen
  python worker_vertraege.py --limit N       höchstens N Kandidaten fragen
  python worker_vertraege.py --neu-pruefen   alle Entscheidungen verwerfen und neu fragen
"""
import os, re, sys, json, time, hashlib, argparse, statistics, datetime, requests, psycopg
from fortschritt import melde
from psycopg.types.json import Jsonb

OLLAMA = os.environ["OLLAMA_URL"].rstrip("/")
MODELL = os.environ.get("VERTRAEGE_MODELL", "gemma3:12b")
MIN_BUCHUNGEN, MIN_MONATE, ZEIGEN = 3, 3, 12
MAX_FEHLER_FOLGE = 3
ARTEN = ["Versicherung", "Energie und Wasser", "Telefon und Internet", "Abo und Mitgliedschaft",
         "Miete und Wohnen", "Kredit und Finanzierung", "Sparen und Anlage", "Steuern und Abgaben",
         "Gehalt und Einkommen", "Sonstiges"]
INTERVALLE = {"monatlich": 31, "vierteljährlich": 92, "halbjährlich": 183, "jährlich": 366, "unregelmäßig": None}

p = argparse.ArgumentParser()
p.add_argument("--trockenlauf", action="store_true")
p.add_argument("--limit", type=int, default=0)
p.add_argument("--neu-pruefen", action="store_true")
args = p.parse_args()

def gruppe(meta):
    text = re.sub(r"[^a-zäöüß]+", " ", (meta.get("beschreibung") or "").lower())
    worte = [w for w in text.split() if len(w) >= 2][:6]
    return f"{meta['gegenkonto']}|{' '.join(worte)}"

def betrag(x):
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

def frage_modell(konto, stat, liste):
    prompt = (
        "Unten stehen wiederkehrende Buchungen aus einer privaten Haushaltsbuchhaltung (GnuCash), alle mit demselben "
        "Gegenkonto und ähnlicher Beschreibung. Entscheide, ob sie zu einem laufenden Vertrag gehören, also einer "
        "regelmäßigen Zahlung auf Grund einer Vereinbarung (z. B. Versicherung, Strom, Handy, Abo, Mitgliedschaft, "
        "Miete, Kredit, Sparplan, Gehalt). Wiederholte Einkäufe beim selben Händler (Supermarkt, Tankstelle, "
        "Versandhandel) sind kein Vertrag. Gib dem Vertrag eine kurze Bezeichnung und nenne den Vertragspartner, "
        "so wie er aus den Beschreibungen hervorgeht.\n\n"
        f"GEGENKONTO: {konto}\n"
        f"ANZAHL: {stat['anzahl']} Buchungen von {stat['erste']} bis {stat['letzte']}, "
        f"üblicher Abstand {stat['abstand']} Tage\n"
        "BUCHUNGEN (neueste zuerst; positiver Betrag = Ausgabe, negativer = Einnahme):\n"
        + "\n".join(f"- {d}: {betrag(b)} | {t}" for d, b, t in liste)
        + "\n\nBegründe zuerst kurz, dann entscheide.")
    schema = {"type": "object",
              "properties": {"begruendung": {"type": "string"}, "ist_vertrag": {"type": "boolean"},
                             "bezeichnung": {"type": "string"}, "partner": {"type": "string"},
                             "art": {"type": "string", "enum": ARTEN},
                             "intervall": {"type": "string", "enum": list(INTERVALLE)}},
              "required": ["begruendung", "ist_vertrag", "bezeichnung", "partner", "art", "intervall"]}
    r = requests.post(f"{OLLAMA}/api/chat", json={
        "model": MODELL, "stream": False, "format": schema,
        "options": {"num_ctx": 8192, "temperature": 0},
        "messages": [{"role": "user", "content": prompt}]}, timeout=1800)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])

with psycopg.connect(os.environ["DB_DSN"], autocommit=True) as conn:
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS vertrag_pruefung (
        gruppe text PRIMARY KEY, ergebnis jsonb NOT NULL, modell text, geprueft_am timestamptz DEFAULT now())""")
    if args.neu_pruefen and not args.trockenlauf:
        print(f"{cur.execute('DELETE FROM vertrag_pruefung').rowcount} Entscheidungen verworfen")

    gruppen = {}
    for qid, datum, meta in cur.execute("""
            SELECT quelle_id, zeitstempel::date, meta FROM eintrag
            WHERE quelle = 'gnucash' AND typ = 'buchung' AND meta->>'gegenkonto' IS NOT NULL""").fetchall():
        gruppen.setdefault(gruppe(meta), []).append((datum, meta["betrag"], meta.get("beschreibung") or "", qid))
    if not gruppen:
        print("Keine Buchungen im Katalog (ingest_gnucash.py zuerst).")
        sys.exit(0)
    stichtag = max(d for g in gruppen.values() for d, *_ in g)   # Stand der Datei, nicht heute

    kandidaten = {}
    for key, liste in gruppen.items():
        liste.sort(reverse=True)
        if len(liste) < MIN_BUCHUNGEN or len({(d.year, d.month) for d, *_ in liste}) < MIN_MONATE:
            continue
        tage = [(a[0] - b[0]).days for a, b in zip(liste, liste[1:])]
        kandidaten[key] = (liste, {"anzahl": len(liste), "erste": liste[-1][0], "letzte": liste[0][0],
                                   "abstand": round(statistics.median(tage)) if tage else 0})
    entschieden = dict(cur.execute("SELECT gruppe, ergebnis FROM vertrag_pruefung").fetchall())
    offen = [k for k in kandidaten if k not in entschieden]
    print(f"{len(gruppen)} Gruppen, {len(kandidaten)} Kandidaten, davon {len(offen)} noch nicht geprüft")
    if args.trockenlauf:
        sys.exit(0)

    gefragt, fehler_folge = 0, 0
    if offen:
        try:
            requests.get(OLLAMA, timeout=5)
            erreichbar = True
        except requests.RequestException:
            print("Ollama nicht erreichbar, PC vermutlich aus: nur bekannte Verträge aktualisieren.")
            erreichbar = False
        liste_offen = (offen[:args.limit] if args.limit else offen) if erreichbar else []
        for nr, key in enumerate(liste_offen):
            melde(nr, len(liste_offen))
            liste, stat = kandidaten[key]
            e = None
            for versuch in (1, 2):
                try:
                    e = frage_modell(key.split("|")[0], stat, [(d, b, t) for d, b, t, _ in liste[:ZEIGEN]])
                    break
                except Exception as ex:
                    # Nur Fehlerart und Statuscode ausgeben: die Meldung könnte Buchungstext enthalten
                    code = getattr(getattr(ex, "response", None), "status_code", "")
                    print(f"Fehler beim Modell ({type(ex).__name__} {code}), Versuch {versuch}")
                    if isinstance(ex, (requests.ConnectionError, requests.Timeout)):
                        break
                    time.sleep(30)   # z. B. 500: Ollama-Prozess abgestürzt, lädt das Modell neu
            if e is None:
                fehler_folge += 1
                if fehler_folge >= MAX_FEHLER_FOLGE:
                    print(f"{fehler_folge} Fehler in Folge, Abbruch; der Rest folgt im nächsten Lauf.")
                    break
                continue
            fehler_folge = 0
            cur.execute("INSERT INTO vertrag_pruefung (gruppe, ergebnis, modell) VALUES (%s, %s, %s)",
                        (key, Jsonb(e), MODELL))
            entschieden[key] = e
            gefragt += 1

    # Verträge anlegen oder aktualisieren; Zahlen kommen immer frisch aus den Buchungen
    aktuell, geaendert = [], 0
    for key, (liste, stat) in kandidaten.items():
        e = entschieden.get(key)
        if not e or not e.get("ist_vertrag"):
            continue
        qid = "vertrag:" + hashlib.sha1(key.encode()).hexdigest()[:16]
        aktuell.append(qid)
        soll = INTERVALLE.get(e["intervall"]) or stat["abstand"] or 31
        aktiv = (stichtag - stat["letzte"]).days <= 2 * soll
        letzter = liste[0][1]
        jahr = sum(b for d, b, *_ in liste if (stichtag - d).days < 365)
        konto = key.split("|")[0]
        titel = e["bezeichnung"] if e["partner"].lower() in e["bezeichnung"].lower() \
            else f"{e['bezeichnung']} ({e['partner']})"
        text = (f"Vertrag: {e['bezeichnung']}\nPartner: {e['partner']}\nArt: {e['art']}\n"
                f"Intervall: {e['intervall']}, letzte Zahlung {betrag(letzter)} am {stat['letzte']}\n"
                f"In den Buchungen seit {stat['erste']}, {stat['anzahl']} Zahlungen, "
                f"{'läuft' if aktiv else 'vermutlich beendet'}\nKonto: {konto}\n"
                f"Summe der letzten 12 Monate: {betrag(jahr)}\nZahlungen:\n"
                + "\n".join(f"- {d}: {betrag(b)} | {t}" for d, b, t, _ in liste))
        felder = {"art": e["art"], "partner": e["partner"], "intervall": e["intervall"], "betrag": letzter,
                  "seit": str(stat["erste"]), "zuletzt": str(stat["letzte"]), "anzahl": stat["anzahl"],
                  "aktiv": "ja" if aktiv else "nein", "summe_12_monate": round(jahr, 2), "konto": konto}
        geaendert += cur.execute("""
            INSERT INTO eintrag (quelle, quelle_id, typ, titel, inhalt_auszug, zeitstempel, felder, meta)
            VALUES ('gnucash', %s, 'vertrag', %s, %s, %s, %s, %s)
            ON CONFLICT (quelle, quelle_id) DO UPDATE SET
                titel = EXCLUDED.titel, inhalt_auszug = EXCLUDED.inhalt_auszug, zeitstempel = EXCLUDED.zeitstempel,
                felder = EXCLUDED.felder, meta = EXCLUDED.meta, status = 'neu', geaendert_am = now()
            WHERE eintrag.inhalt_auszug IS DISTINCT FROM EXCLUDED.inhalt_auszug
               OR eintrag.felder IS DISTINCT FROM EXCLUDED.felder
        """, (qid, titel[:300], text, stat["letzte"], Jsonb(felder),
              Jsonb({"gruppe": key, "buchungen": [q for *_, q in liste]}))).rowcount
    weg = cur.execute("DELETE FROM eintrag WHERE quelle = 'gnucash' AND typ = 'vertrag' AND quelle_id <> ALL(%s)",
                      (aktuell,)).rowcount
print(f"{gefragt} Kandidaten geprüft, {len(aktuell)} Verträge ({geaendert} neu oder geändert, {weg} entfernt)")
