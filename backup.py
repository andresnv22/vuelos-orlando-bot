"""Respaldo diario del historial de precios (estado.json) fuera de /opt/vuelos-bot."""

import os
import shutil
from datetime import datetime
from pathlib import Path

CARPETA = Path(__file__).resolve().parent
DESTINO = Path(os.environ.get("BACKUP_DIR", "/home/ubuntu/backups/vuelos"))
CONSERVAR = 14  # dos semanas de historial


def main() -> None:
    DESTINO.mkdir(parents=True, exist_ok=True)
    sello = datetime.now().strftime("%Y%m%d-%H%M")
    for nombre in ("estado.json", "config.json"):
        origen = CARPETA / nombre
        if origen.exists():
            shutil.copy2(origen, DESTINO / f"{origen.stem}-{sello}{origen.suffix}")
    for vieja in sorted(DESTINO.glob("estado-*.json"))[:-CONSERVAR]:
        vieja.unlink(missing_ok=True)
    print(f"Respaldo en {DESTINO}")


if __name__ == "__main__":
    main()
