# Estrategia `mid_large` (compounders): diseño, decisiones y diferencias con `value_investing`

Estado: FAST `MID_LARGE_COMPOUNDER 4.2.0` (`config/strategies/mid_large.json`, puertas `85 / 75`, salida por sobreextensión en 2 escalones con reparto base `50 % / 50 %`) y DEEP `2.2.0`
(`config/deep_strategies/mid_large.json`; los prompts son comunes, en `config/deep_prompts/`). La guía general de cómo se
construye una estrategia sigue siendo `docs/strategies/value_investing.md`; este documento explica qué se hizo distinto
aquí y por qué.

---

## 1. Qué busca y cuál es su peligro

- **Qué busca:** empresas medianas y grandes de EE. UU. que aumentan su caja por acción durante muchos años
  reinvirtiendo con rentabilidades altas, con ventaja visible, crecimiento propio y balance sano, a un precio que no
  descuenta todo ese futuro.
- **El motor de compounding:** pista para crecer × retorno de lo que reinvierte × ventaja que protege ese retorno; y dos
  condiciones: financiarlo sin destruir valor por acción y no pagar ya en el precio todo el futuro.
- **Peligro principal («el motor que se gasta»):** se acaba la pista, la competencia obliga a bajar precios, la
  reinversión deja de rendir, el crecimiento se compra o se financia, o el precio ya lo descuenta todo.
- **Diferencia con value:** en value la rentabilidad sale de comprar barata la caja de hoy (peligro: trampa de valor);
  aquí sale de que la caja crezca mientras el precio sigue siendo razonable.

---

## 2. Cambio de método: primero el estudio histórico, después el diseño

En value la prueba histórica llegó al final, con scripts temporales y solo con las empresas que siguen vivas. Aquí el
estudio va **antes** del diseño y es reproducible:

- `federales study growth-persistence [--rebuild]` (`config/studies/growth_persistence.json`, `src/study/`): panel
  point-in-time de `companyfacts.zip`, que incluye las empresas que dejaron de existir (sin sesgo de supervivencia en
  los fundamentales). 15 cohortes anuales (2011–2025) en 4 regímenes de mercado, entrenamiento 2011–2016 y prueba
  2017–2025. Tamaño: capitalización flotante del 10-K frente a 3.600 M$ deflactados por el SPY.
- Las variables candidatas se declaran con el mismo formato que los inputs de FAST, así que una variable que gana pasa
  tal cual al score.
- Con precios (yfinance, solo empresas que cotizan hoy): rentabilidad de cada etiqueta, de cada variable y de carteras
  simuladas (top N con rebalanceo anual) para comparar propuestas de calidad, valoración y filtro.
- `federales study growth-persistence --backtest <estrategias>`: la estrategia completa con el **motor real** de FAST en
  cada fecha (hechos y precios de esa fecha). Sirve para cualquier estrategia y para el registro del motor (Fase 7).

**Qué encontró (y corrigió hipótesis):**

| Hallazgo | Consecuencia en el diseño |
|---|---|
| Los compounders de la etiqueta (ventas ≥ 10 % anual y ROIC final ≥ 12 % sin caer > 2 puntos) baten al SPY una mediana de **+6,4 % anual a 5 años**; «solo crecer» apenas +0,2 % | La etiqueta exige ROIC: crecer sin rentabilidad no tiene prima |
| El crecimiento actual no predice que dure (AUC 0,50 a igual crecimiento) | El crecimiento entra como calidad del crecimiento (por acción, estable, orgánico), no como «cuanto más, mejor» |
| La tendencia del ROIC no añade nada al nivel del ROIC (0,52 a igual ROIC); reinvertir mucho resulta peor (0,35) | Se usa el nivel de ROIC y el ROIIC, no la pendiente |
| Separan de verdad: deuda, ROIC y ROIIC, margen bruto y su estabilidad, ventas por acción, adquisiciones y fondo de comercio, volatilidad del crecimiento | Son los 4 pilares de FAST |
| Crecimiento del sector, tasa base de análogos y cuota apenas separan | Se quedan en DEEP (triangulación), no en el score |
| La calidad sola rinde como el SPY (el mercado ya la paga); con valoración y mucho peso de calidad (a = 0,8–0,9) +3–5 % anual | Combinada Q^0,85 × V^0,15 |

---

## 3. FAST: qué cambia respecto a value

| Pieza | `value_investing 2.2.0` | `mid_large 4.0.0` |
|---|---|---|
| Mandato | Beneficio operativo > 0, caja de mantenimiento − SBC positiva (≥ 80 % de 5 años), no encoger | **Solo** ventas por acción ≥ 8 % anual a 3 años (`revenue_per_share_cagr_3y_or_annual`). **No exige beneficio ni autofinanciación** (decisión del usuario) |
| Pilares | Rentabilidad 32 %, resiliencia 28 %, accionista 20 %, crecimiento 12 %, conversión 8 % | 4 pilares al 25 %: **rentabilidad del capital** (ROIC con pérdidas, ROIIC, margen de caja de mantenimiento), **ventaja** (margen bruto, su estabilidad, beneficio bruto / activos, margen operativo), **calidad del crecimiento** (ventas por acción, volatilidad, adquisiciones, fondo de comercio en el crecimiento) y **balance** (deuda neta / beneficio operativo con pérdidas) |
| Curvas | Fijadas a mano y desaturadas en la auditoría | Calibradas con los percentiles 5/20/40/60/80/95 de la población histórica de la estrategia (0–100 puntos); todas absolutas, sin `peers` |
| Penalizaciones | Integridad, apalancamiento extremo, dilución, pérdida operativa, reparto con deuda, infrainversión (F-score retirado en 2.2.2: el mandato ya lo hacía inerte) | Integridad y dilución extrema (el apalancamiento ya es un pilar; sin castigo a las pérdidas) |
| Valoración | Valor sin crecer al 9 %, beneficio operativo normalizado y caja económica (+50 % I+D, −SBC) | 60 % caja normal del accionista / VE (la de value) + 40 % **rentabilidad implícita mecánica** (la caja del accionista crece al ritmo de las ventas por acción, con tope del 25 %, y se frena al 2,5 % en 10 años). La implícita sola premia demasiado a quien más crece, que revierte |
| Selección | Exponente 0,65, calidad ≥ 70 | Exponente 0,85, calidad ≥ 60; `≥ 80` automático / `75–80` manual / `< 75` bloqueada (FAST 4.1.0, con el umbral de entrada aprobado en el estudio comparativo) |

Métricas nuevas en el catálogo común (`src/financials/metrics.py`): `roic_with_losses_annual`, `nopat_with_losses_annual`
(el ROIC del score deja vacíos los años de pérdidas o sin tipo propio; aquí se usa el tipo legal del 21 %),
`revenue_per_share_cagr_3y_or_annual`, `acquisitions_to_revenue_3y`, `goodwill_share_of_asset_growth_3y`,
`net_debt_to_operating_income_or_loss` (con pérdidas: caja neta = −1, deuda neta = 10) y `owner_earnings_ttm`; agregado
`change_std` (volatilidad del crecimiento) y forma de valoración `implied_return` en `src/scoring/valuation.py`.

**Prueba histórica con el motor real (top 15, rebalanceo anual, 2011–2025):** `mid_large 4.0.0` **+8,7 % anual** frente
al SPY (gana el 93 % de los años; +7,2 % en las cohortes de prueba), `value_investing 2.2.0` +7,5 % y la versión anterior
`mid_large 3.2.0` −1,1 %. El nivel está inflado por el sesgo de supervivencia (solo cotizan hoy las que tienen precio);
la comparación entre versiones es la fiable. Solape medio con value: 4–5 de 15 empresas por año.

---

## 4. DEEP: qué cambia respecto a value

| Pieza | `value_investing 1.3.0` | `mid_large 2.1.0` |
|---|---|---|
| Pregunta central | ¿Seguirá siendo buena y hay margen de seguridad, o es una trampa? | ¿Puede seguir creciendo años sin que baje el retorno de lo que reinvierte, qué podría gastarlo y el precio deja ganar? |
| Tasa de descuento | 9 % | **10 %** (comparable a una cartera tipo NASDAQ) |
| 10 preguntas | Negocio · ¿Es buena? · ¿Está barata? · ¿Por qué está barata? · ¿Seguirá siendo buena? · Dirección · ¿Cuánto puedo perder? · ¿Cuánto puedo ganar? · ¿Cómo sabré que me equivoco? · Alternativas | Negocio y **de dónde sale su crecimiento** · **¿Rinde lo que reinvierte?** · **¿Puede defender precios y márgenes?** · **¿Cuánta pista le queda?** · **¿Crece por sí misma y para el accionista?** · **¿Qué puede gastar el motor?** · Dirección y asignación de capital · **¿Qué crecimiento descuenta el precio y es creíble?** · Ganancia y pérdida (escenarios) · ¿Cómo sabré a tiempo que el motor se gasta? |
| Señales críticas | 6: caja hundiéndose, deuda / caja, reparto no cubierto, ROIC bajo, margen bruto cayendo, mala asignación | 7: **reinversión que no rinde** (ROIIC < 10 %, roja solo si además el ROIC < 15 % y reinvierte mucho), **margen bruto cayendo mientras crece**, deuda / beneficio operativo (con pérdidas), **crecimiento comprado**, **dilución con causa** (roja solo si hay SBC ≥ 25 % del FCF o compras), **frenazo estructural** (por debajo de su industria o de su historia, con la cartera por detrás; nunca si vuelve a acelerar) y **expectativas exigentes** (el crecimiento que descuenta el precio al 10 % por encima del percentil 95 de las comparables) |
| Niveles de riesgo | bajo ≤ 1, moderado ≤ 3, alto (2 × rojas + ámbar) | bajo ≤ 1, **moderado ≤ 4**, alto ≥ 5 |
| Fortalezas | ROIC sostenido, balance blindado, crecimiento orgánico, caja limpia, retorno disciplinado | Motor rentable (ROIC y ROIIC ≥ 15 %), crecimiento propio por acción, la ventaja aguanta al crecer, se financia solo con balance sano, demanda visible (cartera ≥ ventas) |
| Tesis obligatoria | Poder de precios, focos value, síntesis del crecimiento, calidad de la inversión | **Motor del crecimiento**, poder de precios, **retorno de la reinversión**, calidad de la inversión, **pista**, síntesis del crecimiento y **formas de desgaste** |
| Escenarios | Año 1 + frenada con vida media hacia el terminal | Igual, más **recuperación** (`recovery_growth`): el año 1 puede ser un bache o un pico y desde el año 2 el negocio vuelve a otro ritmo, que se frena con la vida media. **El bajista y el alcista son extremos plausibles** (declive prolongado con el múltiplo a la baja frente a recuperación completa del motor) |
| Color de las preguntas | El peor de sus señales | Las preguntas del motor solo se colorean con señales críticas (`critical_only`): un aviso es contexto |

Piezas genéricas nuevas del motor DEEP (sirven a cualquier estrategia, sin nombres en Python): rojo condicionado en la
lista de peligros (`red_requires`), señales del catálogo de FAST pedidas por el perfil (`catalog_signals`), señales
derivadas `structural_slowdown` y `expectations_percentile`, bloque genérico `thesis_field:<clave>` para los campos
obligatorios de la tesis, `critical_only` en el color de las preguntas y la recuperación de los escenarios
(`scenarios.recovery`).

---

## 5. Casos de control

Capa determinista (FAST + señales + fortalezas, sin LLM), con lo que se sabía en cada fecha, y resultado posterior:

| Caso | Tipo | ¿Llega a DEEP? | Riesgo · fortalezas | Después (frente al SPY, anual) |
|---|---|---|---|---|
| META 2022-11 | susto pasajero | sí, **nº 1 de FAST** | bajo · 5/5 | +35 % |
| FTNT 2018-06 | éxito | sí | bajo · 4/5 | +31 % |
| CPRT 2016-06 | éxito | sí | bajo · 3/5 | +23 % |
| MSFT 2015-06 | éxito (transición a la nube) | sí | moderado · 1/5 | +28 % |
| NFLX 2022-06 | susto pasajero | no (calidad 53) | moderado · 3/5 | +15 % |
| ISRG 2016-06 | éxito | no (crecía < 8 % ese año) | moderado · 1/5 | +16 % |
| ZM 2021-06 | ya descontado | no (dilución extrema) | moderado · 1/5 | −39 % |
| BHC (Valeant) 2015-06 | deuda y compras | no | alto · 1/5 | −50 % |
| TDOC 2021-03 | deuda y compras | no | alto · 1/5 | −62 % |
| UAA 2016-06 | competencia | no | moderado · 1/5 | −30 % |
| DOCU 2021-06 | competencia / pico covid | no | bajo · 1/5 | −44 % |
| NKE 2021-06 | ya descontado | no (crecía < 8 %) | moderado · 1/5 | −35 % |
| EL 2021-06 | ya descontado | no (crecía < 8 %) | alto · 1/5 | −37 % |

Ningún fracaso combina riesgo bajo con ≥ 3 fortalezas, y FAST deja fuera a todos los fracasos. Lo que se pierde: ISRG
2016 y NFLX 2022 (coste del filtro).

**DEEP completo** (base de control `data/deep/control_mid_large/control.db`, fichas en `data/deep/control_*_mid-large/`):

- **META 2022-11:** riesgo bajo, 5/5, frenazo «temporal», el precio descontaba una caída de ingresos con la inversión
  normalizada (percentil 6). Con la recuperación, rentabilidad ponderada **12,2 %** frente al 10 % exigido (sin ella,
  10,1 %: el modelo antiguo no podía representar un bache seguido de recuperación).
- **ZM 2021-06** (analizada aunque FAST la bloquea): el precio exigía crecer un 38,5 % anual cinco años (percentil 95);
  **ni el escenario alcista** (vuelta al 25 %) llega al precio y la rentabilidad ponderada queda en torno al 4 %.

---

## 6. Correcciones fuera de la estrategia hechas en esta fase

- **Desdoblamientos sin etiqueta XBRL** (`src/screening/split_normalizer.py`): la vía que los deduce de las
  reexpresiones juntaba todos los saltos de una empresa en uno solo y solo se ejecutaba si no había ninguno etiquetado.
  Ahora separa cada cambio de base por la fecha en que los informes cambiaron (el último informe en la base antigua),
  se ejecuta siempre y, cuando coincide con uno etiquetado, corrige su fecha si la etiqueta lleva el día del anuncio
  (MNST 2026). Afectaba a la dilución, las acciones por clase y la capitalización (CPRT, UAA, MNST, CRVL…).
  `config/financial_data.json` → versión 8. En value cambian 6 de 636 empresas (CRVL, calidad 52 → 83) y el top 15 no
  cambia. Es un **arreglo provisional**: el problema, sus límites y el arreglo definitivo (con las decisiones pendientes) están
  en `docs/financials/desdoblamientos.md` (roadmap 6.0c).
- `capital.signals` fallaba con menos años de adquisiciones que su ventana; `run.py` usaba `settings` sin importarlo
  (DEEP no podía leer la instantánea de mercado de una ejecución FAST); la cabecera de la ficha mostraba «puesto None»
  para empresas en seguimiento; la skill `deep-llm` fijaba la pregunta del frenazo en la 5.

---

## 7. Decisiones del usuario (registro)

Tamaño ≥ 3.600 M$; no exigir autofinanciación, buscar ROIC alto y sostenido; los compradores en serie pueden entrar
(se penaliza el crecimiento comprado en la calidad y en DEEP); umbrales 90/80 y selección manual entre 80 y 90 (sustituidos en FAST 4.1.0 por 80 automático / 75 manual, según el estudio comparativo); calidad
mínima 60; tasa de descuento de DEEP del 10 %; las 10 preguntas; frenazo crítico solo si es estructural; las cuatro
correcciones de la capa determinista (C1 condicionada al ROIC, dilución con causa, segunda vía del frenazo, señal de
expectativas); recuperación en los escenarios y extremos plausibles.

## 8. Pendiente

- Activar la recuperación de escenarios también en value (roadmap 6.0b).
- Arreglo definitivo de los desdoblamientos (roadmap 6.0c).
- Rehacer las fichas de `mid_large` del corte actual con el perfil 2.1.0 (las del perfil 1.0 se han borrado de la base de datos y de `data/deep/`).
- Auditoría de cierre de la Fase 6 junto con `small_cap` y las probabilidades por empresa.
