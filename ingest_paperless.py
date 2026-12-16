import os, requests, psycopg
from fortschritt import melde
from psycopg.types.json import Jsonb

URL = os.environ["PAPERLESS_URL"].rstrip("/")
PUB = os.environ["PAPERLESS_PUBLIC_URL"].rstrip("/")
H = {"Authorization": f"Token {os.environ['PAPERLESS_TOKEN']}"}
OBJEKTE = {"Tag": "tags", "Korrespondent": "correspondents", "Dokumenttyp": "document_types"}

def alle(pfad):
    url, out = f"{URL}/api/{pfad}/?page_size=100", []
    while url:
        r = requests.get(url, headers=H, timeout=30)
        r.raise_for_status()
        d = r.json()
        out += d["results"]
        url = d["next"]
        if url and url.startswith("http://") and URL.startswith("http://localhost"):
            url = URL + url[url.index("/api/"):]
    return out

tags = {t["id"]: t["name"] for t in alle("tags")}
korr = {c["id"]: c["name"] for c in alle("correspondents")}
dtyp = {d["id"]: d["name"] for d in alle("document_types")}

with psycopg.connect(os.environ["DB_DSN"]) as conn, conn.cursor() as cur:
    n, fehlend, gesehen = 0, set(), []
    dokumente_api = alle("documents")
    for nr, d in enumerate(dokumente_api):
        melde(nr, len(dokumente_api))
        gesehen.append(str(d["id"]))
        t = [tags[i] for i in d["tags"] if i in tags]
        fehlend.update(("Tag", i) for i in d["tags"] if i not in tags)
        if d.get("correspondent") and d["correspondent"] not in korr:
            fehlend.add(("Korrespondent", d["correspondent"]))
        if d.get("document_type") and d["document_type"] not in dtyp:
            fehlend.add(("Dokumenttyp", d["document_type"]))
        if d.get("correspondent") in korr:
            t.append("von:" + korr[d["correspondent"]])
        if d.get("document_type") in dtyp:
            t.append("art:" + dtyp[d["document_type"]])
        cur.execute("""
            INSERT INTO eintrag (quelle, quelle_id, typ, titel, inhalt_auszug,
                                 zeitstempel, link, tags, geaendert_am, meta)
            VALUES ('paperless', %s, 'dokument', %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (quelle, quelle_id) DO UPDATE SET
                titel = EXCLUDED.titel,
                inhalt_auszug = EXCLUDED.inhalt_auszug,
                tags = EXCLUDED.tags,
                zeitstempel = EXCLUDED.zeitstempel,
                link = EXCLUDED.link,
                meta = EXCLUDED.meta,
                status = CASE WHEN eintrag.geaendert_am < EXCLUDED.geaendert_am
                              THEN 'neu' ELSE eintrag.status END,
                zusammenfassung = CASE WHEN eintrag.geaendert_am < EXCLUDED.geaendert_am
                              THEN NULL ELSE eintrag.zusammenfassung END,
                felder = CASE WHEN eintrag.geaendert_am < EXCLUDED.geaendert_am
                              THEN NULL ELSE eintrag.felder END,
                geaendert_am = EXCLUDED.geaendert_am
        """, (str(d["id"]), d["title"], (d.get("content") or ""),
              d.get("created"), f"{PUB}/documents/{d['id']}/details", t,
              d.get("modified"),
              # Dateiname und Eingangsdatum: verknuepfe.py findet darüber die Mail, die das Dokument als Anhang brachte
              Jsonb({"datei": d.get("original_file_name"), "hinzugefuegt": d.get("added")})))
        n += 1
    # In Paperless gelöschte Dokumente auch im Katalog entfernen (Abschnitte und Beziehungen per CASCADE).
    # Kommt gar nichts zurück, ist eher die API gestört als alles gelöscht: dann nichts anfassen.
    weg = []
    if gesehen:
        weg = cur.execute("""DELETE FROM eintrag WHERE quelle = 'paperless' AND quelle_id <> ALL(%s)
                             RETURNING quelle_id, titel""", (gesehen,)).fetchall()
    print(f"{n} Dokumente verarbeitet, {len(weg)} gelöschte entfernt")
    for qid, titel in weg:
        print(f"  entfernt: {qid} {titel}")
    if fehlend:
        print("WARNUNG: Diese IDs sind für den Token-Benutzer nicht sichtbar, Rechte in Paperless prüfen:",
              ", ".join(f"{a} {i}" for a, i in sorted(fehlend)))
        # Je gesperrtes Objekt ein Vorschlag "Ansichtsrecht setzen" (übernimmt vorschlaege.py mit dem
        # Schreib-Token). Den Namen kann nur der Schreib-Token lesen; ein verworfener Vorschlag kommt nicht wieder.
        schreib = os.environ.get("PAPERLESS_SCHREIB_TOKEN")
        neue = 0
        for a, i in sorted(fehlend):
            objekt, name = OBJEKTE[a], None
            if schreib:
                try:
                    r = requests.get(f"{URL}/api/{objekt}/{i}/", headers={"Authorization": f"Token {schreib}"}, timeout=30)
                    name = r.json().get("name") if r.status_code == 200 else None
                except requests.RequestException:
                    pass
            neue += cur.execute("""
                INSERT INTO vorschlag (art, inhalt, quell_ids)
                SELECT 'paperless_recht', %s, '{}'
                WHERE NOT EXISTS (SELECT 1 FROM vorschlag WHERE art = 'paperless_recht' AND status IN ('offen', 'verworfen')
                                  AND inhalt->>'objekt' = %s AND inhalt->>'id' = %s)
            """, (Jsonb({"objekt": objekt, "id": i, "art": a, "name": name}), objekt, str(i))).rowcount
        print(f"{neue} neue Vorschläge für Ansichtsrechte (Reiter Vorschläge oder python vorschlaege.py)")
