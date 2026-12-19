# katalog-ingest

Ein privater KI-Katalog über die Daten im HomeLab: Paperless-Dokumente, Gmail-Mails, Radicale-Kontakte und Immich-Personen. Alles landet in einer Datenbank, wird durchsuchbar und miteinander verknüpft.

## Rollen

- **Architekt (Mensch):** legt fest, was das System tun soll, und gibt jeden Schreibzugriff auf eine Quelle frei.
- **Builder:** baut den Rahmen, also Schema, Worker, Prompts, JSON-Schemas und Sicherheitsprüfungen.
- **Bewohner (lokales Modell über Ollama):** trifft die inhaltlichen Entscheidungen. Es fasst Dokumente zusammen, zieht Felder heraus und ordnet Tags ein.

Was an eine Quelle geschrieben werden soll, wird zuerst als Eintrag in der Tabelle `vorschlag` angelegt. Erst wenn der Architekt mit `vorschlaege.py ja <id>` zustimmt, wird tatsächlich geschrieben.

## Infrastruktur

| Teil | Ort |
|---|---|
| Postgres 17 mit pgvector (`katalog-db`) | Dockge-Stack `katalog` auf jarvis, Port 5432 nur über localhost |
| Ollama mit `bge-m3` (Embeddings) und `gemma3:12b` (Texte, Felder, Einordnung) | Windows-PC, GTX 1060 mit 3 GB (gemma3 läuft deshalb größtenteils auf der CPU); läuft nachts als Batch |
| Paperless-ngx, Radicale, Immich | eigene Stacks auf jarvis |
| Weboberfläche (`katalog-gui`) | Dockge-Stack `katalog` auf jarvis, http://192.168.1.22:8090 im Heimnetz |

Auf jarvis wird nichts installiert. Jedes Skript läuft in einem Wegwerf-Container:

```sh
docker run --rm --network host --env-file .env -v "$PWD":/app -w /app \
  -v /opt/stacks/radicale/data/collections/collection-root/martin:/radicale:ro \
  python:3.12-slim sh -c "pip install -q requests 'psycopg[binary]' pillow && python -u <skript>.py"
```

Ist der PC aus, brechen die Ollama-Worker ab, ohne etwas zu verändern.

## Pipeline

| Schritt | Skript | Ollama |
|---|---|---|
| 1. Einlesen | `ingest_paperless.py`, `ingest_radicale.py`, `ingest_immich.py` (Personen und Fototage der letzten 10 Jahre), `ingest_mail.py` (Gmail per IMAP, nur lesend, alle neuen Mails), `ingest_gnucash.py` (Buchungen aus GnuCash, nur lesend) | – |
| 1b. Verträge aus den Buchungen ableiten | `worker_vertraege.py` | gemma3 |
| 2. Abschnitte und Embeddings | `worker_abschnitte.py` | bge-m3 |
| 3. Zusammenfassung (nur Dokumente) | `worker_zusammenfassung.py` | gemma3 |
| 4. Feste Felder wie Art, Absender, Betrag, Nummern, Fristen (im Nachtlauf ohne Dokumente mit Tag `Neu`) | `worker_felder.py --ohne-tag Neu` | gemma3 |
| 5. Tags einordnen (Person, Vorgang oder Kategorie) | `worker_tags.py` | gemma3 |
| 5b. Personen-Tags mit Immich-Personen abgleichen (nur Vorschläge) | `worker_personen.py` | gemma3 |
| 5c. Immich-Personen ohne Kontakt abgleichen (nur Vorschläge) | `worker_kontakte.py` | qwen2.5:14b |
| 5c2. Weitere Paperless-Tags vorschlagen (nur Vorschläge, ohne Dokumente mit Tag `Neu`, außer `--mit-neu`) | `worker_paperless_tags.py` | gemma3 |
| 5d. Paperless-Dokumente den Verträgen zuordnen (direkt eingetragen) | `worker_vertragsdokumente.py` | gemma3 |
| 6. Verknüpfen (`--trockenlauf` zählt nur) | `verknuepfe.py` | – |
| 6b. Mail-Adressen den Paperless-Absendern zuordnen (nur Vorschläge) | `worker_adressen.py` | gemma3 |
| 7. Abgleich mit Immich (nur Vorschläge) | `sync_geburtstage.py` (Kontakt → Immich), `sync_fotos.py` (Immich → Kontakt) | – |
| 8. Vorschläge prüfen | `vorschlaege.py`, `vorschlaege.py ja 3 5`, `vorschlaege.py nein 4` | – |

Fragen stellen geht mit `frage.py <Frage>`. Das Modell lässt sich mit `FRAGE_MODELL=…` wählen. Zuerst zerlegt das Modell die Frage in Suchbegriffe, Personen, Zeitraum (Jahre, Monate, von/bis) und ob nach dem Neuesten gefragt ist. Danach laufen eine Ähnlichkeitssuche (bge-m3) und eine Volltextsuche (Postgres, deutsch) über die Abschnitte, deren Ränge per Reciprocal Rank Fusion zusammengeführt werden. `--debug` zeigt den Plan und die Trefferliste, `--json` gibt Antwort und Quellen als JSON aus (für die Oberfläche). Für eine reine Ähnlichkeitssuche gibt es `suche.py <Text>`.

`fristen.py` listet Fristen und Zahlungstermine aus den Feldern der Dokumente: abgelaufene der letzten 14 Tage und anstehende der nächsten 30 Tage (`--tage`, `--zurueck`). Es liest nur und läuft am Ende von `nachtlauf.sh` mit.

Mails werden so verknüpft:

- Jede Adresse aus Von, An und Cc wird ein Knoten (`typ = 'adresse'`), die eigene Adresse aus `MAIL_USER` nicht. Mail → Adresse heißt `von` oder `an`.
- Adresse → Kontakt (`ist`), wenn die Adresse genau so beim Kontakt steht.
- Mail → Paperless-Dokument (`anhang`), wenn ein Anhang denselben Namen hat wie die Originaldatei in Paperless und das Dokument höchstens 7 Tage nach der Mail in Paperless kam oder sein Datum höchstens 14 Tage von der Mail abweicht.
- Mail → vorige Mail im selben Gmail-Verlauf (`folgt`).
- Adresse → Absender (`ist`) entscheidet `worker_adressen.py`: Kandidaten sind Adressen, die ein Wort mit dem Namen des Absenders teilen, höchstens 25 je Absender. Das Modell wählt die passenden aus, sie werden Vorschläge. Jedes Paar wird nur einmal gefragt. `--trockenlauf` zeigt die Kandidaten.

GnuCash: Der Architekt legt eine Kopie seiner GnuCash-Datei in `~/finanzen/` auf jarvis ab (genau eine `*.gnucash`, Sicherungen von GnuCash mit Zeitstempel im Namen zählen nicht; oder `GNUCASH_DATEI` setzen). Der Ordner wird nur lesend als `/finanzen` eingebunden. `ingest_gnucash.py` erkennt XML (gepackt oder nicht) und SQLite, nimmt jede Buchung als Eintrag `buchung` auf und lässt Vorlagen geplanter Buchungen weg. Was in der Datei nicht mehr steht, verschwindet auch aus dem Katalog. `worker_vertraege.py` bildet Gruppen aus Buchungen mit demselben Gegenkonto und derselben Beschreibung ohne Ziffern; Gruppen mit mindestens 3 Buchungen in 3 Monaten fragt es das Modell: Vertrag ja oder nein, Bezeichnung, Partner, Art und Intervall. Jede Gruppe wird einmal gefragt (Tabelle `vertrag_pruefung`, `--neu-pruefen` fragt alle neu). Letzte Zahlung, Anzahl, Summe der letzten 12 Monate und ob der Vertrag noch läuft (letzte Zahlung höchstens zwei Intervalle vor der neuesten Buchung der Datei) rechnet es bei jedem Lauf neu. Beide Skripte geben nur Zahlen aus, keine Namen oder Beträge. `worker_vertragsdokumente.py` sucht zu jedem Vertrag Paperless-Dokumente, deren Absender oder Titel ein Wort mit Partner oder Bezeichnung teilt oder deren Nummern in den Buchungstexten stehen (höchstens 25 je Vertrag), und lässt das Modell entscheiden, welche zum Vertrag gehören. Jedes Paar wird einmal gefragt (Tabelle `vertrag_dokument`), Treffer werden ohne Rückfrage als `beleg` eingetragen. Eine falsche Zuordnung entfernt `--loesen DOKUMENT VERTRAG` (Katalog-IDs) dauerhaft. Claude sieht die Finanzdatei nicht an; Tests laufen mit erfundenen Daten in einer Wegwerf-Datenbank.

`immich_featured_face.py` wählt für jede Person das schärfste Gesichtsfoto als Vorschaubild. Ohne `--apply` macht es nur einen Trockenlauf. Am besten läuft es vor `sync_fotos.py`.

## Oberfläche

Unter http://192.168.1.22:8090 läuft eine Weboberfläche für den Katalog. Sie ist nur im Heimnetz und über WireGuard erreichbar und hat bewusst keinen Login: Wer im Heimnetz ist, sieht alle Dokumente und Mails und kann Vorschläge annehmen.

| Reiter | Inhalt |
|---|---|
| Suche | Volltext- und Ähnlichkeitssuche über alle Abschnitte, optional nach Typ gefiltert, mit markierten Fundstellen |
| Durchblättern | alle Einträge nach Datum, je Typ |
| Frage | Frage an das lokale Modell über `frage.py --json`; die Quellennummern in der Antwort sind anklickbar. Es läuft immer nur eine Frage gleichzeitig. |
| Vorschläge | offene Vorschläge übernehmen oder verwerfen über `vorschlaege.py`, mit denselben Prüfungen wie auf der Kommandozeile |
| Fristen | Ausgabe von `fristen.py` |
| Übersicht | Einträge je Typ und Quelle (eingebettet, offen, Fehler) und Beziehungen je Art |

In der Mitte zeigt ein Graph den gewählten Eintrag mit seinen Beziehungen. Ein Klick öffnet einen Knoten, ein Doppelklick blendet dessen Nachbarn ein. Gestrichelt umrandete Knoten haben noch nicht gezeigte Beziehungen, blaue Kanten sind vom Architekten bestätigt. Rechts stehen die Details: Zusammenfassung, Felder, Tags, Beziehungen, ähnliche Einträge, der Text und ein Link in die Quelle.

Die Suche der Oberfläche fragt das Modell nicht, sie ist deshalb schnell. Sie führt die Ränge der Einträge aus Volltext- und Ähnlichkeitssuche per Reciprocal Rank Fusion zusammen und gewichtet Ähnlichkeitstreffer halb, weil der Volltext bei Namen und Nummern verlässlicher ist. Ist Ollama nicht erreichbar, sucht sie nur im Volltext.

Technik: `gui/app.py` (Flask mit waitress), `gui/static/` (HTML, CSS, JavaScript und Cytoscape.js 3.35.0 als lokale Datei, nichts wird aus dem Internet geladen). Die Oberfläche schreibt nicht selbst in die Datenbank, sondern ruft dafür die Skripte auf. Ändernde Aufrufe verlangen den Kopf `X-Katalog: 1`, damit fremde Webseiten sie nicht auslösen können.

Der Dienst steht im Dockge-Stack `katalog`:

```yaml
  gui:
    image: python:3.12-slim
    container_name: katalog-gui
    restart: unless-stopped
    network_mode: host
    environment:
      GUI_PORT: "8090"
      PYTHONDONTWRITEBYTECODE: "1"
    volumes:
      - /home/martin/katalog-ingest:/app:ro
    working_dir: /app
    command: sh -c "pip install -q --root-user-action=ignore --disable-pip-version-check flask waitress requests 'psycopg[binary]' && python -u gui/app.py"
    depends_on:
      db:
        condition: service_healthy
```

Dockge kann `env_file` außerhalb von `/opt/stacks` nicht prüfen. Deshalb liest `gui/app.py` die `.env` aus dem eingebundenen Ordner selbst, im selben Format wie `docker --env-file`. Nach Änderungen am Code reicht `docker restart katalog-gui`.

## Daten

Die Tabellenstruktur steht in `schema.sql`, das ist ein Dump nur des Schemas. Neu aufsetzen geht so:
`docker exec -i katalog-db psql -U katalog -d katalog < schema.sql`

- `eintrag`: Dokumente, Kontakte, Immich-Personen, Fototage (ein Eintrag je Tag mit Orten, Personen und Bildbeschreibungen) und Knoten (Absender, Personen, Vorgänge) mit `zusammenfassung`, `felder` (jsonb) und `embedding`
- Mails (`typ = 'mail'`, `quelle = 'gmail'`): Kopfzeilen und Text, von Anhängen nur die Namen; Gmail-Labels als Tags `label:…`. Zusammenfassung und Felder gibt es für Mails bisher nicht.
- Buchungen und Verträge (`quelle = 'gnucash'`, `typ = 'buchung'` bzw. `'vertrag'`): Verträge haben `felder` (Art, Partner, Intervall, Betrag, seit, zuletzt, Anzahl, läuft, Summe 12 Monate, Konto). In der Oberfläche sind sie wie alle Einträge sichtbar, also für jeden im Heimnetz (Entscheidung des Architekten).
- `vertrag_pruefung`: die Entscheidung des Modells je Buchungsgruppe
- `tag_pruefung`: welche Paperless-Dokumente `worker_paperless_tags.py` schon geprüft hat und was es wählte
- `vertrag_dokument`: je Paar Vertrag/Dokument, ob es dazugehört (vom Modell oder von Hand gelöst)
- `eintrag.meta` (jsonb): Angaben aus der Quelle, die nur zum Verknüpfen dienen. Bei Mails `thread` (Gmail-Verlauf) und `anhaenge`, bei Dokumenten `datei` (Originaldateiname) und `hinzugefuegt`, bei Buchungen Gegenkonto, Betrag und alle Teile, bei Verträgen die zugehörigen Buchungen.
- `abschnitt`: Textstücke mit Embedding und Volltextindex (`tsv`, berechnet, deutsch) für `frage.py`
- `beziehung`: Verknüpfungen (von, betrifft, gehoert_zu, aehnlich, ist, erwaehnt, zeigt = Fototag → Person, selber_tag = Dokument → Fototag am Dokumentdatum, an = Mail → Empfängeradresse, anhang = Mail → Dokument, folgt = Mail → vorige Mail im Verlauf, zahlung = Buchung → Vertrag, beleg = Dokument → Vertrag). `ableitung = true` heißt berechnet, `false` heißt vom Architekten bestätigt.
- `vorschlag`: offene, übernommene und verworfene Vorschläge
- `tag_klasse`: die Einordnung der Tags durch das Modell. Mit `quelle = 'manuell'` lässt sich eine Einordnung von Hand festlegen, die das Modell nie überschreibt.

## .env

`MAIL_USER`, `MAIL_PASSWORD` (Gmail-App-Passwort), `PAPERLESS_URL`, `PAPERLESS_PUBLIC_URL`, `PAPERLESS_TOKEN`, `DB_DSN`, `OLLAMA_URL`, `IMMICH_URL`, `IMMICH_API_KEY`, `RADICALE_URL`, `RADICALE_USER`, `RADICALE_PASSWORD`; optional `GNUCASH_DATEI`, `VERTRAEGE_MODELL`, `ADRESSEN_MODELL`, `GROCY_URL`, `REZEPT_MODELL`

Die Datei wird nie eingecheckt.

## Git

Die Arbeitskopie liegt auf jarvis in `~/katalog-ingest`, dort laufen die Skripte. GitHub (privat, `bigbadoooff/katalog-ingest`) wird nur vom PC aus beschrieben, damit jarvis keine GitHub-Zugangsdaten braucht.

1. Auf jarvis ändern und committen.
2. Auf dem PC in `C:\Users\engle\jarvis-setup\katalog-ingest` übertragen:
   ```sh
   git pull jarvis main
   git push github main
   ```

Der PC-Klon verwendet das Windows-OpenSSH (`core.sshCommand`), weil der SSH-Schlüssel im Agent des Passwortmanagers liegt.

## Tags für Paperless

`worker_paperless_tags.py` bietet dem Modell alle vorhandenen Paperless-Tags an (ohne Posteingangs-Tags und `Neu`), mit ihrer Einordnung aus `worker_tags.py` (Person, Vorgang, Kategorie) und je zwei Beispieltiteln. Das Modell wählt, welche zusätzlich zu einem Dokument passen; neue Tags erfindet es nicht. Pro Dokument entsteht höchstens ein Vorschlag `paperless_tags`. Erst „Übernehmen“ (oder `vorschlaege.py ja`) fügt die Tags per `bulk_edit modify_tags` in Paperless hinzu; vorhandene Tags bleiben, entfernt wird nichts. Jedes Dokument wird einmal geprüft, `--neu-pruefen` fragt alle neu. Im Reiter „Läufe“ der Oberfläche lässt sich der Worker auch von Hand starten (Probe mit 10 Dokumenten, Trockenlauf, auch Dokumente mit Tag `Neu`).

## Rezepte für Grocy

`rezept_import.py URL` (oder das Feld „Rezept einlesen“ im Reiter „Vorschläge“) liest ein Rezept von einer Webseite und legt einen Vorschlag `grocy_rezept` an. Die Seite muss Rezeptdaten nach schema.org (JSON-LD `Recipe`) enthalten; Name, Zutatenzeilen, Anleitung, Portionen und Dauer kommen von dort. Manche Seiten (z. B. REWE) sperren automatische Abrufe, Chefkoch geht.

- Menge und Einheit liest das Skript selbst aus der Zeile (`750 g`, `1 ½ TL`, `½ Pck.`).
- Das Modell benennt in Schritt 1 je Zeile das Lebensmittel und den Zusatz („mehligkochend“).
- Für jedes Lebensmittel sucht das Skript bis zu sechs mögliche vorhandene Produkte (Namenstreffer, dann Ähnlichkeit mit bge-m3). In Schritt 2 begründet das Modell und wählt eines davon oder NEU mit Produktgruppe.

Abgerufen werden nur öffentliche http(s)-Adressen, auch nach Weiterleitungen, damit die Oberfläche ohne Login keine Geräte im Heimnetz abfragen kann.

Erst „Übernehmen“ schreibt nach Grocy (`GROCY_URL`, Vorgabe `http://192.168.1.22:9284/api`, dort ohne Schlüssel):

1. fehlende Einheiten,
2. neue Produkte, mit dem Lagerort und der Einheit, die die vorhandenen Produkte am häufigsten haben,
3. das Rezept mit Anleitung und Quelllink,
4. die Zutaten, mit „nur prüfen, ob etwas vorrätig ist“. Grocy rechnet damit keine Mengen gegen den Bestand und braucht keine Umrechnung von g oder EL in die Einkaufseinheit. Der Bestand wird bewusst nicht gepflegt.

Gibt es das Rezept schon, wird nichts geschrieben. Den Essensplan und „Fehlendes auf die Einkaufsliste“ macht Grocy selbst.

## Nährwerte (BLS) für Grocy

Quelle: Max Rubner-Institut (2025): Bundeslebensmittelschlüssel (BLS), Version 4.0 – Deutsche
Nährstoffdatenbank. Karlsruhe. DOI: 10.25826/Data20251217-134202-0. Lizenz CC BY 4.0, Download unter
https://blsdb.de/ (ZIP nach `daten/bls/` entpacken).

- `bls_import.py` lädt die 7.140 Lebensmittel mit 138 Nährstoffen je 100 g in die Tabellen `bls` und
  `bls_komponente` (braucht `openpyxl`) und berechnet die Embeddings für die Suche.
- `bls_zuordnung.py [--trockenlauf] [--nur Name1,Name2]` schlägt je Grocy-Produkt einen BLS-Eintrag und das
  Gewicht je Einheit vor (Vorschlag `grocy_naehrwert`). Das Modell nennt erst Fachbegriffe, dann wählt es aus
  der Vorauswahl. „Übernehmen“ speichert die Zuordnung nur im Katalog (`grocy_produkt_bls`).
