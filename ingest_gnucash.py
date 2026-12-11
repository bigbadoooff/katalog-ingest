"""Liest eine GnuCash-Datei in den Katalog, nur lesend: jede Buchung wird ein Eintrag (typ 'buchung').

Die Datei ist eine Kopie, die der Architekt in ~/finanzen/ auf jarvis ablegt (im Container /finanzen, nur lesend
eingebunden). Erkannt werden beide Speicherformate von GnuCash: XML (gepackt oder nicht) und SQLite.
Vorlagen geplanter Buchungen zählen nicht. Was in der Datei nicht mehr steht, verschwindet auch aus dem Katalog.
Die Ausgabe enthält nur Zahlen, keine Namen oder Beträge.

Aufruf:
  python ingest_gnucash.py                 Datei aus GNUCASH_DATEI oder die einzige *.gnucash in /finanzen
  python ingest_gnucash.py --trockenlauf   nur lesen und zählen, nichts schreiben
"""
import os, re, sys, glob, gzip, sqlite3, argparse, xml.etree.ElementTree as ET
from fractions import Fraction
import psycopg
from psycopg.types.json import Jsonb

ORDNER = "/finanzen"
# Eigene Zahlungskonten; die Gegenbuchung auf ein anderes Konto sagt, wofür das Geld war
ZAHLUNGSKONTEN = {"BANK", "CASH", "CREDIT"}

p = argparse.ArgumentParser()
p.add_argument("--trockenlauf", action="store_true", help="nur lesen und zählen, nichts schreiben")
args = p.parse_args()

def finde_datei():
    if os.environ.get("GNUCASH_DATEI"):
        return os.environ["GNUCASH_DATEI"]
    # GnuCash legt neben der Datei Sicherungen wie name.gnucash.20241231120000.gnucash an: die nicht
    kandidaten = [f for f in glob.glob(os.path.join(ORDNER, "*.gnucash"))
                  if not re.search(r"\.\d{14}\.gnucash$", f)]
    if not kandidaten:
        print(f"Keine GnuCash-Datei in {ORDNER}, Buchungen werden übersprungen.")
        sys.exit(0)
    if len(kandidaten) > 1:
        sys.exit(f"Mehr als eine GnuCash-Datei in {ORDNER} ({len(kandidaten)}), bitte nur eine ablegen "
                 "oder GNUCASH_DATEI setzen.")
    return kandidaten[0]

def bruch(s):
    """GnuCash speichert Beträge als Bruch, z. B. -4599/100."""
    z, _, n = (s or "0").partition("/")
    return Fraction(int(z), int(n or 1))

def pfade(konten, wurzel):
    """Voller Kontoname (Aufwendungen:Versicherung:Haftpflicht) für alle Konten unter der Wurzel."""
    kinder = {}
    for gid, (name, typ, eltern) in konten.items():
        kinder.setdefault(eltern, []).append(gid)
    out, offen = {}, [(k, "") for k in kinder.get(wurzel, [])]
    while offen:
        gid, vorn = offen.pop()
        name, typ, _ = konten[gid]
        out[gid] = (f"{vorn}:{name}" if vorn else name, typ)
        offen += [(k, out[gid][0]) for k in kinder.get(gid, [])]
    return out

def lies_xml(roh):
    wurzel_el = ET.fromstring(roh)
    ns = {"gnc": "http://www.gnucash.org/XML/gnc", "act": "http://www.gnucash.org/XML/act",
          "trn": "http://www.gnucash.org/XML/trn", "ts": "http://www.gnucash.org/XML/ts",
          "split": "http://www.gnucash.org/XML/split", "cmdty": "http://www.gnucash.org/XML/cmdty"}
    buch = wurzel_el.find("gnc:book", ns)
    if buch is None:
        sys.exit("XML ohne gnc:book, keine GnuCash-Datei?")
    konten, wurzel = {}, None
    # nur direkte Kinder des Buchs: Vorlagen geplanter Buchungen stehen in gnc:template-transactions
    for a in buch.findall("gnc:account", ns):
        gid, typ = a.findtext("act:id", "", ns), a.findtext("act:type", "", ns)
        if typ == "ROOT":
            wurzel = gid
        konten[gid] = (a.findtext("act:name", "", ns), typ, a.findtext("act:parent", None, ns))
    buchungen = []
    for t in buch.findall("gnc:transaction", ns):
        teile = [(s.findtext("split:account", "", ns), bruch(s.findtext("split:value", "0", ns)),
                  s.findtext("split:memo", "", ns)) for s in t.findall("trn:splits/trn:split", ns)]
        buchungen.append({"id": t.findtext("trn:id", "", ns),
                          "datum": t.findtext("trn:date-posted/ts:date", "", ns)[:10],
                          "beschreibung": t.findtext("trn:description", "", ns),
                          "nummer": t.findtext("trn:num", "", ns),
                          "waehrung": t.findtext("trn:currency/cmdty:id", "", ns),
                          "teile": teile})
    return konten, wurzel, buchungen

def lies_sqlite(pfad):
    # immutable: liest auch von einer nur lesend eingebundenen Datei, legt keine Sperr- oder Journaldatei an
    db = sqlite3.connect(f"file:{pfad}?mode=ro&immutable=1", uri=True)
    wurzel = db.execute("SELECT root_account_guid FROM books").fetchone()[0]
    konten = {g: (n, t, e) for g, n, t, e in
              db.execute("SELECT guid, name, account_type, parent_guid FROM accounts")}
    waehrung = dict(db.execute("SELECT guid, mnemonic FROM commodities"))
    teile = {}
    for tx, konto, wz, wn, memo in db.execute(
            "SELECT tx_guid, account_guid, value_num, value_denom, memo FROM splits"):
        teile.setdefault(tx, []).append((konto, Fraction(wz, wn or 1), memo or ""))
    buchungen = []
    for g, cur_g, num, datum, text in db.execute(
            "SELECT guid, currency_guid, num, post_date, description FROM transactions"):
        ziffern = re.sub(r"\D", "", str(datum or ""))
        buchungen.append({"id": g, "datum": f"{ziffern[:4]}-{ziffern[4:6]}-{ziffern[6:8]}" if len(ziffern) >= 8 else "",
                          "beschreibung": text or "", "nummer": num or "", "waehrung": waehrung.get(cur_g, ""),
                          "teile": teile.get(g, [])})
    db.close()
    return konten, wurzel, buchungen

def betrag(x):
    return f"{float(x):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

datei = finde_datei()
with open(datei, "rb") as f:
    kopf = f.read(16)
if kopf.startswith(b"SQLite format 3"):
    konten, wurzel, roh = lies_sqlite(datei)
else:
    with (gzip.open(datei, "rb") if kopf.startswith(b"\x1f\x8b") else open(datei, "rb")) as f:
        konten, wurzel, roh = lies_xml(f.read())
pfad = pfade(konten, wurzel)

eintraege = []
for b in roh:
    # Nur Teile auf Konten des Buchs; Buchungen ohne solche Teile sind Vorlagen
    teile = [(pfad[k][0], pfad[k][1], w, m) for k, w, m in b["teile"] if k in pfad]
    if not teile or not b["id"] or not b["datum"]:
        continue
    # Das Gegenkonto mit dem größten Betrag, das kein eigenes Zahlungskonto ist (Ausgabe, Einnahme, Kredit, Depot)
    gegen = sorted((t for t in teile if t[1] not in ZAHLUNGSKONTEN), key=lambda t: -abs(t[2]))
    w = f" {b['waehrung']}" if b["waehrung"] else ""
    text = (f"Buchung vom {b['datum']}: {b['beschreibung'] or '(ohne Beschreibung)'}\n"
            + (f"Nummer: {b['nummer']}\n" if b["nummer"] else "")
            + "\n".join(f"- {k}: {betrag(v)}{w}" + (f" ({m})" if m else "") for k, _, v, m in teile))
    eintraege.append((b["id"], (b["beschreibung"] or "(ohne Beschreibung)")[:300], text, b["datum"], Jsonb({
        "beschreibung": b["beschreibung"], "waehrung": b["waehrung"],
        "gegenkonto": gegen[0][0] if gegen else None, "gegenkonto_typ": gegen[0][1] if gegen else None,
        "betrag": float(gegen[0][2]) if gegen else None,
        "teile": [{"konto": k, "typ": t, "wert": float(v), "memo": m} for k, t, v, m in teile]})))

print(f"{len(eintraege)} Buchungen gelesen")
if args.trockenlauf or not eintraege:
    if not eintraege:
        print("Keine Buchungen gefunden, Katalog bleibt unverändert.")
    sys.exit(0)

with psycopg.connect(os.environ["DB_DSN"]) as conn, conn.cursor() as cur:
    neu_oder_geaendert = 0
    for qid, titel, text, datum, meta in eintraege:
        neu_oder_geaendert += cur.execute("""
            INSERT INTO eintrag (quelle, quelle_id, typ, titel, inhalt_auszug, zeitstempel, meta)
            VALUES ('gnucash', %s, 'buchung', %s, %s, %s, %s)
            ON CONFLICT (quelle, quelle_id) DO UPDATE SET
                titel = EXCLUDED.titel, inhalt_auszug = EXCLUDED.inhalt_auszug,
                zeitstempel = EXCLUDED.zeitstempel, meta = EXCLUDED.meta,
                status = 'neu', geaendert_am = now()
            WHERE eintrag.inhalt_auszug IS DISTINCT FROM EXCLUDED.inhalt_auszug
               OR eintrag.meta IS DISTINCT FROM EXCLUDED.meta
        """, (qid, titel, text, datum, meta)).rowcount
    weg = cur.execute("""DELETE FROM eintrag WHERE quelle = 'gnucash' AND typ = 'buchung'
                         AND quelle_id <> ALL(%s)""", ([e[0] for e in eintraege],)).rowcount
print(f"{neu_oder_geaendert} Buchungen neu oder geändert, {weg} entfernt")
