# Guía de pantallas

Las pantallas de Honey Money están en el menú lateral. Usa **Buscar empresa** en la barra superior para abrir su Vista 360°, y el botón **`ES` / `EN`** junto a **Tema** para cambiar de idioma al instante.

![Cartera y reparto de capital en modo demo](../images/demo_cartera.png)

![Vista 360° con la valoración en profundidad en modo demo](../images/demo_vista360_deep.png)

---

## Seguimiento diario y semanal

| Pantalla | Para qué sirve | Qué puedes hacer en ella |
|---|---|---|
| **Inicio** (`/`) | Tablero principal de control en dos pestañas (*Resumen* y *Desde tu última revisión*). | Lanzar la **Actualización general**, ver tu cartera y liquidez, el clima Macro, una **propuesta de FAST por estrategia** que agrupa sus causas (cierre de temporada de resultados, 45 días, versión nueva o lectura Macro completa que sube su peso), las **tareas recomendadas**, la bandeja **Requiere tu atención** y el minicalendario de los **próximos 15 días**. |
| **Cartera** (`/portfolio`) | Registro de posiciones con las pestañas **Posiciones**, **Rentabilidad y análisis** y **Dinero nuevo**. | Registrar compras, ventas y dividendos (estudiados o externos), **exportar todos los movimientos a CSV** (en formato *Excel español* o *Portfolio Performance*) y consultar TWR frente al S&P 500, TIR, reparto por estrategia/sector, beta, correlaciones y coste de oportunidad. El **puente de patrimonio** concilia aportaciones, retiradas, cotización, divisa, dividendos y comisiones con un residual visible; un dividendo cobrado después de vender suma al resultado pero no al TWR. |
| **Watchlist** (`/watchlist`) | Lista de vigilancia de empresas estudiadas con FAST + DEEP que aún no tienes en cartera (o seguidas bajo otra estrategia). | Fijar techos personales o notas, ver distancia al techo DEEP, saltar a Análisis técnico, pasar a Cartera (si cotizan bajo techo) o archivar sin perder historial. |
| **Dinero nuevo** (`/portfolio?tab=dinero-nuevo`) | Pestaña de Cartera para repartir una aportación en EUR o USD. | Filtrar por estrategia, ordenar opciones aptas por rentabilidad esperada, ver el tramo inmediato y la reserva para soportes, alertas de concentración/correlación y motivo de cada exclusión. |
| **Noticias, calendario y diario** (`/journal`) | Centro de contexto en tres pestañas: **Noticias**, **Calendario** y **Diario**. | Leer titulares recientes por empresa, consultar resultados, dividendos e hitos DEEP en el calendario, consultar operaciones y revisar la evolución de cada venta, parcial o de cierre, a 6 y 12 meses desde su fecha frente al S&P 500 (con dividendos y desdoblamientos, medias ponderadas por los euros vendidos). |

---

## Descubrimiento, laboratorio y análisis profundo

| Pantalla | Para qué sirve | Qué puedes hacer en ella |
|---|---|---|
| **Macro** (`/macro`) | Clima de mercado y bandas orientativas para dinero nuevo. | Ver nivel de alerta (0 a 3), tipos, crédito, curva, VIX, índices, pesos por estrategia y gráficos históricos. Con LLM activo, lanzar la lectura explicada. |
| **FAST** (`/fast`) | Filtro y puntuación cuantitativa del universo estadounidense para cualquier estrategia activa (base o creada en `/lab`). | Alternar entre estrategias, lanzar nuevos cortes, filtrar por puerta (*Automática*, *Manual*, *Bloqueada* o veto), revisar el contraste 10-K y lanzar **DEEP**. |
| **DEEP** (`/deep`) | Catálogo de análisis profundos vigentes e históricos. | Ver las 10 preguntas en cuadrícula 5×2, riesgo principal, valor ponderado, rentabilidad implícita e insignia de modo (`Con LLM` vs `Mecánico`), reanudar tareas y abrir comparadores (`/deep/{id}/diff`). |
| **Laboratorio** (`/lab`) | Diseñador y validador de estrategias fundamentales propias en **5 pestañas**. | Clonar o crear estrategias desde cero con 155 métricas SEC/mercado, auto-calibrar tramos (`P10→P98`), configurar DEEP y salidas, probar hoy con inspector empresa a empresa, lanzar backtest 2012–2026 y activar la estrategia en toda la app. |
| **Análisis técnico** (`/technical`) | Zonas de soporte/resistencia, techo DEEP, entradas en 2 tramos con caducidad y salidas en 2 escalones semanales. | Calcular o recalcular el perfil técnico de cualquier empresa con DEEP, consultar tramos pendientes, fecha de caducidad, permisos de promediación/piramidación e invalidación técnica. |
| **Vista 360°** (`/company/{ticker}`) | Ficha completa de una empresa en **6 pestañas** con selector de estrategia. | Recorrer **Resumen** con la cronología de la empresa, **DEEP**, **Escenarios**, **Técnico**, **Seguimiento** y **Novedades**. Las operaciones se consultan en el Diario. |

---

## Control, verificación y ajustes

| Pantalla | Para qué sirve | Qué puedes hacer en ella |
|---|---|---|
| **Registro del motor** (`/track-record`) | Verificación transparente del sistema en 3 pestañas (*Resumen histórico*, *Metodología y sesgos* y *Seguimiento real*). | Explorar la simulación histórica `strategy_comparison 1.4.0` (2012–2026) con políticas aprobadas y aviso de calibración dentro de muestra, revisar sesgos y seguir los resultados reales hacia adelante y el contraste de las 3 vías de crecimiento (incluidos avances parciales trimestrales). |
| **Ajustes** (`/settings`) | Preferencias personales y mantenimiento de datos en 2 pestañas (*Tus ajustes* y *Calidad de datos SEC*). | Elegir **idioma (`Español` / `English`)**, modo con LLM o mecánico, asistente (Codex, Antigravity, Claude Code), liquidez, reparto base, comisiones y tramos; descargar o restaurar copias `.db` y `.zip`; y revisar propuestas XBRL de la SEC. *(La limpieza de cachés en disco se ejecuta automáticamente cada semana.)* |
| **Centro de tareas** (`/jobs`) | Visor unificado de tareas en segundo plano. | Seguir en directo cualquier ejecución (FAST, DEEP, Macro, Técnico, Actualización general, Laboratorio), cancelar limpiamente y abrir el resultado al terminar. |
