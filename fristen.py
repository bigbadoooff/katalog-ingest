"""Listet Fristen und Zahlungstermine aus den Feldern der Dokumente (worker_felder.py).
Liest nur, schreibt nichts.

Aufruf: python fristen.py [--tage 30] [--zurueck 14]
"""
import os, argparse, datetime, psycopg

p = argparse.ArgumentParser()
p.add_argument("--tage", type=int, default=30, help="so viele Tage nach vorn schauen")
p.add_argument("--zurueck", type=int, default=14, help="abgelaufene Termine so viele Tage zurück zeigen")
args = p.parse_args()

heute = datetime.date.today()
von, bis = heute - datetime.timedelta(days=args.zurueck), heute + datetime.timedelta(days=args.tage)

def tag(v):
    try:
        return datetime.date.fromisoformat(str(v or "").strip())
    except ValueError:
        return None

with psycopg.connect(os.environ["DB_DSN"]) as conn:
    docs = conn.execute("""
        SELECT id, titel, link, felder FROM eintrag
        WHERE typ = 'dokument' AND felder IS NOT NULL
    """).fetchall()
    ohne = conn.execute("SELECT count(*) FROM eintrag WHERE typ = 'dokument' AND felder IS NULL").fetchone()[0]

termine = {}
for eid, titel, link, f in docs:
    wer = f.get("absender") or ""
    for x in f.get("fristen") or []:
        d = tag(x.get("datum"))
        if d:
            termine.setdefault((d, eid), [titel, link, wer, []])[3].append(x.get("was") or "Frist")
    d = tag(f.get("faellig_am"))
    if d:
        betrag = f.get("betrag")
        text = "Zahlung fällig" + (f" ({betrag:.2f} €)".replace(".", ",") if isinstance(betrag, (int, float)) else "")
        termine.setdefault((d, eid), [titel, link, wer, []])[3].insert(0, text)

def zeile(d, titel, link, wer, was):
    rest = (d - heute).days
    wann = "heute" if rest == 0 else f"in {rest} Tagen" if rest > 0 else f"vor {-rest} Tagen"
    return (f"{d:%d.%m.%Y} ({wann}): {'; '.join(dict.fromkeys(was))}\n"
            f"    {titel}{f' – {wer}' if wer else ''}\n    {link}")

alt = sorted((k, v) for k, v in termine.items() if von <= k[0] < heute)
neu = sorted((k, v) for k, v in termine.items() if heute <= k[0] <= bis)

print(f"Abgelaufen in den letzten {args.zurueck} Tagen: {len(alt)}")
for (d, _), v in alt:
    print(zeile(d, *v))
print(f"\nFällig in den nächsten {args.tage} Tagen: {len(neu)}")
for (d, _), v in neu:
    print(zeile(d, *v))
if ohne:
    print(f"\nHinweis: {ohne} Dokumente haben noch keine Felder (worker_felder.py), ihre Fristen fehlen hier.")
