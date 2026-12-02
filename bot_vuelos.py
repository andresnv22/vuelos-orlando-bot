"""Bot de precios: vuelos directos Bogotá (BOG) -> Orlando (MCO), diciembre 2026.

Revisa en Google Flights varias combinaciones de fechas (mínimo 4 noches),
solo vuelos directos de las aerolíneas configuradas (sin Frontier), precios en COP para 4 adultos.
Avisa si el precio de Google Flights para una reserva conjunta con un vendedor permitido,
releído para los cuatro, queda por debajo de UMBRAL_TOTAL; también reporta fallas y resúmenes.
Avisa una vez cuando el precio vuelve a subir, y manda un resumen diario (6pm) si ese día no hubo
otros avisos, para que sepas que sigue vivo aunque el precio esté sobre el tope.

Uso:
    python3 bot_vuelos.py              # revisa y avisa si hay algo bueno
    python3 bot_vuelos.py --dry-run    # revisa e imprime, sin correo ni guardar
    python3 bot_vuelos.py --resumen    # fuerza el correo de resumen

En GitHub Actions corre cada 3 horas (ver .github/workflows/bot.yml) y avisa por Gmail.
"""

import base64
import json
import os
import random
import re
import smtplib
import subprocess
import sys
import time
from email.message import EmailMessage
from datetime import date, datetime, timedelta
from pathlib import Path

from playwright.sync_api import sync_playwright

import estado_bot
import grafica
import skyscanner

# ---------------- Configuración ----------------
# "recordatorios" (suena en el iPhone vía iCloud, solo desde el Mac), "gmail" (desde la nube) o "correo" (app Mail)
AVISAR_POR = os.environ.get("AVISAR_POR", "recordatorios")
# Corre en la nube (GitHub Actions o el servidor de Oracle): headless, sin avisos del Mac.
EN_LA_NUBE = (os.environ.get("EN_LA_NUBE") or os.environ.get("GITHUB_ACTIONS") or "").lower() == "true"
CAPTURAS = os.environ.get("CAPTURAS")  # carpeta donde guardar lo que se veía cuando algo falla (GitHub la sube)
LISTA_RECORDATORIOS = "Vuelos Orlando"
EMAIL_TO = "andresxnz@outlook.com"

# Fechas, pasajeros y umbral viven en config.json (se cambian ahí, sin tocar el código).
CONFIG = json.loads((Path(__file__).resolve().parent / "config.json").read_text())
PASAJEROS = CONFIG["pasajeros"]  # el joven de 17 paga tarifa de adulto
FECHAS_IDEALES = tuple(date.fromisoformat(f) for f in CONFIG["fechas_ideales"])
FLEXIBILIDAD_DIAS = CONFIG["flexibilidad_dias"]  # días antes o después, en la ida y en la vuelta
NOCHES_MIN, NOCHES_MAX = CONFIG["noches_min"], CONFIG["noches_max"]
# Solo se buscan estas aerolíneas (código IATA: nombre en Google). El filtro de
# cero escalas se aplica a ambos tramos. Delta también puede vender vuelos de LATAM.
AEROLINEAS = CONFIG["aerolineas"]
UMBRAL_TOTAL = CONFIG["umbral_total_cop"]  # COP ida y vuelta para todos: avisa si el precio queda por debajo
MARGEN_DESDE = 1.10  # el "desde" puede superar al precio final: comprobar también ofertas cercanas
HORAS_REVISION = (6, 9, 12, 15, 18, 21)
PRESUPUESTO_REVISION = 95 * 60  # hay tres horas entre revisiones; la alerta urgente sale antes
RESERVA_CONFIRMACION = 20 * 60  # dejar tiempo para confirmar tarifas y enviar avisos
PRESUPUESTO_SEGUNDA_FUENTE = 4 * 60
CONSULTAR_SKYSCANNER = os.environ.get("CONSULTAR_SKYSCANNER", "false").lower() == "true"
# ------------------------------------------------

# Primero tus fechas, después las cercanas.
COMBINACIONES = sorted(
    (
        (FECHAS_IDEALES[0] + timedelta(days=ds), FECHAS_IDEALES[1] + timedelta(days=dr))
        for ds in range(-FLEXIBILIDAD_DIAS, FLEXIBILIDAD_DIAS + 1)
        for dr in range(-FLEXIBILIDAD_DIAS, FLEXIBILIDAD_DIAS + 1)
        if NOCHES_MIN <= (FECHAS_IDEALES[1] - FECHAS_IDEALES[0]).days + dr - ds <= NOCHES_MAX
    ),
    key=lambda c: (c != FECHAS_IDEALES, c),
)
# Se revisa hasta el día antes de la última salida posible; las salidas que ya pasaron se saltan.
ULTIMO_DIA_REVISION = max(salida for salida, _ in COMBINACIONES) - timedelta(days=1)

CARPETA = Path(__file__).resolve().parent
ESTADO = CARPETA / "estado.json"


def cargar_estado():
    """Lee estado.json de forma segura ante archivos vacíos o corruptos."""
    return estado_bot.cargar_estado(ESTADO)


def guardar_estado(estado):
    """Guarda estado.json atómicamente y poda historial antiguo."""
    estado_bot.guardar_estado(estado, ESTADO)


def revisiones_omitidas(estado, ahora):
    """Detecta franjas cerradas sin registro, excluyendo las ya notificadas."""
    fechas = []
    for revision in estado.get("revisiones", []):
        try:
            fechas.append(datetime.fromisoformat(revision["fecha"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not fechas:
        return []  # La primera revisión no tiene una referencia contra la cual medir un salto.
    ultima = max(fechas)
    ultima_notificada = estado.get("ultima_omision_notificada") or ""
    omitidas = []
    dia = ultima.date()
    while dia <= ahora.date():
        for hora in HORAS_REVISION:
            esperada = datetime.combine(dia, datetime.min.time()).replace(hour=hora)
            fin = esperada.replace(hour=23) if hora == 21 else esperada + timedelta(hours=3)
            marca = esperada.isoformat(timespec="minutes")
            if ultima < esperada and fin <= ahora and marca > ultima_notificada:
                omitidas.append(marca)
        dia += timedelta(days=1)
    return omitidas

ETIQUETA = re.compile(
    r"From ([\d,]+) Colombian pesos round trip total\."
    r"(?P<basica>This price does not include overhead bin access\. )?"
    r"\s*Nonstop flight with (?P<aerolinea>.+?)\."
    r"(?: Operated by (?P<opera>.+?)\.)?"
    r" Leaves .+? at (?P<hora>\d{1,2}:\d{2}\s?[AP]M)"
    r"(?:(?: on [^.]*?)? and arrives at .+? at (?P<llegada>\d{1,2}:\d{2}\s?[AP]M))?"
)
INSIGHT = re.compile(r"Prices are currently (low|typical|high)")
INSIGHT_ES = {"low": "bajos", "typical": "normales", "high": "altos"}
RESERVAR = {
    "avianca": "https://www.avianca.com/es/",
    "latam": "https://www.latamairlines.com/co/es",
}
SEL_VUELO = '[aria-label*="round trip total"], [aria-label*="ida y vuelta"]'


def _campo(numero, valor):
    """Un campo del parámetro tfs de Google Flights (formato protobuf)."""
    def varint(n):
        out = b""
        while n > 0x7F:
            out += bytes([n & 0x7F | 0x80])
            n >>= 7
        return out + bytes([n])
    if isinstance(valor, int):
        return varint(numero << 3) + varint(valor)
    valor = valor.encode() if isinstance(valor, str) else valor
    return varint(numero << 3 | 2) + varint(len(valor)) + valor


def url_busqueda(salida, regreso):
    """Búsqueda de Google Flights de ida y vuelta, solo directos y AEROLINEAS, para PASAJEROS adultos.
    Es la misma que abre el link del correo, así ves exactamente lo que vio el bot."""
    def tramo(fecha, desde, hasta):
        return _campo(3, _campo(2, fecha.isoformat()) + _campo(5, 0)
                      + b"".join(_campo(6, a) for a in AEROLINEAS)
                      + _campo(13, _campo(1, 1) + _campo(2, desde)) + _campo(14, _campo(1, 1) + _campo(2, hasta)))
    datos = (_campo(1, 28) + _campo(2, 2) + tramo(salida, "BOG", "MCO") + tramo(regreso, "MCO", "BOG")
             + _campo(8, 1) * PASAJEROS + _campo(9, 1) + _campo(19, 1))  # adultos, clase turista, ida y vuelta
    tfs = base64.urlsafe_b64encode(datos).decode().rstrip("=")
    return f"https://www.google.com/travel/flights/search?tfs={tfs}&curr=COP&hl=en&gl=CO"


def en_espanol(url):
    return url.replace("hl=en", "hl=es")


def cop(n):
    return "$" + f"{n:,}".replace(",", ".")


MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def fecha_corta(iso):
    d = date.fromisoformat(iso)
    return f"{d.day} {MESES[d.month - 1]}"


OOPS = "Oops, something went wrong"  # error que Google muestra a veces en vez de los resultados


class ErrorDeGoogle(Exception):
    """Google respondió "Oops, something went wrong" en vez de los resultados."""


def hay_visible(page, locator):
    return locator.filter(visible=True).count() > 0


def cerrar_consentimiento(page):
    """Cierra avisos de cookies o consentimiento de Google si aparecen."""
    try:
        if not hasattr(page, "locator"):
            return
        btn = page.locator('button:has-text("Accept all"), button:has-text("Aceptar todo"), button:has-text("I agree"), button:has-text("Acepto todo")')
        if hay_visible(page, btn) and hasattr(btn, "first") and hasattr(btn.first, "click"):
            btn.first.click(timeout=2000)
            page.wait_for_timeout(1000)
    except Exception:
        pass


def intentar_recargar_oops(page):
    """Si Google muestra botón de 'Reload' o 'Volver a cargar', hace clic para reintentar la carga."""
    try:
        if not hasattr(page, "locator"):
            return False
        btn = page.locator("button:has-text('Reload'), button:has-text('Volver a cargar'), button:has-text('Reintentar')")
        if hay_visible(page, btn):
            if hasattr(btn, "first") and hasattr(btn.first, "click"):
                btn.first.click(timeout=3000)
                page.wait_for_timeout(2500)
                return True
            elif hasattr(btn, "click"):
                btn.click()
                page.wait_for_timeout(2500)
                return True
    except Exception:
        pass
    return False


def esperar_resultados(page, selector):
    """Espera hasta 20 s a que aparezca `selector`. Si Google responde "Oops, something went wrong",
    intenta recargar una vez con el botón de Reload si está presente. Si aún así persiste, lanza ErrorDeGoogle."""
    recargado = False
    for _ in range(40):
        if hay_visible(page, page.locator(selector)):
            return
        cerrar_consentimiento(page)
        if hay_visible(page, page.get_by_text(OOPS)):
            if not recargado and intentar_recargar_oops(page):
                recargado = True
                continue
            raise ErrorDeGoogle(OOPS)
        page.wait_for_timeout(500)
    raise TimeoutError(f"no aparecieron resultados ({selector})")


def buscar(page, salida, regreso):
    """Devuelve (vuelos, insight_google, bloqueado)."""
    for intento in range(2):  # limitar el tiempo que una fecha puede bloquear a las demás
        try:
            page.goto(url_busqueda(salida, regreso), wait_until="domcontentloaded", timeout=35000)
            cerrar_consentimiento(page)
            break
        except Exception as e:
            print(f"  intento {intento + 1} falló: {type(e).__name__}")
            page.wait_for_timeout(5000 * (intento + 1))
    else:
        return [], None, False
    if "/sorry/" in page.url or "unusual traffic" in page.content().lower():
        return [], None, True
    try:
        esperar_resultados(page, SEL_VUELO)
    except Exception:
        try:
            # Reintento recargando si la carga inicial falló transitoriamente
            page.wait_for_timeout(2000)
            if hasattr(page, "reload"):
                page.reload(wait_until="domcontentloaded", timeout=20000)
                cerrar_consentimiento(page)
                esperar_resultados(page, SEL_VUELO)
            else:
                return [], None, False
        except Exception:
            return [], None, False
    page.wait_for_timeout(2500)  # dejar que termine de cargar la lista
    etiquetas = page.eval_on_selector_all(
        SEL_VUELO,
        "els => els.map(e => e.getAttribute('aria-label'))",
    )
    m_ins = INSIGHT.search(page.inner_text("body"))
    insight = m_ins.group(1) if m_ins else None

    vuelos, vistos = [], set()
    for et in etiquetas:
        m = ETIQUETA.search(et or "")
        if not m:
            continue
        aerolinea = {"Delta Air Lines": "Delta", "Delta AirLines": "Delta"}.get(
            m.group("aerolinea"), m.group("aerolinea")
        )
        if aerolinea not in AEROLINEAS.values():  # por si Google no aplica el filtro de aerolíneas
            continue
        clave = (aerolinea, m.group("hora"))
        if clave in vistos:
            continue
        vistos.add(clave)
        vuelos.append({
            "salida": salida.isoformat(),
            "regreso": regreso.isoformat(),
            "noches": (regreso - salida).days,
            "aerolinea": aerolinea,
            "hora": m.group("hora"),
            "hora_salida": m.group("hora"),
            "llegada_salida": m.group("llegada") if "llegada" in m.groupdict() else None,
            "hora_regreso": None,
            "llegada_regreso": None,
            "total": int(m.group(1).replace(",", "")),
            "basica": bool(m.group("basica")),
            "insight": insight,
            "url": url_busqueda(salida, regreso),
        })
    return vuelos, insight, False


def link_latam(v):
    return (
        "https://www.latamairlines.com/co/es/ofertas-vuelos?origin=BOG&destination=MCO"
        f"&outbound={v['salida']}T12%3A00%3A00.000Z&inbound={v['regreso']}T12%3A00%3A00.000Z"
        f"&adt={PASAJEROS}&chd=0&inf=0&trip=RT&cabin=Economy&redemption=false&sort=RECOMMENDED"
    )


def es_ideal(v):
    return (v["salida"], v["regreso"]) == (FECHAS_IDEALES[0].isoformat(), FECHAS_IDEALES[1].isoformat())


def vendedor_de(v):
    return v.get("vendedor") or v["aerolinea"]


def nombres_aerolineas():
    nombres = list(AEROLINEAS.values())
    return ", ".join(nombres[:-1]) + " y " + nombres[-1] if len(nombres) > 1 else nombres[0]


def mejores_por_fecha_y_aerolinea(vuelos):
    """El vuelo inicial más barato de cada aerolínea para cada par de fechas."""
    mejores = {}
    for v in vuelos:
        clave = (v["salida"], v["regreso"], v["aerolinea"])
        if clave not in mejores or v["total"] < mejores[clave]["total"]:
            mejores[clave] = v
    return list(mejores.values())


def candidatos_verificacion(vuelos, pendientes=()):
    """Devuelve las aerolíneas de cada fecha candidata, con las fechas ideales primero."""
    por_fecha = {}
    for v in mejores_por_fecha_y_aerolinea(vuelos):
        por_fecha.setdefault((v["salida"], v["regreso"]), []).append(v)
    fechas_pendientes = {(v["salida"], v["regreso"]) for v in pendientes}
    fechas = sorted(por_fecha, key=lambda fecha: (
        fecha != (FECHAS_IDEALES[0].isoformat(), FECHAS_IDEALES[1].isoformat()),
        min(v["total"] for v in por_fecha[fecha]) >= UMBRAL_TOTAL,
        fecha not in fechas_pendientes,
        min(v["total"] for v in por_fecha[fecha]), fecha,
    ))
    seleccionadas = [fecha for fecha in fechas if any(vale_revisar(v["total"]) for v in por_fecha[fecha])]
    candidatos = []
    orden_aerolineas = {nombre: i for i, nombre in enumerate(AEROLINEAS.values())}
    for fecha in seleccionadas:
        candidatos.extend(sorted(por_fecha[fecha], key=lambda v: (
            abs(v["total"] - UMBRAL_TOTAL), orden_aerolineas.get(v["aerolinea"], 99))))
    return candidatos


def opciones_para_reservar(vuelos):
    """Lo que se muestra en el aviso (máx. 3): primero lo confirmado bajo el tope en la aerolínea,
    después tus fechas y luego lo más barato. `vuelos` viene ordenado por precio "desde"."""
    elegidos = sorted(
        (v for v in vuelos if v.get("precio_real") and motivo_umbral(v["precio_real"])),
        key=lambda v: v["precio_real"],
    )[:2]
    for v in [v for v in vuelos if es_ideal(v)][:1] + vuelos:
        if len(elegidos) == 3:
            break
        if v not in elegidos:
            elegidos.append(v)
    return elegidos


def verificar_precios(page, vuelos, plazo, pendientes=()):
    """Confirma ambas aerolíneas de cada fecha candidata y devuelve lo que se revisó.

    No termina al encontrar la primera tarifa bajo el tope: la segunda aerolínea o una fecha
    posterior puede tener una oferta real menor. La alerta se construye después con la menor de
    todas las segundas lecturas confirmadas.
    """
    candidatos = candidatos_verificacion(vuelos, pendientes)
    for v in candidatos:
        if time.monotonic() >= plazo:
            break
        if "reserva" in v:  # ya se intentó en esta misma revisión
            continue
        completar_reserva(page, v)
        real = (cop(v["precio_real"]) if v.get("precio_real")
                else "solo tiquetes separados (no cuenta)" if v.get("solo_separados") else "no se pudo leer")
        vuelta_txt = f", vuelta {v['hora_regreso']}" if v.get("hora_regreso") else ""
        print(f"  {v['aerolinea']} {v['salida']} ({v['hora']}) → {v['regreso']}{vuelta_txt}: desde {cop(v['total'])}, real {real}")
        confirmar_bajo_tope(page, [v])
    return candidatos


def completar_reserva(page, v):
    """Pone en v el link de la página de reserva de Google (botón "Reservar con
    <aerolínea>" que lleva a su web oficial) y el precio real que da la aerolínea ahí.
    Cada intento va en una sesión nueva: en la de la búsqueda, esa misma búsqueda ya se abrió."""
    v.update(reserva=None, precio_real=None, solo_separados=False, confirmado=False)
    v.setdefault("hora_regreso", None)
    v.setdefault("llegada_regreso", None)
    for intento in range(3):  # Google a veces responde "Oops" aun en sesión nueva; al reintentar casi siempre sale
        if intento:
            page.wait_for_timeout(3000 * intento)
        pagina = sesion_nueva(page.context.browser)
        try:
            if v["reserva"]:
                # Ya se tiene el link y solo faltó el precio: se abre directo, sin repetir la búsqueda
                # (cada vez que se repite la misma búsqueda es más probable que Google responda "Oops").
                pagina.goto(v["reserva"].replace("hl=es", "hl=en"), wait_until="domcontentloaded", timeout=60000)
                v["precio_real"], v["solo_separados"] = leer_precio(pagina, v)
            elif reserva := link_reserva_google(pagina, v):
                v["reserva"] = reserva
                v["precio_real"], v["solo_separados"] = leer_precio(pagina, v)
        except Exception as e:
            print(f"  no se pudo abrir la página de reserva ({v['aerolinea']}): {type(e).__name__}")
        finally:
            pagina.context.close()
        if v["precio_real"] or v["solo_separados"]:
            return


def leer_precio(page, v):
    """(precio real, si solo había tiquetes separados) de la página de reserva ya abierta."""
    separados = False
    recargado = False
    for _ in range(12):  # los precios de la aerolínea tardan unos segundos en cargar
        cerrar_consentimiento(page)
        precio, vendedor, separados = mejor_opcion_reserva(
            page.inner_text("body", timeout=5000), [v["vendedor"]] if v.get("vendedor") else AEROLINEAS.values()
        )
        if precio:
            v["vendedor"] = vendedor
            return precio, False
        if hay_visible(page, page.get_by_text(OOPS)):
            if not recargado and intentar_recargar_oops(page):
                recargado = True
                continue
            print(f'  la página de reserva respondió "{OOPS}"')
            break
        page.wait_for_timeout(2500)
    if not separados:
        capturar(page, f"{v['salida']}_{v['aerolinea']}_precio")
    return None, separados


def confirmar_precio(page, v):
    """Segunda lectura del precio real, en una sesión nueva y con el mismo link que va en el correo.
    Google a veces muestra por un rato un precio que después ya no está: el 11/11 a las 6:36pm el bot leyó
    $8.986.800 (Avianca 22 → 27 dic) y 15 minutos después, desde Colombia y desde GitHub, era $10.430.880.
    Devuelve el precio, o None si no se pudo leer."""
    for intento in range(2):
        if intento:
            page.wait_for_timeout(3000)
        pagina = sesion_nueva(page.context.browser)
        try:
            pagina.goto(v["reserva"].replace("hl=es", "hl=en"), wait_until="domcontentloaded", timeout=60000)
            precio, _ = leer_precio(pagina, v)
            if precio:
                if motivo_umbral(precio):  # queda la prueba de lo que mostraba la página (artefacto "capturas")
                    capturar(pagina, f"{v['salida']}_{v['aerolinea']}_aviso")
                return precio
        except Exception as e:
            print(f"  no se pudo volver a abrir la página de reserva: {type(e).__name__}")
        finally:
            pagina.context.close()
    return None


def confirmar_bajo_tope(page, vuelos):
    """Antes de avisar, vuelve a leer el precio de cada opción que salió bajo el tope y se queda con la
    segunda lectura (la más reciente). Si no se pudo leer otra vez, la opción queda sin confirmar y no se
    presenta como precio real."""
    for v in vuelos:
        if v.get("precio_real") and not v.get("confirmado") and motivo_umbral(v["precio_real"]):
            primero = v["precio_real"]
            v["precio_real"] = confirmar_precio(page, v)
            v["sin_confirmar"] = v["precio_real"] is None
            v["confirmado"] = v["precio_real"] is not None
            despues = cop(v["precio_real"]) if v["precio_real"] else "no se pudo leer"
            print(f"  segunda lectura {v['aerolinea']} {v['salida']} → {v['regreso']}: {cop(primero)}, después {despues}")


def mejor_opcion_reserva(texto, vendedores):
    """Menor precio COP de una compra conjunta con un vendedor permitido.

    El vuelo ya se filtró como directo en ambos sentidos. Un vuelo LATAM puede venderse por
    Delta; para la segunda lectura se conserva el mismo vendedor que dio el primer precio.
    """
    # Verificar que el precio aplique a todos los pasajeros (en inglés o español, adultos/pasajeros/viajeros)
    valido_pasajeros = bool(
        re.search(
            rf"(?:for\s+{PASAJEROS}\s+(?:adults|passengers|travelers)|para\s+{PASAJEROS}\s+(?:adultos|pasajeros|viajeros)|{PASAJEROS}\s+(?:passengers|pasajeros|adultos|viajeros|travelers))",
            texto,
            re.I,
        )
    )
    if not valido_pasajeros:
        return None, None, False

    separados = False
    opciones = []
    bloques = re.split(r"(?:Book with |Reservar con |Reservar en )", texto, flags=re.I)[1:]
    for opcion in bloques:
        bloque = opcion[:400]
        if any(sep in bloque for sep in ("Separate tickets", "Billetes separados", "Tiquetes separados")):
            separados = True
            continue
        for vendedor in vendedores:
            if not re.match(rf"{re.escape(vendedor)}(?:\s*(?:Airline|Airlines|Aerolínea|Compañía aérea))?(?=\s|COP|$)", bloque, re.I):
                continue
            m = re.search(r"COP\s*([\d.,\xa0]+)", bloque)
            if m:
                limpio = re.sub(r"[.,\s\xa0]", "", m.group(1))
                if limpio.isdigit():
                    opciones.append((int(limpio), vendedor))
    if opciones:
        precio, vendedor = min(opciones)
        return precio, vendedor, False
    return None, None, separados


def precio_ida_vuelta(texto, aerolinea):
    """Compatibilidad para leer el precio de un solo vendedor en las pruebas."""
    precio, _, separados = mejor_opcion_reserva(texto, [aerolinea])
    return precio, separados


def link_reserva_google(page, v):
    """Elige ida y vuelta en Google Flights y devuelve el link de la página de reserva."""
    paso = "abrir la búsqueda"
    try:
        page.goto(v["url"], wait_until="domcontentloaded", timeout=60000)
        cerrar_consentimiento(page)
        esperar_resultados(page, SEL_VUELO)
        page.wait_for_timeout(2500)
        paso = "elegir la ida"
        loc_ida = page.locator(
            f':is({SEL_VUELO})[aria-label*="Nonstop flight with {v["aerolinea"]}"][aria-label*="at {v["hora"]}"]'
        ).first
        try:
            loc_ida.click(force=True, timeout=30000)
        except Exception:
            loc_ida.evaluate("e => e.click()", timeout=30000)
        paso = "cargar las vueltas"
        sel_vueltas = (
            f':is({SEL_VUELO}):is([aria-label*="Leaves Orlando"], [aria-label*="Sale de Orlando"], '
            f'[aria-label*="Leaves MCO"])'
        )
        esperar_resultados(page, sel_vueltas)
        page.wait_for_timeout(2500)
        etiquetas = page.eval_on_selector_all(SEL_VUELO, "els => els.map(e => e.getAttribute('aria-label'))")
        regresos = [
            (int(m.group(1).replace(",", "")), i, m)
            for i, et in enumerate(etiquetas)
            if (m := ETIQUETA.search(et or "")) and m.group("aerolinea") == v["aerolinea"]
            and any(loc in (et or "") for loc in ("Leaves Orlando", "Sale de Orlando", "Leaves MCO"))
        ]
        if not regresos:
            return None
        mejor_vuelta = min(regresos, key=lambda r: r[0])
        v["hora_regreso"] = mejor_vuelta[2].group("hora")
        if "llegada" in mejor_vuelta[2].groupdict() and mejor_vuelta[2].group("llegada"):
            v["llegada_regreso"] = mejor_vuelta[2].group("llegada")
        paso = "abrir la página de reserva"
        loc_vuelta = page.locator(SEL_VUELO).nth(mejor_vuelta[1])
        try:
            loc_vuelta.click(force=True, timeout=30000)
        except Exception:
            loc_vuelta.evaluate("e => e.click()", timeout=30000)
        page.wait_for_url("**/travel/flights/booking**", timeout=30000)
        return en_espanol(page.url)
    except Exception as e:
        bloqueo = " (Google pidió verificación)" if "/sorry/" in page.url else ""
        print(f"  no se pudo sacar link de reserva ({v['aerolinea']}) al {paso}{bloqueo}: {type(e).__name__}")
        capturar(page, f"{v['salida']}_{v['aerolinea']}_{paso}")
        return None


def capturar(page, nombre):
    """Guarda en CAPTURAS una imagen y el texto de la página, para ver después qué mostraba Google."""
    if not CAPTURAS:
        return
    try:
        carpeta = Path(CAPTURAS)
        carpeta.mkdir(exist_ok=True, parents=True)
        base = carpeta / re.sub(r"[^\w-]+", "-", f"{datetime.now():%H%M%S}_{nombre}")
        if hasattr(page, "screenshot"):
            page.screenshot(path=f"{base}.png", full_page=True, timeout=15000)
        url = getattr(page, "url", "")
        title = page.title() if hasattr(page, "title") else ""
        text = page.inner_text('body', timeout=5000)[:8000] if hasattr(page, "inner_text") else ""
        Path(f"{base}.txt").write_text(f"{url}\n{title}\n\n{text}")
    except Exception as e:
        print(f"  no se pudo guardar la captura: {type(e).__name__}")


def motivo_umbral(total):
    """Motivo si el precio total (para los 4) queda debajo del tope, o None."""
    if total < UMBRAL_TOTAL:
        return f"{cop(total)} ida y vuelta para los {PASAJEROS}, menos de tu tope de {cop(UMBRAL_TOTAL)}"
    return None


def mejor_real(vuelos):
    """La opción con el precio real (de la aerolínea, ya confirmado) más bajo, o None."""
    return min((v for v in vuelos if v.get("precio_real")), key=lambda v: v["precio_real"], default=None)


def vale_revisar(desde):
    """Si con este precio "desde" vale la pena abrir la página de reserva para ver el real."""
    return desde < UMBRAL_TOTAL * MARGEN_DESDE


def detalle(vuelos, estado):
    vuelos = sorted(vuelos, key=lambda v: v["total"])
    mejor = vuelos[0]
    lineas = [
        f"Vuelos DIRECTOS Bogotá → Orlando · {PASAJEROS} adultos · ida y vuelta · solo {nombres_aerolineas()}",
        f"Revisado: {datetime.now():%d/%m/%Y %H:%M}",
        "",
    ]
    real = mejor_real(vuelos)
    if real:
        h_ida = real.get("hora_salida") or real.get("hora") or ""
        h_reg = f" {real['hora_regreso']}" if real.get("hora_regreso") else ""
        lineas += [
            f"MEJOR PRECIO EN LA OPCIÓN DE RESERVA DE GOOGLE: {cop(real['precio_real'])} COP en total ({cop(real['precio_real'] // PASAJEROS)} "
            f"por persona), ida y vuelta en una sola reserva vendida por {vendedor_de(real)} "
            f"(vuelo {real['aerolinea']})",
            f"  sale {fecha_corta(real['salida'])} {h_ida} · regresa {fecha_corta(real['regreso'])}{h_reg} · "
            f"{real['noches']} noches",
            "",
        ]
    m_ida = mejor.get("hora_salida") or mejor.get("hora") or ""
    m_reg = f" {mejor['hora_regreso']}" if mejor.get("hora_regreso") else ""
    lineas += [
        f"Más barato en la búsqueda (\"desde\", no es el precio final): {cop(mejor['total'])} COP en total",
        f"  {mejor['aerolinea']} · sale {fecha_corta(mejor['salida'])} {m_ida} · "
        f"regresa {fecha_corta(mejor['regreso'])}{m_reg} · {mejor['noches']} noches"
        + (" · tarifa básica, sin maleta de mano" if mejor["basica"] else ""),
    ]
    if mejor["insight"]:
        lineas.append(f"  Google dice que los precios para esas fechas están {INSIGHT_ES[mejor['insight']]}")
    mejores_hist = [r["mejor"] for r in estado.get("revisiones", []) if isinstance(r.get("mejor"), (int, float))]
    if mejores_hist:
        minimo = min(mejores_hist)
        lineas.append(f"  Mínimo \"desde\" visto desde que empezó el bot: {cop(min(minimo, mejor['total']))}")
    otra_fuente = estado.get("comparacion_skyscanner")
    if otra_fuente and otra_fuente.get("fecha", "").startswith(datetime.now().date().isoformat()):
        opcion = otra_fuente["mejor"]
        lineas.append(
            f"  Skyscanner (referencia para {PASAJEROS}, sin confirmar en la aerolínea): "
            f"{cop(opcion['total'])} COP · {opcion['aerolinea']} · "
            f"{fecha_corta(opcion['salida'])} → {fecha_corta(opcion['regreso'])}. "
            f"Comparé {otra_fuente['fechas_comparadas']} fechas. {opcion['url']}"
        )

    lineas += ["", "TOP 10 OPCIONES", "-" * 60]
    for i, v in enumerate(vuelos[:10], 1):
        nota = " (básica, sin maleta de mano)" if v["basica"] else ""
        v_ida = v.get("hora_salida") or v.get("hora") or ""
        v_reg = f" · vuelta {v['hora_regreso']}" if v.get("hora_regreso") else ""
        lineas.append(
            f"{i:>2}. {cop(v['total'])} · {v['aerolinea']} · "
            f"{fecha_corta(v['salida'])} → {fecha_corta(v['regreso'])} "
            f"({v['noches']} noches) · sale {v_ida}{v_reg}{nota}"
        )

    lineas += ["", "RESERVAR YA (web oficial de la aerolínea)", "-" * 60]
    for i, v in enumerate(opciones_para_reservar(vuelos), 1):
        v_ida = v.get("hora_salida") or v.get("hora") or ""
        v_horario = f"ida {v_ida} · vuelta {v['hora_regreso']}" if v.get("hora_regreso") else f"sale {v_ida}"
        lineas.append(
            f"{i}. {v['aerolinea']} · {fecha_corta(v['salida'])} → {fecha_corta(v['regreso'])} · "
            f"{v_horario} · {cop(v['total'])}"
        )
        if v.get("precio_real"):
            lineas.append(
                f"   Precio en Google para ida y vuelta en una sola reserva con {vendedor_de(v)}: {cop(v['precio_real'])} "
                f"({cop(v['precio_real'] // PASAJEROS)} por persona)"
            )
        if v.get("reserva"):
            lineas.append(f"   Ida y vuelta ya elegidas → botón \"Reservar con {vendedor_de(v)}\" "
                          f"(no \"Billetes separados\"): {v['reserva']}")
        lineas.append(f"   La búsqueda que hizo el bot (solo directos de {nombres_aerolineas()}): "
                      f"{en_espanol(v['url'])}")
        if "latam" in v["aerolinea"].lower():
            lineas.append(f"   Buscar en latam.com (fechas y 4 pasajeros ya puestos): {link_latam(v)}")
        elif "avianca" in v["aerolinea"].lower():
            lineas.append(f"   avianca.com (ahí toca poner fechas y pasajeros): {RESERVAR['avianca']}")
    lineas += [
        "",
        "Compra en la web oficial de la aerolínea. Desconfía de agencias desconocidas",
        "que ofrecen precios mucho más bajos que estos.",
        "",
        "Precios totales para los 4, con impuestos. Las maletas facturadas van aparte.",
    ]
    return mejor, "\n".join(lineas)


def correos_atascados():
    try:
        r = subprocess.run(
            ["osascript", "-e", 'tell application "Mail" to return count of messages of outbox'],
            capture_output=True, text=True, timeout=10,
        )
        return int(r.stdout.strip() or 0)
    except Exception:
        return 0


def enviar_correo(asunto, cuerpo):
    """Envía por la app Mail y confirma que el correo de verdad salió de la Bandeja de salida."""
    if correos_atascados():
        # Mail no está enviando (p. ej. la cuenta perdió la sesión); no apilar más correos.
        print("Mail tiene correos atascados en la Bandeja de salida; no se envía.")
        return False
    script = '''
on run argv
    tell application "Mail"
        set m to make new outgoing message with properties ¬
            {subject:(item 1 of argv), content:(item 2 of argv), visible:false}
        tell m to make new to recipient at end of to recipients ¬
            with properties {address:(item 3 of argv)}
        send m
    end tell
end run
'''
    try:
        subprocess.run(["osascript", "-e", script, asunto, cuerpo, EMAIL_TO], check=True, timeout=30)
    except Exception as e:
        print(f"Error al enviar por Mail: {e}")
        return False
    for _ in range(12):
        time.sleep(10)
        if not correos_atascados():
            return True
    print("El correo quedó atascado en la Bandeja de salida de Mail.")
    return False


def crear_recordatorio(titulo, notas):
    """Crea un recordatorio en iCloud que suena en el iPhone en un minuto."""
    script = '''
on run argv
    tell application "Reminders"
        if not (exists list (item 3 of argv)) then make new list with properties {name:(item 3 of argv)}
        set d to (current date) + 60
        tell list (item 3 of argv)
            make new reminder with properties ¬
                {name:(item 1 of argv), body:(item 2 of argv), remind me date:d, due date:d, priority:1}
        end tell
    end tell
end run
'''
    try:
        r = subprocess.run(
            ["osascript", "-e", script, titulo, notas, LISTA_RECORDATORIOS], capture_output=True, text=True, timeout=15
        )
        if r.returncode != 0:
            print(f"No se pudo crear el recordatorio: {r.stderr.strip()}")
        return r.returncode == 0
    except Exception as e:
        print(f"No se pudo crear el recordatorio: {e}")
        return False


def texto_recordatorio(vuelos, motivo=None):
    """Versión corta para leer en el celular: precio real y links para reservar."""
    opciones = sorted(
        opciones_para_reservar(sorted(vuelos, key=lambda v: v["total"])),
        key=lambda v: v.get("precio_real") or v["total"],
    )
    lineas = [f"Por qué te aviso: {motivo}.", ""] if motivo else []
    for i, v in enumerate(opciones, 1):
        precio = v.get("precio_real") or v["total"]
        etiqueta = "precio en Google Flights" if v.get("precio_real") else "desde"
        hora_ida = v.get("hora_salida") or v.get("hora") or ""
        horario = f"ida {hora_ida} · vuelta {v['hora_regreso']}" if v.get("hora_regreso") else f"sale {hora_ida}"
        lineas += [
            f"{i}. {'⭐ TUS FECHAS · ' if es_ideal(v) else ''}{v['aerolinea']} · "
            f"{fecha_corta(v['salida'])} → {fecha_corta(v['regreso'])} "
            f"({v['noches']} noches) · {horario}",
            f"   {cop(precio)} ida y vuelta para los {PASAJEROS} ({etiqueta}) · {cop(precio // PASAJEROS)} c/u",
            *([f"   Ida y vuelta en una sola reserva vendida por {vendedor_de(v)} (vuelo {v['aerolinea']}; no son tiquetes separados)"]
              if v.get("precio_real") else []),
            f"   Reservar: {v.get('reserva') or en_espanol(v['url'])}",
            "",
        ]
    lineas += [
        f"Tu tope: menos de {cop(UMBRAL_TOTAL)} ida y vuelta para los {PASAJEROS}.",
        AYUDA_RESERVA,
        "Precios con impuestos; maletas facturadas aparte.",
    ]
    return "\n".join(lineas)


AYUDA_RESERVA = (
    "El link abre Google Flights con la ida y la vuelta ya elegidas. El precio de este correo es el que Google "
    "muestra en la opción de reserva del vendedor indicado en cada vuelo. El total puede cambiar al "
    "abrir la web oficial: compruébalo antes de pagar. "
    "Si arriba sale un \"precio total más bajo\" distinto, puede ser de otro vendedor o de "
    "\"Billetes separados\" (dos compras por aparte): el bot solo cuenta compras conjuntas en COP. "
    f"Tampoco Frontier: el bot solo busca vuelos directos de {nombres_aerolineas()}."
)


def grafica_png(estado):
    """Gráfica del mejor precio total en cada revisión, con la línea de tu tope. PNG o None."""
    return grafica.grafica_png(estado, UMBRAL_TOTAL)


def html_correo(intro, vuelos, con_grafica):
    """Correo HTML pensado primero para celular y compatible con clientes de correo comunes."""
    from html import escape
    opciones = sorted(
        opciones_para_reservar(sorted(vuelos, key=lambda v: v["total"])),
        key=lambda v: v.get("precio_real") or v["total"],
    )
    filas = ""
    for v in opciones:
        precio = v.get("precio_real") or v["total"]
        etiqueta = ("ida y vuelta en una sola reserva con " + escape(vendedor_de(v)) if v.get("precio_real")
                    else "desde (sin confirmar en la aerolínea)")
        ideal = es_ideal(v)
        estrella = ('<div style="display:inline-block;background:#fff3cd;color:#805b00;border-radius:999px;'
                    'padding:5px 9px;font-weight:bold;font-size:11px;letter-spacing:.3px;margin:0 0 10px">'
                    '⭐ TUS FECHAS IDEALES</div>') if ideal else ""
        borde = "#d4a900" if ideal else "#dfe5ec"
        fondo = "#fffdf4" if ideal else "#ffffff"
        color_precio = "#087f4e" if v.get("precio_real") else "#1f2937"
        estado = ("PRECIO RELEÍDO EN GOOGLE FLIGHTS" if v.get("confirmado") else
                  "PRECIO MOSTRADO EN GOOGLE FLIGHTS" if v.get("precio_real") else
                  "PRECIO DESDE · POR CONFIRMAR")
        nota_reserva = (f'<div style="color:#4b5563;font-size:12px;line-height:18px;margin-top:12px">'
                         f'✓ Abre la opción <b>“Reservar con {escape(vendedor_de(v))} · Compañía aérea”</b>. '
                         'No elijas “Billetes separados”.</div>'
                         if v.get("precio_real") else
                         '<div style="color:#6b7280;font-size:12px;line-height:18px;margin-top:12px">'
                         'El bot encontró este precio inicial, pero no logró confirmarlo aún en la aerolínea.</div>')
        hora_ida = v.get("hora_salida") or v.get("hora") or ""
        llegada_ida = f" (llega {escape(v['llegada_salida'])})" if v.get("llegada_salida") else ""
        if v.get("hora_regreso"):
            llegada_vuelta = f" (llega {escape(v['llegada_regreso'])})" if v.get("llegada_regreso") else ""
            vuelta_html = f"<b>Vuelta:</b> sale {escape(v['hora_regreso'])}{llegada_vuelta}"
        else:
            vuelta_html = "<b>Vuelta:</b> horario a elegir en la aerolínea"
        filas += f"""
        <div style="border:1px solid {borde};border-radius:14px;background:{fondo};padding:18px 16px;margin:0 0 14px">
          {estrella}<b style="font-size:15px">{escape(v['aerolinea'])}</b>
          <div style="color:#4b5563;font-size:14px;line-height:21px;margin:5px 0 14px">
            {fecha_corta(v['salida'])} <span style="color:#8b95a1">→</span> {fecha_corta(v['regreso'])} · {v['noches']} noches<br>
            <b>Ida:</b> sale {escape(hora_ida)}{llegada_ida}<br>
            {vuelta_html}
          </div>
          <div style="display:inline-block;background:#eaf8f0;color:#087f4e;border-radius:999px;padding:4px 8px;font-size:10px;font-weight:bold;letter-spacing:.4px">{estado}</div>
          <div style="font-size:25px;line-height:32px;color:{color_precio};font-weight:bold;margin:7px 0 2px">{cop(precio)} <span style="font-size:12px;font-weight:normal;color:#4b5563">COP</span></div>
          <div style="color:#4b5563;font-size:13px;line-height:20px;margin-bottom:14px">Ida y vuelta para {PASAJEROS} personas · {cop(precio // PASAJEROS)} por persona<br><span style="color:#6b7280">{etiqueta}</span></div>
          <a href="{escape(v.get('reserva') or en_espanol(v['url']))}" style="display:inline-block;background:#0759c7;color:#fff;text-decoration:none;padding:12px 18px;border-radius:8px;font-weight:bold;font-size:14px">Ver y reservar con {escape(vendedor_de(v))} →</a>
          {nota_reserva}
          <div style="font-size:12px;margin-top:10px"><a href="{escape(en_espanol(v['url']))}" style="color:#0759c7;text-decoration:underline">Ver búsqueda filtrada</a> <span style="color:#6b7280">· solo directos de {nombres_aerolineas()}</span></div>
        </div>"""
    comparacion = sorted(
        mejores_por_fecha_y_aerolinea(vuelos),
        key=lambda v: (v["salida"], v["regreso"], v["aerolinea"]),
    )
    combos = "".join(
        f"<tr style='border-bottom:1px solid #edf0f3'><td style='padding:8px 6px'>{'⭐ ' if es_ideal(v) else ''}{fecha_corta(v['salida'])} → {fecha_corta(v['regreso'])}<br><span style='font-size:11px;color:#6b7280'>{v['noches']} noches · {escape(v['aerolinea'])}"
        + (f" · ida {escape(v['hora'])}, vuelta {escape(v['hora_regreso'])}" if v.get("hora_regreso") else f" · salida {escape(v.get('hora', ''))}")
        + f"</span></td><td style='padding:8px 6px;text-align:right;font-weight:bold'>{cop(v['total'])}</td></tr>"
        for v in comparacion
    )
    grafica = ('<div style="margin:24px 0 0;padding:18px 16px;background:#f7f9fc;border-radius:12px">'
               '<h3 style="margin:0 0 10px;font-size:16px">Cómo ha ido el precio</h3><img src="cid:grafica" width="100%" '
               'style="display:block;max-width:600px" alt="Gráfica del precio"></div>') if con_grafica else ""
    return f"""<!doctype html>
<html><body style="margin:0;background:#eef2f7;font-family:Arial,Helvetica,sans-serif;color:#172033">
<div style="max-width:640px;margin:0 auto;padding:18px 10px">
  <div style="background:#092d60;border-radius:14px 14px 0 0;padding:22px 18px;color:#fff">
    <div style="font-size:12px;font-weight:bold;letter-spacing:1px;color:#a8d7ff">MONITOR DE VUELOS</div>
    <h1 style="font-size:23px;line-height:30px;margin:6px 0 4px;color:#fff">Bogotá <span style="color:#8bd0ff">→</span> Orlando</h1>
    <div style="font-size:13px;color:#d8e9fb">Vuelos directos · {PASAJEROS} pasajeros · ida y vuelta</div>
  </div>
  <div style="background:#fff;padding:20px 16px;border-radius:0 0 14px 14px">
  <div style="color:#6b7280;font-size:12px;margin-bottom:14px">Revisado {datetime.now():%d/%m/%Y %H:%M} · hora de Colombia</div>
  <div style="font-size:15px;line-height:23px;color:#273247;margin:0 0 18px">{escape(intro).replace(chr(10), '<br>')}</div>
  {filas}
  <div style="font-size:12px;line-height:18px;color:#526071;background:#f7f9fc;border-left:3px solid #86bff4;padding:11px 12px;margin-top:18px">{escape(AYUDA_RESERVA)}</div>
  {grafica}
  <h3 style="margin:24px 0 8px;font-size:16px">Comparación de aerolíneas por fecha</h3>
  <table width="100%" role="presentation" style="border-collapse:collapse;font-size:13px">{combos}</table>
  <p style="font-size:12px;line-height:18px;color:#6b7280;margin:24px 0 0">Tu tope: menos de {cop(UMBRAL_TOTAL)} COP ida y vuelta para los {PASAJEROS}. Precios totales con impuestos; maletas facturadas aparte. Compra solo en la web oficial de la aerolínea.</p>
  </div></div></body></html>"""


def enviar_gmail(asunto, cuerpo, html=None, png=None):
    """Envía desde tu Gmail a ti mismo con una contraseña de aplicación (secretos de GitHub)."""
    usuario = os.environ.get("GMAIL_USER", "").strip()
    clave = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()  # Google la muestra con espacios
    if "@" not in usuario or len(clave) != 16:
        print(
            f"Revisa los secretos: GMAIL_USER {'parece un correo' if '@' in usuario else 'NO parece un correo'}, "
            f"GMAIL_APP_PASSWORD tiene {len(clave)} caracteres sin espacios (deben ser 16)."
        )
        return False
    destinatario = os.environ.get("EMAIL_TO") or EMAIL_TO or usuario
    try:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = asunto, usuario, destinatario
        msg.set_content(cuerpo)  # versión de texto, por si el lector de correo no muestra HTML
        if html:
            try:
                msg.add_alternative(html, subtype="html")
                if png:
                    msg.get_payload()[1].add_related(png, "image", "png", cid="<grafica>")
            except Exception as e_html:
                print(f"Aviso: no se pudo adjuntar HTML/gráfica ({e_html}), se enviará en texto plano.")
    except Exception as e_msg:
        print(f"Error preparando el correo: {e_msg}")
        return False
    for puerto in (465, 587):  # si un puerto falla, se prueba el otro
        paso = "conectar"
        try:
            if puerto == 465:
                s = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30)
            else:
                s = smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
                s.starttls()
            with s:
                paso = "iniciar sesión"
                s.login(usuario, clave)
                paso = "enviar"
                s.send_message(msg)
            return True
        except Exception as e:
            print(f"Gmail (puerto {puerto}) falló al {paso}: {type(e).__name__}: {e}")
    return False


def avisar(asunto, cuerpo_correo, texto_corto, html=None, png=None):
    if AVISAR_POR == "recordatorios":
        return crear_recordatorio(asunto, texto_corto)
    if AVISAR_POR == "gmail":
        texto = f"{texto_corto}\n\n{'-' * 60}\nDETALLE COMPLETO\n\n{cuerpo_correo}"
        return enviar_gmail(asunto, texto, html, png)
    return enviar_correo(asunto, cuerpo_correo)


def abrir_navegador(p):
    # En la nube se usa el Chromium que instala Playwright; en el Mac, tu Google Chrome.
    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-infobars",
    ]
    if EN_LA_NUBE:
        browser = p.chromium.launch(headless=True, args=args)
    else:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True, args=args)
        except Exception:
            browser = p.chromium.launch(headless=True, args=args)
    return browser, sesion_nueva(browser)


def sesion_nueva(browser):
    """Una página en una sesión nueva del navegador con perfil de usuario real para evitar bloqueos."""
    es_mac = sys.platform == "darwin"
    ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        if es_mac
        else "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    headers = {
        "Accept-Language": "en-US,en;q=0.9,es-CO;q=0.8,es;q=0.7",
        "Sec-CH-UA-Platform": '"macOS"' if es_mac else '"Linux"',
    }
    return browser.new_page(
        locale="en-US",
        timezone_id="America/Bogota",
        user_agent=ua,
        viewport={"width": 1366, "height": 768},
        extra_http_headers=headers,
    )


def notificar_mac(titulo, mensaje):
    if EN_LA_NUBE:
        return
    try:
        subprocess.run([
            "osascript", "-e", "on run argv",
            "-e", 'display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"',
            "-e", "end run", titulo, mensaje,
        ], timeout=10)
    except Exception:
        pass


def probar_aviso():
    """Busca un par de fechas y manda un aviso de prueba con precios y links reales."""
    vuelos = []
    with sync_playwright() as p:
        browser, page = abrir_navegador(p)
        for salida, regreso in [FECHAS_IDEALES, (date(2026, 12, 23), date(2026, 12, 28))]:
            vuelos += buscar(page, salida, regreso)[0]
        vuelos.sort(key=lambda v: v["total"])
        for v in opciones_para_reservar(vuelos):
            completar_reserva(page, v)
        browser.close()
    if not vuelos:
        return avisar("🧪 Prueba bot de vuelos", "", "Google no devolvió vuelos ahora, pero los avisos funcionan.")
    intro = "Esto es una PRUEBA del bot (solo 2 fechas revisadas)."
    texto = f"{intro}\n\n" + texto_recordatorio(vuelos)
    print(texto)
    estado = cargar_estado() or {"revisiones": []}
    png = grafica_png(estado)
    return avisar(f"🧪 Prueba bot vuelos BOG→MCO: desde {cop(vuelos[0]['total'])}", texto, texto,
                  html_correo(intro, vuelos, png is not None), png)


def main():
    estado_bot.rotar_log(CARPETA / "bot.log")
    if "--probar-aviso" in sys.argv:
        ok = probar_aviso()
        print("Aviso de prueba enviado" if ok else "El aviso de prueba falló")
        sys.exit(0 if ok else 1)
    dry_run = "--dry-run" in sys.argv
    forzar_resumen = "--resumen" in sys.argv
    ahora = datetime.now()
    hoy = ahora.date().isoformat()
    if ahora.date() > ULTIMO_DIA_REVISION:
        print("El viaje ya pasó; no hay nada que revisar.")
        return

    estado = cargar_estado()
    estado.setdefault("revisiones", [])
    estado.setdefault("bajo_tope", False)  # si el último aviso fue de un precio bajo el tope
    estado.setdefault("ultimo_resumen", None)
    estado.setdefault("ultimo_aviso_error", None)
    estado.setdefault("ultimo_aviso_mail", None)
    estado.setdefault("revisiones_omitidas_pendientes", [])
    estado.setdefault("fechas_pendientes", [])
    estado.setdefault("reservas_pendientes", [])
    estado.setdefault("precios_por_fecha", {})

    # Si el workflow no arrancó durante una franja, la siguiente ejecución lo detecta antes de
    # guardar su propia revisión. Se conserva como pendiente hasta que el aviso salga de verdad.
    omitidas = set(estado["revisiones_omitidas_pendientes"])
    omitidas.update(revisiones_omitidas(estado, ahora))
    estado["revisiones_omitidas_pendientes"] = sorted(omitidas)

    print(f"\n=== Revisión {ahora:%d/%m/%Y %H:%M} ===")
    plazo = time.monotonic() + PRESUPUESTO_REVISION
    fechas_sin_resultado = []
    vuelos, bloqueado = [], False
    alerta_temprana = None
    intentos_tempranos = 0
    with sync_playwright() as p:
        browser, page = abrir_navegador(p)
        pendientes = {tuple(f) for f in estado["fechas_pendientes"]}
        estado["comparacion_skyscanner"] = None
        cotizaciones_skyscanner = []
        plazo_segunda_fuente = min(plazo - RESERVA_CONFIRMACION, time.monotonic() + PRESUPUESTO_SEGUNDA_FUENTE)
        for salida, regreso in COMBINACIONES if CONSULTAR_SKYSCANNER else ():
            if salida <= ahora.date() or time.monotonic() >= plazo_segunda_fuente:
                continue
            opciones = skyscanner.buscar(page, salida, regreso, PASAJEROS)
            if not opciones and (salida, regreso) == FECHAS_IDEALES:
                print("Skyscanner no devolvió resultados fiables; sigo con Google Flights.")
                break
            cotizaciones_skyscanner.extend(opciones)
        mejores_skyscanner = {}
        for opcion in cotizaciones_skyscanner:
            fecha = (opcion["salida"], opcion["regreso"])
            mejores_skyscanner[fecha] = min(opcion["total"], mejores_skyscanner.get(fecha, float("inf")))
        if cotizaciones_skyscanner:
            mejor_sky = min(cotizaciones_skyscanner, key=lambda o: o["total"])
            print(f"Skyscanner (referencia sin confirmar): {cop(mejor_sky['total'])} "
                  f"{mejor_sky['aerolinea']} {mejor_sky['salida']} → {mejor_sky['regreso']}; "
                  f"{len(mejores_skyscanner)} fechas comparadas")
            estado["comparacion_skyscanner"] = {
                "fecha": ahora.isoformat(timespec="minutes"),
                "fechas_comparadas": len(mejores_skyscanner),
                "mejor": {k: mejor_sky[k] for k in ("aerolinea", "total", "salida", "regreso", "url")},
            }
        fechas_ordenadas = sorted(COMBINACIONES, key=lambda f: (
            f != FECHAS_IDEALES,
            mejores_skyscanner.get((f[0].isoformat(), f[1].isoformat()), float("inf")) >= UMBRAL_TOTAL,
            estado["precios_por_fecha"].get(f"{f[0]}|{f[1]}", float("inf")) >= UMBRAL_TOTAL,
            (f[0].isoformat(), f[1].isoformat()) not in pendientes,
            estado["precios_por_fecha"].get(f"{f[0]}|{f[1]}", float("inf")),
            f,
        ))
        for salida, regreso in fechas_ordenadas:
            if salida <= ahora.date():
                continue
            if bloqueado or time.monotonic() >= plazo - RESERVA_CONFIRMACION:
                fechas_sin_resultado.append((salida, regreso))
                continue
            try:
                encontrados, _, bloqueado = buscar(page, salida, regreso)
                if not encontrados and not bloqueado and (salida, regreso) == FECHAS_IDEALES:
                    # Las fechas ideales merecen otro intento inmediato. Las demás se
                    # guardan como pendientes para no bloquear toda la revisión.
                    page.context.close()
                    page = sesion_nueva(browser)
                    encontrados, _, bloqueado = buscar(page, salida, regreso)
            except Exception as e:  # una fecha que falla no tumba toda la revisión
                print(f"{salida} → {regreso}: error {type(e).__name__}")
                fechas_sin_resultado.append((salida, regreso))
                continue
            if not encontrados:
                fechas_sin_resultado.append((salida, regreso))
            print(f"{salida} → {regreso}: {len(encontrados)} vuelos")
            vuelos += encontrados
            if encontrados:
                estado["precios_por_fecha"][f"{salida}|{regreso}"] = min(v["total"] for v in encontrados)
            if (encontrados and alerta_temprana is None and intentos_tempranos < 2
                    and vale_revisar(min(v["total"] for v in encontrados))):
                # Confirmar pronto las fechas ideales o la primera fecha cercana prometedora.
                intentos_tempranos += 1
                verificar_precios(page, encontrados, min(plazo, time.monotonic() + 12 * 60))
                confirmados = [v for v in encontrados if v.get("confirmado") and motivo_umbral(v["precio_real"])]
                if confirmados:
                    primero = min(confirmados, key=lambda v: v["precio_real"])
                    tipo_fecha = "tus fechas ideales" if (salida, regreso) == FECHAS_IDEALES else "una fecha cercana"
                    intro = (f"Precio leído dos veces en la opción de reserva de Google Flights para {tipo_fecha}. "
                             "Comprueba el total final en la web oficial de la aerolínea antes de pagar. "
                             "La revisión de las demás fechas sigue en curso; si aparece una mejor, te aviso de nuevo.")
                    texto = intro + "\n\n" + texto_recordatorio(encontrados, motivo_umbral(primero["precio_real"]))
                    asunto = (f"🔥 ¡Precio bueno! BOG→MCO {salida:%d/%m}–{regreso:%d/%m}: "
                              f"{cop(primero['precio_real'])} COP "
                              f"para {PASAJEROS} · {ahora:%d/%m %H:%M}")
                    if dry_run:
                        print(f"\n{asunto}\n{texto}")
                    elif avisar(asunto, texto, texto, html_correo(intro, encontrados, False)):
                        alerta_temprana = primero["precio_real"]
                        estado["bajo_tope"] = True
                        print(f"Aviso temprano enviado por {AVISAR_POR}")
            page.wait_for_timeout(random.randint(2000, 6000))  # ir despacio

        resumen = False
        motivo = precio_alerta = None
        sin_confirmar = []
        candidatos = []
        if vuelos:
            vuelos.sort(key=lambda v: v["total"])
            mejor = vuelos[0]
            resumen = forzar_resumen or (
                ahora.hour >= 18 and estado["ultimo_resumen"] != hoy  # uno al día, desde la revisión de las 6pm
            )
            # Filtro rápido con el precio "desde" (parecido al real): si ni siquiera queda cerca
            # del tope, no hace falta abrir las páginas de reserva.
            hay_candidatos = vale_revisar(mejor["total"])
            if hay_candidatos:
                candidatos = verificar_precios(page, vuelos, plazo, estado["reservas_pendientes"])
            if hay_candidatos or resumen:
                for v in opciones_para_reservar(vuelos):  # links de lo que se va a mostrar
                    if "reserva" not in v and time.monotonic() < plazo:
                        completar_reserva(page, v)
                        confirmar_bajo_tope(page, [v])
            # Solo cuenta el precio real de la aerolínea, ida y vuelta en una sola reserva. Cada opción
            # se juzga con su propio precio, y un "desde" sin confirmar nunca se presenta como bueno.
            revisados = [v for v in vuelos if "reserva" in v]
            bajo_tope = [v["precio_real"] for v in revisados
                         if v.get("confirmado") and motivo_umbral(v["precio_real"])]
            if bajo_tope:
                precio_alerta = min(bajo_tope)
                motivo = motivo_umbral(precio_alerta)
            sin_confirmar = [v["total"] for v in candidatos if not v.get("precio_real")
                             and not v.get("solo_separados")]
            reservas_pendientes = [v for v in candidatos if not v.get("precio_real")
                                   and not v.get("solo_separados")]
            estado["reservas_pendientes"] = [
                {"salida": v["salida"], "regreso": v["regreso"], "aerolinea": v["aerolinea"]}
                for v in reservas_pendientes
            ]
        browser.close()
    estado["fechas_pendientes"] = [[s.isoformat(), r.isoformat()] for s, r in fechas_sin_resultado]

    # Cada aviso lleva los cambios de estado que solo se guardan si de verdad sale,
    # así una alerta que no se pudo enviar se vuelve a intentar en la próxima revisión.
    avisos = []
    if omitidas:
        horas = ", ".join(datetime.fromisoformat(f).strftime("%d/%m %H:%M") for f in sorted(omitidas))
        texto = (
            f"Se omitió la revisión programada de {horas} (hora de Colombia). "
            "Esta ejecución ya retomó el control; revisaré de nuevo en la próxima franja."
        )
        avisos.append((
            "⚠️ Bot vuelos BOG→MCO: se saltó una revisión",
            texto,
            texto,
            {"revisiones_omitidas_pendientes": [], "ultima_omision_notificada": max(omitidas)},
            None,
        ))
    if not vuelos:
        motivo = (
            "Google pidió verificación (captcha)"
            if bloqueado
            else "Google Flights no devolvió resultados (posible cambio de selectores/estructura en Google Flights)"
        )
        print(f"Sin resultados: {motivo}")
        # Un solo aviso de error por día; no se intenta saltar el captcha.
        if estado["ultimo_aviso_error"] != hoy:
            texto = f"{motivo}. El bot lo vuelve a intentar en la próxima revisión."
            avisos.append(("⚠️ Bot vuelos BOG→MCO: no se pudo revisar", texto, texto, {"ultimo_aviso_error": hoy}, None))
    else:
        mejor, cuerpo = detalle(vuelos, estado)
        parcial = ""
        if fechas_sin_resultado or sin_confirmar:
            parcial = (f"Revisión parcial: {len(fechas_sin_resultado)} pares de fechas sin resultados "
                       f"y {len(sin_confirmar)} opciones de reserva sin confirmar.")
        # La hora en el asunto hace que cada aviso llegue como correo nuevo y no escondido en el anterior.
        cuando = f"{fecha_corta(hoy)}, {ahora.hour % 12 or 12}:{ahora:%M} {'am' if ahora.hour < 12 else 'pm'}"
        if precio_alerta:
            # Se avisa en cada revisión (cada 3 horas) mientras el precio real siga bajo el tope.
            avisos.append((
                f"🔥 ¡Precio bueno! BOG→MCO directo {cop(precio_alerta)} COP (4 personas) · {cuando}",
                f"Por qué te aviso: {motivo}.\n{parcial}\n\n{cuerpo}",
                texto_recordatorio(vuelos, motivo) + (f"\n{parcial}" if parcial else ""),
                {"bajo_tope": True},
                f"🔥 Por qué te aviso: {motivo}.\n{parcial}".strip(),
            ))
        elif parcial:
            # La página de la aerolínea no mostró el precio: no se sabe si está bajo el tope, y el
            # "desde" no sirve para decidir (suele salir bastante más bajo que el real).
            print(parcial)
            if estado["ultimo_aviso_error"] != hoy:  # un solo aviso de este tipo por día
                intro = (
                    f"{parcial} Lo vuelvo a intentar en la próxima revisión."
                )
                avisos.append((
                    ("⚠️ Bot vuelos BOG→MCO: no pude confirmar el precio real" if sin_confirmar
                     else "⚠️ Bot vuelos BOG→MCO: revisión parcial de fechas"),
                    f"{intro}\n\n{cuerpo}",
                    f"{intro}\n\n{texto_recordatorio(vuelos)}",
                    {"ultimo_aviso_error": hoy},
                    f"⚠️ {intro}",
                ))
        elif estado["bajo_tope"]:
            # Venía avisando cada 3 horas y ya no hay nada bajo el tope: se avisa una vez, para que el
            # silencio que sigue no parezca que el bot dejó de funcionar.
            intro = (
                f"El precio subió: en las fechas que revisé ya no hay nada bajo tu tope de {cop(UMBRAL_TOTAL)} "
                f"ida y vuelta para los {PASAJEROS}. Sigo revisando cada 3 horas y te aviso apenas vuelva a bajar."
            )
            avisos.append((
                f"⬆️ Subió el precio BOG→MCO: ya no está bajo tu tope · {cuando}",
                f"{intro}\n\n{cuerpo}",
                f"{intro}\n\n{texto_recordatorio(vuelos)}",
                {"bajo_tope": False},
                f"⬆️ {intro}",
            ))
        # Si ya sale otro aviso, ese mismo dice que el bot sigue vivo: el resumen ("todavía no hay un
        # precio que valga la pena") sobra y se manda en otra revisión sin avisos.
        if resumen and (forzar_resumen or not avisos):
            intro = (
                "Resumen del día: el bot sigue revisando cada 3 horas, pero todavía no hay un precio real "
                f"bajo tu tope.\n"
                f"Te aviso apenas el precio real baje de {cop(UMBRAL_TOTAL)} ida y vuelta para los {PASAJEROS}.\n\n"
            )
            real = mejor_real(vuelos)
            avisos.append((
                f"✈️ Resumen del día BOG→MCO: precio real más bajo {cop(real['precio_real'])} COP" if real
                else f"✈️ Resumen del día BOG→MCO: lo más barato desde {cop(mejor['total'])} COP (sin confirmar)",
                intro + cuerpo,
                intro + texto_recordatorio(vuelos),
                {"ultimo_resumen": hoy},
                intro.strip(),
            ))
        revision = {"fecha": ahora.isoformat(timespec="minutes"), "mejor": mejor["total"]}
        if parcial:
            revision["parcial"] = True
        if mejor_real(vuelos):  # el precio real solo se conoce cuando se abrió la página de reserva
            revision["real"] = mejor_real(vuelos)["precio_real"]
        estado["revisiones"].append(revision)
        print(f"Mejor: {cop(mejor['total'])} · {mejor['aerolinea']} · ¿bueno? {motivo or 'no'}")

    fallo_aviso = False
    png = grafica_png(estado) if avisos and AVISAR_POR == "gmail" else None
    for asunto, texto, corto, cambios, intro_html in avisos:
        if asunto.startswith("🔥") and alerta_temprana is not None and precio_alerta >= alerta_temprana:
            estado.update(cambios)
            print("La alerta de esta revisión ya salió al confirmar las fechas ideales.")
            continue
        print(f"\n{asunto}\n\n{corto if AVISAR_POR == 'recordatorios' else texto}")
        if dry_run:
            continue
        otra_fuente = estado.get("comparacion_skyscanner")
        if intro_html and otra_fuente:
            opcion = otra_fuente["mejor"]
            intro_html += (
                f"\n\nSkyscanner: {cop(opcion['total'])} COP para {PASAJEROS} con {opcion['aerolinea']} "
                f"({fecha_corta(opcion['salida'])} → {fecha_corta(opcion['regreso'])}); "
                "referencia sin confirmar en la aerolínea."
            )
        html = html_correo(intro_html, vuelos, png is not None) if intro_html and vuelos else None
        if avisar(asunto, texto, corto, html, png if html else None):
            estado.update(cambios)
            print(f"\nAviso enviado por {AVISAR_POR}")
            continue
        fallo_aviso = True
        if estado["ultimo_aviso_mail"] != hoy or asunto.startswith("🔥"):
            estado["ultimo_aviso_mail"] = hoy
            notificar_mac(
                "Bot de vuelos: el aviso no salió",
                f"Pendiente: {asunto}. Revisa {'Recordatorios' if AVISAR_POR == 'recordatorios' else 'Mail'}.",
            )
    if not dry_run:
        guardar_estado(estado)
    if fallo_aviso and EN_LA_NUBE:
        sys.exit(1)  # la corrida queda en rojo y GitHub te manda un correo


if __name__ == "__main__":
    main()
