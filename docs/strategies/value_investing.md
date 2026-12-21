# Guía de diseño e implementación de estrategias: caso `value_investing`

Este documento resume cómo se construyó, calibró y validó de punta a punta la estrategia **`value_investing`** (diseñada en `FAST v2.0.0` + `DEEP 1.3.0`; **versión activa en producción: `FAST v2.2.0` con puertas `90 / 80` y `DEEP 1.5.0`**) en `honey_money` (antes `federales`). Su objetivo es servir de contexto y plantilla práctica al diseñar las siguientes estrategias (`mid_large_compounder`, `small_cap` u otras) sin repetir errores ni volver a acoplar lógica específica al código Python.

---

## 1. Arquitectura desacoplada: qué define una estrategia

Tanto FAST como DEEP operan con un **único motor genérico**. El código Python no conoce ninguna estrategia por su nombre. Cada estrategia queda definida por cuatro piezas declarativas:

1. **Configuración FAST** (`config/strategies/<estrategia>.json`):
   - `hygiene`: perfiles excluidos, emisores extranjeros y capitalización mínima/máxima (define el grupo de comparación).
   - `mandate`: reglas mínimas económicas para sobrevivir al filtro.
   - `quality`: pilares, pesos, métricas, agregaciones y curvas de puntuación.
   - `penalties`: riesgos multiplicativos que buenas notas en otros pilares no compensan.
   - `valuation`: rentabilidades frente al valor de empresa (u otra fórmula) que ordenan por precio.
   - `selection`: calidad mínima, exponente calidad/precio (`quality_exponent`), tamaño de la selección y margen de permanencia (`retention_rank`).
2. **Catálogo común de métricas** (`src/financials/metrics.py` + `config/financial_data.json`):
   - Solo se añade una métrica al catálogo cuando responde a una necesidad real de una estrategia. Si una versión nueva sustituye a una anterior, la métrica obsoleta se borra en la misma tarea.
3. **Perfil DEEP** (`config/deep_strategies/<estrategia>.json`):
   - `framing`: encuadre del análisis, peligro principal (en `value_investing`, la trampa de valor; en `growth`, el agotamiento del crecimiento o inversión improductiva), bloques obligatorios/condicionales de la tesis y, en `thesis_prompt`, los textos propios de la estrategia que se insertan en el prompt común de la tesis (enfoque, matices de los campos y condiciones extra).
   - `checklist`: señales de peligro separadas por gravedad (`critical` vs `warning`) y reglas de riesgo (`max_critical_score` o `max_reds`).
   - `strengths`: lista declarativa de fortalezas calibradas.
   - `reading`: preguntas extra inyectadas a la lectura de 10-K, 10-Q y 8-K.
   - `scenarios`: tasa de descuento, modo de proyección (`half_life`), referencia para juzgar recompras, activación de triangulación de crecimiento en 3 vías y banda del crecimiento terminal.
   - `questions`: las diez preguntas en orden, sus señales, bloques de detalle, regla de color y guion narrativo (`write_hint`).
   - `control_cases`: casos históricos de trampa y oportunidad para validar la estrategia.
4. **Prompts** (`config/deep_prompts/`): son comunes a todas las estrategias. Lo que cambia de una a otra (preguntas, peligro, enfoque de la tesis) se escribe en el perfil DEEP, no en copias del prompt.

---

## 2. Cómo se establecieron los criterios de FAST (`VALUE_INVESTING v2.0.0`)

La idea de la estrategia es clara: **encontrar negocios consolidados de buena calidad comprados baratos frente a un valor prudente sin crecimiento**, evitando trampas de valor (negocios en declive o que financian dividendos con deuda) sin castigar injustamente a compañías que invierten en I+D o expansión.

### 2.1. Higiene y mandato económico

- **Higiene:** empresas estadounidenses (`exclude_foreign_issuers: true`), capitalización `≥ 3.600 M$`, excluyendo bancos, aseguradoras, REIT, SPAC, materias primas y biotecnología clínica (cuya contabilidad o riesgo exige modelos propios).
- **Mandato basado en caja de mantenimiento (cambio clave en v2.0.0):**
  - Beneficio operativo TTM `> 0`.
  - Margen de **caja de mantenimiento − SBC** (`OCF − min(capex, D&A) − SBC`) positivo en los últimos 12 meses y positivo en al menos el **80 % de los últimos 5 ejercicios**. Sustituyó al FCF bruto porque el FCF bruto expulsaba o castigaba a negocios sanos que estaban en medio de un pico inversor de expansión.
  - No encoger de forma sostenida (`CAGR ingresos 3a ≥ 0 %` o `CAGR FCF/acción 3a ≥ 0 %`) ni desplomarse en el último año (`crecimiento ingresos TTM ≥ −5 %`).

### 2.2. Calidad por pilares y lecciones de calibración

| Pilar | Peso | Qué mide y por qué se calibró así |
|---|---:|---|
| Rentabilidad (`profitability`) | 32 % | ROIC sostenido (45 %), beneficio bruto/activos frente a pares, margen operativo y margen bruto (50/50 absoluto y relativo al sector). |
| Resiliencia (`resilience`) | 28 % | Estabilidad del margen operativo, caída máxima de ingresos, deuda neta/beneficio operativo y cobertura de intereses. |
| Trato al accionista (`shareholder`) | 20 % | Dilución, SBC sobre ventas, rentabilidad total al accionista, cobertura del dividendo y ausencia de recortes. |
| Crecimiento (`growth`) | 12 % | Subido al 12 % para castigar negocios que se deterioran. En v2.0.0 se sustituyó «ventas por acción» por **ventas totales (30 %) + FCF por acción (25 %)**, junto a crecimiento reciente (25 %) y tendencia del margen bruto (20 %), para no confundir recompras agresivas con crecimiento real del negocio. |
| Conversión en caja (`reinvestment`) | 8 % | Caja de mantenimiento sobre EBITDA (`maintenance_fcf_to_ebitda_annual`). |

**Lección de auditoría (desaturación de curvas):** en la auditoría final de `v2.0.0` detectamos que `fcf_per_share_growth` y `dividend_coverage` tenían más del `40 %` de supervivientes clavados en nota `100` (perdían poder discriminatorio). Ampliar sus techos (`+35 %` y `7,0×`) redujo la saturación al `16 %` y `21 %`. **Regla para nuevas estrategias:** revisar siempre la distribución de cada submétrica sobre los supervivientes (`=0`, `mediana`, `>=95`, `=100`) antes de congelar una estrategia.

### 2.3. Valoración limpia y penalizaciones de disciplina de capital

Al contrastar `v1.1.0` sobre cortes históricos (2021–2024), descubrimos un sesgo importante: la valoración clásica (`FCF/EV` y `beneficio bruto/EV`) castigaba sistemáticamente a empresas intensivas en I+D (software, semiconductores, farma), porque contablemente toda la I+D resta del flujo operativo como si fuera gasto corriente, mientras el capex de una industrial se amortiza.

La solución en **`v2.0.0`** —sin añadir complejidad ni parámetros mágicos— fue:
1. **Reconocer el 50 % de la I+D como inversión** y **descontar siempre la SBC** en los tres yields sobre el valor de empresa (suelo `0,5×` capitalización):
   - **45 % Valor prudente sin crecimiento:** `(caja normal de mantenimiento − SBC + 0,5·I+D) / 9 %` frente a EV.
   - **35 % Beneficio operativo normalizado a 5 años:** `(ingresos TTM × mediana margen operativo 5a + 0,5·I+D) / EV`, evitando confundir un pico cíclico de 1 año con capacidad normal de beneficio.
   - **20 % Caja económica:** `(OCF − D&A − SBC + 0,5·I+D) / EV`, en lugar de `gross_profit_to_ev` (que sobrerrepresentaba empresas con margen bruto alto pero estructura pesada).
2. **Dos penalizaciones multiplicativas nuevas** para frenar las trampas de capital que la valoración sola dejaba pasar:
   - `debt_funded_payout`: penaliza repartir más del `125 %` del FCF en dividendos y recompras cuando la deuda neta supera `1,5×` el beneficio operativo.
   - `chronic_underinvestment`: penaliza `(Capex + I+D) / D&A < 0,70` (se incluyó I+D en el numerador precisamente para evitar falsos positivos en empresas ligeras en capex pero fuertes en I+D como `ADBE`).

**Efecto empírico comprobado:** en los cortes anuales 2021–2024 (con la cautela del sesgo de supervivencia del universo actual), la rentabilidad media del Top-15 pasó del `+11,0 %` (`v1.1.0`) al **`+14,2 %`** (`v2.0.0`), el rebalanceo anual alcanzó `+15,8 %` frente a `+9,3 %` del `SPY`, y las empresas con I+D ≥ 5 % dentro del Top-15 pasaron de `12` a **`29`** (captando en 2022 a `META`, `LRCX`, `KLAC`, `AMAT` y `EXEL`).

---

## 3. Cómo influyó el estudio de casos críticos en el diseño de DEEP (`1.3.0`)

En lugar de diseñar DEEP en abstracto, probamos cada pieza sobre **casos reales con desenlace conocido**:
- **Trampas de valor reales:** `INTC` (2022), `VFC` (2022), `WBA`, `PARA`, `PYPL`.
- **Oportunidades reales castigadas por el mercado:** `META` (desplome nov-2022), `GOOGL` (2022), `DECK`, `ANF`, `FHI`, y empresas sanas de calidad (`V`, `META` 2026).

Cada fracaso o falso positivo detectado en esos casos generó un cambio estructural en DEEP:

### 3.1. Lista de peligro por niveles de gravedad (críticas vs avisos)

En las pruebas iniciales, tanto `META` (2022) como `DECK` (2026) activaban alertas por **frenazo de ingresos** o **aumento de circulante**, igual que `VFC` o `INTC`. El estudio de casos demostró que el frenazo comercial y el circulante son frecuentes en oportunidades temporales y **no discriminan por sí solos una trampa**.

Lo que sí separaba casi limpiamente a las trampas reales eran **6 señales críticas de deterioro estructural**:
1. Margen de **caja de mantenimiento − SBC** hundiéndose frente a 3 años (`≤ −5` pts **y** caída relativa `≥ 20 %`).
2. Deuda neta elevada frente a la **caja de mantenimiento anual** (`> 4×`).
3. Dividendo o devolución al accionista no cubiertos por la caja (`> 1,2×`).
4. ROIC actual deteriorado (`< 10 %`).
5. Margen bruto cayendo frente a 3 años (`≤ −2` pts).
6. Recompras caras o deterioro fuerte de fondo de comercio.

Las demás 9 pruebas (frenazo de ventas, cartera, circulante, reescritura del 10-K, relevos, incumplimiento de guía, peso de SBC, fondo de comercio, infrainversión) quedaron como **`warning`** (avisos informativos de contexto que nunca escalan por sí solos el riesgo de trampa a «alto»).

### 3.2. Fortalezas calibradas (5 pruebas estrictas)

Una primera versión concedía `5/5` fortalezas casi a cualquier empresa que pasase FAST (`DECK 5/5`, `ANF 5/5`). Se endurecieron las 5 fortalezas exigiendo consistencia a 5 años (ROIC mínimo ≥ 14 % y margen operativo estable ≤ 4,5 pts de desviación), balance blindado (deuda neta ≤ 1 año de caja de mantenimiento), crecimiento orgánico limpio (fondo de comercio < 15 %), caja de mantenimiento alta y limpia, y retorno disciplinado cubierto por caja. Resultado: diferenciación real (`VFC 0/5`, `INTC 0/5`, `ANF 2–3/5`, `DECK 3/5`, `FHI 4/5`).

### 3.3. Los tres focos cualitativos y la disrupción

Los números solos no detectaban si la ventaja de una empresa estaba amenazada por una tecnología nueva (ej. IA en `ADBE`) ni si unas ventas aparentemente planas escondían caídas de unidades tapadas con subidas de precio (`ANF`, `VFC`). Por eso la lectura de 10-K/10-Q/8-K y la tesis obligan a evaluar con citas textuales:
- **Concentración** en un producto, marca de moda o patente;
- **Volumen real frente a precio**;
- **Catalizador interno verificable** (y vectores de disrupción explícitos).

### 3.4. Crecimiento a ciegas por 3 vías y crecimiento terminal graduado

Las proyecciones anteriores sufrían dos vicios: (1) extrapolar continuidad sin contraste externo, y (2) usar un crecimiento terminal automático del `2,5 %` o topar varias empresas distintas en el mismo techo (`3,0 %`). Se sustituyó por un módulo genérico (`src/deep/growth.py`):
- **Vía 1 — Abajo arriba (años 1–2):** ritmo actual, guía, cartera y segmentos XBRL (solo si los segmentos cubren ≥ 85 % de los ingresos totales).
- **Vía 2 — Arriba abajo + Curva S del sector cotizado SEC (5 años):** sin TAM inventados de memoria; usa el crecimiento real y la cuota de la empresa dentro de su sector SIC/FF48 cotizado en `companyfacts`.
- **Vía 3 — Histórica (Python puro, 5 años):** mediana y banda P25–P75 de análogos históricos del mismo sector FF48 y fase.
- **A ciegas y mostrando discrepancia:** cada vía se calcula sin ver las otras; la tesis resuelve la discrepancia en `growth_synthesis`, muestra síntomas objetivos de ruptura de tendencia y fija un crecimiento terminal graduado por escenario anclado al sector y los análogos.
- **DCF inverso sensato en contracciones:** cuando el precio descuenta caídas, calcula una tasa anual sostenida a 5 años en lugar de forzar una caída artificial extrema el primer año.

### 3.5. Inversión en expansión y equilibrio en empresas sanas (`META` y `V` vs `INTC`)

Probar DEEP sobre `META` (desplome nov-2022 y ciclo IA nov-2026) y `V` (empresa excelente sin crisis) reveló un punto ciego: usar el FCF bruto tras capex total castigaba igual invertir en centros de datos con alto retorno que perder cuota de mercado. Se corrigió con cuatro reglas quirúrgicas:
- **Separar mantenimiento de expansión** en señales críticas, fortalezas y cálculo de `growth_capex_to_revenue`, `reinvestment_to_ocf` y **`roiic_3y`** (en 2022, `META` tenía `roiic_3y +23,1 %` frente a `−6,6 %` en `INTC`).
- **Guardia de caída relativa (`min_relative_drop: 20 %`)** en la señal crítica de caja, para que `V` bajando del `53 %` al `46,6 %` no salte como trampa.
- **Doble DCF inverso y tope `P95` anclado a caja de mantenimiento** cuando `capex > 1,5×` amortización (permitiendo normalizar el capex de expansión sin que las tasas base bloqueen el escenario normal/alcista).
- **Evaluación condicional `reinvestment_quality`** (solo se activa cuando `capex de expansión ≥ 4 %` de ventas o `reinversión ≥ 50 %` del flujo operativo) y prompts que permiten dejar `reversal_plans` vacío cuando no hay frenazo ni deterioro.

### 3.6. Ficha narrativa de una página y seguimiento en dos capas

- **Ficha narrativa:** las pruebas de lectura mostraron que volcar todas las cifras en la página resumen la hacía farragosa para un lector no financiero. La ficha corta prioriza explicar la historia en español llano (1–2 cifras clave por pregunta, cero jerga, sin repetir la tabla de escenarios), manteniendo el 100 % de la trazabilidad por marcadores de Python y todo el detalle técnico en `detalle/<TICKER>.md` y en los desplegables del HTML.
- **Seguimiento en dos capas (`honey_money deep check`):**
  - Si no hay informes nuevos: actualización rápida solo de precio y rentabilidad implícita (respetando el crecimiento terminal de cada escenario).
  - Si llegan nuevos trimestres: recalcula la **capa 1** (red de seguridad general: 6 señales críticas y 5 fortalezas de la estrategia; 1 nueva crítica en rojo → nivel 2 `debilitada`, 2+ → nivel 3) junto a la **capa 2** específica de cada empresa (invalidación → nivel 4, hitos positivos → `reforzada`, señales de rumbo y desviación del camino proyectado).

---

## 4. Plantilla práctica para diseñar nuevas estrategias (`growth` / `small_cap`)

Al crear la siguiente estrategia (empezando por **`mid_large_compounder` / `growth`**), seguir este orden reutilizando todo el motor sin duplicar código:

1. **Definir en 3 líneas qué busca y cuál es su peligro principal:**
   - En `value_investing`: *calidad consolidada barata vs trampa de valor*.
   - En `growth / compounder`: *crecimiento duradero con alta reinversión a precio razonable vs crecimiento que se agota o inversión que no rinde (ROIIC decreciente)*.
   - En `small_cap`: *asimetría por tamaño y nicho vs iliquidez, riesgo de balance o dependencia de un único cliente/producto*.
2. **Construir primero el `.json` de FAST** (`config/strategies/<id>.json`):
   - Elegir higiene, mandato y pilares coherentes con la tesis de la estrategia (ej. en `growth`, la valoración debe incorporar el crecimiento previsto —por ejemplo rentabilidad implícita mecánica con caja de mantenimiento— para no castigar el crecimiento).
   - Comprobar con `test_every_score_parameter_has_an_effect` que ningún parámetro es decorativo.
   - Ejecutar un informe de sesgos, distribución de saturación por submétrica (`=0` / `=100`) y prueba histórica 2021–2024 frente al índice y frente a `value_investing` (verificar que selecciona empresas distintas y coherentes).
3. **Elegir 4–6 casos de control históricos propios** (mitad aciertos, mitad fracasos típicos de *esa* estrategia; ej. en `growth`: una tecnológica con inversión productiva frente a una de alto crecimiento cuya economía unitaria nunca cuadró o cuyo crecimiento se frenó de golpe).
4. **Escribir el perfil DEEP** (`config/deep_strategies/<id>.json`) sin tocar Python salvo si falta una señal verdaderamente nueva:
   - Adaptar las 10 preguntas (en `growth`, dar mucho más peso a pista de reinversión, ROIIC, economía unitaria y posición de referencia en el sector).
   - Definir su propia lista de peligros por gravedad (`critical` vs `warning`), sus fortalezas calibradas y sus bloques de lectura extra.
   - Activar `growth_triangulation: true` y ajustar `discount_rate` / `terminal_growth_bounds` al perfil de riesgo de la estrategia.
5. **Validar de punta a punta y cerrar con auditoría única** en `docs/audits/<estrategia>.md`:
   - Probar en los casos de control + 2–3 empresas reales del corte actual.
   - Revisar cobertura de variables, etiquetas XBRL faltantes y que ninguna señal pedida salga vacía por error.
