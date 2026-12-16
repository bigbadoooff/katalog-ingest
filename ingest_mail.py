"""Liest Gmail per IMAP in den Katalog, nur lesend.

Der Ordner "Alle Nachrichten" wird schreibgeschützt geöffnet (EXAMINE), Mails werden mit BODY.PEEK
geholt: nichts wird als gelesen markiert, verschoben oder gelöscht. Spam und Papierkorb liegen
bei Gmail nicht in "Alle Nachrichten" und bleiben deshalb draußen.

Aufruf:
  python ingest_mail.py --trockenlauf          nur zählen und Labels zeigen, nichts schreiben
  python ingest_mail.py [--limit N]            neue Mails einlesen, neueste zuerst (Standard: alle)
  python ingest_mail.py --ohne-label Banking   Mails mit diesem Label auslassen (mehrfach möglich)

.env: MAIL_USER, MAIL_PASSWORD (App-Passwort), optional MAIL_IMAP_HOST (Standard imap.gmail.com)
"""
import os, re, sys, base64, imaplib, argparse, collections, datetime, html, email, email.policy, email.utils
from fortschritt import melde
from html.parser import HTMLParser
from urllib.parse import quote
import psycopg
from psycopg.types.json import Jsonb

HOST = os.environ.get("MAIL_IMAP_HOST", "imap.gmail.com")
MAX_TEXT = 20000          # so viele Zeichen Mailtext je Eintrag
BATCH_KOPF, BATCH_INHALT = 1000, 20

p = argparse.ArgumentParser()
p.add_argument("--trockenlauf", action="store_true", help="nur zählen, nichts in die Datenbank schreiben")
p.add_argument("--limit", type=int, default=0, help="höchstens so viele neue Mails je Lauf (0 = alle)")
p.add_argument("--ohne-label", action="append", default=[], metavar="LABEL",
               help="Mails mit diesem Gmail-Label auslassen (mehrfach möglich, Groß/klein egal)")
args = p.parse_args()
ohne = {l.lower() for l in args.ohne_label}

class NurText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.teile, self.weg = [], 0
    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.weg += 1
        elif tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3"):
            self.teile.append("\n")
    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.weg:
            self.weg -= 1
    def handle_data(self, data):
        if not self.weg:
            self.teile.append(data)

def html_text(s):
    p = NurText()
    try:
        p.feed(s)
    except Exception:
        return html.unescape(re.sub(r"<[^>]+>", " ", s))
    return "".join(p.teile)

def utf7(s):
    """IMAP-Ordner und Gmail-Labels sind in modifiziertem UTF-7 kodiert (z. B. &APY- für ö)."""
    def teil(m):
        b = m.group(1)
        if not b:
            return "&"
        b = b.replace(",", "/")
        return base64.b64decode(b + "=" * (-len(b) % 4)).decode("utf-16-be", "replace")
    return re.sub(r"&([A-Za-z0-9+,]*)-", teil, s)

def labels_aus(kopf):
    i = kopf.find(b"X-GM-LABELS (")
    if i < 0:
        return []
    s, j, worte, wort, zitat = kopf[i + 13:].decode("utf-8", "replace"), 0, [], "", False
    while j < len(s):
        c = s[j]
        if zitat:
            if c == "\\" and j + 1 < len(s):
                wort += s[j + 1]
                j += 1
            elif c == '"':
                zitat = False
            else:
                wort += c
        elif c == '"':
            zitat = True
        elif c in " )":
            if wort:
                worte.append(wort)
                wort = ""
            if c == ")":
                break
        else:
            wort += c
        j += 1
    # Systemlabels wie \Inbox, \Important weglassen
    return [utf7(w) for w in worte if not w.startswith("\\")]

def text_aus(msg):
    teil = msg.get_body(preferencelist=("plain", "html"))
    text = ""
    if teil is not None:
        try:
            text = teil.get_content()
        except Exception:
            text = (teil.get_payload(decode=True) or b"").decode("utf-8", "replace")
        if teil.get_content_type() == "text/html":
            text = html_text(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()

def kopf(msg, name):
    try:
        return str(msg.get(name, "") or "").strip()
    except Exception:
        return ""

if not os.environ.get("MAIL_USER") or not os.environ.get("MAIL_PASSWORD"):
    print("MAIL_USER/MAIL_PASSWORD nicht in .env, Mails werden übersprungen.")
    sys.exit(0)

M = imaplib.IMAP4_SSL(HOST)
M.login(os.environ["MAIL_USER"], os.environ["MAIL_PASSWORD"])
alle = None
for zeile in M.list()[1]:
    m = re.match(rb'\((?P<f>[^)]*)\) "(?P<d>[^"]*)" (?P<n>.+)$', zeile)
    if m and rb"\All" in m.group("f"):
        alle = m.group("n").decode()
if not alle:
    sys.exit("Ordner 'Alle Nachrichten' nicht gefunden (IMAP für Gmail aktiv?)")
typ, _ = M.select(alle, readonly=True)
if typ != "OK":
    sys.exit(f"Ordner {alle} nicht lesbar")

uids = M.uid("SEARCH", None, "ALL")[1][0].split()
print(f"{len(uids)} Mails in {alle}")

# Kennungen, Gesprächsverlauf (Thread) und Labels aller Mails (klein, ohne Inhalt)
kennung, label_zahl = {}, collections.Counter()
for i in range(0, len(uids), BATCH_KOPF):
    teil = b",".join(uids[i:i + BATCH_KOPF])
    for antwort in M.uid("FETCH", teil, "(X-GM-MSGID X-GM-THRID X-GM-LABELS)")[1]:
        z = antwort if isinstance(antwort, bytes) else antwort[0]
        u, g = re.search(rb"UID (\d+)", z), re.search(rb"X-GM-MSGID (\d+)", z)
        f = re.search(rb"X-GM-THRID (\d+)", z)
        if u and g:
            ls = labels_aus(z)
            kennung[u.group(1)] = (g.group(1).decode(), ls, f.group(1).decode() if f else None)
            label_zahl.update(ls)
if len(kennung) != len(uids):
    sys.exit(f"Nur {len(kennung)} von {len(uids)} Kennungen gelesen, Abbruch ohne Änderung")

with psycopg.connect(os.environ["DB_DSN"]) as conn, conn.cursor() as cur:
    vorhanden = {r[0] for r in cur.execute("SELECT quelle_id FROM eintrag WHERE quelle = 'gmail'").fetchall()}
    ausgelassen = {u for u, (_, ls, _) in kennung.items() if ohne & {l.lower() for l in ls}}
    neu = [u for u in sorted(kennung, key=int, reverse=True)
           if kennung[u][0] not in vorhanden and u not in ausgelassen]
    gmail_ids = {k[0] for k in kennung.values()}
    weg_ids = sorted(vorhanden - gmail_ids)
    weg_label = sorted({kennung[u][0] for u in ausgelassen} & vorhanden)

    if args.trockenlauf:
        print(f"im Katalog: {len(vorhanden)}, neu: {len(neu)}, ausgelassen per Label: {len(ausgelassen)}, "
              f"in Gmail gelöscht: {len(weg_ids)}")
        print("Labels (Anzahl Mails):")
        for l, n in label_zahl.most_common():
            print(f"  {n:6d}  {l}")
        M.logout()
        sys.exit(0)

    n = 0
    for i in range(0, len(neu), BATCH_INHALT):
        melde(i, len(neu))
        if args.limit and n >= args.limit:
            break
        teil = neu[i:i + BATCH_INHALT][:max(0, args.limit - n) if args.limit else None]
        for antwort in M.uid("FETCH", b",".join(teil), "(UID BODY.PEEK[])")[1]:
            if not isinstance(antwort, tuple):
                continue
            u = re.search(rb"UID (\d+)", antwort[0])
            if not u or u.group(1) not in kennung:
                continue
            gid, ls, faden = kennung[u.group(1)]
            msg = email.message_from_bytes(antwort[1], policy=email.policy.default)
            try:
                datum = email.utils.parsedate_to_datetime(kopf(msg, "Date"))
                if datum.tzinfo is None:
                    datum = datum.replace(tzinfo=datetime.timezone.utc)
            except Exception:
                datum = None
            anh = [a.get_filename() for a in msg.iter_attachments() if a.get_filename()]
            betreff = kopf(msg, "Subject") or "(ohne Betreff)"
            text = (f"Von: {kopf(msg, 'From')}\nAn: {kopf(msg, 'To')}\n"
                    + (f"Cc: {kopf(msg, 'Cc')}\n" if kopf(msg, "Cc") else "")
                    + f"Betreff: {betreff}\n"
                    + (f"Anhänge: {', '.join(anh)}\n" if anh else "")
                    + "\n" + text_aus(msg))[:MAX_TEXT]
            mid = kopf(msg, "Message-ID").strip("<>")
            link = (f"https://mail.google.com/mail/u/0/#search/rfc822msgid%3A{quote(mid, safe='')}"
                    if mid else "https://mail.google.com/mail/u/0/#all")
            tags = [f"label:{l}" for l in ls]
            cur.execute("""
                INSERT INTO eintrag (quelle, quelle_id, typ, titel, inhalt_auszug, zeitstempel, link, tags,
                                     geaendert_am, meta)
                VALUES ('gmail', %s, 'mail', %s, %s, %s, %s, %s, coalesce(%s, now()), %s)
                ON CONFLICT (quelle, quelle_id) DO NOTHING
            """, (gid, betreff[:300], text.replace("\x00", ""), datum, link, tags, datum,
                  Jsonb({"thread": faden, "anhaenge": anh})))
            n += 1
        conn.commit()
        print(f"  {n} von {min(len(neu), args.limit or len(neu))} eingelesen")

    # Labels bereits eingelesener Mails nachziehen; geänderte Labels heißt neu einbetten
    geaendert = 0
    for gid, ls, _ in kennung.values():
        if gid in vorhanden:
            geaendert += cur.execute("""
                UPDATE eintrag SET tags = %s, status = 'neu'
                WHERE quelle = 'gmail' AND quelle_id = %s AND tags IS DISTINCT FROM %s
            """, ([f"label:{l}" for l in ls], gid, [f"label:{l}" for l in ls])).rowcount
    # Thread-Kennung nachtragen (Mails von vor dem Feld meta) und aktuell halten
    cur.execute("CREATE TEMP TABLE gm (gid text, faden text) ON COMMIT DROP")
    with cur.copy("COPY gm FROM STDIN") as cp:
        for gid, _, faden in kennung.values():
            cp.write_row((gid, faden))
    faeden = cur.execute("""
        UPDATE eintrag e SET meta = coalesce(e.meta, '{}') || jsonb_build_object('thread', gm.faden)
        FROM gm WHERE e.quelle = 'gmail' AND e.quelle_id = gm.gid
          AND e.meta->>'thread' IS DISTINCT FROM gm.faden
    """).rowcount
    # In Gmail gelöschte und per Label ausgeschlossene Mails entfernen
    entfernt = cur.execute("DELETE FROM eintrag WHERE quelle = 'gmail' AND quelle_id = ANY(%s)",
                           (weg_ids + weg_label,)).rowcount
print(f"{n} Mails neu, {geaendert} mit geänderten Labels, {faeden} mit Thread nachgetragen, {entfernt} entfernt "
      f"({len(weg_ids)} in Gmail gelöscht, {len(weg_label)} per Label ausgeschlossen), "
      f"noch offen: {max(0, len(neu) - n)}")
M.logout()
