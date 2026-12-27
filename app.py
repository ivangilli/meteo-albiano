from __future__ import annotations

from io import BytesIO

from flask import Flask, jsonify, render_template, request, send_file

from MeteoAlbiano import (
    MONTHS,
    WEEKDAYS,
    ZONE_LABELS,
    cell_text,
    date_label,
    day_type,
    holiday_name,
    fetch_month,
    fetch_rain_month,
    RainResult,
    latest_label,
    make_pdf,
    now_rome,
)

app = Flask(__name__)


def selection():
    current = now_rome()
    try:
        year = int(request.args.get("year", current.year))
        month = int(request.args.get("month", current.month))
    except (TypeError, ValueError):
        return None, (jsonify(error="Anno o mese non valido."), 400)

    clock = request.args.get("clock", "solare")
    mode = request.args.get("mode", "temperature")
    if not 1 <= month <= 12 or clock not in ZONE_LABELS or mode not in ("temperature", "rain"):
        return None, (jsonify(error="Mese o riferimento orario non valido."), 400)
    if (year, month) < (2019, 3) or (year, month) > (current.year, current.month):
        return None, (jsonify(error="Selezionare un mese da marzo 2019 fino al mese corrente."), 400)
    return (year, month, clock, mode), None


def result_or_error(year: int, month: int, clock: str, mode: str):
    try:
        return (fetch_rain_month if mode == "rain" else fetch_month)(year, month, clock), None
    except (RuntimeError, ValueError, OSError) as exc:
        app.logger.warning("Richiesta dati Meteotrentino non riuscita: %s", exc)
        return None, (jsonify(error=str(exc)), 502)
    except Exception:
        app.logger.exception("Errore imprevisto durante l'elaborazione dei dati meteo.")
        return None, (jsonify(error="Errore imprevisto durante l'elaborazione. Riprova più tardi."), 500)


@app.get("/")
def index():
    current = now_rome()
    return render_template(
        "index.html",
        months=MONTHS,
        years=range(current.year, 2018, -1),
        current_year=current.year,
        current_month=current.month,
        clocks=ZONE_LABELS,
    )


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.get("/api/month")
def month_data():
    params, error = selection()
    if error:
        return error

    result, error = result_or_error(*params)
    if error:
        return error

    rows = []
    rain = isinstance(result, RainResult)
    for day in result.days:
        calendar_fields = {
            "date": date_label(day.date),
            "weekday": WEEKDAYS[day.date.weekday()],
            "day_type": day_type(day.date),
            "holiday": holiday_name(day.date),
        }
        if rain:
            rows.append({
                **calendar_fields, "rain": day.display,
                "mm": day.mm, "over_threshold": day.over_threshold,
                "samples": day.samples, "expected_samples": day.expected,
                "complete": day.complete, "quality": day.quality, "future": day.future,
            })
            continue
        rows.append({
            **calendar_fields,
            "at8": cell_text(day.at8, day.date, 8, result),
            "at10": cell_text(day.at10, day.date, 10, result),
            "cold8": day.at8 is not None and day.at8.value < 1,
            "cold10": day.at10 is not None and day.at10.value < 1,
        })
    return jsonify(
        year=result.year,
        month=result.month,
        month_name=MONTHS[result.month - 1],
        days=rows,
        available=result.available,
        expected=len(result.days) if rain else len(result.days) * 2,
        mode="rain" if rain else "temperature",
        latest=latest_label(result.source_last),
    )


@app.get("/api/month.pdf")
def month_pdf():
    params, error = selection()
    if error:
        return error

    result, error = result_or_error(*params)
    if error:
        return error

    prefix = "Precipitazioni" if isinstance(result, RainResult) else "Temperature"
    filename = f"{prefix}_Albiano_{result.year}-{result.month:02d}.pdf"
    return send_file(
        BytesIO(make_pdf(result)),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename,
    )
