"""Segunda fuente indicativa de tarifas; nunca confirma una oferta de compra."""

import re
from datetime import date


def url_busqueda(salida: date, regreso: date, pasajeros: int) -> str:
    ida = salida.strftime("%y%m%d")
    vuelta = regreso.strftime("%y%m%d")
    return (
        f"https://www.skyscanner.com.co/transporte/vuelos/bog/mco/{ida}/{vuelta}/"
        f"?adultsv2={pasajeros}&cabinclass=economy&rtn=1&preferdirects=true"
        "&currency=COP&market=CO&locale=es-CO"
    )


def leer_opciones(descripciones: list[str], pasajeros: int) -> list[dict]:
    """Conserva solo totales para el grupo con ambos tramos directos en AV o LA."""
    opciones = []
    nombres = {"Avianca": "Avianca", "LATAM Airlines": "LATAM", "LATAM Airlines Colombia": "LATAM"}
    for texto in descripciones:
        precio = re.search(r"Costo total:\s*\$\s*([\d.,]+)", texto, re.I)
        ida = re.search(r"Vuelo de ida con ([^.]+)\.", texto, re.I)
        vuelta = re.search(r"Vuelo de regreso con ([^.]+)\.", texto, re.I)
        if not (precio and ida and vuelta and texto.count("Vuelo directo") >= 2):
            continue
        aerolinea = nombres.get(ida.group(1).strip())
        if not aerolinea or nombres.get(vuelta.group(1).strip()) != aerolinea:
            continue
        total = int(re.sub(r"\D", "", precio.group(1)))
        if total <= 0:
            continue
        opciones.append({"aerolinea": aerolinea, "total": total, "pasajeros": pasajeros})
    return opciones


def buscar(page, salida: date, regreso: date, pasajeros: int) -> list[dict]:
    """Lee resultados públicos para cuatro viajeros; un fallo deja a Google como fuente principal."""
    url = url_busqueda(salida, regreso, pasajeros)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        page.locator('div[class*="FlightsTicketA11yDescriptor_"] h3').first.wait_for(
            state="attached", timeout=18000
        )
        cuerpo = page.locator("body").inner_text(timeout=5000)
        if not re.search(rf"\b{pasajeros}\s+viajeros\b", cuerpo, re.I):
            return []
        descripciones = page.locator('div[class*="FlightsTicketA11yDescriptor_"]').all_text_contents()
        opciones = leer_opciones(descripciones, pasajeros)
        for opcion in opciones:
            opcion.update(salida=salida.isoformat(), regreso=regreso.isoformat(), url=url)
        return opciones
    except Exception as e:
        print(f"  Skyscanner {salida} → {regreso}: {type(e).__name__}")
        return []
