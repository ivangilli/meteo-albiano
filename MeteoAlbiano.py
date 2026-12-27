"""Meteo Albiano - temperature istantanee 08:00 e 10:00.
Python 3.12+, Flask e duckdb. Per Windows installare anche tzdata.
Dati: Provincia Autonoma di Trento - Meteotrentino, CC BY 4.0.
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import math
import os
import queue
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo
try:
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import filedialog, messagebox, ttk
except ImportError:
    tk = tkfont = filedialog = messagebox = ttk = None

BASE = "https://archivio.meteotrentino.it/share/"
STATION = "T0117"
NAME = "Albiano (Cave di Porfido)"
VARIABLE = "400.00"
RAIN_VARIABLE = "10.00"
RAIN_THRESHOLD = 1.5
MONTHS = ["Gennaio", "Febbraio", "Marzo", "Aprile", "Maggio", "Giugno",
          "Luglio", "Agosto", "Settembre", "Ottobre", "Novembre", "Dicembre"]
WEEKDAYS = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]
SOLAR = dt.timezone(dt.timedelta(hours=1), "UTC+1")
ROME = ZoneInfo("Europe/Rome")
ZONE_LABELS = {"solare": "Ora solare (UTC+1, come archivio)",
               "civile": "Ora italiana (solare/legale)"}
QUALITY_NOTE = "* non validato (145)    ! incerto (140/6/85/90)    ~ altro codice non validato"
SOURCE_NOTE = "Fonte: Provincia Autonoma di Trento - Meteotrentino, Archivio Dati (CC BY 4.0)"
LIMIT = 25 * 1024 * 1024


@dataclass(frozen=True)
class Measure:
    value: float
    quality: int

    def display(self) -> str:
        suffix = "" if self.quality in (1, 2, 3) else "*" if self.quality == 145 else "!" if self.quality in (6, 85, 90, 140) else "~"
        return f"{self.value:.1f}".replace(".", ",") + suffix


@dataclass(frozen=True)
class Day:
    date: dt.date
    at8: Measure | None
    at10: Measure | None


@dataclass(frozen=True)
class Result:
    year: int
    month: int
    clock: str
    days: list[Day]
    source_last: str
    fetched: dt.datetime

    @property
    def available(self) -> int:
        return sum(m is not None for d in self.days for m in (d.at8, d.at10))


def request_bytes(url: str, limit: int = LIMIT) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "MeteoAlbiano/1.0", "Accept": "*/*",
                                               "Cache-Control": "no-cache"})
    last_error = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=45) as response:
                if int(response.headers.get("Content-Length", "0")) > limit:
                    raise ValueError("File troppo grande.")
                payload = response.read(limit + 1)
                if len(payload) > limit:
                    raise ValueError("File troppo grande.")
                return payload
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500:
                break
            if attempt == 0:
                time.sleep(0.7)
    raise RuntimeError(f"Connessione a Meteotrentino non riuscita: {last_error}") from last_error


def now_rome() -> dt.datetime:
    return dt.datetime.now(ROME)


def month_days(year: int, month: int) -> list[dt.date]:
    return [dt.date(year, month, day) for day in range(1, calendar.monthrange(year, month)[1] + 1)]


def select_series(catalog: dict, variable: str = VARIABLE) -> dict:
    item = next((s for s in catalog.get("series", [])
                 if s.get("station") == STATION and s.get("code") == variable), None)
    if not item:
        raise RuntimeError(f"La serie {STATION} / {variable} non è disponibile nel catalogo.")
    return item


def safe_archive_url(rel: str) -> str:
    if not isinstance(rel, str) or not rel.startswith(f"data/{STATION}/") or not rel.endswith(".parquet"):
        raise ValueError("Percorso dati non valido nel catalogo.")
    url = urllib.parse.urljoin(BASE, rel)
    if not url.startswith(BASE + f"data/{STATION}/"):
        raise ValueError("Percorso dati non valido.")
    return url


def extract_month(parquet_file: Path, year: int, month: int, clock: str,
                  fetched: dt.datetime | None = None, source_last: str = "") -> Result:
    import duckdb
    fetched = fetched or now_rome()
    zone = SOLAR if clock == "solare" else ROME
    days = month_days(year, month)
    # Confronto in UTC: indipendente dal fuso di DuckDB, anche nei cambi ora legale.
    targets = {}
    for day in days:
        for hour in (8, 10):
            instant = dt.datetime.combine(day, dt.time(hour), tzinfo=zone).astimezone(dt.timezone.utc)
            if instant <= fetched.astimezone(dt.timezone.utc):
                targets[int(instant.timestamp())] = (day, hour)
    values: dict[tuple[dt.date, int], Measure] = {}
    if targets:
        query = """
            SELECT epoch(time)::BIGINT AS stamp, value, quality
            FROM read_parquet(?)
            WHERE time >= to_timestamp(?) AND time <= to_timestamp(?)
              AND quality NOT IN (151, 255)
              AND value IS NOT NULL AND isfinite(value)
        """
        with duckdb.connect(":memory:") as con:
            for stamp, value, quality in con.execute(query, [str(parquet_file), min(targets), max(targets)]).fetchall():
                if stamp not in targets or quality is None or not math.isfinite(value):
                    continue
                key = targets[stamp]
                measure = Measure(float(value), int(quality))
                prior = values.get(key)
                if prior is None or (measure.quality in (1, 2, 3) and prior.quality not in (1, 2, 3)):
                    values[key] = measure
    return Result(year, month, clock, [Day(day, values.get((day, 8)), values.get((day, 10))) for day in days],
                  source_last, fetched)


def fetch_series_month(year: int, month: int, clock: str, variable: str, extractor, update):
    current = now_rome()
    if year < 2019 or (year, month) > (current.year, current.month):
        raise ValueError("Selezionare un mese da marzo 2019 fino al mese corrente.")
    if year == 2019 and month < 3:
        raise ValueError("La serie inizia il 1 marzo 2019.")
    for attempt in range(2):
        update("Consultazione del catalogo ufficiale...")
        catalog = json.loads(request_bytes(BASE + "catalog/series.json"))
        series = select_series(catalog, variable)
        path = (series.get("file_current") if series.get("current_year") == year else series.get("file"))
        path = path or series.get("file")
        update("Scaricamento delle misure originali...")
        try:
            payload = request_bytes(safe_archive_url(path))
        except RuntimeError as err:
            if attempt == 0 and isinstance(err.__cause__, urllib.error.HTTPError) and err.__cause__.code == 404:
                continue
            raise
        if not payload.startswith(b"PAR1") or not payload.endswith(b"PAR1"):
            raise RuntimeError("Il server non ha restituito un file Parquet valido.")
        update("Elaborazione delle misure originali...")
        with tempfile.TemporaryDirectory(prefix="MeteoAlbiano_") as folder:
            p = Path(folder) / "misure.parquet"
            p.write_bytes(payload)
            return extractor(p, year, month, clock, current, str(series.get("last", "")))
    raise RuntimeError("L'archivio è in aggiornamento. Riprovare tra qualche minuto.")


def fetch_month(year: int, month: int, clock: str, update=lambda msg: None) -> Result:
    return fetch_series_month(year, month, clock, VARIABLE, extract_month, update)


@dataclass(frozen=True)
class RainDay:
    date: dt.date
    mm: float | None
    samples: int
    expected: int
    quality: str
    future: bool = False

    @property
    def complete(self) -> bool:
        return self.samples == self.expected and self.mm is not None

    @property
    def over_threshold(self) -> bool:
        return self.mm is not None and self.mm >= RAIN_THRESHOLD - 1e-9

    @property
    def display(self) -> str:
        if self.future:
            return "—"
        if self.mm is None:
            return "n.d."
        value = f"{self.mm:.1f}".replace(".", ",")
        return value if self.complete else value + " (parz.)"


@dataclass(frozen=True)
class RainResult:
    year: int
    month: int
    clock: str
    days: list[RainDay]
    source_last: str
    fetched: dt.datetime

    @property
    def available(self) -> int:
        return sum(d.complete for d in self.days)


def extract_rain_month(parquet_file: Path, year: int, month: int, clock: str,
                       fetched: dt.datetime | None = None, source_last: str = "") -> RainResult:
    """Somma dei totali originali di 5 minuti in un giorno 00-24.
    Il timestamp è il termine dell'intervallo: mezzanotte finale appartiene
    al giorno appena concluso. Le giornate incomplete non sono totali finali.
    """
    import duckdb
    fetched = fetched or now_rome()
    zone = SOLAR if clock == "solare" else ROME
    ranges = []
    for day in month_days(year, month):
        start = int(dt.datetime.combine(day, dt.time(), zone).timestamp())
        end = int(dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), zone).timestamp())
        ranges.append((day, start, end))
    cutoff = min(ranges[-1][2], int(fetched.timestamp()))
    records = []
    if cutoff > ranges[0][1]:
        query = """
            SELECT epoch(time)::BIGINT AS stamp, value, quality
            FROM read_parquet(?)
            WHERE time > to_timestamp(?) AND time <= to_timestamp(?)
              AND quality NOT IN (151, 255)
              AND value IS NOT NULL AND isfinite(value) AND value >= 0
        """
        with duckdb.connect(":memory:") as con:
            records = con.execute(query, [str(parquet_file), ranges[0][1], cutoff]).fetchall()
    # Deduplicare istanti, privilegiando misure validate come per la temperatura.
    by_stamp = {}
    for stamp, value, quality in records:
        if quality is None or stamp % 300 or not math.isfinite(value):
            continue
        measure = Measure(float(value), int(quality))
        prior = by_stamp.get(stamp)
        if prior is None or (measure.quality in (1, 2, 3) and prior.quality not in (1, 2, 3)):
            by_stamp[stamp] = measure
    results = []
    for day, start, end in ranges:
        expected = (end - start) // 300
        measurements = [by_stamp[t] for t in range(start + 300, end + 1, 300) if t in by_stamp]
        codes = sorted({m.quality for m in measurements})
        quality = "Validato" if codes and all(c in (1, 2, 3) for c in codes) else "Non validato / incerto" if codes else "—"
        results.append(RainDay(day, math.fsum(m.value for m in measurements) if measurements else None,
                               len(measurements), expected, quality, start >= int(fetched.timestamp())))
    return RainResult(year, month, clock, results, source_last, fetched)


def fetch_rain_month(year: int, month: int, clock: str, update=lambda msg: None) -> RainResult:
    return fetch_series_month(year, month, clock, RAIN_VARIABLE, extract_rain_month, update)


def date_label(day: dt.date) -> str:
    return day.strftime("%d/%m/%Y")


# Calendario civile e patronale di Albiano. Il 4 ottobre torna festivo dal
# 2026 (L. 151/2025); non alterare gli anni d'archivio precedenti.
# CCPL porfido Trento: patrono del luogo abituale di lavoro; Comune di Albiano:
# San Biagio, 3 febbraio. Le chiusure aziendali specifiche non sono deducibili.
FIXED_HOLIDAYS = {
    (1, 1): "Capodanno", (1, 6): "Epifania", (2, 3): "San Biagio",
    (4, 25): "Liberazione", (5, 1): "Festa del lavoro",
    (6, 2): "Festa della Repubblica", (8, 15): "Ferragosto",
    (11, 1): "Ognissanti", (12, 8): "Immacolata",
    (12, 25): "Natale", (12, 26): "Santo Stefano",
}


def easter_sunday(year: int) -> dt.date:
    """Computus gregoriano (Meeus/Jones/Butcher)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day0 = divmod(h + l - 7 * m + 114, 31)
    return dt.date(year, month, day0 + 1)


def holiday_name(day: dt.date) -> str | None:
    if day.year >= 2026 and (day.month, day.day) == (10, 4):
        return "San Francesco"
    fixed = FIXED_HOLIDAYS.get((day.month, day.day))
    if fixed:
        return fixed
    easter = easter_sunday(day.year)
    if day == easter:
        return "Pasqua"
    if day == easter + dt.timedelta(days=1):
        return "Pasquetta"
    return None


def day_type(day: dt.date) -> str:
    """Una festività nominata ha precedenza sul normale weekend."""
    if holiday_name(day):
        return "holiday"
    return "weekend" if day.weekday() >= 5 else "workday"


def latest_label(timestamp: str) -> str:
    try:
        return dt.datetime.fromisoformat(timestamp).astimezone(SOLAR).strftime("%d/%m/%Y %H:%M")
    except (ValueError, TypeError):
        return "non indicata"


def cell_text(m: Measure | None, day: dt.date, hour: int, result: Result) -> str:
    zone = SOLAR if result.clock == "solare" else ROME
    if dt.datetime.combine(day, dt.time(hour), tzinfo=zone) > result.fetched:
        return "—"
    return m.display() if m else "n.d."


# PDF vettoriale autonomo, A4, font Helvetica standard (nessuna libreria PDF).
def make_pdf(result: Result | RainResult, destination: Path | None = None) -> bytes:
    is_rain = isinstance(result, RainResult)
    W, H = 595.28, 841.89
    ops: list[bytes] = []
    def add(s):
        ops.append(s.encode("ascii") if isinstance(s, str) else s)
    def rect(x, top, w, h, color):
        add(f"{color} rg {x:.2f} {H-top-h:.2f} {w:.2f} {h:.2f} re f")
    def line(x1, top, x2, color="0.82 0.87 0.9"):
        add(f"{color} RG 0.5 w {x1:.2f} {H-top:.2f} m {x2:.2f} {H-top:.2f} l S")
    def text(x, top, val, size=10, bold=False, color="0.12 0.18 0.23"):
        b = val.encode("cp1252", "replace")
        b = b.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
        add(f"BT /{'F2' if bold else 'F1'} {size} Tf {color} rg 1 0 0 1 {x:.2f} {H-top:.2f} Tm ".encode() + b"(" + b + b") Tj ET")
    navy="0.08 0.20 0.28"; teal="0.0 0.35 0.36"; grey="0.36 0.42 0.46"
    rect(0,0,W,8,teal)
    text(41,40,"METEO ALBIANO",11,True,teal)
    title = "Precipitazioni di" if is_rain else "Temperature di"
    text(41,68,f"{title} {MONTHS[result.month-1].lower()} {result.year}",23,True,navy)
    text(41,90,f"Stazione {STATION}  |  {NAME}  |  780 m s.l.m.",11,True)
    description = "Precipitazione 00-24 (somma misure 5 min, serie 10.00)" if is_rain else "Temperatura istantanea dell'aria (serie 400.00)"
    text(41,108,description + "  -  " + ZONE_LABELS[result.clock],8 if is_rain else 9)
    text(41,124,"Ultima misura in archivio: " + latest_label(result.source_last) + " (ora solare)",9,False,grey)
    coverage = f"Giorni completi: {result.available}/{len(result.days)}" if is_rain else f"Letture disponibili: {result.available}/{len(result.days)*2}"
    text(41,139,f"Elaborato: {result.fetched.astimezone(ROME).strftime('%d/%m/%Y %H:%M')}  |  {coverage}",9,False,grey)
    x0=41; width=W-82; y=152; rh=18.4
    rect(x0,y,width,25,navy)
    text(52,y+16,"Data",10,True,"1 1 1")
    text(190,y+16,"Giorno",10,True,"1 1 1")
    text(305,y+16,"Pioggia (mm)" if is_rain else "08:00  (°C)",10,True,"1 1 1")
    text(434,y+16,"Letture / attese" if is_rain else "10:00  (°C)",10,True,"1 1 1")
    y+=25
    for i, d in enumerate(result.days):
        kind = day_type(d.date)
        holiday = holiday_name(d.date)
        if kind == "holiday":
            rect(x0,y,width,rh,"1.0 0.92 0.92")
        elif kind == "weekend":
            rect(x0,y,width,rh,"0.88 0.91 0.93")
        elif i%2==0:
            rect(x0,y,width,rh,"0.95 0.97 0.98")
        label_color = "0.55 0.18 0.18" if holiday else navy
        text(52,y+12.4,date_label(d.date),10,bool(holiday),label_color)
        weekday = WEEKDAYS[d.date.weekday()]
        if holiday:
            text(190,y+11.8,weekday + " - " + holiday,8,True,label_color)
        else:
            text(190,y+12.4,weekday,10)
        if is_rain:
            if d.over_threshold:
                rect(293,y+1,112,rh-2,"1.0 0.84 0.62")
            value = d.display + (" *" if d.mm is not None and d.quality != "Validato" else "")
            text(305,y+12.4,value,10,d.over_threshold, "0.46 0.17 0.0" if d.over_threshold else navy)
            text(434,y+12.4,f"{d.samples}/{d.expected}",9,False,grey)
        else:
            for x,hour,m in ((305,8,d.at8),(434,10,d.at10)):
                cold=m is not None and m.value < 1
                if cold:
                    rect(x-12,y+1,112,rh-2,"1.0 0.84 0.62")
                text(x,y+12.4,cell_text(m,d.date,hour,result),10,m is not None,
                     "0.46 0.17 0.0" if cold else navy if m is not None else grey)
        y+=rh
    line(x0,y,x0+width)
    footer = y+16
    if is_rain:
        text(41,footer,"n.d. = dati mancanti  |  — = futuro  |  parz. = totale incompleto  |  * = non validato/incerto",8,False,grey)
        text(41,footer+12,"Soglia orientativa INPS 1,5 mm (circolare 139/2016 §6.4); non implica concessione CIGO.",8,False,grey)
        text(41,footer+24,"Valutare orario, condizioni effettive e pioggia dei giorni precedenti (mess. INPS 1856/2017).",8,False,grey)
    else:
        text(41,footer,"n.d. = misura mancante  |  — = orario futuro rispetto all'elaborazione",8,False,grey)
        text(41,footer+12,QUALITY_NOTE,8,False,grey)
        text(41,footer+24,"Le misure sono originali: non vengono interpolate o sostituite con stime AI.",8,False,grey)
    rect(41,footer+29,10,8,"1.0 0.92 0.92")
    text(54,footer+36,"Festività nazionali e San Biagio",8,False,grey)
    rect(200,footer+29,10,8,"0.88 0.91 0.93")
    text(213,footer+36,"Weekend",8,False,grey)
    rect(274,footer+29,10,8,"1.0 0.84 0.62")
    text(287,footer+36,"Pioggia >= 1,5 mm" if is_rain else "Temperatura < 1 °C",8,False,grey)
    text(41,footer+48,SOURCE_NOTE,8,False,grey)
    text(41,footer+60,BASE,8,False,teal)
    text(525,footer+60,"1/1",8,False,grey)
    stream=b"\n".join(ops)
    objects=[
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {W:.2f} {H:.2f}] /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode()+stream+b"\nendstream",
    ]
    doc=bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets=[0]
    for n,obj in enumerate(objects,1):
        offsets.append(len(doc)); doc.extend(f"{n} 0 obj\n".encode()+obj+b"\nendobj\n")
    xref=len(doc)
    doc.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        doc.extend(f"{offset:010d} 00000 n \n".encode())
    doc.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    pdf = bytes(doc)
    if destination is not None:
        destination.write_bytes(pdf)
    return pdf


class MeteoApp:
    BG="#f3f6f7"; WHITE="#ffffff"; INK="#16313b"; TEAL="#116a6b"; MUTED="#58717c"

    def __init__(self, root: tk.Tk):
        self.root=root
        current=now_rome()
        self.result: Result | None=None
        self.busy=False
        self.messages=queue.Queue()
        root.title("Meteo Albiano | Temperature")
        root.geometry("860x750")
        root.minsize(700,560)
        root.configure(background=self.BG)
        s=ttk.Style(root)
        s.theme_use("clam")
        self.font_regular=tkfont.Font(root,name="MeteoRegular",family="Segoe UI",size=10)
        self.font_small=tkfont.Font(root,name="MeteoSmall",family="Segoe UI",size=9)
        self.font_medium=tkfont.Font(root,name="MeteoMedium",family="Segoe UI",size=15,weight="bold")
        self.font_header=tkfont.Font(root,name="MeteoHeader",family="Segoe UI",size=23,weight="bold")
        self.font_bold=tkfont.Font(root,name="MeteoBold",family="Segoe UI",size=10,weight="bold")
        s.configure(".", font=str(self.font_regular), background=self.BG, foreground=self.INK)
        s.configure("TFrame", background=self.BG)
        s.configure("Card.TFrame", background=self.WHITE)
        s.configure("TLabel", background=self.BG, foreground=self.INK)
        s.configure("Card.TLabel", background=self.WHITE, foreground=self.INK)
        s.configure("Muted.TLabel", foreground=self.MUTED)
        s.configure("Primary.TButton", background=self.TEAL, foreground="white", padding=(15,10), font=str(self.font_bold), borderwidth=0)
        s.map("Primary.TButton", background=[("disabled","#a9b8ba"),("active","#0c5556")])
        s.configure("TButton", padding=(12,9))
        s.configure("Treeview", background=self.WHITE, fieldbackground=self.WHITE, rowheight=27, borderwidth=0, font=str(self.font_regular))
        s.configure("Treeview.Heading", background="#e3ecee", foreground=self.INK, font=str(self.font_bold), padding=(8,9), relief="flat")
        s.map("Treeview", background=[("selected","#cce7e6")], foreground=[("selected",self.INK)])
        s.configure("TCombobox", padding=5, fieldbackground=self.WHITE)
        header=tk.Frame(root,bg=self.INK,padx=25,pady=20)
        header.pack(fill="x")
        tk.Label(header,text="Meteo Albiano",font=str(self.font_header),bg=self.INK,fg="white").pack(anchor="w")
        tk.Label(header,text="T0117  ·  Albiano (Cave di Porfido)  ·  780 m",font=str(self.font_regular),bg=self.INK,fg="#c7e4e6").pack(anchor="w",pady=(4,0))
        main=ttk.Frame(root,padding=(24,18,24,16))
        main.pack(fill="both",expand=True)
        filters=ttk.Frame(main,style="Card.TFrame",padding=(14,12))
        filters.pack(fill="x")
        self.month=tk.StringVar(value=MONTHS[current.month-1])
        self.year=tk.StringVar(value=str(current.year))
        self.clock=tk.StringVar(value=ZONE_LABELS["solare"])
        for col, title in enumerate(("Mese","Anno","Riferimento orario")):
            ttk.Label(filters,text=title,style="Card.TLabel",font=str(self.font_bold)).grid(row=0,column=col,sticky="w",padx=(0,12),pady=(0,5))
        self.month_box=ttk.Combobox(filters,state="readonly",textvariable=self.month,values=MONTHS,width=13)
        self.year_box=ttk.Combobox(filters,state="readonly",textvariable=self.year,values=[str(y) for y in range(current.year,2018,-1)],width=7)
        self.clock_box=ttk.Combobox(filters,state="readonly",textvariable=self.clock,values=list(ZONE_LABELS.values()),width=29)
        for col, field in enumerate((self.month_box,self.year_box,self.clock_box)):
            field.grid(row=1,column=col,sticky="ew",padx=(0,12))
            field.bind("<<ComboboxSelected>>", self.invalidate)
        filters.columnconfigure(2,weight=1)
        self.fetch_btn=ttk.Button(filters,text="Scarica dati",style="Primary.TButton",command=self.refresh)
        self.fetch_btn.grid(row=1,column=3,sticky="e")
        toolbar=ttk.Frame(main)
        toolbar.pack(fill="x",pady=(17,8))
        self.summary=tk.StringVar(value="Temperature giornaliere")
        ttk.Label(toolbar,textvariable=self.summary,font=str(self.font_medium)).pack(side="left")
        self.pdf_btn=ttk.Button(toolbar,text="Esporta PDF",style="Primary.TButton",command=self.export,state="disabled")
        self.pdf_btn.pack(side="right")
        tableframe=ttk.Frame(main,style="Card.TFrame")
        tableframe.pack(fill="both",expand=True)
        self.table_canvas=tk.Canvas(tableframe,background=self.WHITE,highlightthickness=0)
        scroll=ttk.Scrollbar(tableframe,orient="vertical",command=self.table_canvas.yview)
        self.table_canvas.configure(yscrollcommand=scroll.set)
        self.table_content=ttk.Frame(self.table_canvas,style="Card.TFrame")
        self.table_window=self.table_canvas.create_window((0,0),window=self.table_content,anchor="nw")
        self.table_content.bind("<Configure>",lambda _event:self.table_canvas.configure(scrollregion=self.table_canvas.bbox("all")))
        self.table_canvas.bind("<Configure>",lambda event:self.table_canvas.itemconfigure(self.table_window,width=event.width))
        self.table_canvas.pack(side="left",fill="both",expand=True); scroll.pack(side="right",fill="y")
        self.table_columns=(("Data",150,"w"),("Giorno",120,"center"),("08:00 (°C)",165,"center"),("10:00 (°C)",165,"center"))
        for col, (label, _, anchor) in enumerate(self.table_columns):
            self.table_content.grid_columnconfigure(col,weight=1,minsize=100)
            tk.Label(self.table_content,text=label,bg="#e3ecee",fg=self.INK,font=str(self.font_bold),
                     anchor=anchor,padx=8,pady=9).grid(row=0,column=col,sticky="nsew",padx=1,pady=1)
        ttk.Label(main,text="n.d. = dato mancante · — = orario futuro · * = non validato · ! = incerto · ~ = altro codice · temperatura < 1 °C evidenziata",style="Muted.TLabel",wraplength=790).pack(anchor="w",pady=(10,3))
        self.status=tk.StringVar(value="Pronto")
        ttk.Label(main,textvariable=self.status,style="Muted.TLabel",wraplength=790).pack(anchor="w",pady=(2,0))
        self.progress=ttk.Progressbar(main,mode="indeterminate")
        self.progress.pack(fill="x",pady=(7,2))
        source=tk.Label(main,text="Fonte: Meteotrentino · archivio dati ufficiale (CC BY 4.0)",fg=self.TEAL,bg=self.BG,font=str(self.font_small),cursor="hand2")
        source.pack(anchor="w",pady=(4,0))
        source.bind("<Button-1>",lambda event: __import__("webbrowser").open(BASE+"#/stazioni/"+STATION))
        self.root.after(120,self.poll)
        self.root.after(400,self.refresh)

    def invalidate(self, _event=None):
        self.result=None; self.pdf_btn.config(state="disabled")
        for widget in self.table_content.grid_slaves():
            if int(widget.grid_info()["row"]) > 0:
                widget.destroy()
        self.table_canvas.yview_moveto(0)
        self.summary.set("Temperature giornaliere")
        self.status.set("Premere Scarica dati per aggiornare la tabella.")

    def selection(self):
        return int(self.year.get()),MONTHS.index(self.month.get())+1,next(k for k,v in ZONE_LABELS.items() if v==self.clock.get())

    def refresh(self):
        if self.busy: return
        year,month,clock=self.selection()
        current=now_rome()
        if (year,month)<(2019,3) or (year,month)>(current.year,current.month):
            messagebox.showwarning("Periodo non disponibile","Scegli un mese da marzo 2019 fino al mese corrente.",parent=self.root)
            return
        self.invalidate()
        self.busy=True
        for w in (self.month_box,self.year_box,self.clock_box,self.fetch_btn,self.pdf_btn): w.config(state="disabled")
        self.progress.start(11)
        self.status.set("Connessione all'archivio Meteotrentino...")
        def worker():
            try:
                result=fetch_month(year,month,clock,lambda msg:self.messages.put(("status",msg)))
                self.messages.put(("result",result))
            except Exception as exc:
                self.messages.put(("error",str(exc)))
        threading.Thread(target=worker,daemon=True).start()

    def poll(self):
        try:
            while True:
                kind, data=self.messages.get_nowait()
                if kind=="status": self.status.set(data); continue
                self.busy=False
                self.progress.stop()
                for w in (self.month_box,self.year_box,self.clock_box): w.config(state="readonly")
                self.fetch_btn.config(state="normal")
                if kind=="error":
                    self.status.set("Scaricamento non riuscito. Riprova.")
                    messagebox.showerror("Errore di scaricamento",data,parent=self.root)
                else:
                    self.show_result(data)
        except queue.Empty: pass
        self.root.after(120,self.poll)

    def show_result(self,r):
        self.result=r
        self.summary.set(f"{MONTHS[r.month-1]} {r.year}")
        for i,d in enumerate(r.days):
            background="#f2f7f8" if i%2==0 else self.WHITE
            values=(date_label(d.date),WEEKDAYS[d.date.weekday()],
                    cell_text(d.at8,d.date,8,r),cell_text(d.at10,d.date,10,r))
            measures=(None,None,d.at8,d.at10)
            for col,(value,measure) in enumerate(zip(values,measures)):
                cold=measure is not None and measure.value < 1
                cell=tk.Label(self.table_content,text=value,
                              bg="#ffd8a8" if cold else background,
                              fg="#762b00" if cold else self.INK,
                              font=str(self.font_bold if cold else self.font_regular),
                              anchor=self.table_columns[col][2],padx=8,pady=6,
                              relief="solid" if cold else "flat",borderwidth=1 if cold else 0)
                cell.grid(row=i+1,column=col,sticky="nsew",padx=1,pady=1)
        self.status.set(f"{r.available} letture disponibili su {len(r.days)*2} · Ultima misura in archivio: {latest_label(r.source_last)} (ora solare)")
        self.pdf_btn.config(state="normal")

    def export(self):
        if self.result is None: return
        r=self.result
        suggested=f"Temperature_Albiano_{r.year}-{r.month:02d}.pdf"
        path=filedialog.asksaveasfilename(parent=self.root,title="Salva il rapporto mensile",defaultextension=".pdf",initialfile=suggested,filetypes=[("Documento PDF","*.pdf")])
        if not path: return
        try:
            make_pdf(r,Path(path))
        except OSError as exc:
            messagebox.showerror("Impossibile salvare",str(exc),parent=self.root)
            return
        if messagebox.askyesno("PDF salvato","Rapporto mensile salvato correttamente. Aprire il PDF?",parent=self.root):
            try:
                if os.name=="nt": os.startfile(path)
                else: __import__("webbrowser").open(Path(path).resolve().as_uri())
            except OSError as exc:
                messagebox.showwarning("Apertura PDF",str(exc),parent=self.root)


def main():
    if tk is None:
        raise RuntimeError("L'interfaccia desktop richiede tkinter; per il web avviare app.py.")
    root=tk.Tk()
    MeteoApp(root)
    root.mainloop()


if __name__=="__main__":
    main()
