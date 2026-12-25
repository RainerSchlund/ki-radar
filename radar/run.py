"""Tageslauf: abrufen → Bekanntes filtern → kuratieren → Dashboard → veröffentlichen.

  python3 radar/run.py              # Tageslauf inkl. git push
  python3 radar/run.py --no-publish # alles außer push
  python3 radar/run.py --force      # auch wenn heute schon gelaufen
  python3 radar/run.py --render     # nur Seiten neu erzeugen
  python3 radar/run.py --pruefen    # Repo-Prüfung + Leitstand-Export für heute nachholen (ohne Abruf)

Schlägt Abruf oder Kuratierung fehl, wird NICHTS ins Archiv geschrieben
(Exit 1) — der nächste Versuch holt alles nach. Scheitern dagegen Repo-Prüfung oder
Leitstand-Bericht, läuft der Tag ohne sie weiter; das steht im Log und auf der Tagesseite.
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from archive import Archive  # noqa: E402
from curate import curate  # noqa: E402
from fetch_github import GitHubFetcher  # noqa: E402
from fetch_news import NewsFetcher  # noqa: E402
from fetch_reddit import RedditFetcher  # noqa: E402
import leitstand  # noqa: E402
from pruefung import review_top  # noqa: E402
import render  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATUS = os.path.join(ROOT, "archive", "status.json")
# Quelle → (Abrufer, Anzeigename). Jede Quelle wird getrennt abgerufen und kuratiert.
SOURCES = {"news": (NewsFetcher, "News"), "github": (GitHubFetcher, "GitHub"),
           "reddit": (RedditFetcher, "Reddit")}


def active_sources(cfg):
    """Quellen, die nicht per "enabled": false in config.json abgeschaltet sind."""
    return [k for k in SOURCES if cfg[k].get("enabled", True)]


def fill_missing(day, cfg):
    """Nicht abgerufene Quellen leer ergänzen; abgeschaltete tragen "aus" und werden nicht angezeigt."""
    active = active_sources(cfg)
    for k in SOURCES:
        empty = {"headline": "", "items": [], "candidates": 0, "fetched": 0, "failures": []}
        day.setdefault(k, empty if k in active else {**empty, "aus": True})


def result_text(day):
    names = {"news": "News", "github": "Repos", "reddit": "Reddit-Beiträge"}
    return ", ".join(f"{len(day[k]['items'])} {names[k]}" for k in SOURCES if not day[k].get("aus"))


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    with open(os.path.join(ROOT, "logs", "run.log"), "a") as f:
        f.write(line + "\n")


def git(*args, check=True):
    return subprocess.run(["git", *args], cwd=ROOT, check=check, capture_output=True, text=True)


def publish(today, has_news):
    git("add", "docs", "archive")
    if not git("diff", "--cached", "--quiet", check=False).returncode:
        log("publish: nichts zu committen")
        return
    msg = f"Radar {today}: " + ("neue Ausgabe" if has_news else "keine Neuigkeiten")
    git("commit", "-m", msg)
    git("pull", "--rebase", "--autostash")
    git("push")
    log("publish: gepusht")


def no_mentions(text):
    """Verhindert, dass '@name' aus Fremdtext im Issue echte GitHub-Nutzer anpingt."""
    return (text or "").replace("@", "@\u200b")


def latest_json(cfg, day):
    def top(items, n=5):
        return [{"title": no_mentions(i.get("headline_de") or i.get("full_name")
                                      or i.get("title")),
                 "what": no_mentions(i["what"]), "importance": i["importance"]}
                for i in items[:n]]
    return {
        "date": day["date"],
        "url": f"{cfg['site_url']}/days/{day['date']}.html",
        "archive_url": f"{cfg['site_url']}/",
        "notify": cfg.get("notify_github_user"),
        "news": {"count": len(day["news"]["items"]), "headline": no_mentions(day["news"]["headline"]),
                 "top": top(day["news"]["items"], 7)},
        "github": {"count": len(day["github"]["items"]), "headline": no_mentions(day["github"]["headline"]),
                   "top": top(day["github"]["items"])},
        "reddit": {"count": len(day["reddit"]["items"]), "headline": no_mentions(day["reddit"]["headline"]),
                   "top": top(day["reddit"]["items"]), "aus": bool(day["reddit"].get("aus"))},
    }


def enrich(day, cfg, today, review=True):
    """Repo-Prüfung der Top-N und Leitstand-Export. Scheitert etwas, wird es vermerkt
    (day['hinweise'], Log) — der Lauf geht weiter."""
    notes = []
    if review:
        failed = review_top(day["github"]["items"], cfg, today, log)
        if failed:
            notes.append(f"Repo-Prüfung gescheitert für {len(failed)} Repo(s): {', '.join(failed)}")
    try:
        leitstand.export(day, cfg, log)
        if day.get("leitstand_report", {}).get("fehler"):
            notes.append("Leitstand-Bericht gescheitert (Ersatztext)")
    except Exception as e:
        log(f"FEHLER Leitstand-Export: {type(e).__name__}: {e}")
        notes.append("Leitstand-Export gescheitert")
    day["hinweise"] = notes
    for n in notes:
        log("VERMERK " + n)
    return notes


def run(args):
    with open(os.path.join(ROOT, "config.json")) as f:
        cfg = json.load(f)
    today = date.today()
    day_file = os.path.join(ROOT, "archive", "items", f"{today}.json")
    status = {}
    if os.path.exists(STATUS):
        with open(STATUS) as f:
            status = json.load(f)

    if args.render:
        render.render_all(status)
        return 0
    if args.pruefen:
        if not os.path.exists(day_file):
            log(f"--pruefen: keine Ausgabe für {today}")
            return 1
        with open(day_file) as f:
            day = json.load(f)
        enrich(day, cfg, today)
        with open(day_file, "w") as f:
            json.dump(day, f, indent=1, ensure_ascii=False)
        render.render_all(status)
        if args.publish:
            publish(today, True)
        return 0
    if status.get("last_date") == today.isoformat() and not (args.force or args.only):
        log(f"heute ({today}) schon gelaufen — nichts zu tun")
        return 0

    sources = args.only or active_sources(cfg)
    fetchers = {k: SOURCES[k][0](cfg[k], log=log) for k in sources}
    with ThreadPoolExecutor(len(fetchers)) as ex:
        jobs = {k: ex.submit(f.fetch) for k, f in fetchers.items()}
        fetched = {k: j.result() for k, j in jobs.items()}
    if not any(fetched.values()):
        log("Abruf leer — offline? Abbruch ohne Archiv-Eintrag")
        return 1

    arc = Archive(os.path.join(ROOT, "archive", "seen.json"))
    new = {k: arc.filter_new(v, today, cfg["reject_cooldown_days"]) for k, v in fetched.items()}
    log("neu: " + ", ".join(f"{SOURCES[k][1]} {len(new[k])}/{len(fetched[k])}" for k in sources))

    # Bestehende Tagesausgabe (z. B. bei --only) wird ergänzt, nicht ersetzt.
    day = {"date": today.isoformat()}
    if os.path.exists(day_file):
        with open(day_file) as f:
            day = json.load(f)
    for k in sources:
        recent = (arc.recent_titles(today, cfg["news"]["recent_titles_days"])
                  if k == "news" else ())
        head, items = curate(k, new[k], cfg["model"], cfg["max_items_per_source"], recent=recent,
                             einsatz=cfg.get("einsatz", ()))
        log(f"kuratiert {SOURCES[k][1]}: {len(items)}")
        old = day.get(k)
        if old and old["items"]:
            items = old["items"] + items
            head = old["headline"] + (" " + head if new[k] else "")
        day[k] = {"headline": head, "items": items, "candidates": len(new[k]),
                  "fetched": len(fetched[k]), "failures": fetchers[k].failures}
        arc.record(new[k], {i["key"] for i in items}, today)
        if k == "news":
            arc.remember_titles([i["headline_de"] for i in items if i.get("headline_de")], today)
    fill_missing(day, cfg)
    notes = enrich(day, cfg, today, review="github" in sources)
    day["generated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    counts = {k: len(day[k]["items"]) for k in SOURCES}
    has_news = any(counts.values())
    with open(day_file, "w") as f:
        json.dump(day, f, indent=1, ensure_ascii=False)
    arc.save()

    status = {"last_date": today.isoformat(),
              "last_check": datetime.now().strftime("%Y-%m-%d %H:%M"),
              "last_result": result_text(day) if has_news else "keine Neuigkeiten"}
    with open(STATUS, "w") as f:
        json.dump(status, f, indent=1, ensure_ascii=False)
    if has_news:
        with open(os.path.join(ROOT, "docs", "latest.json"), "w") as f:
            json.dump(latest_json(cfg, day), f, indent=1, ensure_ascii=False)
    render.render_all(status)
    log(f"fertig: {status['last_result']}" + (f" — Vermerke: {'; '.join(notes)}" if notes else ""))
    if args.publish:
        publish(today, has_news)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-publish", dest="publish", action="store_false")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--render", action="store_true")
    ap.add_argument("--pruefen", action="store_true",
                    help="Repo-Prüfung + Leitstand-Export für die heutige Ausgabe nachholen")
    ap.add_argument("--only", nargs="+", choices=["news", "github", "reddit"],
                    help="nur diese Quellen; Ergebnis wird in die heutige Ausgabe eingefügt")
    args = ap.parse_args()
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    with open(os.path.join(ROOT, "logs", ".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("läuft bereits — Abbruch")
            return 0
        try:
            return run(args)
        except Exception as e:
            log(f"FEHLER: {type(e).__name__}: {e}")
            return 1


if __name__ == "__main__":
    sys.exit(main())
