"""Lädt den Bundeslebensmittelschlüssel (BLS) 4.0 in die Katalog-Datenbank.

Quelle: Max Rubner-Institut (2025): Bundeslebensmittelschlüssel (BLS), Version 4.0 - Deutsche
Nährstoffdatenbank. Karlsruhe. DOI: 10.25826/Data20251217-134202-0. Lizenz CC BY 4.0.
Download: https://blsdb.de/ (BLS_4_0_2025_DE.zip, entpackt unter daten/bls/).

Tabellen:
  bls_komponente  Nährstoff-Code (EuroFIR, z. B. ENERCC, LACS), Name, Einheit
  bls             ein Lebensmittel je Zeile; werte = {Code: Wert je 100 g}; embedding für die Suche
  grocy_produkt_bls  Zuordnung Grocy-Produkt -> BLS-Eintrag und Gramm je Einheit (füllt erst
                  "Übernehmen" eines Vorschlags grocy_naehrwert)

Liest nur die Datei und schreibt nur in den Katalog. Ohne Ollama (PC aus) fehlen nur die
Embeddings; ein späterer Aufruf ergänzt sie.

Aufruf (braucht openpyxl):  python bls_import.py [Pfad zur Daten-xlsx]
"""
import os, re, sys, glob, requests, psycopg

OLLAMA = os.environ["OLLAMA_URL"].rstrip("/")
STANDARD = "daten/bls/BLS_4_0_2025_DE/BLS_4_0_Daten_2025_DE.xlsx"

TABELLEN = """
CREATE TABLE IF NOT EXISTS bls_komponente (
    code text PRIMARY KEY, name text NOT NULL, einheit text NOT NULL);
CREATE TABLE IF NOT EXISTS bls (
    code text PRIMARY KEY, name text NOT NULL, name_en text, werte jsonb NOT NULL,
    hinweis text, embedding vector(1024));
CREATE INDEX IF NOT EXISTS bls_embedding_idx ON bls USING hnsw (embedding vector_cosine_ops);
CREATE TABLE IF NOT EXISTS grocy_produkt_bls (
    produkt_id integer PRIMARY KEY, produkt text NOT NULL, bls_code text NOT NULL REFERENCES bls(code),
    gramm_je_einheit jsonb NOT NULL DEFAULT '{}', vorschlag_id bigint, uebernommen_am timestamptz DEFAULT now());
"""

def zahl(v):
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None

def main():
    import openpyxl
    from psycopg.types.json import Jsonb
    pfad = sys.argv[1] if len(sys.argv) > 1 else STANDARD
    if not os.path.exists(pfad):
        treffer = glob.glob("daten/bls/**/*Daten*.xlsx", recursive=True)
        if not treffer:
            sys.exit(f"{pfad} fehlt: BLS von https://blsdb.de/ laden und unter daten/bls/ entpacken")
        pfad = treffer[0]
    ws = openpyxl.load_workbook(pfad, read_only=True).worksheets[0]
    zeilen = ws.iter_rows(values_only=True)
    kopf = [str(k or "") for k in next(zeilen)]
    # Wert-Spalten: "LACS Lactose [g/100g]"; daneben "... Datenherkunft" und "... Referenz"
    spalten = {}
    for i, k in enumerate(kopf):
        m = re.fullmatch(r"([A-Z0-9_:]+) (.+?) \[(.+?)/100g\]", k)
        if m:
            spalten[i] = (m.group(1), m.group(2), m.group(3))
    hinweis = kopf.index("Hinweis") if "Hinweis" in kopf else None
    if not spalten or kopf[:3] != ["BLS Code", "Lebensmittelbezeichnung", "Food name"]:
        sys.exit(f"Unerwarteter Aufbau der Datei: {kopf[:4]}")

    with psycopg.connect(os.environ["DB_DSN"], autocommit=True) as conn:
        conn.execute(TABELLEN)
        for code, name, einheit in spalten.values():
            conn.execute("INSERT INTO bls_komponente VALUES (%s, %s, %s) ON CONFLICT (code) DO UPDATE "
                         "SET name = EXCLUDED.name, einheit = EXCLUDED.einheit", (code, name, einheit))
        n = 0
        with conn.transaction():
            for z in zeilen:
                if not z or not z[0]:
                    continue
                werte = {c: w for i, (c, _, _) in spalten.items() if (w := zahl(z[i])) is not None}
                conn.execute("""INSERT INTO bls (code, name, name_en, werte, hinweis) VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (code) DO UPDATE SET werte = EXCLUDED.werte, hinweis = EXCLUDED.hinweis,
                        embedding = CASE WHEN bls.name = EXCLUDED.name THEN bls.embedding END,
                        name = EXCLUDED.name, name_en = EXCLUDED.name_en""",
                             (z[0], z[1], z[2], Jsonb(werte), z[hinweis] if hinweis is not None else None))
                n += 1
        print(f"{n} Lebensmittel, {len(spalten)} Nährstoffe geladen")

        offen = conn.execute("SELECT code, name FROM bls WHERE embedding IS NULL ORDER BY code").fetchall()
        if not offen:
            return
        try:
            requests.get(OLLAMA, timeout=5)
        except requests.RequestException:
            print(f"Ollama nicht erreichbar: {len(offen)} Embeddings fehlen, später erneut aufrufen")
            return
        for s in range(0, len(offen), 64):
            teil = offen[s:s + 64]
            r = requests.post(f"{OLLAMA}/api/embed", json={"model": "bge-m3", "input": [t[1] for t in teil]},
                              timeout=600)
            r.raise_for_status()
            with conn.transaction():
                for (code, _), v in zip(teil, r.json()["embeddings"]):
                    conn.execute("UPDATE bls SET embedding = %s::vector WHERE code = %s", (str(v), code))
            print(f"  Embeddings {min(s + 64, len(offen))}/{len(offen)}", flush=True)

if __name__ == "__main__":
    main()
