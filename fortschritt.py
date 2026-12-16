"""Fortschritt für die Oberfläche: Zeilen "@@fortschritt <fertig> <gesamt>".

Nur aktiv, wenn KATALOG_FORTSCHRITT gesetzt ist (das tut gui/app.py beim Start eines Laufs);
im Nachtlauf bleibt die Ausgabe wie bisher. Die Oberfläche blendet die Zeilen aus und zeigt
stattdessen einen Balken mit geschätzter Restzeit. Enthält nur Zahlen.
"""
import os

AKTIV = bool(os.environ.get("KATALOG_FORTSCHRITT"))

def melde(fertig, gesamt):
    if AKTIV and gesamt:
        print(f"@@fortschritt {fertig} {gesamt}", flush=True)
