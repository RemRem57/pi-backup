#!/usr/bin/env python3
"""nas-led — affiche l'état du NAS sur la LED du Raspberry Pi 5.

Usage : sudo nas-led            boucle principale (lancée par systemd)
        sudo nas-led --demo     fait défiler les 5 états
        sudo nas-led --status   affiche l'état calculé, sans toucher à la LED

  vert lent      tout va bien
  orange lent    backup à faire : brancher le HDD
  orange rapide  HDD en cours d'utilisation : NE PAS débrancher
  rouge lent     alerte Grafana active, ou Grafana injoignable / pas encore démarré
  rouge rapide   grave : RAID ou backup échoué
  orange fixe    arrêt du Pi en cours (puis rouge fixe : Pi éteint)
  éteinte        nas-led ne tourne plus

Les seuils restent dans Grafana : ce script ne fait que lire les alertes actives.
"""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request
from pathlib import Path

LEDS = Path(os.environ.get("NAS_LED_SYSFS", "/sys/class/leds"))
GRAFANA = os.environ.get("NAS_LED_GRAFANA", "http://localhost:3000")
TOKEN_FILE = Path(os.environ.get("NAS_LED_TOKEN", "/appdata/pi-backup/.grafana-token"))
LOCK = Path(os.environ.get("NAS_LED_LOCK", "/var/lock/pi-backup.lock"))
HDD_MOUNT = "/srv/dev-disk-by-uuid-686E-B978"

POLL = 20          # secondes entre deux lectures de Grafana
POLL_INIT = 5      # idem, tant que Grafana n'a jamais répondu (boot)
STALE = 120        # sans réponse de Grafana depuis ce délai : rouge lent

# Nom d'alerte (minuscules, sans accents) -> état. Le premier motif trouvé gagne,
# toute autre alerte active donne "warning".
RULES = [
    (r"disque en panne|array (pas actif|degrade)", "critical"),
    (r"backup.*echoue", "critical"),
    (r"backup.*trop ancien", "due"),
]
SEVERITY = ["ok", "due", "warning", "critical"]

# état -> (LED à pulser, durée allumée en ms, période en s)
GREEN, ORANGE, RED = ("ACT",), ("ACT", "PWR"), ("PWR",)
STATES = {
    "ok":       (GREEN,  600, 3.0),
    "due":      (ORANGE, 600, 3.0),
    "busy":     (ORANGE, 150, 0.4),
    "warning":  (RED,    600, 3.0),
    "critical": (RED,    150, 0.4),
}


# --- LED ---------------------------------------------------------------------
# Mode oneshot : le noyau éteint lui-même la LED après chaque pulsation, donc
# LED éteinte si le script meurt. Sur ce Pi, ACT est inversée (0 = allumée) :
# invert=1 lui donne un repos éteint, et sa durée allumée est alors delay_off.

def write(led, name, value):
    (LEDS / led / name).write_text(str(value))


def setup():
    os.system("modprobe -q ledtrig-oneshot")
    for led in ("ACT", "PWR"):
        write(led, "trigger", "oneshot")
        write(led, "invert", int(led == "ACT"))


def set_duration(ms):
    for led, lit, dark in (("ACT", "delay_off", "delay_on"),
                           ("PWR", "delay_on", "delay_off")):
        write(led, lit, ms)
        write(led, dark, 50)


def pulse(state):
    for led in STATES[state][0]:
        write(led, "shot", 1)


def on_sigterm(*_):
    """Arrêt du Pi : orange fixe, que le noyau garde après la fin du script.
    Simple arrêt du service : LED éteinte."""
    system = subprocess.run(["systemctl", "is-system-running"],
                            capture_output=True, text=True).stdout.strip()
    halting = system == "stopping"
    for led in ("ACT", "PWR"):
        write(led, "trigger", "none")
    write("ACT", "brightness", 0 if halting else 1)   # inversée : 0 = allumée
    write("PWR", "brightness", 1 if halting else 0)
    print("arrêt du Pi en cours" if halting else "arrêt du service", flush=True)
    sys.exit(0)


# --- État --------------------------------------------------------------------

def hdd_busy():
    """Verrou de backup-now détenu, ou HDD encore monté (démontage échoué)."""
    if any(line.split()[1] == HDD_MOUNT for line in open("/proc/mounts")):
        return True
    # Lecture passive : prendre le flock, même un instant, ferait avorter backup-now.
    try:
        inode = str(LOCK.stat().st_ino)
    except FileNotFoundError:
        return False
    return any(inode == field.rsplit(":", 1)[-1]
               for line in open("/proc/locks") if "FLOCK" in line and "->" not in line
               for field in line.split() if field.count(":") == 2)


def classify(name):
    plain = unicodedata.normalize("NFKD", name.lower()).encode("ascii", "ignore").decode()
    return next((state for rx, state in RULES if re.search(rx, plain)), "warning")


def active_alerts():
    req = urllib.request.Request(
        GRAFANA + "/api/alertmanager/grafana/api/v2/alerts"
                  "?active=true&silenced=false&inhibited=false",
        headers={"Authorization": "Bearer " + TOKEN_FILE.read_text().strip()})
    with urllib.request.urlopen(req, timeout=10) as r:
        labels = [a["labels"] for a in json.load(r)]
    # Sur "No Data"/"Error", Grafana met le vrai nom de la règle dans rulename.
    # La mesure manque alors : c'est un warning, quelle que soit la règle.
    return sorted({(l.get("rulename") or l["alertname"],
                    "warning" if l["alertname"].startswith("Datasource")
                    else classify(l["alertname"])) for l in labels})


class Watcher(threading.Thread):
    """Interroge Grafana à part, pour qu'une lenteur ne fige pas la LED."""

    def __init__(self):
        super().__init__(daemon=True)
        self.alerts, self.last_ok = [], None   # None : aucune réponse depuis le démarrage

    def run(self):
        while True:
            try:
                self.alerts = active_alerts()
                self.last_ok = time.monotonic()
            except Exception as e:
                print(f"Grafana injoignable : {e}", flush=True)
            time.sleep(POLL if self.last_ok else POLL_INIT)

    def state(self):
        if hdd_busy():
            return "busy"
        found = [s for _, s in self.alerts]
        if self.last_ok is None or time.monotonic() - self.last_ok > STALE:
            found.append("warning")
        return max(found, key=SEVERITY.index, default="ok")


# --- Commandes ---------------------------------------------------------------

def demo():
    setup()
    for state, (_, ms, period) in STATES.items():
        print(state, flush=True)
        set_duration(ms)
        end = time.monotonic() + 9
        while time.monotonic() < end:
            pulse(state)
            time.sleep(period)
        time.sleep(1.5)


def status():
    print("HDD occupé :", "oui" if hdd_busy() else "non")
    alerts = active_alerts()
    for name, state in alerts:
        print(f"  {state:<9} {name}")
    if not alerts:
        print("Aucune alerte active")


def main():
    setup()
    watcher = Watcher()
    watcher.start()
    signal.signal(signal.SIGTERM, on_sigterm)
    time.sleep(1)      # laisse passer la première réponse : pas de flash rouge au restart
    current = None
    while True:
        state = watcher.state()
        if state != current:
            print(f"état : {current} -> {state} {[n for n, _ in watcher.alerts]}", flush=True)
            set_duration(STATES[state][1])
            current = state
        pulse(state)
        time.sleep(STATES[state][2])


if __name__ == "__main__":
    {"--demo": demo, "--status": status}.get(sys.argv[1] if len(sys.argv) > 1 else "", main)()
