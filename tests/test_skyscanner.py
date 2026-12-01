import unittest
from datetime import date

import skyscanner


class PruebaSkyscanner(unittest.TestCase):
    def test_descarta_aerolinea_mixta_y_escalas(self):
        avianca = (
            "Opción de vuelo 3: $ 2.496.590 por pasajero. Costo total: $ 9.986.360. "
            "Vuelo de ida con Avianca. Vuelo directo a las 4 horas. "
            "Vuelo de regreso con Avianca. Vuelo directo a las 4 horas."
        )
        mixto = avianca.replace("Vuelo de regreso con Avianca", "Vuelo de regreso con Frontier Airlines")
        escala = avianca.replace("Vuelo directo", "Vuelo con 1 escala", 1)
        self.assertEqual(skyscanner.leer_opciones([avianca, mixto, escala], 4), [
            {"aerolinea": "Avianca", "total": 9_986_360, "pasajeros": 4}
        ])

    def test_enlace_con_fechas_y_cuatro_pasajeros(self):
        url = skyscanner.url_busqueda(date(2026, 12, 22), date(2026, 12, 27), 4)
        self.assertIn("/261222/261227/", url)
        self.assertIn("adultsv2=4", url)
        self.assertIn("preferdirects=true", url)
        self.assertIn("currency=COP", url)
