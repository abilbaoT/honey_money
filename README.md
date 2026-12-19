<p align="center">
  <img src="docs/images/logo.png" width="96" height="96" alt="Honey Money" />
</p>

<h1 align="center">Honey Money</h1>

<p align="center">
  <strong>Español</strong> · <a href="README.en.md">English</a> ·
  <a href="https://abilbaot.github.io/honey_money/">Guía web (ES)</a> ·
  <a href="https://abilbaot.github.io/honey_money/en/">User Guide (EN)</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B%20(probado%20en%203.14)-166534?style=flat-square" alt="Python 3.12+" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/Licencia-MIT-a66a0f?style=flat-square" alt="Licencia MIT" /></a>
  <a href="https://github.com/abilbaoT/honey_money/actions/workflows/tests.yml"><img src="https://github.com/abilbaoT/honey_money/actions/workflows/tests.yml/badge.svg" alt="Tests CI" /></a>
  <a href="https://abilbaot.github.io/honey_money/"><img src="https://img.shields.io/badge/Docs-GitHub%20Pages-166534?style=flat-square" alt="GitHub Pages" /></a>
</p>

**Aplicación web local, gratuita y bilingüe (ES / EN) para diseñar, probar y seguir tus propias estrategias de inversión fundamental sobre empresas de Estados Unidos con datos oficiales de la SEC.**

Todo funciona sobre una base de datos SQLite en tu equipo, sin servidores externos, sin APIs de pago y con un **Laboratorio de estrategias** visual conectado a un simulador histórico 2012–2026.

---

## Recorrido en 15 segundos (Modo Demo)

![Demo interactiva de Honey Money](docs/images/demo.gif)

| Portada | Laboratorio de estrategias (`/lab`) |
|---|---|
| ![Portada de Honey Money en modo demo](docs/images/demo_portada.png) | ![Laboratorio de estrategias en modo demo](docs/images/demo_lab.png) |

| Cartera y reparto de capital | Vista 360° · Valoración y Escenarios DEEP |
|---|---|
| ![Cartera y reparto de capital en modo demo](docs/images/demo_cartera.png) | ![Vista 360 grados con valoración DEEP en modo demo](docs/images/demo_vista360_deep.png) |

*(Todas las capturas y el GIF están generados con `honey_money demo` sobre cuatro empresas 100 % ficticias: `ALDR`, `VLTR`, `KSTR` y `BORL`.)*

---

## Por qué Honey Money

- **Crea y valida tus propias estrategias sin tocar Python (`/lab`):** clona una plantilla o empieza de cero eligiendo entre más de 155 métricas contables (SEC XBRL) y de mercado, auto-calibra los tramos (`P10 → P98`), inspecciona qué empresas pasan el filtro hoy, lanza un **backtest semanal point-in-time (2012–2026)** y actívala para que aparezca automáticamente en toda la aplicación.
- **Tres estrategias base calibradas con transparencia:** *Value Investing*, *Compounders* y *Small Caps* se diseñaron y afinaron usando el mismo estudio histórico (`2012–2026`, con empresas desaparecidas, costes realistas y seguimiento semanal en `/track-record`). La app avisa explícitamente de que los resultados históricos reflejan **calibración dentro de muestra** (y pueden incorporar parte de sobreajuste); la prueba real se registra hacia adelante en *Registro del motor*.
- **Números en Python, criterio en el LLM:** todo cálculo (extracción SEC, nota FAST, modelo calibrado de crecimiento y margen `FCF − SBC`, valoración DCF, probabilidades, indicadores técnicos, TWR/TIR) es Python determinista. Cuando activas un asistente LLM, este lee informes SEC con citas literales verificadas y propone supuestos, nunca inventa cifras finales.
- **Modo mecánico o con asistente por suscripción (sin APIs de pago):** funciona de punta a punta en modo mecánico (solo Python) o conectado al asistente de tu suscripción (**Codex**, **Antigravity** o **Claude Code**).
- **100 % bilingüe (Español / English):** cambia de idioma en 1 clic desde la barra superior o arranca directamente en inglés con `honey_money demo --lang en`.

---

## El flujo completo

```text
Laboratorio (/lab: diseña, calibra y valida tus estrategias en 2012–2026)
  └──► Macro (clima de mercado y bandas de reparto)
         └──► FAST (cribado contable + nota de Calidad y Precio sobre EE. UU.)
                └──► DEEP (10 preguntas, 3 vías de crecimiento, margen FCF−SBC y DCF en Python)
                       └──► Técnico (plan de entrada en 2 tramos con caducidad y salida en 2 escalones)
                              └──► Watchlist / Cartera (CSV) / Diario / Alertas SEC e Insiders
```

---

## Inicio rápido

### Opción A — Instalación en 1 clic (recomendada, gestiona Python automáticamente)

Usa **`uv`** para instalar `honey_money` aislado con Python 3.12 (sin configurar entornos a mano):

- **Windows:** descarga el repositorio y haz doble clic en [`instalar.bat`](instalar.bat).
- **macOS / Linux:** ejecuta [`./install.sh`](install.sh).

### Opción B — Entorno Python manual (`Python >= 3.12`, probado en `3.14`)

```bash
git clone https://github.com/abilbaoT/honey_money.git
cd honey_money
python -m venv .venv
.venv\Scripts\activate          # Windows (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt
pip install -e . --no-deps
```

### 1. Probar la demo en 30 segundos (sin red ni claves)

```bash
honey_money demo            # Español
honey_money demo --lang en  # English
```

Se creará una base SQLite temporal con **cuatro empresas ficticias** (`ALDR`, `VLTR`, `KSTR` y `BORL`), se abrirá tu navegador en `http://127.0.0.1:8000` con el aviso de **MODO DEMO** y podrás recorrer todas las pantallas al instante. Tu base real nunca se toca y la carpeta temporal se limpia al cerrar.

### 2. Usarlo con tus propios datos

1. Copia `.env.example` como `.env` y rellena `SEC_USER_AGENT` con tu nombre y correo electrónico (identificador gratuito exigido por la SEC; no requiere registro ni contraseña). Con la opción B el fichero va en la carpeta del repositorio; con la opción A, en `%LOCALAPPDATA%\HoneyMoney\.env` (Windows), `~/Library/Application Support/HoneyMoney/.env` (macOS) o `~/.local/share/honey-money/.env` (Linux):
   ```dotenv
   SEC_USER_AGENT=Tu Nombre tu-correo@ejemplo.com
   ```

   Sustituye el ejemplo por tus datos. La aplicación rechaza el identificador de muestra antes de contactar con la SEC.
2. Ejecuta tu primer cribado FAST (la primera descarga de `companyfacts.zip` tarda unos minutos; las siguientes son incrementales):
   ```bash
   honey_money run --strategy value-investing
   ```
3. Abre la aplicación web:
   ```bash
   honey_money ui
   ```
   Desde **Ajustes** puedes elegir idioma (`ES` / `EN`), modo **Mecánico (sin LLM)** o tu asistente por suscripción (**Codex**, **Antigravity** o **Claude Code**), y desde **Cartera** exportar tus movimientos a CSV (Excel español o Portfolio Performance).

---

## Servicios externos y claves gratuitas

Honey Money no requiere ningún servicio de pago. Todas las claves opcionales se guardan solo en `.env` (fuera de git).

| Servicio / integración | Requisito | Para qué sirve | Si no lo configuras |
|---|---|---|---|
| **Modo Demo** (`honey_money demo`) | **Ninguno** (sin red) | Explorar toda la app en ES o EN con 4 empresas ficticias | — |
| **Yahoo Finance** y **FRED** | **Sin clave** | Precios históricos, EUR/USD, dividendos/splits, PIB nominal y Macro | Funciona de serie |
| **SEC EDGAR** | `SEC_USER_AGENT` *(gratis, sin registro)* | Fundamentales XBRL (`companyfacts`), 10-K, 10-Q, 8-K, Form 4 y 13D | Necesario para `fetch`, `run`, `deep` y seguimiento real |
| **Finnhub** | `FINNHUB_API_KEY` *(plan gratuito opcional)* | Noticias de contexto y fechas confirmadas de resultados | Se omiten noticias; resultados estimados por Yahoo / SEC |
| **Twelve Data** | `TWELVE_DATA_API_KEY` *(plan gratuito opcional)* | Histórico diario OHLCV para Análisis técnico | Respaldo automático con Yahoo Finance |
| **Massive** *(antes Polygon.io)* | `MASSIVE_API_KEY` *(plan gratuito opcional)* | Cierre diario de todo EE. UU. en 1 petición/sesión | Respaldo automático con caché incremental de Yahoo Finance |
| **Modo mecánico (sin LLM)** | **Ninguno** (opción en Ajustes) | Escenarios DEEP por tasas base y seguimiento numérico en Python | Marcado como «fiabilidad baja»; sin lectura cualitativa |
| **Asistente LLM por suscripción** | **Codex**, **Antigravity** o **Claude Code** | Lectura de informes SEC, tesis/antítesis y fichas en ES o EN | Cola local segura; nunca usa claves de API de pago |

---

## Guías y documentación web

Lee la guía completa en **[GitHub Pages (Español)](https://abilbaot.github.io/honey_money/)** o **[GitHub Pages (English)](https://abilbaot.github.io/honey_money/en/)**, o consulta los capítulos directamente:

- **[Laboratorio y creación de estrategias](docs/crear_estrategia.md)** — diseñar, calibrar y validar tus propias estrategias fundamentales en `/lab` y `src/study/`.
- **[Las tres estrategias y su calibración histórica](docs/usuario/estrategias.md)** — *Value Investing*, *Compounders* y *Small Caps*, reglas de salida y transparencia sobre el estudio 2012–2026.
- **[Guía de pantallas](docs/usuario/pantallas.md)** — mapa completo de todas las secciones, incluida la Vista 360° con Escenarios y la exportación CSV.
- **[Preguntas frecuentes (FAQ)](docs/faq.md)** — instalación, uso sin LLM, idiomas, cachés automáticas y privacidad.

---

## Tests y estructura del repositorio

```bash
pytest -m "not local_data"
```

```text
src/
  cli.py          Comando único `honey_money` (ui, demo, run, deep, macro, technical, update, study, lab...)
  i18n.py         Catálogos ES/EN, formateo por idioma y cargador bilingüe de prompts
  contracts.py    Códigos internos canónicos independientes del idioma
  paths.py        Separación entre configuración empaquetada (`config/`) y datos de usuario
  demo.py         Generador del Modo Demo bilingüe en SQLite temporal
  db.py           Esquema SQLite y migraciones locales (`data/federales.db`)
  fetch/          Descargas SEC EDGAR, precios, splits y suplementos XBRL
  financials/     Extracción unificada y catálogo común de métricas
  screening/      Filtro preliminar (higiene y mandato económico)
  scoring/        Puntuación FAST dinámica (calidad, valoración, selección y contraste 10-K)
  deep/           Análisis profundo DEEP, crecimiento/margen calibrados, DCF en Python y cola LLM
  macro/          Clima de mercado y bandas de reparto
  technical/      Perfil técnico, entradas en 2 tramos con caducidad y salidas en 2 escalones
  portfolio/      Cartera, Watchlist, TWR/TIR, Diario, exportación CSV y Asistente de dinero nuevo
  monitoring/     Disparadores SEC/Insiders, noticias, Calendario y mantenimiento automático de caché
  study/          Estudios históricos y pruebas de estrés, Registro del motor y Lab (`/lab`)
  ui/             Interfaz web (FastAPI + Jinja2 + HTMX + Tabler + ECharts)
config/           Estrategias FAST/DEEP, prompts ES/EN, catálogos i18n y parámetros económicos
docs/             Guías de usuario (ES y EN), capturas e imágenes
tests/            Suite de pruebas de comportamiento (>500 tests)
```

---

## Aviso importante

> **Honey Money no es un bróker ni ofrece asesoramiento financiero.**
> La herramienta aplica de forma transparente los criterios configurados por el usuario, muestra qué empresas cumplen dichos criterios y calcula rangos estimados de valor a partir de supuestos explícitos que pueden no cumplirse. Los resultados históricos mostrados en el estudio reflejan calibración dentro de muestra y no garantizan resultados futuros. Toda decisión de inversión es exclusivamente tuya y conlleva riesgo de pérdida de capital.
