#!/bin/bash
# Gesamtlauf: alle Schritte in fester Reihenfolge, in einem Wegwerf-Container.
# Schreibt nie in eine Quelle. Was dorthin soll, bleibt als Vorschlag liegen bis
# "vorschlaege.py ja/nein". Ist der PC aus, überspringen die Ollama-Worker ihren Teil.
# Start jeden Abend 22:00 per systemd-User-Timer (systemd/), von Hand mit ./nachtlauf.sh.
# Protokoll unter logs/.
set -u

SCHRITTE="
ingest_paperless
ingest_radicale
ingest_immich
ingest_mail
ingest_gnucash
worker_vertraege
worker_abschnitte
worker_zusammenfassung
worker_felder
worker_tags
worker_paperless_tags
worker_vertragsdokumente
verknuepfe
worker_adressen
worker_personen
worker_kontakte
sync_geburtstage
sync_fotos
"

if [ "${1:-}" = "--im-container" ]; then
    pip install -q --root-user-action=ignore --disable-pip-version-check requests 'psycopg[binary]' || exit 1
    fehler=""
    for s in $SCHRITTE; do
        echo "=== $(date +%H:%M:%S) $s"
        case "$s" in
            # Dokumente mit Tag "Neu" sind in Paperless noch nicht fertig bearbeitet
            worker_felder) extra="--ohne-tag Neu" ;;
            *) extra="" ;;
        esac
        python -u "$s.py" $extra || fehler="$fehler $s"
    done
    echo "=== $(date +%H:%M:%S) offene Vorschläge"
    python -u vorschlaege.py
    echo "=== $(date +%H:%M:%S) Fristen"
    python -u fristen.py || fehler="$fehler fristen"
    if [ -n "$fehler" ]; then
        echo "=== fertig, Fehler in:$fehler"
        exit 1
    fi
    echo "=== fertig ohne Fehler"
    exit 0
fi

cd "$(dirname "$0")"
mkdir -p logs
# Gemeinsame Sperre mit den Läufen aus der Oberfläche (gui/app.py). Läuft dort gerade ein Worker,
# wartet der Nachtlauf bis zu 2 Stunden.
[ -e logs/.katalog-lauf.lock ] || : > logs/.katalog-lauf.lock
exec 9<logs/.katalog-lauf.lock
flock -w 7200 9 || { echo "Ein anderer Lauf ist nach 2 Stunden noch nicht fertig, Abbruch."; exit 1; }
LOG="logs/nachtlauf-$(date +%Y%m%d-%H%M%S).log"
docker run --rm --network host --env-file .env -v "$PWD":/app -w /app \
    -v /opt/stacks/radicale/data/collections/collection-root/martin:/radicale:ro \
    -v "$HOME/finanzen":/finanzen:ro \
    python:3.12-slim bash /app/nachtlauf.sh --im-container 2>&1 | tee "$LOG"
status=${PIPESTATUS[0]}
echo "Protokoll: $LOG"
exit "$status"
