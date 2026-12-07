#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Debatclub
=========

Alles in een bestand. Start met:

    python debatclub.py

Daarna open je de site op deze laptop (http://localhost:8321) of op een
telefoon in hetzelfde wifi netwerk (het adres staat in het venster).

Wat het doet:
  * Leerlingen dienen stellingen in. Een eerlijke wachtrij zorgt dat ieders
    stelling een keer aan de beurt komt (wie nog niets heeft gedebatteerd gaat voor).
  * Twee sprekers debatteren, ieder met een eigen USB microfoon (of samen met
    een laptopmicrofoon, dan kiest de moderator wie er praat).
  * Lokale spraakherkenning met Whisper (faster-whisper, draait op de CPU).
  * Het publiek kan vanaf de telefoon een fact check aanvragen. Het debat
    staat dan stil tot er een unaniem besluit is.
  * Na afloop komt er een leesbaar verslag (Markdown) en optioneel een opname (WAV).

Er is bewust geen ledensysteem: wil je komen, dan kom je.
"""
from __future__ import annotations

import argparse
import collections
import copy
import datetime as dt
import html as htmlmod
import http.server
import importlib.util
import json
import os
import queue
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import wave
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSIE = "1.0.1"
BEVROREN = getattr(sys, "frozen", False)          # True als dit de .exe versie is
# Bij de exe komen config en data naast het .exe bestand, niet in een tijdelijke map.
APP_DIR = Path(sys.executable).resolve().parent if BEVROREN else Path(__file__).resolve().parent
DATA = APP_DIR / "debatclub_data"
CONFIG_PATH = APP_DIR / "debatclub_config.json"
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

# ===========================================================================
# Afhankelijkheden (worden bij de eerste start automatisch geinstalleerd)
# ===========================================================================
PAKKETTEN = {"numpy": "numpy", "sounddevice": "sounddevice", "faster_whisper": "faster-whisper"}


def installeer_ontbrekende():
    if BEVROREN:            # in de exe zit alles al ingebouwd
        return
    missend = [pip for mod, pip in PAKKETTEN.items() if importlib.util.find_spec(mod) is None]
    if not missend:
        return
    print("Eerste start: deze pakketten worden geinstalleerd:", ", ".join(missend))
    print("Dat kan een paar minuten duren en heeft eenmalig internet nodig.\n")
    try:
        subprocess.call([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *missend])
    except Exception as e:
        print("Installeren lukte niet:", e)
    importlib.invalidate_caches()


np = None
sd = None
AUDIO_FOUT = ""


def laad_audio_modules():
    global np, sd, AUDIO_FOUT
    try:
        import numpy as _np
        np = _np
    except Exception as e:
        AUDIO_FOUT = f"numpy ontbreekt ({e})"
        return
    try:
        import sounddevice as _sd
        sd = _sd
    except Exception as e:
        AUDIO_FOUT = f"sounddevice werkt niet ({e})"


# ===========================================================================
# Instellingen
# ===========================================================================
DEFAULTS = {
    # Branding: alles is in Beheer > Instellingen aan te passen.
    "club_naam": "Debatclub",
    "school": "",                  # naam van je school of organisatie (mag leeg)
    "ondertitel": "Iedereen mag komen, niemand hoeft lid te worden. Dien een stelling in, kom luisteren of ga zelf de discussie aan.",
    "kleuren": {"hoofd": "#1f2a5a", "accent": "#3d6df2"},
    "beheer_pincode": "1234",
    "schema": {"dag": "donderdag", "tijd": "15:30", "duur_minuten": 45, "plek": ""},
    "server": {"host": "0.0.0.0", "poort": 8321},
    "whisper": {"model": "base", "taal": "nl", "threads": 0, "vooraf_laden": True},
    "audio": {
        "modus": "twee",            # "twee" = twee USB microfoons, "een" = een (laptop)microfoon
        "mic_a": None, "mic_b": None, "mic_m": None,
        "versterking_a": 1.0, "versterking_b": 1.0, "versterking_m": 3.0,
        "auto_versterking": True,   # normaliseert elk fragment voor Whisper
        "drempel": 0.01,            # minimale geluidssterkte om spraak te herkennen
        "dominantie": 1.4,          # hoeveel harder je eigen mic moet zijn dan de andere
        "stilte_sec": 0.8,
        "max_fragment_sec": 12,
        "min_spraak_sec": 0.4,
    },
    "debat": {"spreektijd_minuten": 3, "opnemen": False},
}
DAGEN = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]
MAANDEN = ["januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus",
           "september", "oktober", "november", "december"]
WHISPER_MODELLEN = ["tiny", "base", "small"]


def _merge(basis, extra):
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(basis.get(k), dict):
            _merge(basis[k], v)
        else:
            basis[k] = v
    return basis


def laad_config():
    cfg = copy.deepcopy(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            _merge(cfg, json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as e:
            print(f"Let op: {CONFIG_PATH.name} kon niet gelezen worden ({e}). Standaardwaarden worden gebruikt.")
    else:
        bewaar_config(cfg)
    return cfg


_config_lock = threading.Lock()


def bewaar_config(cfg):
    with _config_lock:
        tmp = CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)


def volgende_sessie(schema, nu=None):
    """Geeft (start, nu_bezig) van de eerstvolgende vaste debatsessie."""
    nu = nu or dt.datetime.now()
    try:
        dag = DAGEN.index(str(schema.get("dag", "")).strip().lower())
        uu, mm = (int(x) for x in str(schema.get("tijd", "15:30")).split(":"))
    except Exception:
        return None, False
    duur = dt.timedelta(minutes=int(schema.get("duur_minuten", 45) or 45))
    start = nu.replace(hour=uu, minute=mm, second=0, microsecond=0) + dt.timedelta(days=(dag - nu.weekday()) % 7)
    if start + duur <= nu:
        start += dt.timedelta(days=7)
    return start, start <= nu < start + duur


def datum_tekst(d, met_jaar=False):
    s = f"{DAGEN[d.weekday()]} {d.day} {MAANDEN[d.month - 1]}"
    return s + (f" {d.year}" if met_jaar else "")


def mmss(sec):
    sec = int(max(0, sec or 0))
    return f"{sec // 60:02d}:{sec % 60:02d}"


# ===========================================================================
# Database
# ===========================================================================
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS topics(
  id INTEGER PRIMARY KEY, text TEXT NOT NULL, submitter TEXT NOT NULL, submitter_key TEXT NOT NULL,
  created_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'wacht', debate_id INTEGER);
CREATE TABLE IF NOT EXISTS debates(
  id INTEGER PRIMARY KEY, topic_id INTEGER, stelling TEXT NOT NULL, ingediend_door TEXT,
  speaker_a TEXT, speaker_b TEXT, side_a TEXT, side_b TEXT, mode TEXT,
  started_at REAL, ended_at REAL, recorded INTEGER DEFAULT 0, log_path TEXT,
  spoken_a REAL DEFAULT 0, spoken_b REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS entries(
  id INTEGER PRIMARY KEY, debate_id INTEGER NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL,
  label TEXT, speaker TEXT, text TEXT NOT NULL, factcheck_id INTEGER);
CREATE INDEX IF NOT EXISTS idx_entries ON entries(debate_id, id);
CREATE TABLE IF NOT EXISTS factchecks(
  id INTEGER PRIMARY KEY, debate_id INTEGER NOT NULL, created_at REAL NOT NULL, claim TEXT NOT NULL,
  reporter TEXT, status TEXT NOT NULL DEFAULT 'open', conclusion TEXT, resolved_at REAL);
"""


class DB:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA_SQL)

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        r = self.q(sql, args)
        return r[0] if r else None

    def x(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid


def naam_sleutel(naam):
    return " ".join(str(naam).lower().split())


def wachtrij(db):
    """Eerlijke volgorde: wie het minst gedebatteerd heeft gaat voor, daarna wie het eerst indiende."""
    open_ = db.q("SELECT * FROM topics WHERE status='wacht' ORDER BY created_at, id")
    teller = {r["k"]: r["c"] for r in db.q(
        "SELECT submitter_key k, COUNT(*) c FROM topics WHERE status IN ('gedebatteerd','bezig') GROUP BY submitter_key")}
    uit = []
    rest = list(open_)
    while rest:
        beste = min(rest, key=lambda r: (teller.get(r["submitter_key"], 0), r["created_at"], r["id"]))
        rest.remove(beste)
        teller[beste["submitter_key"]] = teller.get(beste["submitter_key"], 0) + 1
        uit.append(beste)
    return uit


class ApiFout(Exception):
    def __init__(self, bericht, code=400):
        super().__init__(bericht)
        self.code = code


# ===========================================================================
# Audio: opname, versterking en spraakdetectie
# ===========================================================================
TARGET_SR = 16000
BLOK_SEC = 0.05
PREROLL_BLOKKEN = 6


def lijst_microfoons():
    if sd is None:
        return []
    uit = []
    try:
        apis = sd.query_hostapis()
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] <= 0:
                continue
            api = apis[d["hostapi"]]["name"]
            if "WDM-KS" in api:      # geeft op Windows vaak problemen
                continue
            uit.append({"index": i, "naam": d["name"], "api": api, "sleutel": f"{d['name']}|{api}",
                        "samplerate": int(d["default_samplerate"])})
    except Exception:
        pass
    volgorde = {"MME": 0, "Windows WASAPI": 1, "Windows DirectSound": 2}
    uit.sort(key=lambda m: (volgorde.get(m["api"], 3), m["index"]))
    return uit


def zoek_apparaat(spec):
    """Een opgeslagen microfoon (naam|api of index) terugvinden, ook als de indexen verschoven zijn."""
    if spec in (None, "", "standaard"):
        return None
    if isinstance(spec, int) or str(spec).isdigit():
        return int(spec)
    naam, _, api = str(spec).partition("|")
    for m in lijst_microfoons():
        if m["naam"] == naam and (not api or m["api"] == api):
            return m["index"]
    for m in lijst_microfoons():
        if m["naam"] == naam:
            return m["index"]
    raise ApiFout(f"Microfoon niet gevonden: {naam}. Zit hij in de laptop?")


def resample(x, sr):
    if sr == TARGET_SR:
        return x.astype(np.float32, copy=False)
    if sr % TARGET_SR == 0:
        f = sr // TARGET_SR
        m = len(x) // f * f
        return x[:m].reshape(-1, f).mean(axis=1).astype(np.float32)
    n = max(1, int(round(len(x) * TARGET_SR / sr)))
    return np.interp(np.arange(n) * (sr / TARGET_SR), np.arange(len(x)), x).astype(np.float32)


class Segmenter:
    """Knipt een audiostroom in spraakfragmenten.

    Leert zelf het ruisniveau, zodat een versterkte laptopmicrofoon (met meer ruis)
    niet de hele tijd 'spraak' denkt te horen. Bij twee microfoons telt een blok
    alleen als spraak wanneer deze microfoon duidelijk harder is dan de andere.
    """

    def __init__(self, acfg):
        self.basis = float(acfg.get("drempel", 0.01))
        self.dom = float(acfg.get("dominantie", 1.4))
        self.stilte = float(acfg.get("stilte_sec", 0.8))
        self.max = float(acfg.get("max_fragment_sec", 12))
        self.min_spraak = float(acfg.get("min_spraak_sec", 0.4))
        self.ruis = self.basis / 3
        self.preroll = collections.deque(maxlen=PREROLL_BLOKKEN)
        self.reset()

    @property
    def drempel(self):
        return max(self.basis, self.ruis * 3.0)

    @property
    def actief(self):
        return self.start is not None

    def reset(self):
        self.seg, self.start, self.stil, self.spraak, self.lengte = [], None, 0.0, 0.0, 0.0

    def feed(self, t, y, lvl, ander=0.0):
        d = len(y) / TARGET_SR
        if self.start is None:
            if lvl >= self.drempel and lvl >= ander * self.dom:
                pre = list(self.preroll)
                self.preroll.clear()
                self.seg = [b for _, b in pre] + [y]
                self.start = pre[0][0] if pre else t
                self.lengte = sum(len(b) for b in self.seg) / TARGET_SR
                self.spraak, self.stil = d, 0.0
            else:
                self.preroll.append((t, y))
            self._leer_ruis(lvl)
            return None
        self._leer_ruis(lvl)
        self.seg.append(y)
        self.lengte += d
        if lvl >= self.drempel * 0.7 and lvl >= ander:
            self.stil = 0.0
            self.spraak += d
        else:
            self.stil += d
        if self.stil >= self.stilte or self.lengte >= self.max:
            return self.flush()
        return None

    def _leer_ruis(self, lvl):
        # Ruisvloer: daalt snel, stijgt langzaam (ongeveer 10 seconden).
        # Pauzes tussen woorden houden hem laag, constante ruis van een versterkte mic tilt hem op.
        if lvl < self.ruis:
            self.ruis = 0.8 * self.ruis + 0.2 * lvl
        else:
            self.ruis = min(0.1, 0.995 * self.ruis + 0.005 * lvl)

    def flush(self):
        frag = None
        if self.start is not None and self.spraak >= self.min_spraak:
            frag = (self.start, np.concatenate(self.seg), self.lengte, self.spraak)
        self.reset()
        return frag


class Mic:
    def __init__(self, label, device, versterking):
        info = sd.query_devices(device, "input")
        self.label, self.naam = label, info["name"]
        self.versterking = float(versterking)
        self.sr = int(info["default_samplerate"]) or TARGET_SR
        self.level, self.clip_op = 0.0, 0.0
        self.q = queue.Queue(maxsize=200)
        self.stream = sd.InputStream(device=device, channels=1, samplerate=self.sr,
                                     blocksize=int(self.sr * BLOK_SEC), dtype="float32", callback=self._cb)

    def _cb(self, indata, frames, t, status):
        x = indata[:, 0] * self.versterking          # software volume boost
        if len(x) and float(np.max(np.abs(x))) >= 0.99:
            self.clip_op = time.time()
        np.clip(x, -1.0, 1.0, out=x)
        self.level = float(np.sqrt(np.dot(x, x) / len(x))) if len(x) else 0.0
        try:
            self.q.put_nowait((time.time() - frames / self.sr, x, self.level))
        except queue.Full:
            pass


class AudioEngine:
    """Een of twee microfoons tegelijk. Per microfoon een lichte verwerkingsthread."""

    def __init__(self, apparaten, acfg, bij_fragment, opname_prefix=None):
        self.bij_fragment = bij_fragment
        self.mics, self.segs, self.wavs, self.threads = {}, {}, {}, []
        self.gepauzeerd = False
        self.loopt = False
        self.opnames = []
        try:
            for label, (dev, versterking) in apparaten.items():
                self.mics[label] = Mic(label, dev, versterking)
                self.segs[label] = Segmenter(acfg)
            if opname_prefix:
                for label in self.mics:
                    pad = Path(f"{opname_prefix}_{label}.wav")
                    w = wave.open(str(pad), "wb")
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(TARGET_SR)
                    self.wavs[label] = w
                    self.opnames.append(pad)
        except Exception:
            self._sluit()
            raise

    def start(self):
        self.loopt = True
        for label, m in self.mics.items():
            m.stream.start()
            th = threading.Thread(target=self._loop, args=(label,), daemon=True)
            th.start()
            self.threads.append(th)

    def _loop(self, label):
        m, seg, wav = self.mics[label], self.segs[label], self.wavs.get(label)
        anderen = [o for k, o in self.mics.items() if k != label]
        while self.loopt:
            try:
                t, x, lvl = m.q.get(timeout=0.3)
            except queue.Empty:
                continue
            y = resample(x, m.sr)
            if wav is not None:
                wav.writeframes((y * 32767).astype("<i2").tobytes())
            if self.gepauzeerd:
                frag = seg.flush()
            else:
                frag = seg.feed(t, y, lvl, max((o.level for o in anderen), default=0.0))
            if frag:
                self._stuur(label, frag)
        frag = seg.flush()
        if frag:
            self._stuur(label, frag)

    def _stuur(self, label, frag):
        try:
            self.bij_fragment(label, *frag)
        except Exception:
            traceback.print_exc()

    def zet_versterking(self, label, waarde):
        if label in self.mics:
            self.mics[label].versterking = float(waarde)

    def niveaus(self):
        nu = time.time()
        return {k: {"level": round(m.level, 4), "praat": self.segs[k].actief,
                    "clip": nu - m.clip_op < 1.0, "drempel": round(self.segs[k].drempel, 4)}
                for k, m in self.mics.items()}

    def _sluit(self):
        for m in self.mics.values():
            try:
                m.stream.stop()
                m.stream.close()
            except Exception:
                pass
        for w in self.wavs.values():
            try:
                w.close()
            except Exception:
                pass

    def stop(self):
        self.loopt = False
        for m in self.mics.values():
            try:
                m.stream.stop()
            except Exception:
                pass
        for th in self.threads:
            th.join(timeout=3)
        self._sluit()


# ===========================================================================
# Spraakherkenning (Whisper, lokaal)
# ===========================================================================
HALLUCINATIES = ("ondertiteling", "ondertiteld door", "bedankt voor het kijken", "amara.org", "tv gelderland",
                 "abonneer", "www.", "dank je wel voor het kijken", "bedankt voor het luisteren",
                 "zie je bij de volgende", "tot de volgende keer")


class Transcriber:
    """Een enkele werkthread met een model: zuinig met geheugen en CPU."""

    def __init__(self, wcfg, auto_versterking=True):
        self.cfg = wcfg
        self.auto_versterking = auto_versterking
        self.q = queue.Queue()
        self.status = "nog niet gestart"
        self.klaar = False
        self.bezig = 0
        self.open = collections.Counter()
        self.lock = threading.Lock()
        self.thread = None

    def start(self):
        with self.lock:
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()

    def stuur(self, tag, audio, meta, callback):
        self.start()
        with self.lock:
            self.open[tag] += 1
        self.q.put((tag, audio, meta, callback))

    def wachtend(self, tag=None):
        with self.lock:
            return self.open[tag] if tag is not None else sum(self.open.values())

    def _run(self):
        model = None
        try:
            if np is None:
                raise RuntimeError("numpy ontbreekt")
            self.status = f"model '{self.cfg.get('model', 'base')}' laden (eerste keer: downloaden)"
            from faster_whisper import WhisperModel
            threads = int(self.cfg.get("threads") or 0) or max(1, min(4, (os.cpu_count() or 2) - 1))
            model = WhisperModel(self.cfg.get("model", "base"), device="cpu", compute_type="int8",
                                 cpu_threads=threads, num_workers=1, download_root=str(DATA / "modellen"))
            self.klaar = True
            self.status = f"klaar ({self.cfg.get('model', 'base')}, {threads} threads)"
        except Exception as e:
            self.status = f"spraakherkenning niet beschikbaar: {e}"
        while True:
            tag, audio, meta, cb = self.q.get()
            try:
                tekst = self._herken(model, audio) if model is not None else ""
                if tekst:
                    cb(tekst, meta)
            except Exception as e:
                self.status = f"fout bij herkennen: {e}"
                traceback.print_exc()
            finally:
                with self.lock:
                    self.open[tag] -= 1
                    if self.open[tag] <= 0:
                        del self.open[tag]

    def _herken(self, model, audio):
        audio = audio.astype(np.float32, copy=False)
        if self.auto_versterking and len(audio):
            piek = float(np.percentile(np.abs(audio), 99.5))
            if piek > 1e-4:
                audio = np.clip(audio * min(0.8 / piek, 40.0), -1.0, 1.0)
        segmenten, _ = model.transcribe(
            audio, language=self.cfg.get("taal") or None, beam_size=1, best_of=1, temperature=0.0,
            condition_on_previous_text=False, without_timestamps=True, vad_filter=False)
        delen = [s.text.strip() for s in segmenten if s.no_speech_prob < 0.6 and s.avg_logprob > -1.2]
        tekst = " ".join(p for p in delen if p).strip()
        laag = tekst.lower()
        if not re.search(r"\w", tekst):
            return ""
        if len(tekst) < 90 and any(h in laag for h in HALLUCINATIES):
            return ""
        return tekst


# ===========================================================================
# Verslag (Markdown)
# ===========================================================================
UITKOMSTEN = {"klopt": "Klopt", "klopt_niet": "Klopt niet", "onbeslist": "Geen unaniem besluit"}


def blokken(db, debat_id):
    d = db.one("SELECT * FROM debates WHERE id=?", (debat_id,))
    if not d:
        return None, []
    uit = []
    for e in db.q("SELECT * FROM entries WHERE debate_id=? ORDER BY ts, id", (debat_id,)):
        vorige = uit[-1] if uit else None
        if (e["kind"] == "spraak" and vorige and vorige["kind"] == "spraak" and vorige["label"] == e["label"]
                and vorige["factcheck_id"] == e["factcheck_id"] and e["ts"] - vorige["eind"] < 20):
            vorige["text"] += " " + e["text"]
            vorige["eind"] = e["ts"]
            continue
        b = dict(e)
        b["eind"] = e["ts"]
        b["rel"] = max(0.0, e["ts"] - (d["started_at"] or e["ts"]))
        uit.append(b)
    return d, uit


def maak_verslag(db, debat_id, school=""):
    d, bl = blokken(db, debat_id)
    if not d:
        return ""
    start = dt.datetime.fromtimestamp(d["started_at"])
    eind = dt.datetime.fromtimestamp(d["ended_at"] or time.time())
    duur = int((eind - start).total_seconds() // 60)
    fcs = db.q("SELECT * FROM factchecks WHERE debate_id=? ORDER BY id", (debat_id,))
    namen = {"A": d["speaker_a"], "B": d["speaker_b"]}
    kanten = {"A": d["side_a"], "B": d["side_b"]}
    r = [f"# Debat: {d['stelling']}", ""]
    if school:
        r.append(f"**School:** {school}  ")
    r.append(f"**Datum:** {datum_tekst(start, True)}, {start:%H:%M} tot {eind:%H:%M} ({duur} minuten)  ")
    r.append(f"**{(kanten['A'] or 'voor').capitalize()}:** {namen['A']}  ")
    r.append(f"**{(kanten['B'] or 'tegen').capitalize()}:** {namen['B']}  ")
    if d.get("ingediend_door"):
        r.append(f"**Stelling ingediend door:** {d['ingediend_door']}  ")
    r += ["", "## Verloop", ""]
    fc_nr = {f["id"]: i + 1 for i, f in enumerate(fcs)}
    for b in bl:
        tijd = mmss(b["rel"])
        if b["kind"] == "spraak":
            extra = f" (tijdens fact check {fc_nr.get(b['factcheck_id'])})" if b["factcheck_id"] else ""
            r.append(f"**[{tijd}] {namen.get(b['label'], b['speaker'])} ({kanten.get(b['label'], '')}){extra}:** {b['text']}")
        elif b["kind"] == "factcheck":
            r.append(f"> **[{tijd}] Fact check {fc_nr.get(b['factcheck_id'], '')}:** {b['text']}")
        elif b["kind"] == "uitkomst":
            r.append(f"> **[{tijd}] Uitkomst fact check {fc_nr.get(b['factcheck_id'], '')}:** {b['text']}")
        elif b["kind"] == "notitie":
            r.append(f"*[{tijd}] Notitie moderator: {b['text']}*")
        else:
            r.append(f"*[{tijd}] {b['text']}*")
        r.append("")
    if fcs:
        r += ["## Fact checks", "", "| # | Claim | Gemeld door | Uitkomst | Conclusie |", "|---|---|---|---|---|"]
        for f in fcs:
            cel = lambda s: str(s or "").replace("|", "/").replace("\n", " ")
            r.append(f"| {fc_nr[f['id']]} | {cel(f['claim'])} | {cel(f['reporter'])} | "
                     f"{UITKOMSTEN.get(f['status'], 'Open')} | {cel(f['conclusion'])} |")
        r.append("")
    r += ["## Spreektijd", "", f"* {namen['A']}: {mmss(d['spoken_a'])}", f"* {namen['B']}: {mmss(d['spoken_b'])}", ""]
    opnames = sorted((DATA / "opnames").glob(f"debat_{debat_id}_*.wav"))
    if opnames:
        r += ["## Opnames", ""] + [f"* {p.name}" for p in opnames] + [""]
    r.append(f"*Automatisch gemaakt door de debatclub{' van ' + school if school else ''}. Spraakherkenning kan fouten bevatten.*")
    return "\n".join(r)


def slug(tekst):
    s = re.sub(r"[^a-z0-9]+", "_", tekst.lower()).strip("_")
    return s[:50] or "debat"


# ===========================================================================
# Debat besturing
# ===========================================================================
class Debat:
    def __init__(self, app):
        self.app = app
        self.db = app.db
        self.lock = threading.RLock()
        self.debat = None
        self.fase = "idle"           # idle, debat, factcheck, pauze, afronden
        self.engine = None
        self.audio_fout = ""
        self.huidig = "A"            # wie praat er (alleen bij een microfoon)
        self.spreektijd = {"A": 0.0, "B": 0.0}
        self.beurt = {"label": None, "sec": 0.0}
        self.test_engine = None
        self.test_tekst = ""
        self.test_tijd = 0.0
        self._herstel()

    # Hulp
    def _systeem(self, debat_id, tekst, kind="systeem", fc=None):
        return self.db.x("INSERT INTO entries(debate_id, ts, kind, text, factcheck_id) VALUES(?,?,?,?,?)",
                         (debat_id, time.time(), kind, tekst, fc))

    def _herstel(self):
        for d in self.db.q("SELECT id FROM debates WHERE ended_at IS NULL"):
            self._systeem(d["id"], "Debat afgebroken omdat het programma werd afgesloten.")
            self._afronden(d["id"])

    def _afronden(self, did):
        self.db.x("UPDATE debates SET ended_at=COALESCE(ended_at, ?) WHERE id=?", (time.time(), did))
        self.db.x("UPDATE factchecks SET status='onbeslist', resolved_at=? WHERE debate_id=? AND status='open'",
                  (time.time(), did))
        self.db.x("UPDATE topics SET status='gedebatteerd' WHERE debate_id=?", (did,))
        d = self.db.one("SELECT * FROM debates WHERE id=?", (did,))
        (DATA / "verslagen").mkdir(parents=True, exist_ok=True)
        pad = DATA / "verslagen" / f"{dt.datetime.fromtimestamp(d['started_at']):%Y_%m_%d_%H%M}_{slug(d['stelling'])}.md"
        pad.write_text(maak_verslag(self.db, did, self.app.cfg.get("school", "")), encoding="utf-8")
        self.db.x("UPDATE debates SET log_path=? WHERE id=?", (str(pad), did))
        return pad

    def _open_fc(self):
        if not self.debat:
            return []
        return self.db.q("SELECT * FROM factchecks WHERE debate_id=? AND status='open' ORDER BY id", (self.debat["id"],))

    def _maak_engine(self, p, bij_fragment, opname_prefix=None):
        if sd is None or np is None:
            raise ApiFout(f"Audio werkt niet op deze laptop: {AUDIO_FOUT or 'onbekende fout'}")
        modus = p.get("modus", "twee")
        if modus == "een":
            apparaten = {"M": (zoek_apparaat(p.get("mic_m")), float(p.get("versterking_m", 3.0)))}
        else:
            a, b = zoek_apparaat(p.get("mic_a")), zoek_apparaat(p.get("mic_b"))
            if a is None or b is None:
                raise ApiFout("Kies voor allebei de sprekers een microfoon.")
            if a == b:
                raise ApiFout("Spreker A en B hebben dezelfde microfoon. Kies twee verschillende, of gebruik de modus met een microfoon.")
            apparaten = {"A": (a, float(p.get("versterking_a", 1.0))), "B": (b, float(p.get("versterking_b", 1.0)))}
        eng = AudioEngine(apparaten, self.app.cfg["audio"], bij_fragment, opname_prefix)
        eng.start()
        return eng

    def _onthoud_audio(self, p):
        a = self.app.cfg["audio"]
        for k in ("modus", "mic_a", "mic_b", "mic_m"):
            if k in p:
                a[k] = p[k]
        for k in ("versterking_a", "versterking_b", "versterking_m"):
            if k in p:
                a[k] = round(float(p[k]), 2)
        if "opnemen" in p:
            self.app.cfg["debat"]["opnemen"] = bool(p["opnemen"])
        bewaar_config(self.app.cfg)

    # Microfoon test
    def start_test(self, p):
        with self.lock:
            if self.debat:
                raise ApiFout("Er is een debat bezig.")
            self.stop_test()
            self.test_tekst = ""
            self.test_engine = self._maak_engine(p, self._test_fragment)
            self._onthoud_audio(p)

    def _test_fragment(self, label, start, audio, lengte, spraak):
        self.app.transcriber.stuur("test", audio, {"label": label},
                                   lambda t, m: self._test_resultaat(m["label"], t))

    def _test_resultaat(self, label, tekst):
        self.test_tekst = f"{'Microfoon' if label == 'M' else 'Spreker ' + label}: {tekst}"
        self.test_tijd = time.time()

    def stop_test(self):
        eng, self.test_engine = self.test_engine, None
        if eng:
            eng.stop()

    # Debat
    def start(self, p):
        with self.lock:
            if self.debat:
                raise ApiFout("Er is al een debat bezig.")
            self.stop_test()
            naam_a = str(p.get("naam_a", "")).strip()[:40]
            naam_b = str(p.get("naam_b", "")).strip()[:40]
            if not naam_a or not naam_b:
                raise ApiFout("Vul de namen van beide sprekers in.")
            kant_a = "tegen" if p.get("kant_a") == "tegen" else "voor"
            kant_b = "voor" if kant_a == "tegen" else "tegen"
            topic = None
            if p.get("topic_id"):
                topic = self.db.one("SELECT * FROM topics WHERE id=? AND status='wacht'", (int(p["topic_id"]),))
                if not topic:
                    raise ApiFout("Deze stelling staat niet meer in de wachtrij.")
                stelling, door = topic["text"], topic["submitter"]
            else:
                stelling, door = str(p.get("stelling", "")).strip()[:300], ""
                if len(stelling) < 5:
                    raise ApiFout("Kies een stelling uit de wachtrij of typ er zelf een.")
            modus = "een" if p.get("modus") == "een" else "twee"
            opnemen = bool(p.get("opnemen"))
            nu = time.time()
            did = self.db.x(
                "INSERT INTO debates(topic_id, stelling, ingediend_door, speaker_a, speaker_b, side_a, side_b, mode, started_at, recorded)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (topic["id"] if topic else None, stelling, door, naam_a, naam_b, kant_a, kant_b, modus, nu, int(opnemen)))
            if topic:
                self.db.x("UPDATE topics SET status='bezig', debate_id=? WHERE id=?", (did, topic["id"]))
            self.debat = self.db.one("SELECT * FROM debates WHERE id=?", (did,))
            self.fase = "debat"
            self.huidig = "A"
            self.spreektijd = {"A": 0.0, "B": 0.0}
            self.beurt = {"label": None, "sec": 0.0}
            self.audio_fout = ""
            prefix = None
            if opnemen:
                (DATA / "opnames").mkdir(parents=True, exist_ok=True)
                prefix = DATA / "opnames" / f"debat_{did}_{dt.datetime.now():%Y_%m_%d_%H%M}"
            try:
                self.engine = self._maak_engine(p, self._fragment, prefix)
            except Exception as e:
                self.engine = None
                self.audio_fout = str(e)
                self._systeem(did, "Audio werkt niet; de moderator kan notities typen.")
            self._onthoud_audio(p)
            self._systeem(did, f"Debat gestart: {naam_a} ({kant_a}) tegen {naam_b} ({kant_b}).")

    def _fragment(self, label, start, audio, lengte, spraak):
        with self.lock:
            d = self.debat
            if not d or self.fase not in ("debat", "factcheck", "afronden"):
                return
            lab = self.huidig if label == "M" else label
            self.spreektijd[lab] += spraak
            if self.beurt["label"] != lab:
                self.beurt = {"label": lab, "sec": 0.0}
            self.beurt["sec"] += spraak
            open_ = self._open_fc()
            meta = {"debat": d["id"], "label": lab, "ts": start, "fc": open_[0]["id"] if open_ else None,
                    "naam": d["speaker_a"] if lab == "A" else d["speaker_b"]}
        self.app.transcriber.stuur(d["id"], audio, meta, self._tekst)

    def _tekst(self, tekst, m):
        self.db.x("INSERT INTO entries(debate_id, ts, kind, label, speaker, text, factcheck_id) VALUES(?,?,?,?,?,?,?)",
                  (m["debat"], m["ts"], "spraak", m["label"], m["naam"], tekst, m["fc"]))

    def factcheck(self, claim, melder):
        claim = str(claim or "").strip()[:500]
        melder = str(melder or "").strip()[:40] or "Iemand uit het publiek"
        if len(claim) < 3:
            raise ApiFout("Schrijf kort op wat je wilt laten checken.")
        with self.lock:
            if not self.debat or self.fase in ("idle", "afronden"):
                raise ApiFout("Er is nu geen debat bezig.")
            if len(self._open_fc()) >= 5:
                raise ApiFout("Er staan al genoeg fact checks open. Even wachten.")
            did = self.debat["id"]
            fid = self.db.x("INSERT INTO factchecks(debate_id, created_at, claim, reporter) VALUES(?,?,?,?)",
                            (did, time.time(), claim, melder))
            self._systeem(did, f"{melder} vraagt een fact check: {claim}", "factcheck", fid)
            if self.fase == "debat":
                self.fase = "factcheck"
            return fid

    def besluit(self, fid, uitkomst, conclusie):
        if uitkomst not in UITKOMSTEN:
            raise ApiFout("Onbekende uitkomst.")
        conclusie = str(conclusie or "").strip()[:800]
        with self.lock:
            fc = self.db.one("SELECT * FROM factchecks WHERE id=? AND status='open'", (int(fid),))
            if not fc or not self.debat or fc["debate_id"] != self.debat["id"]:
                raise ApiFout("Deze fact check is al afgehandeld.")
            self.db.x("UPDATE factchecks SET status=?, conclusion=?, resolved_at=? WHERE id=?",
                      (uitkomst, conclusie, time.time(), fc["id"]))
            tekst = UITKOMSTEN[uitkomst] + (" (unaniem)" if uitkomst != "onbeslist" else "")
            if conclusie:
                tekst += f". {conclusie}"
            self._systeem(fc["debate_id"], tekst, "uitkomst", fc["id"])
            if self.fase == "factcheck" and not self._open_fc():
                self.fase = "debat"
                self._systeem(fc["debate_id"], "Het debat gaat verder.")

    def pauze(self, aan):
        with self.lock:
            if not self.debat or self.fase in ("idle", "afronden"):
                raise ApiFout("Er is geen debat bezig.")
            if aan and self.fase != "pauze":
                self.fase = "pauze"
                self._systeem(self.debat["id"], "Debat gepauzeerd.")
            elif not aan and self.fase == "pauze":
                self.fase = "factcheck" if self._open_fc() else "debat"
                self._systeem(self.debat["id"], "Debat hervat.")
            if self.engine:
                self.engine.gepauzeerd = self.fase == "pauze"

    def zet_spreker(self, label):
        if label not in ("A", "B"):
            raise ApiFout("Kies A of B.")
        with self.lock:
            self.huidig = label

    def zet_versterking(self, label, waarde):
        waarde = max(0.1, min(50.0, float(waarde)))
        sleutel = {"A": "versterking_a", "B": "versterking_b", "M": "versterking_m"}.get(label)
        if not sleutel:
            raise ApiFout("Onbekende microfoon.")
        for eng in (self.engine, self.test_engine):
            if eng:
                eng.zet_versterking(label, waarde)
        self.app.cfg["audio"][sleutel] = round(waarde, 2)
        bewaar_config(self.app.cfg)

    def notitie(self, tekst):
        tekst = str(tekst or "").strip()[:800]
        with self.lock:
            if not self.debat:
                raise ApiFout("Er is geen debat bezig.")
            if tekst:
                self._systeem(self.debat["id"], tekst, "notitie")

    def stop(self):
        with self.lock:
            if not self.debat or self.fase == "afronden":
                raise ApiFout("Er is geen debat om te stoppen.")
            d = self.debat
            self.fase = "afronden"
            eng, self.engine = self.engine, None
            self._systeem(d["id"], "Debat afgelopen.")
        if eng:
            eng.stop()                      # laatste fragment wordt nog verwerkt
        threading.Thread(target=self._afronden_na_herkenning, args=(d["id"],), daemon=True).start()

    def _afronden_na_herkenning(self, did):
        grens = time.time() + 900
        while self.app.transcriber.wachtend(did) > 0 and time.time() < grens:
            time.sleep(0.5)
        with self.lock:
            self.db.x("UPDATE debates SET spoken_a=?, spoken_b=?, ended_at=? WHERE id=?",
                      (self.spreektijd["A"], self.spreektijd["B"], time.time(), did))
            try:
                self._afronden(did)
            except Exception:
                traceback.print_exc()
            self.debat = None
            self.fase = "idle"

    # Status voor de site
    def niveaus(self):
        eng = self.engine or self.test_engine
        if not eng:
            return {}
        n = eng.niveaus()
        if "M" in n and self.debat:
            leeg = {"level": 0.0, "praat": False, "clip": False}
            n = {self.huidig: n["M"], ("B" if self.huidig == "A" else "A"): leeg, "M": n["M"]}
        return n

    def toestand(self, since, debat_param, admin):
        with self.lock:
            d = self.debat
            fase = self.fase
        uit = {"fase": fase, "debat": None, "regels": [], "factchecks": [], "nu": time.time()}
        if d:
            van = since if debat_param == d["id"] else 0
            uit["debat"] = {k: d[k] for k in ("id", "stelling", "ingediend_door", "speaker_a", "speaker_b",
                                              "side_a", "side_b", "mode", "started_at", "recorded")}
            uit["regels"] = self.db.q("SELECT id, ts, kind, label, speaker, text, factcheck_id FROM entries "
                                      "WHERE debate_id=? AND id>? ORDER BY id LIMIT 500", (d["id"], van))
            uit["factchecks"] = self._open_fc()
            uit["spreektijd"] = {k: round(v, 1) for k, v in self.spreektijd.items()}
            uit["beurt"] = self.beurt
            uit["huidig"] = self.huidig
            uit["niveaus"] = self.niveaus()
            uit["audio_fout"] = self.audio_fout
            uit["achterstand"] = self.app.transcriber.wachtend(d["id"])
        if admin:
            a = self.app.cfg["audio"]
            uit["versterking"] = {"A": a["versterking_a"], "B": a["versterking_b"], "M": a["versterking_m"]}
            uit["test"] = {"aan": self.test_engine is not None, "tekst": self.test_tekst,
                           "niveaus": self.niveaus() if self.test_engine else {}}
        return uit


# ===========================================================================
# Webserver
# ===========================================================================
class App:
    def __init__(self, cfg, audio=True):
        self.cfg = cfg
        DATA.mkdir(parents=True, exist_ok=True)
        self.db = DB(DATA / "debatclub.db")
        self.transcriber = Transcriber(cfg["whisper"], cfg["audio"].get("auto_versterking", True))
        self.audio = audio
        self.debat = Debat(self)
        self.tokens = set()
        self.pogingen = collections.defaultdict(list)
        self.fc_tijden = {}
        self.indien_tijden = collections.defaultdict(list)
        self.adressen = []
        if audio and cfg["whisper"].get("vooraf_laden", True):
            self.transcriber.start()

    def titel(self):
        return " ".join(x for x in (self.cfg.get("club_naam", ""), self.cfg.get("school", "")) if x).strip() or "Debatclub"

    def kleuren(self):
        k = self.cfg.get("kleuren") or {}
        hoofd = k.get("hoofd") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(k.get("hoofd"))) else "#1f2a5a"
        accent = k.get("accent") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(k.get("accent"))) else "#3d6df2"

        def meng(a, b, f):
            ra, rb = [int(a[i:i + 2], 16) for i in (1, 3, 5)], [int(b[i:i + 2], 16) for i in (1, 3, 5)]
            return "#" + "".join(f"{round(x * (1 - f) + y * f):02x}" for x, y in zip(ra, rb))
        return {"hoofd": hoofd, "accent": accent, "accent_licht": meng(accent, "#ffffff", 0.88),
                "midden": meng(hoofd, accent, 0.35)}

    def schema_info(self):
        s = self.cfg["schema"]
        start, nu = volgende_sessie(s)
        if not start:
            return {"tekst": "Nog geen vast tijdstip ingesteld.", "nu": False}
        tekst = "Nu bezig!" if nu else f"{datum_tekst(start)} om {start:%H:%M}".capitalize()
        return {"tekst": tekst, "nu": nu, "dag": s.get("dag"), "tijd": s.get("tijd"),
                "plek": s.get("plek", ""), "duur": s.get("duur_minuten")}


ROUTES = []


def route(methode, patroon, admin=False):
    def deco(fn):
        ROUTES.append((methode, re.compile(patroon), fn, admin))
        return fn
    return deco


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "Debatclub/" + VERSIE
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    @property
    def app(self) -> App:
        return self.server.app

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def _cookie(self, naam):
        for deel in self.headers.get("Cookie", "").split(";"):
            k, _, v = deel.strip().partition("=")
            if k == naam:
                return v
        return None

    def is_admin(self):
        t = self._cookie("dc_beheer")
        return bool(t) and t in self.app.tokens

    def _route(self, methode):
        u = urlparse(self.path)
        try:
            body = {}
            if methode == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                if n > 65536:
                    raise ApiFout("Te veel tekst.", 413)
                if n:
                    body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                    if not isinstance(body, dict):
                        raise ApiFout("Ongeldige aanvraag.")
            for m, pat, fn, admin in ROUTES:
                if m != methode:
                    continue
                mt = pat.fullmatch(u.path)
                if not mt:
                    continue
                if admin and not self.is_admin():
                    raise ApiFout("Log eerst in als beheerder.", 401)
                return fn(self, *mt.groups(), body=body, qs=parse_qs(u.query))
            raise ApiFout("Niet gevonden.", 404)
        except ApiFout as e:
            self.json({"fout": str(e)}, e.code)
        except (json.JSONDecodeError, ValueError) as e:
            self.json({"fout": f"Ongeldige invoer: {e}"}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            self.json({"fout": f"Er ging iets mis: {e}"}, 500)

    def stuur(self, data: bytes, ctype, code=200, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def json(self, obj, code=200, extra=None):
        self.stuur(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", code, extra)


def _ip(h):
    return h.client_address[0]


@route("GET", r"/")
def r_index(h, body, qs):
    k = h.app.kleuren()
    pagina = (INDEX_HTML.replace("__TITEL__", htmlmod.escape(h.app.titel()))
              .replace("__HOOFD__", k["hoofd"]).replace("__ACCENT__", k["accent"])
              .replace("__ACCENT_LICHT__", k["accent_licht"]).replace("__MIDDEN__", k["midden"]))
    h.stuur(pagina.encode("utf-8"), "text/html; charset=utf-8")


@route("GET", r"/favicon\.ico")
def r_favicon(h, body, qs):
    k = h.app.kleuren()
    h.stuur(FAVICON_SVG.replace("__HOOFD__", k["hoofd"]).replace("__ACCENT__", k["accent"]).encode(), "image/svg+xml")


@route("GET", r"/api/state")
def r_state(h, body, qs):
    since = int((qs.get("since") or ["0"])[0] or 0)
    debat = int((qs.get("debat") or ["0"])[0] or 0)
    admin = h.is_admin()
    st = h.app.debat.toestand(since, debat, admin)
    st.update({"school": h.app.cfg["school"], "club": h.app.cfg["club_naam"], "titel": h.app.titel(),
               "ondertitel": h.app.cfg.get("ondertitel", ""), "sessie": h.app.schema_info(),
               "adressen": h.app.adressen, "admin": admin,
               "spreektijd_max": int(h.app.cfg["debat"].get("spreektijd_minuten", 3)) * 60,
               "whisper": h.app.transcriber.status})
    h.json(st)


@route("GET", r"/api/wachtrij")
def r_wachtrij(h, body, qs):
    rij = wachtrij(h.app.db)
    klaar = h.app.db.one("SELECT COUNT(*) c FROM topics WHERE status='gedebatteerd'")["c"]
    h.json({"wachtrij": [{"id": r["id"], "tekst": r["text"], "door": r["submitter"], "positie": i + 1}
                         for i, r in enumerate(rij)], "gedebatteerd": klaar})


@route("POST", r"/api/stelling")
def r_stelling(h, body, qs):
    tekst = " ".join(str(body.get("tekst", "")).split())
    naam = " ".join(str(body.get("naam", "")).split())[:40]
    if len(tekst) < 8:
        raise ApiFout("Je stelling is te kort.")
    if len(tekst) > 280:
        raise ApiFout("Houd je stelling korter dan 280 tekens.")
    if len(naam) < 2:
        raise ApiFout("Vul je naam in, dan weten we van wie de stelling is.")
    nu = time.time()
    t = [x for x in h.app.indien_tijden[_ip(h)] if nu - x < 60]
    if len(t) >= 3:
        raise ApiFout("Rustig aan, probeer het over een minuut nog eens.", 429)
    t.append(nu)
    h.app.indien_tijden[_ip(h)] = t
    db = h.app.db
    sleutel = naam_sleutel(naam)
    if db.one("SELECT id FROM topics WHERE status='wacht' AND lower(text)=lower(?)", (tekst,)):
        raise ApiFout("Deze stelling staat al in de wachtrij.")
    open_ = db.one("SELECT COUNT(*) c FROM topics WHERE status='wacht' AND submitter_key=?", (sleutel,))["c"]
    if open_ >= 3:
        raise ApiFout("Je hebt al 3 stellingen in de wachtrij. Wacht tot er een gedebatteerd is.")
    db.x("INSERT INTO topics(text, submitter, submitter_key, created_at) VALUES(?,?,?,?)", (tekst, naam, sleutel, nu))
    h.json({"ok": True})


@route("POST", r"/api/factcheck")
def r_factcheck(h, body, qs):
    nu = time.time()
    if not h.is_admin() and nu - h.app.fc_tijden.get(_ip(h), 0) < 15:
        raise ApiFout("Je hebt net al een fact check gevraagd. Even wachten.", 429)
    fid = h.app.debat.factcheck(body.get("claim"), body.get("naam"))
    h.app.fc_tijden[_ip(h)] = nu
    h.json({"ok": True, "id": fid})


@route("GET", r"/api/archief")
def r_archief(h, body, qs):
    rij = h.app.db.q(
        "SELECT d.id, d.stelling, d.speaker_a, d.speaker_b, d.side_a, d.side_b, d.started_at, d.ended_at, d.recorded,"
        " (SELECT COUNT(*) FROM factchecks f WHERE f.debate_id=d.id) fc"
        " FROM debates d WHERE d.ended_at IS NOT NULL ORDER BY d.started_at DESC")
    h.json({"debatten": rij})


@route("GET", r"/api/archief/(\d+)")
def r_archief_een(h, did, body, qs):
    d, bl = blokken(h.app.db, int(did))
    if not d or not d["ended_at"]:
        raise ApiFout("Debat niet gevonden.", 404)
    fcs = h.app.db.q("SELECT * FROM factchecks WHERE debate_id=? ORDER BY id", (int(did),))
    opn = [{"naam": p.name, "url": f"/opname/{p.name}"} for p in sorted((DATA / "opnames").glob(f"debat_{did}_*.wav"))]
    h.json({"debat": d, "blokken": bl, "factchecks": fcs, "opnames": opn})


@route("GET", r"/archief/(\d+)\.md")
def r_verslag(h, did, body, qs):
    d = h.app.db.one("SELECT * FROM debates WHERE id=?", (int(did),))
    if not d or not d["ended_at"]:
        raise ApiFout("Debat niet gevonden.", 404)
    tekst = maak_verslag(h.app.db, int(did), h.app.cfg["school"])
    naam = f"debat_{did}_{slug(d['stelling'])}.md"
    h.stuur(tekst.encode("utf-8"), "text/markdown; charset=utf-8",
            extra={"Content-Disposition": f'attachment; filename="{naam}"'})


@route("GET", r"/opname/(debat_\d+_[0-9_]+_[ABM]\.wav)")
def r_opname(h, naam, body, qs):
    pad = DATA / "opnames" / naam
    if not pad.is_file():
        raise ApiFout("Opname niet gevonden.", 404)
    h.send_response(200)
    h.send_header("Content-Type", "audio/wav")
    h.send_header("Content-Length", str(pad.stat().st_size))
    h.end_headers()
    with open(pad, "rb") as f:
        while True:
            blok = f.read(256 * 1024)
            if not blok:
                break
            h.wfile.write(blok)


@route("POST", r"/api/login")
def r_login(h, body, qs):
    nu = time.time()
    p = [x for x in h.app.pogingen[_ip(h)] if nu - x < 60]
    if len(p) >= 5:
        raise ApiFout("Te veel pogingen. Wacht een minuut.", 429)
    if not secrets.compare_digest(str(body.get("pin", "")), str(h.app.cfg.get("beheer_pincode", ""))):
        p.append(nu)
        h.app.pogingen[_ip(h)] = p
        raise ApiFout("Verkeerde pincode.", 403)
    token = secrets.token_urlsafe(24)
    h.app.tokens.add(token)
    h.json({"ok": True}, extra={"Set-Cookie": f"dc_beheer={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200"})


@route("POST", r"/api/logout")
def r_logout(h, body, qs):
    h.app.tokens.discard(h._cookie("dc_beheer"))
    h.json({"ok": True}, extra={"Set-Cookie": "dc_beheer=; Path=/; Max-Age=0"})


@route("GET", r"/api/beheer", admin=True)
def r_beheer(h, body, qs):
    c = h.app.cfg
    h.json({"microfoons": lijst_microfoons(), "audio": c["audio"], "audio_fout": AUDIO_FOUT,
            "wachtrij": [{"id": r["id"], "tekst": r["text"], "door": r["submitter"]} for r in wachtrij(h.app.db)],
            "instellingen": {"school": c["school"], "club_naam": c["club_naam"], "ondertitel": c.get("ondertitel", ""),
                             "kleuren": h.app.kleuren(), "schema": c["schema"],
                             "spreektijd_minuten": c["debat"]["spreektijd_minuten"], "opnemen": c["debat"].get("opnemen", False),
                             "model": c["whisper"]["model"], "modellen": WHISPER_MODELLEN},
            "whisper": h.app.transcriber.status})


@route("POST", r"/api/beheer/(\w+)", admin=True)
def r_beheer_actie(h, actie, body, qs):
    d = h.app.debat
    if actie == "start":
        d.start(body)
    elif actie == "stop":
        d.stop()
    elif actie == "pauze":
        d.pauze(bool(body.get("aan", True)))
    elif actie == "besluit":
        d.besluit(body.get("id"), body.get("uitkomst"), body.get("conclusie"))
    elif actie == "spreker":
        d.zet_spreker(body.get("label"))
    elif actie == "versterking":
        d.zet_versterking(body.get("label"), body.get("waarde", 1.0))
    elif actie == "notitie":
        d.notitie(body.get("tekst"))
    elif actie == "test":
        if body.get("aan"):
            d.start_test(body)
        else:
            d.stop_test()
    elif actie == "verwijder":
        h.app.db.x("UPDATE topics SET status='verwijderd' WHERE id=? AND status='wacht'", (int(body.get("id")),))
    elif actie == "instellingen":
        c = h.app.cfg
        if "school" in body:
            c["school"] = str(body["school"] or "").strip()[:60]
        if str(body.get("club_naam") or "").strip():
            c["club_naam"] = str(body["club_naam"]).strip()[:60]
        if "ondertitel" in body:
            c["ondertitel"] = str(body["ondertitel"] or "").strip()[:300]
        for k in ("hoofd", "accent"):
            kleur = str((body.get("kleuren") or {}).get(k, ""))
            if re.fullmatch(r"#[0-9a-fA-F]{6}", kleur):
                c.setdefault("kleuren", {})[k] = kleur.lower()
        s = body.get("schema") or {}
        if str(s.get("dag", "")).lower() in DAGEN:
            c["schema"]["dag"] = s["dag"].lower()
        if re.fullmatch(r"\d{1,2}:\d{2}", str(s.get("tijd", ""))):
            c["schema"]["tijd"] = s["tijd"]
        if str(s.get("duur_minuten", "")).isdigit():
            c["schema"]["duur_minuten"] = int(s["duur_minuten"])
        if "plek" in s:
            c["schema"]["plek"] = str(s["plek"]).strip()[:120]
        if str(body.get("spreektijd_minuten", "")).isdigit():
            c["debat"]["spreektijd_minuten"] = max(1, int(body["spreektijd_minuten"]))
        if body.get("model") in WHISPER_MODELLEN:
            c["whisper"]["model"] = body["model"]
        pin = str(body.get("pincode") or "").strip()
        if pin:
            if len(pin) < 4:
                raise ApiFout("De pincode moet minstens 4 tekens hebben.")
            c["beheer_pincode"] = pin
        bewaar_config(c)
    else:
        raise ApiFout("Onbekende actie.", 404)
    h.json({"ok": True})


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    # Op Windows laat SO_REUSEADDR je over een poort van een ander programma heen binden. Niet doen.
    allow_reuse_address = os.name != "nt"


def poort_bezet(poort):
    """Luistert er al iets op deze poort (ook alleen op localhost, zoals Steam op 8080)?"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", poort)) == 0


def start_server(host, gewenst, pogingen=30):
    for poort in range(gewenst, gewenst + pogingen):
        if poort_bezet(poort):
            continue
        try:
            return Server((host, poort), Handler), poort
        except OSError:
            continue
    return None, gewenst


def lokale_adressen(poort):
    """Het adres op het echte (wifi) netwerk. Virtuele adapters (Docker, VirtualBox, VPN) laten we weg."""
    # Een UDP 'connect' verstuurt niets; het vraagt alleen welk adres Windows voor die route zou gebruiken.
    for doel in ("8.8.8.8", "192.168.1.1", "10.255.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((doel, 1))
                ip = s.getsockname()[0]
            if not ip.startswith(("127.", "169.254.", "0.")):
                return [f"http://{ip}:{poort}"]
        except Exception:
            pass
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    ips = sorted(i for i in ips if not i.startswith("127.") and not i.startswith("169.254."))
    return [f"http://{ip}:{poort}" for ip in ips]


# ===========================================================================
# Zelftest
# ===========================================================================
def zelftest():
    laad_audio_modules()
    fouten = 0

    def check(naam, ok):
        nonlocal fouten
        print(("  OK    " if ok else "  FOUT  ") + naam)
        fouten += 0 if ok else 1

    print("Zelftest")
    nu = dt.datetime(2026, 12, 7, 12, 0)   # maandag
    s, bezig = volgende_sessie({"dag": "donderdag", "tijd": "15:30", "duur_minuten": 45}, nu)
    check("volgende sessie op donderdag", s == dt.datetime(2026, 12, 10, 15, 30) and not bezig)
    s, bezig = volgende_sessie({"dag": "maandag", "tijd": "11:45", "duur_minuten": 45}, nu)
    check("sessie nu bezig", bezig and s.day == 7)
    s, bezig = volgende_sessie({"dag": "maandag", "tijd": "09:00", "duur_minuten": 45}, nu)
    check("sessie van vandaag voorbij gaat naar volgende week", s.day == 14 and not bezig)

    db = DB(":memory:")
    for i, (tekst, naam) in enumerate([("s1", "Anna"), ("s2", "Anna"), ("s3", "Bram"), ("s4", "anna "), ("s5", "Cas")]):
        db.x("INSERT INTO topics(text, submitter, submitter_key, created_at) VALUES(?,?,?,?)",
             (tekst, naam, naam_sleutel(naam), 100 + i))
    volgorde = [r["text"] for r in wachtrij(db)]
    check(f"eerlijke wachtrij {volgorde}", volgorde == ["s1", "s3", "s5", "s2", "s4"])
    db.x("UPDATE topics SET status='gedebatteerd' WHERE text='s1'")
    volgorde = [r["text"] for r in wachtrij(db)]
    check(f"na een debat van Anna {volgorde}", volgorde == ["s3", "s5", "s2", "s4"])

    if np is not None:
        cfg = DEFAULTS["audio"]
        blok = int(TARGET_SR * BLOK_SEC)
        rng = np.random.default_rng(1)

        def voer(seg, niveaus, ander=0.0):
            frags, t = [], 0.0
            for lvl in niveaus:
                y = (rng.standard_normal(blok) * lvl).astype(np.float32)
                f = seg.feed(t, y, lvl, ander)
                if f:
                    frags.append(f)
                t += BLOK_SEC
            return frags

        seg = Segmenter(cfg)
        frags = voer(seg, [0.002] * 20 + [0.1] * 20 + [0.002] * 30)
        check("een spraakfragment herkend", len(frags) == 1 and 0.9 <= frags[0][3] <= 1.1)
        seg = Segmenter(cfg)
        check("andere microfoon harder: geen fragment", voer(seg, [0.002] * 10 + [0.05] * 30 + [0.002] * 30, ander=0.1) == [])
        seg = Segmenter(cfg)
        voer(seg, [0.02] * 300)       # versterkte laptopmic met veel ruis
        check(f"ruisdrempel past zich aan ({seg.drempel:.3f})", seg.drempel > 0.04)
        frags = voer(seg, [0.25] * 20 + [0.02] * 30)
        check("spraak boven versterkte ruis herkend", len(frags) == 1)
        check("resample 48k naar 16k", len(resample(np.zeros(2400, np.float32), 48000)) == 800)
        check("resample 44.1k naar 16k", len(resample(np.zeros(2205, np.float32), 44100)) == 800)
    else:
        print("  (numpy ontbreekt, audiotests overgeslagen)")
    print("Alles goed!" if not fouten else f"{fouten} test(s) mislukt.")
    return fouten == 0


# ===========================================================================
# Start
# ===========================================================================
def main():
    ap = argparse.ArgumentParser(description="Debatclub: stellingen, live debat met spraakherkenning en fact checks.")
    ap.add_argument("--poort", type=int, help="poort van de website (standaard 8321)")
    ap.add_argument("--zonder-audio", action="store_true", help="start zonder microfoons en spraakherkenning")
    ap.add_argument("--geen-installatie", action="store_true", help="installeer ontbrekende pakketten niet automatisch")
    ap.add_argument("--microfoons", action="store_true", help="toon de beschikbare microfoons en stop")
    ap.add_argument("--zelftest", action="store_true", help="voer de ingebouwde tests uit")
    ap.add_argument("--geen-browser", action="store_true", help="open de browser niet automatisch (exe versie)")
    args = ap.parse_args()

    if args.zelftest:
        sys.exit(0 if zelftest() else 1)
    if not args.zonder_audio and not args.geen_installatie:
        installeer_ontbrekende()
    if not args.zonder_audio:
        laad_audio_modules()
    if args.microfoons:
        for m in lijst_microfoons():
            print(f"{m['index']:>3}  {m['naam']}  ({m['api']}, {m['samplerate']} Hz)")
        return

    cfg = laad_config()
    gewenst = args.poort or int(cfg["server"]["poort"])
    app = App(cfg, audio=not args.zonder_audio)
    srv, poort = start_server(cfg["server"]["host"], gewenst)
    if not srv:
        print(f"Geen vrije poort gevonden vanaf {gewenst}. Start met bijvoorbeeld: python debatclub.py --poort 9123")
        sys.exit(1)
    if poort != gewenst:
        print(f"\n  Let op: poort {gewenst} wordt al door een ander programma gebruikt (bijvoorbeeld Steam).")
        print(f"  De debatclub gebruikt daarom poort {poort}.")
    srv.app = app
    app.adressen = lokale_adressen(poort)
    print()
    print(f"  {app.titel()} draait!")
    print(f"  Op deze laptop:   http://localhost:{poort}")
    for a in app.adressen:
        print(f"  Op je telefoon:   {a}   (zelfde wifi)")
    print(f"  Beheer pincode staat in {CONFIG_PATH.name}  (standaard 1234, verander hem!)")
    if AUDIO_FOUT:
        print(f"  Let op: {AUDIO_FOUT}")
    print("  Stoppen: Ctrl+C of dit venster sluiten\n")
    if BEVROREN and not args.geen_browser:
        import webbrowser
        threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{poort}")).start()
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nAfsluiten...")
    finally:
        try:
            if app.debat.debat:
                app.debat.stop()
                time.sleep(1)
            app.debat.stop_test()
        except Exception:
            pass
        srv.server_close()


# ===========================================================================
# Website (een pagina, geen internet nodig)
# ===========================================================================
FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="__HOOFD__"/><path d="M14 18h22a6 6 0 0 1 6 6v10a6 6 0 0 1-6 6H26l-8 7v-7h-4a6 6 0 0 1-6-6V24a6 6 0 0 1 6-6z" fill="__ACCENT__"/><path d="M30 28h20a6 6 0 0 1 6 6v8a6 6 0 0 1-6 6h-2v6l-7-6H30a6 6 0 0 1-6-6v-8a6 6 0 0 1 6-6z" fill="#ff9f43"/></svg>"""

INDEX_HTML = r"""<!doctype html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="__HOOFD__">
<title>__TITEL__</title>
<link rel="icon" href="/favicon.ico" type="image/svg+xml">
<style>
:root{
  --bg:#f4f6fb; --kaart:#fff; --tekst:#1b2140; --zacht:#626a8a; --lijn:#e3e7f2;
  --nacht:__HOOFD__; --a:__ACCENT__; --a-licht:__ACCENT_LICHT__; --midden:__MIDDEN__; --b:#f08a24; --b-licht:#fff1e3;
  --fc:#e5484d; --fc-licht:#ffecec; --ok:#1f9d63; --ok-licht:#e4f6ed; --geel:#f5b400;
  --r:16px; --schaduw:0 1px 2px rgba(20,30,70,.06),0 6px 24px rgba(20,30,70,.06);
}
*{box-sizing:border-box}
html,body{margin:0}
body{font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--tekst);min-height:100vh}
a{color:var(--a)}
button,input,select,textarea{font:inherit;color:inherit}
header{background:var(--nacht);color:#fff;position:sticky;top:0;z-index:20;box-shadow:0 2px 12px rgba(0,0,0,.15)}
.balk{max-width:1200px;margin:0 auto;display:flex;align-items:center;gap:16px;padding:10px 18px}
.logo{display:flex;align-items:center;gap:10px;font-weight:800;letter-spacing:.2px;color:#fff;text-decoration:none;font-size:18px}
.logo img{width:32px;height:32px}
.logo small{display:block;font-weight:500;opacity:.7;font-size:12px;letter-spacing:.5px;text-transform:uppercase}
nav{display:flex;gap:4px;margin-left:auto;flex-wrap:wrap}
nav a{color:#cfd6f5;text-decoration:none;padding:8px 12px;border-radius:10px;font-weight:600;font-size:15px}
nav a.actief,nav a:hover{background:rgba(255,255,255,.12);color:#fff}
.livepunt{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--fc);margin-right:6px;animation:puls 1.4s infinite;vertical-align:middle}
@keyframes puls{0%{box-shadow:0 0 0 0 rgba(229,72,77,.7)}70%{box-shadow:0 0 0 8px rgba(229,72,77,0)}100%{box-shadow:0 0 0 0 rgba(229,72,77,0)}}
main{max-width:1200px;margin:0 auto;padding:22px 18px 110px}
.kaart{background:var(--kaart);border-radius:var(--r);box-shadow:var(--schaduw);padding:20px;border:1px solid var(--lijn)}
.kaart h2{margin:0 0 12px;font-size:19px}
.raster{display:grid;gap:18px}
@media(min-width:900px){.r2{grid-template-columns:1.2fr 1fr}.r-live{grid-template-columns:1fr 360px}}
.held{background:linear-gradient(135deg,var(--nacht) 0%,var(--midden) 60%,var(--a) 130%);color:#fff;border-radius:22px;padding:28px;position:relative;overflow:hidden}
.held h1{margin:0 0 6px;font-size:clamp(26px,4vw,40px);line-height:1.15}
.held p{margin:0;opacity:.85;max-width:620px}
.held .sessie{margin-top:18px;display:inline-flex;gap:14px;align-items:center;background:rgba(255,255,255,.12);padding:12px 16px;border-radius:14px;flex-wrap:wrap}
.held .sessie b{font-size:18px}
.held:after{content:"";position:absolute;right:-60px;top:-60px;width:240px;height:240px;border-radius:50%;background:rgba(255,159,67,.25)}
.knop{display:inline-flex;align-items:center;justify-content:center;gap:8px;border:0;border-radius:12px;padding:11px 18px;font-weight:700;cursor:pointer;background:var(--a);color:#fff;text-decoration:none;transition:transform .08s,filter .15s}
.knop:hover{filter:brightness(1.07)}.knop:active{transform:scale(.97)}
.knop:disabled{opacity:.5;cursor:not-allowed}
.knop.grijs{background:#eef1f8;color:var(--tekst)}
.knop.rood{background:var(--fc)}.knop.groen{background:var(--ok)}.knop.oranje{background:var(--b)}
.knop.wit{background:#fff;color:var(--nacht)}
.knop.klein{padding:7px 12px;font-size:14px;border-radius:10px}
label{display:block;font-weight:600;font-size:14px;margin:12px 0 5px;color:var(--zacht)}
input[type=text],input[type=password],input[type=number],input[type=time],input[type=color],select,textarea{width:100%;padding:11px 13px;border:1.5px solid var(--lijn);border-radius:12px;background:#fbfcff;outline:none}
input[type=color]{height:46px;padding:4px 6px;cursor:pointer}
input:focus,select:focus,textarea:focus{border-color:var(--a);background:#fff}
textarea{min-height:84px;resize:vertical}
.rij{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.rij>*{flex:1}
.vast{flex:0 0 auto!important}
.stap{display:flex;gap:12px;margin:10px 0}
.stap i{flex:0 0 32px;height:32px;border-radius:10px;background:var(--a-licht);color:var(--a);font-style:normal;font-weight:800;display:grid;place-items:center}
.lijst{list-style:none;margin:0;padding:0}
.lijst li{display:flex;gap:12px;align-items:flex-start;padding:12px 0;border-bottom:1px solid var(--lijn)}
.lijst li:last-child{border-bottom:0}
.nr{flex:0 0 30px;height:30px;border-radius:50%;background:#eef1f8;display:grid;place-items:center;font-weight:700;font-size:14px;color:var(--zacht)}
.lijst li.eerst .nr{background:var(--b);color:#fff}
.sub{color:var(--zacht);font-size:14px}
.leeg{color:var(--zacht);text-align:center;padding:24px}
.melding{position:fixed;left:50%;bottom:24px;transform:translateX(-50%) translateY(120px);background:var(--nacht);color:#fff;padding:12px 18px;border-radius:12px;box-shadow:0 8px 30px rgba(0,0,0,.25);transition:transform .25s;z-index:100;max-width:90vw}
.melding.toon{transform:translateX(-50%) translateY(0)}
.melding.fout{background:var(--fc)}
/* live */
.podium{text-align:center;padding:26px 20px}
.fase{display:inline-flex;align-items:center;gap:8px;font-weight:700;font-size:13px;text-transform:uppercase;letter-spacing:.8px;padding:6px 12px;border-radius:999px;background:var(--ok-licht);color:var(--ok)}
.fase.factcheck{background:var(--fc-licht);color:var(--fc)}.fase.pauze{background:#fff6d9;color:#9a7200}.fase.afronden{background:#eef1f8;color:var(--zacht)}
.stelling{font-size:clamp(22px,3.4vw,36px);line-height:1.2;margin:14px auto 6px;max-width:900px;font-weight:800}
.klok{color:var(--zacht);font-variant-numeric:tabular-nums}
.sprekers{display:grid;grid-template-columns:1fr auto 1fr;gap:14px;align-items:stretch;margin:18px 0}
.vs{align-self:center;font-weight:900;color:var(--zacht);font-size:20px}
.spk{border-radius:var(--r);padding:16px 18px;background:var(--kaart);border:2px solid var(--lijn);box-shadow:var(--schaduw);transition:border-color .2s,box-shadow .2s,transform .2s;position:relative}
.spk.A{--c:var(--a);--cl:var(--a-licht)}.spk.B{--c:var(--b);--cl:var(--b-licht)}
.spk.praat{border-color:var(--c);box-shadow:0 0 0 4px var(--cl),var(--schaduw);transform:translateY(-2px)}
.spk .kant{display:inline-block;font-size:12px;font-weight:800;text-transform:uppercase;letter-spacing:.8px;color:var(--c);background:var(--cl);padding:3px 9px;border-radius:999px}
.spk .naam{font-size:22px;font-weight:800;margin:6px 0 10px;overflow-wrap:anywhere}
.meter{height:10px;border-radius:99px;background:#eef1f8;overflow:hidden}
.meter i{display:block;height:100%;width:0;background:var(--c,var(--a));border-radius:99px;transition:width .12s}
.meter.clip i{background:var(--fc)}
.spk .stats{display:flex;justify-content:space-between;margin-top:10px;font-size:14px;color:var(--zacht);font-variant-numeric:tabular-nums}
.beurt{height:5px;border-radius:9px;background:#eef1f8;margin-top:8px;overflow:hidden}
.beurt i{display:block;height:100%;width:0;background:var(--c)}
.beurt.over i{background:var(--fc)}
.spk .praatlabel{position:absolute;top:14px;right:16px;font-size:12px;font-weight:700;color:var(--c);opacity:0;transition:opacity .2s}
.spk.praat .praatlabel{opacity:1}
.fcbanner{border-radius:var(--r);background:var(--fc-licht);border:2px solid var(--fc);padding:16px 18px;margin-bottom:18px;animation:in .3s}
.fcbanner h3{margin:0 0 6px;color:var(--fc)}
.fcbanner .claim{background:#fff;border-radius:12px;padding:10px 12px;margin-top:8px}
@keyframes in{from{opacity:0;transform:translateY(-6px)}to{opacity:1;transform:none}}
.verloop{max-height:62vh;overflow-y:auto;scroll-behavior:smooth;padding-right:4px}
.regel{display:flex;margin:10px 0;animation:in .25s}
.regel.B{justify-content:flex-end}
.bel{max-width:80%;padding:10px 14px;border-radius:16px;background:var(--a-licht);border-bottom-left-radius:4px;cursor:pointer}
.regel.B .bel{background:var(--b-licht);border-bottom-left-radius:16px;border-bottom-right-radius:4px}
.bel:hover{outline:2px solid rgba(0,0,0,.06)}
.bel .wie{font-size:12px;font-weight:700;color:var(--a);margin-bottom:2px}
.regel.B .bel .wie{color:var(--b);text-align:right}
.bel .tijd{font-weight:500;color:var(--zacht);margin-left:6px}
.bel.infc{border:1.5px dashed var(--fc)}
.sys{text-align:center;margin:12px 0;font-size:14px;color:var(--zacht)}
.sys span{background:#eef1f8;padding:4px 12px;border-radius:999px;display:inline-block}
.sys.factcheck span{background:var(--fc-licht);color:var(--fc);font-weight:600}
.sys.uitkomst span{background:var(--ok-licht);color:var(--ok);font-weight:600}
.sys.notitie span{background:#fff6d9;color:#7a5b00}
.fab{position:fixed;right:22px;bottom:22px;z-index:30;border:0;border-radius:999px;padding:16px 22px;background:var(--fc);color:#fff;font-weight:800;font-size:17px;box-shadow:0 10px 30px rgba(229,72,77,.45);cursor:pointer;display:flex;gap:8px;align-items:center}
.fab:active{transform:scale(.96)}
.tip{font-size:13px;color:var(--zacht);text-align:center;margin-top:10px}
.mee{display:flex;gap:10px;align-items:center;justify-content:center;flex-wrap:wrap;color:var(--zacht);font-size:14px;margin-top:14px}
.mee code{background:#fff;border:1px solid var(--lijn);padding:4px 10px;border-radius:8px;font-size:15px;color:var(--tekst)}
/* beheer */
.paneel h3{margin:16px 0 8px;font-size:15px;text-transform:uppercase;letter-spacing:.6px;color:var(--zacht)}
.paneel h3:first-child{margin-top:0}
.status{display:flex;gap:8px;align-items:center;font-size:14px;color:var(--zacht);margin:4px 0}
.stip{width:9px;height:9px;border-radius:50%;background:var(--zacht);flex:0 0 9px}
.stip.ok{background:var(--ok)}.stip.bezig{background:var(--geel)}.stip.fout{background:var(--fc)}
.fckaart{border:1.5px solid var(--fc);border-radius:12px;padding:12px;margin-bottom:10px;background:#fffafa}
.fckaart .knoppen{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:8px}
.fckaart .knoppen .breed{grid-column:1/-1}
.schakel{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.schakel button{padding:14px;border-radius:12px;border:2px solid var(--lijn);background:#fff;font-weight:800;cursor:pointer}
.schakel button.aan.A{border-color:var(--a);background:var(--a-licht);color:var(--a)}
.schakel button.aan.B{border-color:var(--b);background:var(--b-licht);color:var(--b)}
.schuif{display:flex;align-items:center;gap:10px}
.schuif input{flex:1;accent-color:var(--a)}
.schuif output{flex:0 0 54px;text-align:right;font-variant-numeric:tabular-nums;font-weight:700}
.tabs{display:flex;gap:6px;background:#eef1f8;border-radius:12px;padding:4px;margin-bottom:6px}
.tabs label{flex:1;margin:0;text-align:center;padding:9px;border-radius:9px;cursor:pointer;color:var(--zacht)}
.tabs input{display:none}
.tabs input:checked+span{color:var(--tekst)}
.tabs label:has(input:checked){background:#fff;box-shadow:var(--schaduw);color:var(--tekst)}
.testvak{background:#f7f9ff;border-radius:12px;padding:12px;margin-top:12px;display:none}
.testvak.toon{display:block}
.vink{display:flex;gap:8px;align-items:center;font-weight:600;color:var(--tekst);margin-top:14px}
.vink input{width:18px;height:18px;accent-color:var(--a)}
dialog{border:0;border-radius:20px;padding:0;max-width:520px;width:calc(100% - 28px);box-shadow:0 20px 60px rgba(0,0,0,.3)}
dialog::backdrop{background:rgba(20,26,60,.45)}
dialog form{padding:22px}
dialog h2{margin:0 0 4px}
.archief-item{display:block;text-decoration:none;color:inherit;padding:16px;border-radius:14px;border:1px solid var(--lijn);margin-bottom:10px;background:#fff;transition:border-color .15s,transform .15s}
.archief-item:hover{border-color:var(--a);transform:translateY(-1px)}
.label{display:inline-block;font-size:12px;font-weight:700;padding:2px 8px;border-radius:99px;background:#eef1f8;color:var(--zacht);margin-right:6px}
.label.rood{background:var(--fc-licht);color:var(--fc)}
@media(max-width:640px){
  .sprekers{grid-template-columns:1fr 1fr}.vs{display:none}
  .spk .naam{font-size:18px}
  .bel{max-width:92%}
  nav a{padding:6px 8px;font-size:14px}
  .logo small{display:none}
}
</style>
</head>
<body>
<header><div class="balk">
  <a class="logo" href="#/"><img src="/favicon.ico" alt=""><span><span id="clubnaam">Debatclub</span><small id="schoolnaam"></small></span></a>
  <nav>
    <a href="#/" data-v="home">Start</a>
    <a href="#/live" data-v="live"><span id="navpunt"></span>Live</a>
    <a href="#/archief" data-v="archief">Archief</a>
    <a href="#/beheer" data-v="beheer">Beheer</a>
  </nav>
</div></header>
<main id="app"></main>
<div class="melding" id="melding"></div>

<dialog id="fcdialoog"><form method="dialog" id="fcform">
  <h2>Fact check aanvragen</h2>
  <p class="sub" style="margin:0 0 6px">Klopt er iets niet? Het debat stopt even en we zoeken het samen uit.</p>
  <label for="fcclaim">Wat moet er gecheckt worden?</label>
  <textarea id="fcclaim" required maxlength="500" placeholder="Bijvoorbeeld: Bram zegt dat 80% van de leerlingen te weinig slaapt."></textarea>
  <label for="fcnaam">Jouw naam</label>
  <input type="text" id="fcnaam" maxlength="40" placeholder="Voornaam">
  <div class="rij" style="margin-top:18px">
    <button type="button" class="knop grijs" onclick="fcdialoog.close()">Annuleren</button>
    <button class="knop rood" id="fcverstuur">Fact check!</button>
  </div>
</form></dialog>

<script>
"use strict";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const mmss = s => { s = Math.max(0, Math.floor(s || 0)); return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0"); };
const dag = ts => new Date(ts * 1000).toLocaleDateString("nl-NL", {weekday: "long", day: "numeric", month: "long", year: "numeric"});
const uur = ts => new Date(ts * 1000).toLocaleTimeString("nl-NL", {hour: "2-digit", minute: "2-digit"});

async function api(pad, body) {
  const opt = body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)};
  const r = await fetch(pad, opt);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.fout || ("Fout " + r.status));
  return j;
}
let meldTimer;
function meld(tekst, fout = false) {
  const m = $("#melding");
  m.textContent = tekst; m.className = "melding toon" + (fout ? " fout" : "");
  clearTimeout(meldTimer); meldTimer = setTimeout(() => m.className = "melding", 3200);
}
async function doe(pad, body, ok) {
  try { const r = await api(pad, body); if (ok) meld(ok); poll(true); return r; }
  catch (e) { meld(e.message, true); throw e; }
}

const S = {view: "", st: null, since: 0, debat: null, regels: [], getoond: 0, sleutel: "", fcIds: "", timer: null, beheer: null, klokOffset: 0};

// ---------- router ----------
function route() {
  const h = (location.hash || "#/").slice(1);
  const [, v, id] = h.match(/^\/?([a-z]*)\/?(\d+)?/) || [];
  S.view = v || "home"; S.sleutel = ""; S.getoond = 0;
  $$("nav a").forEach(a => a.classList.toggle("actief", a.dataset.v === S.view));
  const app = $("#app");
  if (S.view === "home") toonHome(app);
  else if (S.view === "live") app.innerHTML = "";
  else if (S.view === "archief") id ? toonDebat(app, id) : toonArchief(app);
  else if (S.view === "beheer") app.innerHTML = "";
  else app.innerHTML = '<div class="leeg">Pagina niet gevonden.</div>';
  window.scrollTo(0, 0);
  poll(true);
}
window.addEventListener("hashchange", route);

// ---------- polling ----------
async function poll(nu) {
  clearTimeout(S.timer);
  try {
    const st = await api(`/api/state?since=${S.since}&debat=${S.debat || 0}`);
    S.klokOffset = st.nu - Date.now() / 1000;
    const did = st.debat ? st.debat.id : null;
    if (did !== S.debat) { S.debat = did; S.since = 0; S.regels = []; S.getoond = 0; S.sleutel = ""; }
    for (const r of st.regels) { S.regels.push(r); S.since = Math.max(S.since, r.id); }
    S.st = st;
    algemeen(st);
    if (S.view === "live") toonLive($("#app"), false);
    if (S.view === "beheer") toonBeheer($("#app"));
    if (S.view === "home") updateHomeLive();
  } catch (e) { /* verbinding even weg; volgende poging */ }
  const snel = (S.view === "live" || S.view === "beheer") && S.st && (S.st.debat || (S.st.test && S.st.test.aan));
  S.timer = setTimeout(poll, snel ? 700 : 3000);
}
function algemeen(st) {
  $("#clubnaam").textContent = st.club; $("#schoolnaam").textContent = st.school || "";
  document.title = st.titel;
  $("#navpunt").innerHTML = st.debat ? '<span class="livepunt"></span>' : "";
}

// ---------- home ----------
function toonHome(app) {
  const st = S.st;
  app.innerHTML = `
  <section class="held">
    <h1 id="h-titel">${esc(st ? st.titel : "")}</h1>
    <p id="h-onder">${esc(st ? st.ondertitel : "")}</p>
    <div class="sessie" id="h-sessie"></div>
  </section>
  <div class="raster r2" style="margin-top:18px">
    <div class="raster">
      <div class="kaart">
        <h2>Stelling indienen</h2>
        <form id="indienen">
          <label for="s-tekst">Jouw stelling</label>
          <textarea id="s-tekst" maxlength="280" required placeholder="Bijvoorbeeld: Huiswerk zou verboden moeten worden."></textarea>
          <div class="rij" style="align-items:flex-end">
            <div><label for="s-naam">Jouw naam</label><input id="s-naam" type="text" maxlength="40" required placeholder="Voornaam"></div>
            <button class="knop vast" style="margin-top:12px">Indienen</button>
          </div>
          <p class="sub" style="margin:10px 0 0">Elke stelling komt een keer aan de beurt. Wie nog geen stelling gedebatteerd heeft, gaat voor.</p>
        </form>
      </div>
      <div class="kaart">
        <h2>Zo werkt het</h2>
        <div class="stap"><i>1</i><div><b>Twee sprekers</b><div class="sub">Een is voor, een is tegen. Ieder praat in een eigen microfoon.</div></div></div>
        <div class="stap"><i>2</i><div><b>Het publiek luistert mee</b><div class="sub">Alles wat gezegd wordt verschijnt live op het scherm.</div></div></div>
        <div class="stap"><i>3</i><div><b>Klopt het wel?</b><div class="sub">Druk op Fact check. Het debat staat stil tot we het samen unaniem eens zijn.</div></div></div>
        <div class="stap"><i>4</i><div><b>Alles wordt bewaard</b><div class="sub">Een leesbaar verslag in het archief, en een opname als de sprekers dat willen.</div></div></div>
      </div>
    </div>
    <div class="kaart"><h2>Wachtrij <span class="sub" id="w-telling"></span></h2><ul class="lijst" id="wachtrij"><li class="leeg">Laden...</li></ul></div>
  </div>`;
  $("#s-naam").value = localStorage.getItem("dc_naam") || "";
  $("#indienen").onsubmit = async ev => {
    ev.preventDefault();
    const naam = $("#s-naam").value.trim();
    localStorage.setItem("dc_naam", naam);
    try { await doe("/api/stelling", {tekst: $("#s-tekst").value, naam}, "Bedankt! Je stelling staat in de wachtrij."); $("#s-tekst").value = ""; laadWachtrij(); } catch (e) {}
  };
  laadWachtrij(); updateHomeLive();
}
async function laadWachtrij() {
  try {
    const w = await api("/api/wachtrij");
    $("#w-telling").textContent = `(${w.wachtrij.length} wachtend, ${w.gedebatteerd} gedebatteerd)`;
    $("#wachtrij").innerHTML = w.wachtrij.length ? w.wachtrij.map((r, i) => `
      <li class="${i === 0 ? "eerst" : ""}"><span class="nr">${r.positie}</span><div><div>${esc(r.tekst)}</div>
      <div class="sub">van ${esc(r.door)}${i === 0 ? " &middot; <b>is als volgende aan de beurt</b>" : ""}</div></div></li>`).join("")
      : '<li class="leeg">Nog geen stellingen. Wees de eerste!</li>';
  } catch (e) {}
}
function updateHomeLive() {
  const st = S.st; if (!st || !$("#h-sessie")) return;
  $("#h-titel").textContent = st.titel; $("#h-onder").textContent = st.ondertitel;
  const s = st.sessie;
  $("#h-sessie").innerHTML = st.debat
    ? `<span class="livepunt"></span><b>Er is nu een debat bezig</b><a class="knop wit klein" href="#/live">Kijk live mee</a>`
    : `<span>Volgende debat</span><b>${esc(s.tekst)}</b>${s.plek ? `<span>${esc(s.plek)}</span>` : ""}`;
}

// ---------- live (publiek en beheer delen dit) ----------
function liveSkelet(st, admin) {
  const d = st.debat;
  return `
  <div class="kaart podium">
    <span class="fase" id="l-fase"></span>
    <div class="stelling">${esc(d.stelling)}</div>
    <div class="klok"><span id="l-klok">00:00</span>${d.ingediend_door ? ` &middot; stelling van ${esc(d.ingediend_door)}` : ""}${d.recorded ? ' &middot; <span style="color:var(--fc)">&#9679; opname</span>' : ""}</div>
  </div>
  <div class="sprekers">
    ${["A", "B"].map(l => `<div class="spk ${l}" id="spk${l}">
      <span class="praatlabel">spreekt</span>
      <span class="kant">${esc(l === "A" ? d.side_a : d.side_b)}</span>
      <div class="naam">${esc(l === "A" ? d.speaker_a : d.speaker_b)}</div>
      <div class="meter"><i></i></div>
      <div class="stats"><span>Spreektijd <b class="st">00:00</b></span><span class="bt"></span></div>
      <div class="beurt"><i></i></div>
    </div>`).join('<div class="vs">VS</div>')}
  </div>
  <div id="l-fc"></div>
  <div class="raster ${admin ? "r-live" : ""}">
    <div class="kaart"><h2 style="display:flex;justify-content:space-between;align-items:center">Verloop <span class="sub" id="l-achter"></span></h2>
      <div class="verloop" id="l-verloop"></div>
      <div class="tip">Tik op een zin om die te laten fact checken.</div>
    </div>
    ${admin ? '<div class="kaart paneel" id="b-paneel"></div>' : ""}
  </div>
  ${st.adressen && st.adressen.length ? `<div class="mee">Doe mee op je telefoon: ${st.adressen.map(a => `<code>${esc(a)}</code>`).join(" ")}</div>` : ""}
  ${admin ? "" : '<button class="fab" id="fab" title="Fact check aanvragen">&#128269; Fact check</button>'}`;
}
const FASES = {debat: "Debat bezig", factcheck: "Fact check", pauze: "Gepauzeerd", afronden: "Afgelopen, verslag wordt gemaakt"};

function toonLive(app, admin) {
  const st = S.st;
  if (!st) return;
  if (!st.debat) {
    if (S.sleutel !== "leeg") {
      S.sleutel = "leeg";
      app.innerHTML = `<div class="kaart podium"><span class="fase pauze">Geen debat bezig</span>
        <div class="stelling" style="font-size:26px">Het volgende debat is ${esc(st.sessie.tekst.toLowerCase())}</div>
        <div class="klok">${esc(st.sessie.plek || "")}</div>
        <p style="margin-top:20px"><a class="knop" href="#/">Stelling indienen</a> <a class="knop grijs" href="#/archief">Archief bekijken</a></p></div>`;
    }
    return;
  }
  const sleutel = "d" + st.debat.id + (admin ? "a" : "p");
  if (S.sleutel !== sleutel) {
    S.sleutel = sleutel; S.getoond = 0; S.fcIds = "";
    app.innerHTML = liveSkelet(st, admin);
    if ($("#fab")) $("#fab").onclick = () => openFc("");
    $("#l-verloop").onclick = ev => {
      const b = ev.target.closest(".bel"); if (!b) return;
      openFc(`"${b.dataset.tekst}" (${b.dataset.wie})`);
    };
  }
  // fase
  const f = $("#l-fase"); f.className = "fase " + st.fase;
  f.innerHTML = (st.fase === "debat" ? '<span class="livepunt"></span>' : "") + esc(FASES[st.fase] || st.fase);
  const nu = Date.now() / 1000 + S.klokOffset;
  $("#l-klok").textContent = mmss(nu - st.debat.started_at);
  $("#l-achter").textContent = st.achterstand > 1 ? `${st.achterstand} fragmenten nog in verwerking` : "";
  // sprekers
  for (const l of ["A", "B"]) {
    const el = $("#spk" + l), n = (st.niveaus || {})[l] || {level: 0};
    const pct = Math.max(0, Math.min(100, (20 * Math.log10((n.level || 0) + 1e-6) + 55) / 50 * 100));
    $(".meter i", el).style.width = pct + "%";
    $(".meter", el).classList.toggle("clip", !!n.clip);
    el.classList.toggle("praat", !!n.praat || (st.debat.mode === "een" && st.huidig === l && admin));
    $(".st", el).textContent = mmss((st.spreektijd || {})[l]);
    const actief = st.beurt && st.beurt.label === l;
    const sec = actief ? st.beurt.sec : 0, max = st.spreektijd_max || 180;
    $(".bt", el).textContent = actief ? `Beurt ${mmss(sec)} / ${mmss(max)}` : "";
    $(".beurt i", el).style.width = Math.min(100, sec / max * 100) + "%";
    $(".beurt", el).classList.toggle("over", sec > max);
  }
  // fact check banner
  const fcs = st.factchecks || [];
  const fcSleutel = fcs.map(f => f.id).join(",");
  if ($("#l-fc").dataset.k !== fcSleutel) $("#l-fc").dataset.k = fcSleutel, $("#l-fc").innerHTML = fcs.length ? `<div class="fcbanner"><h3>Fact check! Het debat staat even stil.</h3>
    <div class="sub">Bespreek het samen en zoek het na. Bij een unaniem besluit gaat het debat verder.</div>
    ${fcs.map(f => `<div class="claim"><b>${esc(f.reporter)}:</b> ${esc(f.claim)}</div>`).join("")}</div>` : "";
  // verloop
  const v = $("#l-verloop");
  const onderaan = v.scrollHeight - v.scrollTop - v.clientHeight < 80;
  const d = st.debat;
  let html = "";
  for (; S.getoond < S.regels.length; S.getoond++) {
    const r = S.regels[S.getoond], t = mmss(r.ts - d.started_at);
    if (r.kind === "spraak") {
      const wie = r.label === "A" ? d.speaker_a : d.speaker_b;
      html += `<div class="regel ${r.label}"><div class="bel${r.factcheck_id ? " infc" : ""}" data-tekst="${esc(r.text)}" data-wie="${esc(wie)}">
        <div class="wie">${esc(wie)}<span class="tijd">${t}</span></div>${esc(r.text)}</div></div>`;
    } else {
      const pre = {factcheck: "Fact check: ", uitkomst: "Uitkomst: ", notitie: "Notitie: "}[r.kind] || "";
      html += `<div class="sys ${r.kind}"><span>${t} &middot; ${esc(pre + r.text)}</span></div>`;
    }
  }
  if (html) { v.insertAdjacentHTML("beforeend", html); if (onderaan) v.scrollTop = v.scrollHeight; }
  if (admin) beheerPaneel(st);
}

function openFc(claim) {
  if (!S.st || !S.st.debat) return meld("Er is nu geen debat bezig.", true);
  $("#fcclaim").value = claim; $("#fcnaam").value = localStorage.getItem("dc_naam") || "";
  $("#fcdialoog").showModal(); (claim ? $("#fcnaam") : $("#fcclaim")).focus();
}
$("#fcform").onsubmit = async ev => {
  ev.preventDefault();
  const naam = $("#fcnaam").value.trim(); if (naam) localStorage.setItem("dc_naam", naam);
  try { await doe("/api/factcheck", {claim: $("#fcclaim").value, naam}, "Fact check gevraagd!"); $("#fcdialoog").close(); } catch (e) {}
};

// ---------- archief ----------
async function toonArchief(app) {
  app.innerHTML = '<div class="kaart"><h2>Archief</h2><div id="a-lijst" class="leeg">Laden...</div></div>';
  try {
    const r = await api("/api/archief");
    $("#a-lijst").className = "";
    $("#a-lijst").innerHTML = r.debatten.length ? r.debatten.map(d => `
      <a class="archief-item" href="#/archief/${d.id}"><b>${esc(d.stelling)}</b>
      <div class="sub" style="margin-top:4px">${esc(dag(d.started_at))} &middot; ${esc(d.speaker_a)} (${esc(d.side_a)}) tegen ${esc(d.speaker_b)} (${esc(d.side_b)})</div>
      <div style="margin-top:6px">${d.fc ? `<span class="label rood">${d.fc} fact check${d.fc > 1 ? "s" : ""}</span>` : ""}${d.recorded ? '<span class="label">opname</span>' : ""}
      <span class="label">${Math.round((d.ended_at - d.started_at) / 60)} min</span></div></a>`).join("")
      : '<div class="leeg">Nog geen debatten gehouden.</div>';
  } catch (e) { $("#a-lijst").textContent = e.message; }
}
async function toonDebat(app, id) {
  app.innerHTML = '<div class="leeg">Laden...</div>';
  try {
    const r = await api("/api/archief/" + id), d = r.debat;
    const namen = {A: d.speaker_a, B: d.speaker_b};
    const nr = {}; r.factchecks.forEach((f, i) => nr[f.id] = i + 1);
    const uitk = {klopt: "Klopt", klopt_niet: "Klopt niet", onbeslist: "Geen unaniem besluit", open: "Open"};
    app.innerHTML = `
    <p><a href="#/archief">&larr; Terug naar archief</a></p>
    <div class="kaart podium"><span class="fase afronden">${esc(dag(d.started_at))}, ${uur(d.started_at)} tot ${uur(d.ended_at)}</span>
      <div class="stelling">${esc(d.stelling)}</div>
      <div class="klok">${esc(d.speaker_a)} (${esc(d.side_a)}, ${mmss(d.spoken_a)} spreektijd) tegen ${esc(d.speaker_b)} (${esc(d.side_b)}, ${mmss(d.spoken_b)} spreektijd)</div>
      <p style="margin-top:16px"><a class="knop" href="/archief/${d.id}.md">Verslag downloaden</a></p>
      ${r.opnames.map(o => `<div style="margin-top:10px"><div class="sub">${esc(o.naam)}</div><audio controls preload="none" src="${o.url}" style="width:100%;max-width:520px"></audio></div>`).join("")}
    </div>
    <div class="raster r2" style="margin-top:18px">
      <div class="kaart"><h2>Verloop</h2><div>${r.blokken.map(b => b.kind === "spraak"
        ? `<div class="regel ${b.label}"><div class="bel${b.factcheck_id ? " infc" : ""}" style="cursor:default"><div class="wie">${esc(namen[b.label] || b.speaker)}<span class="tijd">${mmss(b.rel)}</span></div>${esc(b.text)}</div></div>`
        : `<div class="sys ${b.kind}"><span>${mmss(b.rel)} &middot; ${esc(b.text)}</span></div>`).join("") || '<div class="leeg">Geen tekst opgenomen.</div>'}</div></div>
      <div class="kaart"><h2>Fact checks</h2>${r.factchecks.length ? r.factchecks.map(f => `
        <div class="fckaart" style="border-color:${f.status === "klopt" ? "var(--ok)" : "var(--fc)"}"><b>#${nr[f.id]} ${esc(uitk[f.status])}</b>
        <div>${esc(f.claim)}</div><div class="sub">gemeld door ${esc(f.reporter)}</div>${f.conclusion ? `<div style="margin-top:6px">${esc(f.conclusion)}</div>` : ""}</div>`).join("")
        : '<div class="leeg">Geen fact checks.</div>'}</div>
    </div>`;
  } catch (e) { app.innerHTML = `<div class="leeg">${esc(e.message)}</div>`; }
}

// ---------- beheer ----------
function toonBeheer(app) {
  const st = S.st;
  if (!st.admin) {
    if (S.sleutel === "login") return;
    S.sleutel = "login";
    app.innerHTML = `<div class="kaart" style="max-width:420px;margin:40px auto"><h2>Beheer</h2>
      <p class="sub">Voor de moderator. Vul de pincode in (die staat in debatclub_config.json).</p>
      <form id="login"><input type="password" id="pin" inputmode="numeric" autocomplete="current-password" placeholder="Pincode" required>
      <button class="knop" style="width:100%;margin-top:12px">Inloggen</button></form></div>`;
    $("#login").onsubmit = async ev => { ev.preventDefault(); try { await doe("/api/login", {pin: $("#pin").value}, "Ingelogd"); } catch (e) {} };
    $("#pin").focus();
    return;
  }
  if (st.debat) return toonLive(app, true);
  if (S.sleutel !== "setup") { S.sleutel = "setup"; setupScherm(app); }
  else testUpdate(st);
}

function micOpties(lijst, gekozen) {
  const groepen = {};
  lijst.forEach(m => (groepen[m.api] = groepen[m.api] || []).push(m));
  return '<option value="">Kies een microfoon</option>' + Object.entries(groepen).map(([api, ms]) =>
    `<optgroup label="${esc(api)}">${ms.map(m => `<option value="${esc(m.sleutel)}" ${m.sleutel === gekozen ? "selected" : ""}>${esc(m.naam)}</option>`).join("")}</optgroup>`).join("");
}
const gNaarSchuif = g => Math.round(Math.log(g / 0.5) / Math.log(60) * 100);
const schuifNaarG = v => +(0.5 * Math.pow(60, v / 100)).toFixed(2);
function schuif(label, waarde) {
  return `<div class="schuif"><input type="range" min="0" max="100" value="${gNaarSchuif(waarde)}" data-label="${label}"><output>x${waarde.toFixed(1)}</output></div>`;
}
let versterkTimer = {};
function koppelSchuiven(root) {
  $$(".schuif input", root).forEach(inp => inp.oninput = () => {
    const g = schuifNaarG(+inp.value), l = inp.dataset.label;
    inp.nextElementSibling.textContent = "x" + g.toFixed(1);
    clearTimeout(versterkTimer[l]);
    versterkTimer[l] = setTimeout(() => api("/api/beheer/versterking", {label: l, waarde: g}).catch(e => meld(e.message, true)), 150);
  });
}

async function setupScherm(app) {
  app.innerHTML = '<div class="leeg">Laden...</div>';
  let b;
  try { b = S.beheer = await api("/api/beheer"); } catch (e) { app.innerHTML = `<div class="leeg">${esc(e.message)}</div>`; return; }
  const a = b.audio, ins = b.instellingen;
  app.innerHTML = `
  <div class="raster r2">
    <div class="kaart"><h2>Nieuw debat starten</h2>
      <form id="startform">
        <label for="d-topic">Stelling</label>
        <select id="d-topic">${b.wachtrij.map((r, i) => `<option value="${r.id}">${i === 0 ? "(aan de beurt) " : ""}${esc(r.tekst)} &middot; ${esc(r.door)}</option>`).join("")}
          <option value="">Zelf een stelling typen...</option></select>
        <input type="text" id="d-eigen" maxlength="300" placeholder="Typ hier de stelling" style="margin-top:8px;display:none">
        <div class="rij">
          <div><label for="d-a">Spreker A</label><input type="text" id="d-a" maxlength="40" placeholder="Naam" required></div>
          <div class="vast"><label for="d-kant">Kant</label><select id="d-kant"><option value="voor">voor</option><option value="tegen">tegen</option></select></div>
        </div>
        <div class="rij">
          <div><label for="d-b">Spreker B</label><input type="text" id="d-b" maxlength="40" placeholder="Naam" required></div>
          <div class="vast"><label>Kant</label><input type="text" id="d-kantb" value="tegen" disabled style="width:90px"></div>
        </div>
        <label>Microfoons</label>
        <div class="tabs">
          <label><input type="radio" name="modus" value="twee" ${a.modus !== "een" ? "checked" : ""}><span>Twee USB microfoons</span></label>
          <label><input type="radio" name="modus" value="een" ${a.modus === "een" ? "checked" : ""}><span>Een microfoon (laptop)</span></label>
        </div>
        ${b.microfoons.length ? "" : `<p class="sub" style="color:var(--fc)">Geen microfoons gevonden. ${esc(b.audio_fout || "")} Het debat kan wel, dan typ je notities.</p>`}
        <div id="m-twee">
          <label for="m-a">Microfoon spreker A</label><select id="m-a">${micOpties(b.microfoons, a.mic_a)}</select>
          ${schuif("A", a.versterking_a)}
          <label for="m-b">Microfoon spreker B</label><select id="m-b">${micOpties(b.microfoons, a.mic_b)}</select>
          ${schuif("B", a.versterking_b)}
        </div>
        <div id="m-een">
          <label for="m-m">Microfoon</label><select id="m-m">${micOpties(b.microfoons, a.mic_m)}</select>
          <label>Versterking (zet hoger als de laptop zacht opneemt)</label>
          ${schuif("M", a.versterking_m)}
          <p class="sub">Met een microfoon kiest de moderator tijdens het debat wie er praat (toets 1 of 2).</p>
        </div>
        <div class="testvak" id="testvak">
          <div id="t-meters"></div>
          <div class="sub" style="margin-top:8px">Zeg iets. De herkende tekst verschijnt hier:</div>
          <div id="t-tekst" style="font-weight:600;min-height:24px"></div>
        </div>
        <label class="vink"><input type="checkbox" id="d-opnemen" ${ins.opnemen ? "checked" : ""}> Debat ook opnemen als geluidsbestand</label>
        <div class="rij" style="margin-top:18px">
          <button type="button" class="knop grijs" id="testknop">Microfoons testen</button>
          <button class="knop groen">Start debat</button>
        </div>
        <div class="status" style="margin-top:12px"><span class="stip" id="w-stip"></span><span id="w-status">${esc(b.whisper)}</span></div>
      </form>
    </div>
    <div class="raster">
      <div class="kaart"><h2>Wachtrij</h2><ul class="lijst">${b.wachtrij.map((r, i) => `<li><span class="nr">${i + 1}</span><div style="flex:1">${esc(r.tekst)}<div class="sub">van ${esc(r.door)}</div></div>
        <button class="knop grijs klein vast" data-verwijder="${r.id}">Verwijder</button></li>`).join("") || '<li class="leeg">Leeg</li>'}</ul></div>
      <div class="kaart"><h2>Instellingen</h2><form id="insform">
        <div class="rij"><div><label>Naam club</label><input type="text" id="i-club" value="${esc(ins.club_naam)}"></div>
          <div><label>School of organisatie</label><input type="text" id="i-school" value="${esc(ins.school)}" placeholder="Mag leeg"></div></div>
        <label>Welkomsttekst op de startpagina</label><input type="text" id="i-onder" maxlength="300" value="${esc(ins.ondertitel)}">
        <div class="rij"><div><label>Hoofdkleur</label><input type="color" id="i-hoofd" value="${esc(ins.kleuren.hoofd)}"></div>
          <div><label>Accentkleur</label><input type="color" id="i-accent" value="${esc(ins.kleuren.accent)}"></div></div>
        <div class="rij"><div><label>Vaste dag</label><select id="i-dag">${["maandag","dinsdag","woensdag","donderdag","vrijdag","zaterdag","zondag"].map(d => `<option ${d === ins.schema.dag ? "selected" : ""}>${d}</option>`).join("")}</select></div>
          <div><label>Tijd</label><input type="time" id="i-tijd" value="${esc(ins.schema.tijd)}"></div>
          <div><label>Minuten</label><input type="number" id="i-duur" min="10" max="240" value="${esc(ins.schema.duur_minuten)}"></div></div>
        <label>Plek</label><input type="text" id="i-plek" value="${esc(ins.schema.plek)}">
        <div class="rij"><div><label>Spreektijd per beurt (min)</label><input type="number" id="i-spreek" min="1" max="30" value="${esc(ins.spreektijd_minuten)}"></div>
          <div><label>Whisper model</label><select id="i-model">${ins.modellen.map(m => `<option ${m === ins.model ? "selected" : ""}>${m}</option>`).join("")}</select></div></div>
        <p class="sub" style="margin:6px 0 0">tiny is het snelst (oude laptop), base is de beste balans, small is het nauwkeurigst maar traag. Een ander model werkt na herstarten.</p>
        <label>Nieuwe pincode (leeg laten = niet veranderen)</label><input type="password" id="i-pin" autocomplete="new-password">
        <div class="rij" style="margin-top:14px"><button class="knop">Opslaan</button><button type="button" class="knop grijs" id="uitlog">Uitloggen</button></div>
      </form></div>
    </div>
  </div>`;
  const modus = () => $("input[name=modus]:checked").value;
  const toonModus = () => { $("#m-twee").style.display = modus() === "twee" ? "" : "none"; $("#m-een").style.display = modus() === "een" ? "" : "none"; };
  $$("input[name=modus]").forEach(r => r.onchange = () => { toonModus(); if (S.st.test && S.st.test.aan) startTest(); });
  toonModus();
  $("#d-topic").onchange = () => $("#d-eigen").style.display = $("#d-topic").value ? "none" : "";
  if (!b.wachtrij.length) $("#d-eigen").style.display = "";
  $("#d-kant").onchange = () => $("#d-kantb").value = $("#d-kant").value === "voor" ? "tegen" : "voor";
  koppelSchuiven(app);
  const audioKeuze = () => {
    const g = {}; $$(".schuif input").forEach(i => g["versterking_" + i.dataset.label.toLowerCase()] = schuifNaarG(+i.value));
    return {modus: modus(), mic_a: $("#m-a").value, mic_b: $("#m-b").value, mic_m: $("#m-m").value, ...g};
  };
  const startTest = () => doe("/api/beheer/test", {aan: true, ...audioKeuze()}).catch(() => {});
  $("#testknop").onclick = () => (S.st.test && S.st.test.aan) ? doe("/api/beheer/test", {aan: false}) : startTest();
  $$("#m-a,#m-b,#m-m").forEach(s => s.onchange = () => { if (S.st.test && S.st.test.aan) startTest(); });
  $("#startform").onsubmit = async ev => {
    ev.preventDefault();
    try {
      await doe("/api/beheer/start", {topic_id: $("#d-topic").value || null, stelling: $("#d-eigen").value,
        naam_a: $("#d-a").value, naam_b: $("#d-b").value, kant_a: $("#d-kant").value, opnemen: $("#d-opnemen").checked, ...audioKeuze()}, "Debat gestart!");
    } catch (e) {}
  };
  $$("[data-verwijder]").forEach(k => k.onclick = async () => {
    if (!confirm("Deze stelling uit de wachtrij halen?")) return;
    await doe("/api/beheer/verwijder", {id: +k.dataset.verwijder}, "Verwijderd"); S.sleutel = "";
  });
  $("#insform").onsubmit = async ev => {
    ev.preventDefault();
    try {
      await doe("/api/beheer/instellingen", {school: $("#i-school").value, club_naam: $("#i-club").value,
        ondertitel: $("#i-onder").value, kleuren: {hoofd: $("#i-hoofd").value, accent: $("#i-accent").value},
        schema: {dag: $("#i-dag").value, tijd: $("#i-tijd").value, duur_minuten: $("#i-duur").value, plek: $("#i-plek").value},
        spreektijd_minuten: $("#i-spreek").value, model: $("#i-model").value, pincode: $("#i-pin").value}, "Opgeslagen");
      $("#i-pin").value = "";
      setTimeout(() => location.reload(), 600);   // nieuwe kleuren en namen toepassen
    } catch (e) {}
  };
  $("#uitlog").onclick = async () => { await doe("/api/logout", {}, "Uitgelogd"); S.sleutel = ""; };
  testUpdate(S.st);
}

function meterHtml(niveaus) {
  return Object.entries(niveaus).map(([l, n]) => {
    const pct = Math.max(0, Math.min(100, (20 * Math.log10((n.level || 0) + 1e-6) + 55) / 50 * 100));
    const kleur = l === "B" ? "var(--b)" : "var(--a)";
    return `<div style="margin:6px 0"><div class="sub" style="display:flex;justify-content:space-between"><span>${l === "M" ? "Microfoon" : "Spreker " + l}${n.praat ? " &middot; <b>spraak</b>" : ""}</span>
      <span>${n.clip ? '<b style="color:var(--fc)">te hard, zet versterking lager</b>' : ""}</span></div>
      <div class="meter${n.clip ? " clip" : ""}" style="--c:${kleur}"><i style="width:${pct}%"></i></div></div>`;
  }).join("");
}
function testUpdate(st) {
  const t = st.test || {}, vak = $("#testvak"); if (!vak) return;
  vak.classList.toggle("toon", !!t.aan);
  $("#testknop").textContent = t.aan ? "Test stoppen" : "Microfoons testen";
  $("#t-meters").innerHTML = meterHtml(t.niveaus || {});
  $("#t-tekst").textContent = t.tekst || "";
  const w = st.whisper || "";
  $("#w-status").textContent = "Spraakherkenning: " + w;
  $("#w-stip").className = "stip " + (w.startsWith("klaar") ? "ok" : /niet|fout/.test(w) ? "fout" : "bezig");
}

function beheerPaneel(st) {
  const p = $("#b-paneel"), d = st.debat, een = d.mode === "een";
  if (!p.dataset.klaar) {
    p.dataset.klaar = "1";
    p.innerHTML = `
      <h3>Besturing</h3>
      <div class="rij"><button class="knop oranje" id="b-pauze">Pauze</button><button class="knop rood" id="b-stop">Stop debat</button></div>
      ${een ? `<h3>Wie praat er? (toets 1 / 2)</h3><div class="schakel"><button class="A" data-spk="A">1 &middot; ${esc(d.speaker_a)}</button><button class="B" data-spk="B">2 &middot; ${esc(d.speaker_b)}</button></div>` : ""}
      <h3>Versterking</h3>
      ${een ? schuif("M", st.versterking.M) : `<div class="sub">${esc(d.speaker_a)}</div>${schuif("A", st.versterking.A)}<div class="sub">${esc(d.speaker_b)}</div>${schuif("B", st.versterking.B)}`}
      <div id="b-clip"></div>
      <h3>Fact checks</h3><div id="b-fcs"></div>
      <button class="knop grijs klein" id="b-fcnieuw" style="width:100%">Fact check openen (hand opgestoken)</button>
      <h3>Notitie toevoegen</h3>
      <form id="b-notform" class="rij"><input type="text" id="b-not" placeholder="Bijvoorbeeld een samenvatting van een punt"><button class="knop klein vast">Plaats</button></form>
      <h3>Status</h3>
      <div class="status"><span class="stip" id="b-wstip"></span><span id="b-whisper"></span></div>
      <div class="status" id="b-audio"></div>`;
    $("#b-pauze").onclick = () => doe("/api/beheer/pauze", {aan: S.st.fase !== "pauze"});
    $("#b-stop").onclick = () => { if (confirm("Debat stoppen en verslag maken?")) doe("/api/beheer/stop", {}, "Debat gestopt, het verslag wordt gemaakt."); };
    $("#b-fcnieuw").onclick = () => openFc("");
    $$("[data-spk]", p).forEach(k => k.onclick = () => doe("/api/beheer/spreker", {label: k.dataset.spk}));
    $("#b-notform").onsubmit = async ev => { ev.preventDefault(); const t = $("#b-not").value.trim(); if (!t) return; await doe("/api/beheer/notitie", {tekst: t}); $("#b-not").value = ""; };
    koppelSchuiven(p);
    S.fcIds = "";
  }
  $("#b-pauze").textContent = st.fase === "pauze" ? "Hervatten" : "Pauze";
  $("#b-pauze").disabled = $("#b-stop").disabled = st.fase === "afronden";
  $$("[data-spk]", p).forEach(k => k.classList.toggle("aan", k.dataset.spk === st.huidig));
  const n = st.niveaus || {};
  $("#b-clip").innerHTML = Object.values(n).some(x => x.clip) ? '<div class="sub" style="color:var(--fc);font-weight:700">Te hard: zet de versterking lager.</div>' : "";
  const ids = (st.factchecks || []).map(f => f.id).join(",");
  if (ids !== S.fcIds) {
    S.fcIds = ids;
    $("#b-fcs").innerHTML = (st.factchecks || []).map(f => `<div class="fckaart" data-fc="${f.id}">
      <b>${esc(f.reporter)}:</b> ${esc(f.claim)}
      <textarea placeholder="Conclusie van de groep (wat hebben jullie gevonden?)" style="min-height:60px;margin-top:8px"></textarea>
      <div class="knoppen"><button class="knop groen klein" data-u="klopt">Klopt (unaniem)</button><button class="knop rood klein" data-u="klopt_niet">Klopt niet (unaniem)</button>
      <button class="knop grijs klein breed" data-u="onbeslist">Geen unaniem besluit, ga door</button></div></div>`).join("") || '<div class="sub">Geen open fact checks.</div>';
    $$("[data-u]", $("#b-fcs")).forEach(k => k.onclick = () => {
      const kaart = k.closest("[data-fc]");
      doe("/api/beheer/besluit", {id: +kaart.dataset.fc, uitkomst: k.dataset.u, conclusie: $("textarea", kaart).value}, "Besluit vastgelegd");
    });
  }
  const w = st.whisper || "";
  $("#b-whisper").textContent = w + (st.achterstand ? ` (${st.achterstand} in wachtrij)` : "");
  $("#b-wstip").className = "stip " + (w.startsWith("klaar") ? (st.achterstand > 4 ? "bezig" : "ok") : /niet|fout/.test(w) ? "fout" : "bezig");
  $("#b-audio").innerHTML = st.audio_fout ? `<span class="stip fout"></span><span>${esc(st.audio_fout)}</span>` : '<span class="stip ok"></span><span>Microfoons actief</span>';
}

document.addEventListener("keydown", ev => {
  if (S.view !== "beheer" || !S.st || !S.st.debat || !S.st.admin) return;
  if (/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName) || $("#fcdialoog").open) return;
  if (ev.key === "1" || ev.key === "2") { if (S.st.debat.mode === "een") doe("/api/beheer/spreker", {label: ev.key === "1" ? "A" : "B"}); }
  else if (ev.key === "p") doe("/api/beheer/pauze", {aan: S.st.fase !== "pauze"});
});

route();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    if BEVROREN:
        # Laat het venster open bij een fout, zodat je kunt lezen wat er misging.
        try:
            main()
        except SystemExit as e:
            if e.code not in (0, None):
                input("\nDruk op Enter om af te sluiten...")
            raise
        except Exception:
            traceback.print_exc()
            input("\nEr ging iets mis. Druk op Enter om af te sluiten...")
    else:
        main()
