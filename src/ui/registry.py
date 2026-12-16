"""Modular navigation and feature registry for the federales local web UI.

Modules are grouped by functional blocks so upcoming features (Watchlist, Portfolio,
Journal, News/Calendar, Motor Track Record) appear cleanly from day 1 and can be
activated in later phases without reorganizing the shell.
"""
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class NavModule:
    slug: str
    title: str
    short_title: str
    block: str
    url: str
    icon: str
    status: str  # "ready" | "planned"
    phase: str
    summary: str
    features: Tuple[str, ...] = ()
    connects_to: Tuple[str, ...] = ()


MODULES: Tuple[NavModule, ...] = (
    # Block 1: General
    NavModule(
        slug="dashboard",
        title="Panel de inicio",
        short_title="Inicio",
        block="General",
        url="/",
        icon="home",
        status="ready",
        phase="Activa",
        summary="Resumen ejecutivo del clima macro, alertas de seguimiento DEEP, oportunidades técnicas y tareas en curso.",
    ),
    NavModule(
        slug="macro",
        title="Macro y clima de mercado",
        short_title="Macro",
        block="General",
        url="/macro",
        icon="world",
        status="ready",
        phase="Fase 2",
        summary="Las 5 variables diarias sin retardo (tipos 10A/real, crédito HY/BBB, curva, VIX/VIX3M y SPY), orientación para dinero nuevo y aviso táctico.",
    ),
    # Block 2: Analysis
    NavModule(
        slug="fast",
        title="FAST · Filtro y puntuación",
        short_title="FAST",
        block="Análisis",
        url="/fast",
        icon="filter",
        status="ready",
        phase="Fase 1",
        summary="Explorador interactivo de cortes FAST por estrategia: calidad por pilares, penalizaciones, valoración y selección para DEEP.",
    ),
    NavModule(
        slug="deep",
        title="DEEP · Análisis fundamental",
        short_title="DEEP",
        block="Análisis",
        url="/deep",
        icon="microscope",
        status="ready",
        phase="Fase 1",
        summary="Ranking de empresas analizadas, ficha de 10 preguntas antes de invertir, escenarios DCF, sensibilidad, evidencia citada y seguimiento.",
    ),
    NavModule(
        slug="lab",
        title="Laboratorio de estrategias",
        short_title="Laboratorio",
        block="Análisis",
        url="/lab",
        icon="flask",
        status="ready",
        phase="v1.2",
        summary="Crea, clona, calibra y valida estrategias fundamentales propias (FAST, DEEP y salidas) con evaluación en vivo y backtest histórico 2012–2026.",
    ),
    NavModule(
        slug="technical",
        title="Análisis técnico y entrada",
        short_title="Técnico",
        block="Análisis",
        url="/technical",
        icon="chart-candle",
        status="ready",
        phase="Fase 2",
        summary="Gráficos interactivos con soportes, techo de valoración DEEP, rango atractivo, régimen de tendencia y plan de entrada por tramos.",
    ),
    # Block 3: Tracking (Watchlist, Portfolio, Journal + News & Calendar)
    NavModule(
        slug="watchlist",
        title="Watchlist · Lista de seguimiento",
        short_title="Watchlist",
        block="Seguimiento",
        url="/watchlist",
        icon="eye",
        status="ready",
        phase="Fase 3",
        summary="Empresas en vigilancia por (CIK, estrategia) con precio actual, rentabilidad esperada DEEP hoy, alertas de valoración y acceso directo a revisar tesis.",
    ),
    NavModule(
        slug="portfolio",
        title="Cartera",
        short_title="Cartera",
        block="Seguimiento",
        url="/portfolio",
        icon="briefcase",
        status="ready",
        phase="Fase 3",
        summary="Posiciones reales en acciones estadounidenses, rentabilidad frente al S&P 500, riesgos, coste de oportunidad y asistente de dinero nuevo.",
    ),
    NavModule(
        slug="journal",
        title="Noticias, calendario y diario",
        short_title="Noticias",
        block="Seguimiento",
        url="/journal",
        icon="calendar",
        status="ready",
        phase="Fase 5",
        summary="Titulares recientes de contexto, calendario unificado de resultados, dividendos e hitos DEEP, y diario de decisiones con evaluación post-venta.",
    ),
    # Block 4: Control (Track record & Settings)
    NavModule(
        slug="track-record",
        title="Registro del motor",
        short_title="Registro del motor",
        block="Control",
        url="/track-record",
        icon="trophy",
        status="ready",
        phase="Fase 7",
        summary="Comparativa histórica mecánica (2012–2026), seguimiento hacia adelante sin sesgo de supervivencia frente al S&P 500 y calibración de proyecciones DEEP frente a resultados reales.",
    ),
    NavModule(
        slug="settings",
        title="Ajustes",
        short_title="Ajustes",
        block="Control",
        url="/settings",
        icon="settings",
        status="ready",
        phase="Fase 3",
        summary="Tus preferencias (liquidez, modo de análisis, pesos, tramos, dividendos y avisos), copia de seguridad y, como apartado avanzado, la calidad de los datos SEC.",
    ),
)

BLOCK_ORDER: Tuple[str, ...] = (
    "General",
    "Análisis",
    "Seguimiento",
    "Control",
)

_BLOCK_I18N_KEYS: Dict[str, str] = {
    "General": "nav.blocks.general",
    "Análisis": "nav.blocks.analysis",
    "Seguimiento": "nav.blocks.tracking",
    "Control": "nav.blocks.control",
}


def _localized_module(m: NavModule, lang: Optional[str] = None) -> NavModule:
    from dataclasses import replace
    from src import i18n

    return replace(
        m,
        title=i18n.t(f"nav.{m.slug}.title", lang=lang, default=m.title),
        short_title=i18n.t(f"nav.{m.slug}.short", lang=lang, default=m.short_title),
        summary=i18n.t(f"nav.{m.slug}.summary", lang=lang, default=m.summary),
    )


def nav_blocks(lang: Optional[str] = None) -> List[Dict[str, object]]:
    from src import i18n

    grouped: Dict[str, List[NavModule]] = {b: [] for b in BLOCK_ORDER}
    for m in MODULES:
        grouped.setdefault(m.block, []).append(_localized_module(m, lang=lang))
    return [
        {"name": i18n.t(_BLOCK_I18N_KEYS.get(b, b), lang=lang, default=b), "modules": grouped[b]}
        for b in BLOCK_ORDER
        if grouped.get(b)
    ]


def get_module(slug: str, lang: Optional[str] = None) -> Optional[NavModule]:
    for m in MODULES:
        if m.slug == slug:
            return _localized_module(m, lang=lang)
    return None
