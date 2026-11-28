"""Manejo de estado persistente (estado.json) y rotación de logs."""

import json
import os
from datetime import datetime, timedelta
from pathlib import Path


def cargar_estado(estado_path: Path) -> dict:
    """Lee estado.json de forma segura ante archivos vacíos o corruptos."""
    if not estado_path.exists():
        return {}
    try:
        return json.loads(estado_path.read_text())
    except Exception as e:
        print(f"Aviso: estado.json corrupto o ilegible ({e}), inicializando estado limpio.")
        return {}


def podar_estado(estado: dict, max_revisiones: int = 120) -> dict:
    """Limita el historial de revisiones para evitar crecimiento ilimitado de estado.json."""
    revisiones = estado.get("revisiones")
    if isinstance(revisiones, list) and len(revisiones) > max_revisiones:
        estado["revisiones"] = revisiones[-max_revisiones:]
    return estado


def guardar_estado(estado: dict, estado_path: Path, max_revisiones: int = 120) -> None:
    """Guarda estado.json atómicamente para prevenir corrupción si el proceso se interrumpe."""
    podar_estado(estado, max_revisiones=max_revisiones)
    try:
        tmp = estado_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(estado, indent=2))
        os.replace(tmp, estado_path)
    except Exception as e:
        print(f"Aviso: guardado atómico falló ({e}), intentando guardado directo.")
        try:
            estado_path.write_text(json.dumps(estado, indent=2))
        except Exception:
            pass


def rotar_log(log_path: Path, max_bytes: int = 512 * 1024) -> None:
    """Mantiene bot.log bajo un tamaño máximo conservando las líneas más recientes."""
    try:
        if not log_path.exists() or log_path.stat().st_size <= max_bytes:
            return
        lineas = log_path.read_text(errors="replace").splitlines(keepends=True)
        mitad = max(1, len(lineas) // 2)
        log_path.write_text("".join(lineas[mitad:]))
    except Exception:
        pass


def revisiones_omitidas(estado: dict, ahora: datetime, horas_revision: tuple[int, ...]) -> list[str]:
    """Franjas programadas entre la última revisión registrada y la actual que quedaron sin registro."""
    revisiones = estado.get("revisiones", [])
    if not revisiones:
        return []
    ultima = datetime.fromisoformat(revisiones[-1]["fecha_hora"])
    franja_actual = max((h for h in horas_revision if h <= ahora.hour), default=horas_revision[-1])
    actual = ahora.replace(hour=franja_actual, minute=0, second=0, microsecond=0)
    if ahora.hour < horas_revision[0]:
        actual -= timedelta(days=1)
    omitidas = []
    dia = ultima.date()
    while dia <= actual.date():
        for h in horas_revision:
            franja = datetime(dia.year, dia.month, dia.day, h, 0)
            if ultima < franja < actual and not any(
                abs((datetime.fromisoformat(r["fecha_hora"]) - franja).total_seconds()) < 5400
                for r in revisiones
            ):
                omitidas.append(franja.strftime("%d/%m %I:%M %p").lstrip("0"))
        dia += timedelta(days=1)
    return omitidas
