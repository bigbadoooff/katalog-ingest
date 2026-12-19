"""Liest ein Rezept von einer Webseite und legt es als Vorschlag "grocy_rezept" an.

Rahmen: Die Seite muss Rezeptdaten nach schema.org (JSON-LD, "Recipe") enthalten, wie sie die meisten
Rezeptseiten für Suchmaschinen mitliefern. Name, Zutatenzeilen, Anleitung und Portionen kommen von dort.
Wie eine Zutatenzeile in Menge, Einheit und Produkt zerfällt und welchem vorhandenen Grocy-Produkt sie
entspricht, entscheidet das lokale Modell. Gibt es kein passendes Produkt, schlägt das Modell ein neues mit
Produktgruppe vor.

Geschrieben wird nur in den Katalog (Tabelle vorschlag). Erst "vorschlaege.py ja" bzw. "Übernehmen" in der
Oberfläche legt in Grocy fehlende Einheiten und Produkte und dann das Rezept an.

Abgerufen werden nur öffentliche http(s)-Adressen, auch nach Weiterleitungen: Die Oberfläche läuft ohne
Login, sie soll darüber keine Geräte im Heimnetz abfragen können.

Aufruf:
  python rezept_import.py URL                 Vorschlag anlegen
  python rezept_import.py URL --trockenlauf   nur zeigen, was erkannt wurde
"""
import os, re, sys, json, html, socket, argparse, ipaddress, urllib.parse, requests

OLLAMA = os.environ["OLLAMA_URL"].rstrip("/")
GROCY = os.environ.get("GROCY_URL", "http://192.168.1.22:9284/api").rstrip("/")
MODELL = os.environ.get("REZEPT_MODELL", "gemma3:12b")
MAX_BYTES, MAX_WEITER, MAX_ZUTATEN = 5_000_000, 5, 60
KOPF = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Rezeptimport", "Accept-Language": "de-DE,de;q=0.9"}

# Einheiten, die das Modell zusätzlich zu den vorhandenen Grocy-Einheiten nehmen darf (Name: Mehrzahl)
EINHEITEN = {"g": "g", "kg": "kg", "ml": "ml", "l": "l", "EL": "EL", "TL": "TL", "Prise": "Prisen",
             "Msp.": "Msp.", "Stück": "Stücke", "Bund": "Bund", "Zehe": "Zehen", "Dose": "Dosen",
             "Pack": "Packs", "Becher": "Becher", "Scheibe": "Scheiben", "Tasse": "Tassen", "Glas": "Gläser",
             "Blatt": "Blätter", "Zweig": "Zweige", "Würfel": "Würfel", "Stange": "Stangen", "Kopf": "Köpfe",
             "Handvoll": "Handvoll", "Spritzer": "Spritzer", "Schuss": "Schuss", "cl": "cl", "Paar": "Paar",
             "Tüte": "Tüten"}

# ---------- Seite holen, nur öffentliche Adressen ----------
def pruefe_adresse(url):
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("nur http- oder https-Links")
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except socket.gaierror:
        raise ValueError(f"Adresse {u.hostname} nicht gefunden")
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise ValueError("nur öffentliche Webseiten, keine Adressen im Heimnetz")

def hole(url, was="Seite"):
    """Lädt eine öffentliche Adresse (jede Weiterleitung wird geprüft), höchstens MAX_BYTES."""
    for _ in range(MAX_WEITER + 1):
        pruefe_adresse(url)
        r = requests.get(url, headers=KOPF, timeout=30, allow_redirects=False, stream=True)
        if r.is_redirect:
            url = urllib.parse.urljoin(url, r.headers["Location"])
            r.close()
            continue
        if r.status_code != 200:
            raise ValueError(f"{was} antwortet mit HTTP {r.status_code}")
        daten = b""
        for stueck in r.iter_content(65536):
            daten += stueck
            if len(daten) > MAX_BYTES:
                raise ValueError(f"{was} ist zu groß")
        return daten, r
    raise ValueError("zu viele Weiterleitungen")

def hole_seite(url):
    daten, r = hole(url)
    # ohne charset im Kopf rät requests ISO-8859-1; Rezeptseiten sind praktisch immer UTF-8
    enc = r.encoding if "charset" in r.headers.get("Content-Type", "").lower() else "utf-8"
    return daten.decode(enc, errors="replace")

# Dateianfang -> Endung; nur echte Bilder werden nach Grocy hochgeladen
BILDARTEN = ((b"\xff\xd8\xff", "jpg"), (b"\x89PNG\r\n\x1a\n", "png"), (b"GIF8", "gif"))

def hole_bild(url):
    """Lädt das Rezeptbild; liefert (Bytes, Endung) oder wirft ValueError."""
    daten, _ = hole(url, "Bild")
    for anfang, endung in BILDARTEN:
        if daten.startswith(anfang):
            return daten, endung
    if daten[:4] == b"RIFF" and daten[8:12] == b"WEBP":
        return daten, "webp"
    raise ValueError("Bild-Adresse liefert kein Bild")

def ld_objekte(seite):
    for m in re.finditer(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', seite, re.S | re.I):
        try:
            yield from objekte(json.loads(m.group(1).strip()))
        except ValueError:
            continue

def bild_url(seite, rez, seite_url):
    """schema.org "image": Text, Liste, ImageObject oder Verweis (@id) auf ein ImageObject im selben
    Datenblock (so macht es Chefkoch); sonst das Vorschaubild der Seite (og:image). Absolute Adresse."""
    b = rez.get("image")
    while isinstance(b, list):
        b = b[0] if b else None
    if isinstance(b, dict) and not (b.get("url") or b.get("contentUrl")) and b.get("@id"):
        b = next((o for o in ld_objekte(seite) if o.get("@id") == b["@id"] and o is not b), b)
    if isinstance(b, dict):
        b = b.get("url") or b.get("contentUrl")
    if not isinstance(b, str) or not b.strip():
        m = (re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', seite, re.I)
             or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', seite, re.I))
        b = html.unescape(m.group(1)) if m else ""
    if not b.strip():
        return ""
    u = urllib.parse.urljoin(seite_url, b.strip())
    return u if urllib.parse.urlparse(u).scheme in ("http", "https") else ""

# ---------- Rezeptdaten (schema.org) ----------
def objekte(d):
    if isinstance(d, list):
        for x in d:
            yield from objekte(x)
    elif isinstance(d, dict):
        yield d
        if "@graph" in d:
            yield from objekte(d["@graph"])

def ist_rezept(o):
    t = o.get("@type")
    return "Recipe" in (t if isinstance(t, list) else [t])

def finde_rezept(seite):
    return next((o for o in ld_objekte(seite) if ist_rezept(o)), None)

def text(s):
    s = re.sub(r"<[^>]+>", " ", html.unescape(str(s or "")))
    return re.sub(r"\s+", " ", s).strip()

def schritte(anl):
    if isinstance(anl, str):
        teile = [text(x) for x in re.split(r"\n+|<br\s*/?>|</p>", anl, flags=re.I)]
        return [t for t in teile if t]
    aus = []
    for x in anl if isinstance(anl, list) else [anl]:
        if isinstance(x, str):
            aus += schritte(x)
        elif isinstance(x, dict):
            if x.get("itemListElement"):
                if x.get("name"):
                    aus.append(text(x["name"]) + ":")
                aus += schritte(x["itemListElement"])
            elif x.get("text") or x.get("name"):
                aus.append(text(x.get("text") or x.get("name")))
    return [a for a in aus if a]

def portionen(y):
    for x in y if isinstance(y, list) else [y]:
        m = re.search(r"\d+", str(x or ""))
        if m and 0 < int(m.group()) < 100:
            return int(m.group())
    return 1

def dauer(iso):
    m = re.fullmatch(r"P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?", str(iso or ""))
    if not m or not any(m.groups()):
        return None
    minuten = int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
    return minuten or None

# ---------- Grocy (nur lesen) ----------
def grocy(objekt):
    r = requests.get(f"{GROCY}/objects/{objekt}", timeout=30)
    r.raise_for_status()
    return r.json()

# ---------- Menge und Einheit (reines Zerlegen, ohne Modell) ----------
BRUCH = {"½": .5, "¼": .25, "¾": .75, "⅓": 1 / 3, "⅔": 2 / 3, "⅛": .125}
# Schreibweisen in Rezepten -> Einheit wie in EINHEITEN
ALIAS = {"g": "g", "gr": "g", "gramm": "g", "kg": "kg", "kilo": "kg", "ml": "ml", "l": "l", "liter": "l", "cl": "cl",
         "el": "EL", "essl": "EL", "esslöffel": "EL", "tl": "TL", "teel": "TL", "teelöffel": "TL",
         "prise": "Prise", "prisen": "Prise", "msp": "Msp.", "messerspitze": "Msp.", "bund": "Bund",
         "zehe": "Zehe", "zehen": "Zehe", "zehe(n)": "Zehe", "dose": "Dose", "dosen": "Dose", "dose(n)": "Dose",
         "pck": "Pack", "pack": "Pack", "packung": "Pack", "päckchen": "Pack", "becher": "Becher",
         "scheibe": "Scheibe", "scheiben": "Scheibe", "scheibe(n)": "Scheibe", "tasse": "Tasse", "tassen": "Tasse",
         "glas": "Glas", "gläser": "Glas", "blatt": "Blatt", "blätter": "Blatt", "zweig": "Zweig", "zweige": "Zweig",
         "zweig(e)": "Zweig", "würfel": "Würfel", "stange": "Stange", "stangen": "Stange", "stange(n)": "Stange",
         "kopf": "Kopf", "handvoll": "Handvoll", "spritzer": "Spritzer", "schuss": "Schuss", "paar": "Paar",
         "tüte": "Tüte", "tüten": "Tüte", "stück": "Stück", "stk": "Stück", "pfund": "Pfund"}

def zahl(t):
    return float(t.replace(",", "."))

def menge_einheit(zeile):
    """'750 g Kartoffeln' -> (750, 'g'); '1 ½ TL Salz' -> (1.5, 'TL'); 'Salz' -> (0, '')."""
    s = zeile.strip()
    menge, rest = 0, s
    for muster, wert in (
            (r"(\d+)\s+(\d+)\s*/\s*(\d+)", lambda m: int(m[1]) + int(m[2]) / int(m[3])),
            (r"(\d+)\s*/\s*(\d+)", lambda m: int(m[1]) / int(m[2])),
            (r"(\d+(?:[.,]\d+)?)?\s*([½¼¾⅓⅔⅛])", lambda m: (zahl(m[1]) if m[1] else 0) + BRUCH[m[2]]),
            (r"(\d+(?:[.,]\d+)?)(?:\s*[-–]\s*(\d+(?:[.,]\d+)?))?", lambda m: zahl(m[2] or m[1]))):
        m = re.match(muster, s)
        if m:
            menge, rest = round(wert(m), 3), s[m.end():]
            break
    wort = re.match(r"\s*([^\s,]+)", rest)
    einheit = ALIAS.get(wort[1].casefold().rstrip(".,"), "") if wort and menge else ""
    return menge, einheit

# ---------- Modell ----------
def frage(prompt, schema):
    r = requests.post(f"{OLLAMA}/api/chat", json={
        "model": MODELL, "stream": False, "format": schema, "options": {"num_ctx": 8192, "temperature": 0},
        "messages": [{"role": "user", "content": prompt}]}, timeout=1800)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])

def benenne(zeilen):
    """Schritt 1: Was wird eingekauft? Je Zeile Lebensmittel, Zusatz und Mengentext."""
    n = len(zeilen)
    eintrag = {"type": "object", "properties": {"lebensmittel": {"type": "string"}, "notiz": {"type": "string"},
                                                "menge_text": {"type": "string"}},
               "required": ["lebensmittel", "notiz", "menge_text"]}
    schema = {"type": "object", "properties": {str(k): eintrag for k in range(1, n + 1)},
              "required": [str(k) for k in range(1, n + 1)]}
    prompt = (
        "Hier ist die Zutatenliste eines Rezepts. Sag für jede Zeile:\n"
        "- lebensmittel: was man dafür einkauft, kurz und allgemein, wie auf einem Einkaufszettel "
        "(„Kartoffeln, mehligkochende“ → „Kartoffeln“; „Knoblauchzehe(n)“ → „Knoblauch“).\n"
        "- notiz: Zusätze wie „mehligkochend“, „gehackt“, „zimmerwarm“, „oder Gemüsebrühe“; sonst leer.\n"
        "- menge_text: nur wenn die Zeile mit keiner Zahl beginnt, die Mengenangabe in Worten "
        "(„etwas“, „nach Geschmack“); sonst leer.\n\n"
        "ZUTATEN:\n" + "\n".join(f"{k}. {z}" for k, z in enumerate(zeilen, 1)))
    a = frage(prompt, schema)
    return [a[str(k)] for k in range(1, n + 1)]

def einbetten(texte):
    r = requests.post(f"{OLLAMA}/api/embed", json={"model": "bge-m3", "input": texte}, timeout=300)
    r.raise_for_status()
    return r.json()["embeddings"]

def wortende(a, b):
    """Endet das längere Wort auf das kürzere (höchstens mit Mehrzahl-Endung dahinter)? Bei
    zusammengesetzten Wörtern sagt der letzte Teil, was es ist: Frischkäse ist Käse, Käsekrainer
    nicht; Dosentomaten sind Tomaten."""
    a, b = a.casefold().strip(), b.casefold().strip()
    kurz, lang = sorted((a, b), key=len)
    if not kurz:
        return False
    i = lang.rfind(kurz)
    return i >= 0 and lang[i + len(kurz):] in ("", "n", "en", "e", "s", "er", "r")

def kandidaten(lebensmittel, produkte, anzahl=6):
    """Mögliche vorhandene Produkte je Lebensmittel, als Auswahl für das Modell: erst Namen, auf die
    das Lebensmittel endet oder die darauf enden, dann die ähnlichsten nach Bedeutung (bge-m3)."""
    vek = einbetten(lebensmittel + produkte)
    def norm(v):
        l = sum(x * x for x in v) ** .5 or 1
        return [x / l for x in v]
    vek = [norm(v) for v in vek]
    le, pr = vek[:len(lebensmittel)], vek[len(lebensmittel):]
    aus = []
    for l, v in zip(lebensmittel, le):
        wort = [p for p in produkte if wortende(l, p)]
        wert = sorted(((sum(a * b for a, b in zip(v, w)), p) for w, p in zip(pr, produkte)), reverse=True)
        liste = wort + [p for _, p in wert if p not in wort]
        aus.append(liste[:max(anzahl, len(wort))])
    return aus

def ordne_zu(lebensmittel, kand, gruppen):
    """Schritt 2: Ist einer der Kandidaten genau dieses Lebensmittel? Sonst NEU mit Produktgruppe.
    Erst begründen, dann wählen: ohne Begründung nimmt das Modell gern den ersten Kandidaten."""
    schema = {"type": "object", "properties": {}, "required": []}
    for k, c in enumerate(kand, 1):
        schema["properties"][str(k)] = {"type": "object", "properties": {
            "begruendung": {"type": "string"},
            "produkt": {"type": "string", "enum": ["NEU"] + c},
            "produktgruppe": {"type": "string", "enum": [""] + gruppen}},
            "required": ["begruendung", "produkt", "produktgruppe"]}
        schema["required"].append(str(k))
    prompt = (
        "Ordne jede Zutat einem vorhandenen Produkt zu. Ein Produkt passt nur, wenn es GENAU dasselbe "
        "Lebensmittel ist; Sorte, Marke oder Einzahl/Mehrzahl sind egal („Weizenmehl“ → „Mehl“, „Möhre“ → "
        "„Karotten“). Ein ähnliches oder verwandtes Lebensmittel passt nicht: Schlagsahne ist kein Schmand, Salz "
        "sind keine Salzstangen, Hühnerbrühe ist keine Hähnchenbrust. Die Liste „möglich“ ist nur eine grobe "
        "Vorauswahl und enthält oft nichts Passendes.\n"
        "- begruendung: ein kurzer Satz, welches Produkt genau dieses Lebensmittel ist, oder dass keins passt.\n"
        "- produkt: das passende Produkt, sonst NEU. Lieber NEU als ein falsches Produkt.\n"
        "- produktgruppe: nur bei NEU die passende Gruppe, sonst leer.\n\n"
        f"PRODUKTGRUPPEN: {', '.join(gruppen)}\n\nZUTATEN:\n" +
        "\n".join(f"{k}. {l} – möglich: {', '.join(c)}" for k, (l, c) in enumerate(zip(lebensmittel, kand), 1)))
    a = frage(prompt, schema)
    return [a[str(k)] for k in range(1, len(lebensmittel) + 1)]

def erkenne(url):
    """Seite lesen, Zutaten vom Modell zuordnen lassen; liefert den Inhalt des Vorschlags."""
    try:
        seite = hole_seite(url)
    except (ValueError, requests.RequestException) as e:
        sys.exit(f"Seite nicht lesbar: {e}")
    rez = finde_rezept(seite)
    if not rez:
        sys.exit("Die Seite enthält keine Rezeptdaten (schema.org/Recipe). Andere Seite versuchen.")
    name = text(rez.get("name")) or "Rezept"
    zeilen = [text(z) for z in rez.get("recipeIngredient") or rez.get("ingredients") or []]
    zeilen = [z for z in zeilen if z][:MAX_ZUTATEN]
    if not zeilen:
        sys.exit(f"„{name}“: keine Zutatenliste in den Rezeptdaten.")

    try:
        produkte, gruppen, rezepte = (grocy(o) for o in ("products", "product_groups", "recipes"))
    except requests.RequestException as e:
        sys.exit(f"Grocy nicht erreichbar: {e}")
    if any(r["name"].casefold() == name.casefold() for r in rezepte):
        sys.exit(f"„{name}“ gibt es in Grocy schon.")
    p_namen = {p["name"]: p["id"] for p in produkte if int(p.get("active", 1))}
    g_namen = [g["name"] for g in gruppen]

    try:
        requests.get(OLLAMA, timeout=5)
    except requests.RequestException:
        sys.exit("Das lokale Modell ist nicht erreichbar (PC aus?).")
    benannt = benenne(zeilen)
    lebensmittel = [b["lebensmittel"].strip() or z for b, z in zip(benannt, zeilen)]
    wahl = ordne_zu(lebensmittel, kandidaten(lebensmittel, list(p_namen)), g_namen) if p_namen else \
        [{"produkt": "NEU", "produktgruppe": ""} for _ in zeilen]

    zutaten = []
    for zeile, b, l, w in zip(zeilen, benannt, lebensmittel, wahl):
        neu = w["produkt"] == "NEU"
        pname = l if neu else w["produkt"]
        # Ist das neue Lebensmittel dem Namen nach schon da, das vorhandene nehmen
        treffer = next((n for n in p_namen if n.casefold() == pname.casefold()), None)
        if treffer:
            neu, pname = False, treffer
        menge, einheit = menge_einheit(zeile)
        zutaten.append({"zeile": zeile, "menge": menge,
                        "menge_text": "" if menge else (b["menge_text"].strip() or "nach Bedarf"),
                        "einheit": einheit, "produkt": pname, "produkt_id": None if neu else p_namen[pname],
                        "neu": neu, "produktgruppe": w["produktgruppe"] if neu else "", "notiz": b["notiz"].strip()})

    return {"url": url, "name": name, "portionen": portionen(rez.get("recipeYield")),
            "dauer_min": dauer(rez.get("totalTime")), "anleitung": schritte(rez.get("recipeInstructions")),
            "bild": bild_url(seite, rez, url), "zutaten": zutaten, "modell": MODELL}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--trockenlauf", action="store_true")
    args = ap.parse_args()
    inhalt = erkenne(args.url.strip())

    from vorschlaege import beschreibung
    kopf, grund = beschreibung("grocy_rezept", inhalt)
    print(kopf + "\n" + grund)
    if args.trockenlauf:
        print("\nTrockenlauf: kein Vorschlag angelegt.")
        return
    import psycopg
    from psycopg.types.json import Jsonb
    with psycopg.connect(os.environ["DB_DSN"], autocommit=True) as conn:
        alt = conn.execute("UPDATE vorschlag SET status = 'verworfen' WHERE art = 'grocy_rezept' AND status = 'offen' "
                           "AND inhalt->>'url' = %s", (inhalt["url"],)).rowcount
        vid = conn.execute("INSERT INTO vorschlag (art, inhalt) VALUES ('grocy_rezept', %s) RETURNING id",
                           (Jsonb(inhalt),)).fetchone()[0]
    print(f"\nVorschlag {vid} angelegt" + (f" (ersetzt {alt} älteren zum selben Link)" if alt else "") +
          ". Prüfen und übernehmen im Reiter „Vorschläge“.")

if __name__ == "__main__":
    main()
