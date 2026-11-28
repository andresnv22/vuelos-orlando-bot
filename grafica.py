"""Generación de gráficas de historial de precios."""

from datetime import datetime


def grafica_png(estado: dict, umbral_total: int, moneda: str = "COP"):
    """Gráfica del mejor precio total en cada revisión, con la línea de tu tope. PNG o None."""
    try:
        puntos = []
        for r in estado.get("revisiones", []):
            try:
                if r.get("fecha", "").startswith("20") and r.get("mejor") is not None:
                    puntos.append((datetime.fromisoformat(r["fecha"]), float(r["mejor"]) / 1e6))
            except (ValueError, TypeError):
                continue
        if len(puntos) < 2:
            return None
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except (ImportError, Exception):
        return None

    try:
        fig, ax = plt.subplots(figsize=(7, 3), dpi=120)
        ax.plot(
            [p[0] for p in puntos],
            [p[1] for p in puntos],
            color="#1a73e8",
            linewidth=2,
            marker="o",
            markersize=3,
            label='Precio "desde" en la búsqueda (no es el final)',
        )
        reales = []
        for r in estado.get("revisiones", []):
            try:
                if r.get("real") and r.get("fecha", "").startswith("20"):
                    reales.append((datetime.fromisoformat(r["fecha"]), float(r["real"]) / 1e6))
            except (ValueError, TypeError):
                continue
        if reales:
            ax.scatter(
                [p[0] for p in reales],
                [p[1] for p in reales],
                color="#e8710a",
                s=18,
                zorder=3,
                label="Precio real en la aerolínea (cuando se revisó)",
            )
        ax.axhline(umbral_total / 1e6, color="#d93025", linestyle="--", linewidth=1.5, label="Tu tope")
        ax.set_ylabel(f"Millones {moneda} ida y vuelta")
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m"))
        ax.grid(alpha=0.3)
        ax.legend(loc="upper left", fontsize=8, frameon=False)
        for borde in ("top", "right"):
            ax.spines[borde].set_visible(False)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        print(f"No se pudo generar la gráfica: {type(e).__name__}: {e}")
        return None
