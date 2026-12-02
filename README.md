# ✈️ Bot de precios: Bogotá → Orlando

Vigila los vuelos **directos** de Bogotá (BOG) a Orlando (MCO) en diciembre de 2026 y avisa por correo
**solo cuando el precio de verdad vale la pena**. Corre solo en el servidor de Oracle (systemd), así que no
depende de que ningún computador esté prendido ni de que GitHub Actions se digne a ejecutarse.

## Qué hace

- Cada 3 horas, de 6am a 9pm hora de Colombia, busca en Google Flights:
  - las **fechas ideales** (22 → 27 dic) y las cercanas (hasta 2 días antes o después, de 4 a 7 noches);
  - solo vuelos **directos de Avianca, LATAM, Delta y Emirates** (sin Frontier), para **4 pasajeros**,
    con precios en **COP**. El filtro de cero escalas va en ambos tramos.
- Cuando el precio está bajo el tope o cerca, abre la opción de reserva de Google Flights y lee el **precio que Google muestra para reservar con la aerolínea**
  en la línea "Book with [vendedor] · Airline" (ida y vuelta en una sola compra, para los 4). No cuenta
  "Separate tickets". En cada fecha candidata compara las aerolíneas directas disponibles y las opciones
  de reserva conjunta que Google muestra en COP. Delta puede vender un vuelo operado por LATAM; el correo
  distingue operador y vendedor. Relee la oferta del mismo vendedor antes de avisar.
  Emirates solo entra si Google muestra un vuelo BOG–MCO directo o una venta conjunta de un vuelo directo
  elegible; no se permiten conexiones por Miami.
  Si las fechas ideales no cargan, las intenta una vez más; las demás quedan pendientes para la próxima
  revisión. Si la página de reserva no carga, la intenta hasta 3 veces, cada una en
  una sesión nueva del navegador (si ya tiene el link, lo abre directo sin repetir la búsqueda).
- La integración opcional con **Skyscanner** comprueba cuatro viajeros y descarta escalas o combinaciones
  con Frontier. Está desactivada en Oracle: su página presenta un CAPTCHA al navegador del servidor.
  Una segunda fuente automática fiable requiere acceso a una API de tarifas autorizada. Las referencias
  de Skyscanner nunca activarían por sí solas una alerta de compra.
- Antes de avisar, **vuelve a leer el precio** con el mismo link que va en el correo, en otra sesión. Avisa con
  esa segunda lectura y solo si también queda bajo el tope (el 11/11 Google mostró un rato $8.986.800 que a
  los 15 minutos ya era $10.430.880). De la página que mostró el precio queda una captura en `capturas/`.
- Si una fecha temprana muestra un precio bajo el tope en dos lecturas, avisa enseguida y sigue buscando.
  Si otra fecha resulta mejor, envía una actualización. El precio final se debe comprobar en la web oficial
  antes de pagar; Google Flights no prueba el total en el checkout de la aerolínea.
- Manda un correo con diseño, botones para **reservar en la web oficial** de Avianca o LATAM, el link a
  **la misma búsqueda que hizo el bot** y una **gráfica** de cómo ha ido el precio (el "desde" de la búsqueda y, cuando se revisó, el precio real).

## Cuándo llega un correo

| Correo | Cuándo |
|---|---|
| 🔥 **¡Precio bueno!** | La opción de Google Flights para comprar ida y vuelta con Avianca o LATAM para los 4 queda por debajo del tope (menos de $10.000.000) en dos lecturas. El aviso sale en cuanto se verifica una fecha y se actualiza si aparece una mejor; vuelve a llegar en la siguiente revisión si sigue bajo el tope. Comprueba el total final en la web oficial. |
| ⬆️ **Subió el precio** | Una sola vez, cuando venía avisando y el precio real ya no está bajo el tope. Después no llega nada hasta que vuelva a bajar. |
| ✈️ **Resumen del día** | A las 6pm, si ese día no salió otro aviso: el precio real más barato del día, para saber que el bot sigue vivo aunque el precio esté sobre el tope. |
| ⚠️ **No se pudo revisar** / **no pude confirmar el precio real** | Google no devolvió resultados, o la página de la aerolínea no mostró el precio de una opción que en la búsqueda sale bajo el tope (máximo uno al día). |
| ⚠️ **Se saltó una revisión** / **falló una revisión** | Si una franja termina sin registro, la siguiente ejecución lo avisa. Si la unidad de systemd falla, `vuelos-bot-fallo.service` manda un correo mínimo. Si solo pudo revisar parte de la búsqueda, el aviso indica cuántas fechas u opciones quedaron pendientes. |

## Cambiar fechas, pasajeros o umbral

Todo está en [`config.json`](config.json); no hace falta tocar el código:

| Campo | Qué es |
|---|---|
| `pasajeros` | Número de pasajeros (desde los 12 años pagan tarifa de adulto). |
| `fechas_ideales` | Salida y regreso que de verdad quieren. |
| `flexibilidad_dias` | Cuántos días antes o después se aceptan, en la ida y en la vuelta. |
| `noches_min`, `noches_max` | Duración aceptable del viaje. |
| `aerolineas` | Aerolíneas que se buscan: `AV` Avianca, `LA` LATAM, `DL` Delta, `EK` Emirates. |
| `umbral_total_cop` | Tope del precio ida y vuelta **para todos**: se avisa si queda por debajo (hoy 10.000.000). |

El bot se apaga solo el día antes de la última salida posible (23 dic) y el timer sigue ahí sin hacer nada;
después se puede desinstalar.

## Servidor (Oracle)

- **Host:** `oracle-chambas` (alias SSH en `~/.ssh/config`).
- **Código:** `/opt/vuelos-bot`, con su `.venv` y un `.env` con permisos `600` (correo y rutas).
- **Timer:** `vuelos-bot.timer` dispara `vuelos-bot.service` a las 6, 9, 12, 15, 18 y 21 de Bogotá.
  Si el servidor estuvo apagado, `Persistent=true` recupera la franja perdida al arrancar.
- **Respaldo:** `vuelos-bot-backup.timer` copia `estado.json` y `config.json` cada día a las 9am a
  `/home/ubuntu/backups/vuelos` (14 copias).
- **Límite de memoria:** la unidad está acotada a 800 MB de RAM y 1.5 GB de swap para no tumbar el radar de
  chambas cuando Chromium se pone pesado.

```bash
# ver el estado y la próxima corrida
ssh oracle-chambas "systemctl list-timers 'vuelos-bot*'; systemctl status vuelos-bot.timer --no-pager"

# revisar ahora, a mano (manda correos de verdad)
ssh oracle-chambas "sudo systemctl start vuelos-bot.service"

# revisión sin correo ni historial (la misma que usa la validación)
ssh oracle-chambas "sudo -u ubuntu bash -c 'set -a; . /opt/vuelos-bot/.env; set +a; \
  cd /opt/vuelos-bot && .venv/bin/python bot_vuelos.py --dry-run'"

# ver el log de la última corrida
ssh oracle-chambas "journalctl -u vuelos-bot -n 80 --no-pager"
```

Los equipos/systemd viven en [`linux/`](linux/) y se reinstalan con:

```bash
sudo bash linux/instalar.sh
```

## Correo

El `.env` del servidor define:

| Clave | Qué es |
|---|---|
| `AVISAR_POR` | `gmail` (el bot manda por SMTP de Gmail). |
| `GMAIL_USER` | Cuenta de Gmail que envía los correos. |
| `GMAIL_APP_PASSWORD` | Contraseña de aplicación (16 letras) de **esa misma** cuenta. |
| `EMAIL_TO` | Destinatario de los avisos (si falta, se manda a `GMAIL_USER`). |

Para cambiarlos: editar `/opt/vuelos-bot/.env` (nunca se sube al repositorio).

## Probar a mano

```bash
python bot_vuelos.py --dry-run        # revisión real sin enviar nada
python bot_vuelos.py --resumen        # revisión completa + resumen
python bot_vuelos.py --probar-aviso   # manda un correo de prueba con precios y links reales
python diagnostico.py                 # abre la reserva de cada fecha y mide tiempos (sin correo)
```

Cuando no sale un link de reserva, la corrida guarda lo que mostraba Google en `capturas/`.

## Desarrollo

```bash
pip install -r requirements.txt
python -m playwright install chromium
python -m unittest discover -s tests -v   # pruebas con precios simulados
```

Archivos:

- `bot_vuelos.py`: el bot.
- `notificar_fallo.py`: aviso mínimo por Gmail si falla una revisión.
- `backup.py`: respaldo diario del historial.
- `diagnostico.py`: revisa si las páginas de reserva cargan (modo `diagnostico`).
- `skyscanner.py`: segunda fuente indicativa para detectar y priorizar fechas, sin confirmar compras.
- `config.json`: fechas, pasajeros y umbral.
- `estado.json`: historial de precios; lo actualiza el bot en cada revisión.
- `tests/`: pruebas automáticas.
- `linux/`: unidades de systemd, `.env.example` e instalador.

Los precios vienen de Google Flights, que muestra las tarifas publicadas por las aerolíneas. Compra siempre en
la web oficial de la aerolínea.
