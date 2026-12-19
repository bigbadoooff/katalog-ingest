import os, io, sys, base64, requests, psycopg

HILFE = """Aufruf:
  python vorschlaege.py              offene Vorschläge anzeigen
  python vorschlaege.py ja 3 5       Vorschläge 3 und 5 übernehmen
  python vorschlaege.py nein 4       Vorschlag 4 verwerfen (kommt nicht wieder)
  python vorschlaege.py bls 7 M402500 Stück=250
                                     Nährwert-Vorschlag 7 korrigieren: anderer BLS-Eintrag, Gewichte je
                                     Einheit (bleibt offen, danach übernehmen)"""

# Nährstoffe, die ein Nährwert-Vorschlag zur Kontrolle zeigt (EuroFIR-Codes aus bls_komponente)
NAEHR_KURZ = ["ENERCC", "PROT625", "FAT", "CHO", "FIBT", "LACS", "NACL"]

def korrigiere_naehrwert(cur, vid, code, gewichte):
    """Ändert einen offenen Vorschlag grocy_naehrwert: BLS-Eintrag und/oder Gramm je Einheit.
    Geändert wird nur der Vorschlag im Katalog; übernommen wird er erst mit "ja"."""
    from psycopg.types.json import Jsonb
    row = cur.execute("SELECT inhalt FROM vorschlag WHERE id = %s AND art = 'grocy_naehrwert' AND status = 'offen'",
                      (vid,)).fetchone()
    if not row:
        return f"[{vid}] kein offener Nährwert-Vorschlag"
    i = row[0]
    if code != i["bls_code"]:
        b = cur.execute("SELECT name, werte FROM bls WHERE code = %s", (code,)).fetchone()
        if not b:
            return f"[{vid}] BLS-Code {code} unbekannt"
        namen = dict(cur.execute("SELECT code, name FROM bls_komponente WHERE code = ANY(%s)", (NAEHR_KURZ,)).fetchall())
        i["begruendung"] = f"von Hand gewählt (Modell hatte „{i['bls_name']}“)"
        i["bls_code"], i["bls_name"] = code, b[0]
        i["kurz"] = {namen.get(c, c): b[1].get(c) for c in NAEHR_KURZ}
    for e, g in gewichte.items():
        if e not in i["gramm_je_einheit"]:
            return f"[{vid}] Einheit {e} gehört nicht zu diesem Produkt"
        if not 0 < g <= 20000:
            return f"[{vid}] Gewicht für {e} muss zwischen 0 und 20000 g liegen"
        if i["gramm_je_einheit"][e] != g:
            i["gramm_je_einheit"][e] = g
            i["gewicht_begruendung"] = "von Hand angepasst"
    cur.execute("UPDATE vorschlag SET inhalt = %s WHERE id = %s", (Jsonb(i), vid))
    print(f"[{vid}] geändert: „{i['produkt']}“ = BLS „{i['bls_name']}“, "
          + (", ".join(f"1 {e} ≈ {g:g} g" for e, g in i["gramm_je_einheit"].items()) or "nur Gramm"))
    return None

def beschreibung(art, i):
    if art == "geburtstag_immich":
        alt = f" (bisher {i['alt']})" if i.get("alt") else ""
        return (f"Immich: Geburtstag {i['name']} -> {i['geburtstag']}{alt}",
                f"aus Kontakt {i['kontakt_titel']}: {i['grund']}")
    if art == "foto_kontakt":
        return (f"Kontakt {i['kontakt_titel']}: Foto von Immich-Person {i['name']}",
                f"Kontakt hat noch kein Foto; {i['grund']}")
    if art == "paperless_recht":
        return (f"Paperless: {i['art']} „{i.get('name') or 'Name unbekannt'}“ (ID {i['id']}) für den Katalog sichtbar machen",
                "Der Lese-Benutzer des Katalogs sieht dieses Objekt nicht. Gesetzt wird nur das Ansichtsrecht, "
                "Besitzer und Änderungsrechte bleiben.")
    if art == "paperless_tags":
        return (f"Paperless: Tags {', '.join(i['tags'])} für „{i['titel']}“", i.get("begruendung"))
    if art == "grocy_rezept":
        neu = sum(1 for z in i["zutaten"] if z["neu"])
        zeilen = []
        for z in i["zutaten"]:
            menge = (f"{z['menge']:g} {z['einheit']}".strip() if z["menge"] else z.get("menge_text") or "")
            ziel = (f"NEU: {z['produkt']}" + (f" ({z['produktgruppe']})" if z.get("produktgruppe") else "")
                    if z["neu"] else z["produkt"])
            notiz = f", {z['notiz']}" if z.get("notiz") else ""
            zeilen.append(f"{z['zeile']}  →  {menge + ' ' if menge else ''}{ziel}{notiz}")
        return (f"Grocy: Rezept „{i['name']}“ anlegen ({len(i['zutaten'])} Zutaten, davon {neu} neue Produkte, "
                f"{i['portionen']} Portionen)", "\n".join(zeilen) + f"\nQuelle: {i['url']}"
                + (f"\nBild: {i['bild']}" if i.get("bild") else "\nBild: keins auf der Seite"))
    if art == "grocy_naehrwert":
        def z(w):
            return "?" if w is None else f"{w:.1f}".replace(".", ",").replace(",0", "")
        werte = " · ".join(f"{k.split(' (')[0]} {z(w)}" for k, w in i["kurz"].items())
        gewichte = ", ".join(f"1 {e} ≈ {g:g} g" for e, g in i["gramm_je_einheit"].items()) or "nur Gramm-Angaben"
        return (f"Nährwerte: „{i['produkt']}“ = BLS „{i['bls_name']}“",
                f"je 100 g: {werte}\nGewichte: {gewichte} ({i['gewicht_begruendung']})\n"
                f"Begründung: {i['begruendung']}\nQuelle: BLS 4.0, Max Rubner-Institut (CC BY 4.0), Code {i['bls_code']}")
    return f"{i.get('von_titel')}  --{i.get('art')}-->  {i.get('zu_titel')}", i.get("begruendung")

def uebernimm_grocy_naehrwert(cur, vid, i):
    """Speichert die Zuordnung Grocy-Produkt -> BLS nur im Katalog; Grocy bleibt unverändert."""
    from psycopg.types.json import Jsonb
    if not cur.execute("SELECT 1 FROM bls WHERE code = %s", (i["bls_code"],)).fetchone():
        return f"BLS-Code {i['bls_code']} nicht (mehr) im Katalog"
    cur.execute("""INSERT INTO grocy_produkt_bls (produkt_id, produkt, bls_code, gramm_je_einheit, vorschlag_id)
        VALUES (%s, %s, %s, %s, %s) ON CONFLICT (produkt_id) DO UPDATE SET produkt = EXCLUDED.produkt,
        bls_code = EXCLUDED.bls_code, gramm_je_einheit = EXCLUDED.gramm_je_einheit,
        vorschlag_id = EXCLUDED.vorschlag_id, uebernommen_am = now()""",
                (i["produkt_id"], i["produkt"], i["bls_code"], Jsonb(i["gramm_je_einheit"]), vid))
    return None

def uebernimm_paperless_recht(i):
    """Gibt dem Lese-Benutzer des Katalogs das Ansichtsrecht auf einen Tag, Korrespondenten oder Dokumenttyp.
    Bestehende Ansichts- und Änderungsrechte und der Besitzer bleiben unverändert."""
    if i.get("objekt") not in ("tags", "correspondents", "document_types"):
        return f"unbekannte Objektart {i.get('objekt')}"
    url = os.environ["PAPERLESS_URL"].rstrip("/")
    token = os.environ.get("PAPERLESS_SCHREIB_TOKEN")
    if not token:
        return "PAPERLESS_SCHREIB_TOKEN fehlt in .env"
    h = {"Authorization": f"Token {token}"}
    ich = requests.get(f"{url}/api/ui_settings/", headers={"Authorization": f"Token {os.environ['PAPERLESS_TOKEN']}"},
                       timeout=30)
    if ich.status_code != 200:
        return f"Lese-Benutzer nicht ermittelbar (HTTP {ich.status_code})"
    uid = ich.json()["user"]["id"]
    pfad = f"{url}/api/{i['objekt']}/{int(i['id'])}/"
    o = requests.get(pfad + "?full_perms=true", headers=h, timeout=30)
    if o.status_code != 200:
        return f"Objekt in Paperless nicht lesbar (HTTP {o.status_code})"
    p = o.json().get("permissions") or {}
    view = p.get("view") or {"users": [], "groups": []}
    change = p.get("change") or {"users": [], "groups": []}
    if uid in view["users"]:
        return None   # schon sichtbar
    r = requests.patch(pfad, headers=h, timeout=30, json={"set_permissions": {
        "view": {"users": view["users"] + [uid], "groups": view["groups"]}, "change": change}})
    if r.status_code != 200:
        return f"Paperless-Fehler HTTP {r.status_code}: {r.text[:200]}"
    return None

def uebernimm_paperless_tags(i):
    """Fügt die Tags in Paperless hinzu (bulk_edit modify_tags: nur hinzufügen, nichts entfernen).
    Der Lese-Token des Katalogs darf nichts ändern; geschrieben wird mit PAPERLESS_SCHREIB_TOKEN."""
    url = os.environ["PAPERLESS_URL"].rstrip("/")
    token = os.environ.get("PAPERLESS_SCHREIB_TOKEN")
    if not token:
        return "PAPERLESS_SCHREIB_TOKEN fehlt in .env (Token eines Paperless-Benutzers, der Dokumente ändern darf)"
    h = {"Authorization": f"Token {token}"}
    dok = requests.get(f"{url}/api/documents/{i['paperless_id']}/", headers=h, timeout=30)
    if dok.status_code != 200:
        return f"Dokument in Paperless nicht lesbar (HTTP {dok.status_code})"
    ids, fehlen = [], []
    for name in i["tags"]:
        r = requests.get(f"{url}/api/tags/", params={"name__iexact": name}, headers=h, timeout=30)
        treffer = [t["id"] for t in r.json().get("results", []) if t["name"] == name] if r.status_code == 200 else []
        if treffer:
            ids.append(treffer[0])
        else:
            fehlen.append(name)
    if fehlen:
        return f"Tag existiert in Paperless nicht mehr: {', '.join(fehlen)}"
    neu = [t for t in ids if t not in dok.json().get("tags", [])]
    if not neu:
        return None   # hat die Tags inzwischen schon
    r = requests.post(f"{url}/api/documents/bulk_edit/", headers=h, timeout=60, json={
        "documents": [i["paperless_id"]], "method": "modify_tags",
        "parameters": {"add_tags": neu, "remove_tags": []}})
    if r.status_code != 200:
        return f"Paperless-Fehler HTTP {r.status_code}: {r.text[:200]}"
    return None

def uebernimm_grocy_rezept(i):
    """Legt das Rezept in Grocy an, vorher fehlende Einheiten und Produkte. Neue Produkte bekommen den
    Lagerort und die Einheit, die die vorhandenen Produkte am häufigsten haben. Zutaten werden mit
    "nur prüfen, ob etwas vorrätig ist" angelegt: Grocy rechnet dann keine Mengen gegen den Bestand
    und braucht keine Umrechnung zwischen Rezept-Einheit (g, EL …) und Einkaufseinheit."""
    import html
    from collections import Counter
    from rezept_import import EINHEITEN
    url = os.environ.get("GROCY_URL", "http://192.168.1.22:9284/api").rstrip("/")

    def hol(o):
        r = requests.get(f"{url}/objects/{o}", timeout=30)
        r.raise_for_status()
        return r.json()

    def neu(o, daten):
        r = requests.post(f"{url}/objects/{o}", json=daten, timeout=30)
        if r.status_code not in (200, 201):
            raise RuntimeError(f"Grocy-Fehler bei {o}: HTTP {r.status_code}: {r.text[:200]}")
        return int(r.json()["created_object_id"])

    try:
        if any(r["name"].casefold() == i["name"].casefold() for r in hol("recipes")):
            return f"Rezept „{i['name']}“ gibt es in Grocy schon"
        produkte = hol("products")
        nach_id = {p["id"]: p for p in produkte}
        nach_name = {p["name"].casefold(): p for p in produkte}
        qus = {q["name"].casefold(): q["id"] for q in hol("quantity_units")}
        gruppen = {g["name"].casefold(): g["id"] for g in hol("product_groups")}
        lager = Counter(p["location_id"] for p in produkte).most_common(1)
        lager = lager[0][0] if lager else hol("locations")[0]["id"]
        einheit = Counter(p["qu_id_stock"] for p in produkte).most_common(1)
        einheit = einheit[0][0] if einheit else None
    except (requests.RequestException, IndexError, RuntimeError) as e:
        return f"Grocy nicht lesbar: {e}"

    angelegt, pos_ids, rid = [], [], None
    try:
        if einheit is None:
            einheit = qus.get("stück") or neu("quantity_units", {"name": "Stück", "name_plural": "Stücke"})
        for z in i["zutaten"]:
            e = z.get("einheit") or ""
            if e and e.casefold() not in qus:
                qus[e.casefold()] = neu("quantity_units", {"name": e, "name_plural": EINHEITEN.get(e, e)})
                angelegt.append(f"Einheit {e}")
        pids = []
        for z in i["zutaten"]:
            p = nach_id.get(z.get("produkt_id")) or nach_name.get(z["produkt"].casefold())
            if not p:
                daten = {"name": z["produkt"], "location_id": lager, "qu_id_purchase": einheit,
                         "qu_id_stock": einheit, "qu_id_consume": einheit, "qu_id_price": einheit}
                if gruppen.get((z.get("produktgruppe") or "").casefold()):
                    daten["product_group_id"] = gruppen[z["produktgruppe"].casefold()]
                p = {**daten, "id": neu("products", daten)}
                nach_name[z["produkt"].casefold()] = p
                angelegt.append(f"Produkt {z['produkt']}")
            pids.append(p)

        teile = []
        if i.get("dauer_min"):
            teile.append(f"<p>Dauer: etwa {int(i['dauer_min'])} Minuten</p>")
        if i.get("anleitung"):
            teile.append("<ol>" + "".join(f"<li>{html.escape(s)}</li>" for s in i["anleitung"]) + "</ol>")
        q = html.escape(i["url"], quote=True)
        teile.append(f'<p>Quelle: <a href="{q}">{q}</a></p>')
        rid = neu("recipes", {"name": i["name"], "description": "\n".join(teile),
                              "base_servings": i["portionen"], "desired_servings": i["portionen"]})
        for z, p in zip(i["zutaten"], pids):
            pos = {"recipe_id": rid, "product_id": p["id"], "only_check_single_unit_in_stock": 1,
                   "amount": z["menge"] or 1,
                   "qu_id": qus.get((z.get("einheit") or "").casefold()) or p["qu_id_stock"]}
            if z.get("notiz"):
                pos["note"] = z["notiz"]
            if not z["menge"]:
                pos["variable_amount"] = z.get("menge_text") or "nach Bedarf"
            pos_ids.append(neu("recipes_pos", pos))
    except (requests.RequestException, RuntimeError) as e:
        # halbes Rezept wieder entfernen; angelegte Einheiten und Produkte bleiben (schaden nicht)
        for pid in pos_ids:
            requests.delete(f"{url}/objects/recipes_pos/{pid}", timeout=30)
        if rid:
            requests.delete(f"{url}/objects/recipes/{rid}", timeout=30)
        rest = f" (schon angelegt: {', '.join(angelegt)})" if angelegt else ""
        return f"{e}{rest}"
    bild = ""
    if i.get("bild"):
        try:
            grocy_bild(url, rid, i["bild"])
            bild = ", mit Bild"
        except (requests.RequestException, ValueError, RuntimeError) as e:
            bild = f", ohne Bild ({e})"   # Rezept bleibt trotzdem
    print(f"      Grocy: Rezept {rid} mit {len(pos_ids)} Zutaten{bild}"
          + (f", neu angelegt: {', '.join(angelegt)}" if angelegt else ""))
    return None

def grocy_bild(url, rid, bild_url):
    """Lädt das Rezeptbild (nur öffentliche Adressen, nur echte Bilder) und hängt es an Rezept rid.
    Grocy erwartet den Dateinamen Base64-kodiert im Pfad; der Name wird so gewählt, dass darin weder
    / noch + noch = vorkommen."""
    import secrets
    from rezept_import import hole_bild
    daten, endung = hole_bild(bild_url)
    while True:
        stamm = f"rezept{rid}_{secrets.token_hex(4)}"
        stamm += "x" * (-(len(stamm) + 1 + len(endung)) % 3)   # Länge durch 3 teilbar: kein = am Ende
        name = f"{stamm}.{endung}"
        kodiert = base64.b64encode(name.encode()).decode()
        if "/" not in kodiert and "+" not in kodiert:
            break
    r = requests.put(f"{url}/files/recipepictures/{kodiert}", data=daten, timeout=60,
                     headers={"Content-Type": "application/octet-stream"})
    if r.status_code not in (200, 204):
        raise RuntimeError(f"Upload HTTP {r.status_code}: {r.text[:200]}")
    r = requests.put(f"{url}/objects/recipes/{rid}", json={"picture_file_name": name}, timeout=30)
    if r.status_code not in (200, 204):
        requests.delete(f"{url}/files/recipepictures/{kodiert}", timeout=30)
        raise RuntimeError(f"Bild nicht eingetragen: HTTP {r.status_code}: {r.text[:200]}")

def uebernimm_beziehung(cur, vid, i):
    da = cur.execute("SELECT count(*) FROM eintrag WHERE id IN (%s, %s)", (i["von"], i["zu"])).fetchone()[0]
    if da < 2:
        return "Einträge existieren nicht mehr, bitte verwerfen"
    # ableitung = false: von Hand bestätigt, verknuepfe.py lässt sie stehen
    cur.execute("""
        INSERT INTO beziehung (von_id, zu_id, art, ableitung, begruendung)
        VALUES (%s, %s, %s, false, %s)
        ON CONFLICT (von_id, zu_id, art) DO UPDATE SET ableitung = false,
                                                       begruendung = EXCLUDED.begruendung
    """, (i["von"], i["zu"], i["art"], "bestätigt: " + i.get("begruendung", "")))
    return None

def uebernimm_geburtstag(i):
    url = os.environ["IMMICH_URL"].rstrip("/")
    h = {"x-api-key": os.environ["IMMICH_API_KEY"]}
    jetzt = requests.get(f"{url}/api/people/{i['person_id']}", headers=h, timeout=30)
    if jetzt.status_code != 200:
        return f"Immich-Person nicht lesbar (HTTP {jetzt.status_code})"
    if (jetzt.json().get("birthDate") or None) != (i.get("alt") or None):
        return "Geburtstag wurde in Immich inzwischen geändert, nichts geschrieben"
    r = requests.put(f"{url}/api/people/{i['person_id']}", headers=h,
                     json={"birthDate": i["geburtstag"]}, timeout=30)
    if r.status_code != 200:
        return f"Immich-Fehler HTTP {r.status_code}: {r.text[:200]}"
    return None

def falte(zeile):
    # vCard-Zeilen höchstens 75 Zeichen, Fortsetzung mit führendem Leerzeichen
    teile = [zeile[:75]] + [" " + zeile[i:i + 74] for i in range(75, len(zeile), 74)]
    return "\r\n".join(teile)

def uebernimm_foto(i):
    rad_url = os.environ.get("RADICALE_URL", "").rstrip("/")
    auth = (os.environ.get("RADICALE_USER", ""), os.environ.get("RADICALE_PASSWORD", ""))
    if not rad_url or not all(auth):
        return "RADICALE_URL, RADICALE_USER oder RADICALE_PASSWORD fehlt in .env"
    url, h = os.environ["IMMICH_URL"].rstrip("/"), {"x-api-key": os.environ["IMMICH_API_KEY"]}
    bild = requests.get(f"{url}/api/people/{i['person_id']}/thumbnail", headers=h, timeout=60)
    if bild.status_code != 200 or not bild.content:
        return f"Immich-Bild nicht lesbar (HTTP {bild.status_code})"
    daten = bild.content
    if not daten.startswith(b"\xff\xd8"):
        from PIL import Image
        puffer = io.BytesIO()
        Image.open(io.BytesIO(daten)).convert("RGB").save(puffer, "JPEG", quality=90)
        daten = puffer.getvalue()

    karte_url = f"{rad_url}/{auth[0]}/{i['sammlung']}/{i['datei']}"
    alt = requests.get(karte_url, auth=auth, timeout=30)
    if alt.status_code != 200:
        return f"Kontakt per CardDAV nicht lesbar (HTTP {alt.status_code})"
    text = alt.content.decode("utf-8")
    zeilen = text.replace("\r\n", "\n").split("\n")
    if any(z.split(":", 1)[0].split(";")[0].split(".")[-1].upper() == "PHOTO"
           for z in zeilen if ":" in z and not z.startswith((" ", "\t"))):
        return "Kontakt hat inzwischen ein Foto, nichts geschrieben"
    b64 = base64.b64encode(daten).decode()
    v4 = any(z.strip().upper() == "VERSION:4.0" for z in zeilen)
    foto = f"PHOTO:data:image/jpeg;base64,{b64}" if v4 else f"PHOTO;ENCODING=b;TYPE=JPEG:{b64}"
    ende = max(n for n, z in enumerate(zeilen) if z.strip().upper() == "END:VCARD")
    neu = "\r\n".join(z for z in zeilen[:ende] if z) + "\r\n" + falte(foto) + "\r\nEND:VCARD\r\n"
    kopf = {"Content-Type": "text/vcard; charset=utf-8"}
    if alt.headers.get("ETag"):
        kopf["If-Match"] = alt.headers["ETag"]
    r = requests.put(karte_url, data=neu.encode("utf-8"), headers=kopf, auth=auth, timeout=30)
    if r.status_code not in (200, 201, 204):
        return f"CardDAV-Fehler HTTP {r.status_code}: {r.text[:200]}"
    return None

def main():
    with psycopg.connect(os.environ["DB_DSN"], autocommit=True) as conn, conn.cursor() as cur:
        if len(sys.argv) == 1:
            rows = cur.execute("SELECT id, art, inhalt FROM vorschlag WHERE status = 'offen' ORDER BY id").fetchall()
            for vid, art, i in rows:
                kopf, grund = beschreibung(art, i)
                print(f"[{vid}] {kopf}\n      {grund}")
            print(f"\n{len(rows)} offene Vorschläge\n\n{HILFE}")
            return

        if sys.argv[1] == "bls":
            import re
            if len(sys.argv) < 4 or not sys.argv[2].isdigit() or not re.fullmatch(r"[A-Z][0-9]{6}", sys.argv[3]):
                sys.exit(HILFE)
            gewichte = {}
            for a in sys.argv[4:]:
                e, _, g = a.rpartition("=")
                try:
                    gewichte[e] = round(float(g.replace(",", ".")), 1)
                except ValueError:
                    sys.exit(f"Gewicht nicht lesbar: {a}")
            fehler = korrigiere_naehrwert(cur, int(sys.argv[2]), sys.argv[3], gewichte)
            if fehler:
                print(fehler)
                sys.exit(1)
            return

        aktion, ids = sys.argv[1], [int(x) for x in sys.argv[2:]]
        if aktion not in ("ja", "nein") or not ids:
            sys.exit(HILFE)
        for vid in ids:
            row = cur.execute("SELECT art, inhalt FROM vorschlag WHERE id = %s AND status = 'offen'",
                              (vid,)).fetchone()
            if not row:
                print(f"[{vid}] nicht gefunden oder nicht mehr offen")
                continue
            art, i = row
            kopf, _ = beschreibung(art, i)
            if aktion == "nein":
                cur.execute("UPDATE vorschlag SET status = 'verworfen' WHERE id = %s", (vid,))
                print(f"[{vid}] verworfen: {kopf}")
                continue
            if art == "beziehung":
                fehler = uebernimm_beziehung(cur, vid, i)
            elif art == "geburtstag_immich":
                fehler = uebernimm_geburtstag(i)
            elif art == "foto_kontakt":
                fehler = uebernimm_foto(i)
            elif art == "paperless_tags":
                fehler = uebernimm_paperless_tags(i)
            elif art == "paperless_recht":
                fehler = uebernimm_paperless_recht(i)
            elif art == "grocy_rezept":
                fehler = uebernimm_grocy_rezept(i)
            elif art == "grocy_naehrwert":
                fehler = uebernimm_grocy_naehrwert(cur, vid, i)
            else:
                fehler = f"Art {art} kann noch nicht übernommen werden"
            if fehler:
                print(f"[{vid}] NICHT übernommen: {fehler}")
                continue
            cur.execute("UPDATE vorschlag SET status = 'uebernommen' WHERE id = %s", (vid,))
            print(f"[{vid}] übernommen: {kopf}")

if __name__ == "__main__":
    main()
