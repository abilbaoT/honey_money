# Estrategia `small_cap` (asimetría): diseño, decisiones y diferencias con `value_investing` y `mid_large`

Estado: FAST `SMALL_CAP_ASYMMETRY 4.4.3` (`config/strategies/small_cap.json`, puertas `85 / 75`, veto de entrada S3 y salida por sobreextensión en 2 escalones con reparto base `60 % / 40 %`) y DEEP `2.2.0`
(`config/deep_strategies/small_cap.json`; los prompts son comunes, en `config/deep_prompts/`). La guía
metodológica general sigue siendo `docs/strategies/value_investing.md` y el flujo de estudio histórico previo sigue el
patrón de `docs/strategies/mid_large_compounder.md`.

---

## 1. Qué busca y cuál es su peligro

- **Qué busca:** empresas pequeñas y **micro caps** de EE. UU. (`50–4.400 M$`) en posición de crecer fuerte y ganar
  escala operativa en un horizonte de **2–4 años**, maximizando la **asimetría riesgo/beneficio** (escenario alcista
  frente a bajista). A diferencia de `value_investing` y `mid_large`, **no exige que la empresa sea ya madura ni
  rentable hoy**: admite compañías prerrentables cerca del punto de equilibrio (sobre todo con fuerte I+D) si tienen
  colchón financiero y disciplina de dilución.
- **Peligro principal («crecimiento frágil o ilusión de escala»):** la empresa crece rápido hoy, pero el crecimiento no
  se sostiene ni se convierte en caja por acción (pico puntual o moda, dependencia de pocos clientes/productos/proveedores,
  economía unitaria que no mejora al escalar, dilución o deuda que devoran al accionista, o un precio que ya exige el
  escenario perfecto dejando mala asimetría).
- **Ejecución técnica (media móvil de 40 semanas):** diferida expresamente por el usuario hasta evaluar las tres
  estrategias juntas en la Fase 7 (`docs/study/comparativa_estrategias.md`).

---

## 2. Estudio histórico reproducible previo (`federales study small-cap-asymmetry`)

- Configuración: `config/studies/small_cap_asymmetry.json` (`src/study/`). Panel *point-in-time* sobre
  `companyfacts.zip` (empresas vivas y desaparecidas, sin sesgo de supervivencia en fundamentales), **14 cohortes
  anuales (`2012–2025`)** —se excluye 2011 porque las *non-accelerated filers* no presentaron XBRL hasta mediados de
  2011— y horizontes de 1, 2 y 3 años. Tamaño: capitalización flotante `50–4.400 M$` deflactada por `SPY`. Benchmark
  secundario: **`IWM`** (Russell 2000).
- Universo: **20.491 observaciones** (`8.496` en la población principal que ya crece ≥ 10 %, `3.140` empresas
  distintas). Entrenamiento `2012–2017`, prueba `2018–2025`.
- **Corrección de splits entre cohortes (`src/study/panel.py`):** al calcular `h{y}_shares_cagr` y
  `h{y}_rev_per_share_cagr` se ajustan las acciones de `t0` con `sec_events(cik, cut)` del registro único
  (`data/corporate_actions/splits.json`), evitando que splits o contrasplits entre `t0` y `t0 + años` distorsionen las
  etiquetas de dilución y crecimiento por acción.

**Hallazgos clave que guiaron el diseño:**

| Hallazgo | Consecuencia en el diseño |
|---|---|
| Las biotecnológicas clínicas (`SIC 2834/2835/2836`) con pagos puntuales por hitos > 10 M$ esquivaban la exclusión `BIOTECH` (`< 10 M$`), introduciendo 1.937 filas muy ruidosas (−25,6 %/año de exceso mediano a 3a) | Nueva regla declarativa `hygiene.exclude_sic_when` en `small_cap.json` que excluye `2834/2835/2836` cuando tienen pérdidas operativas, volatilidad de crecimiento > 50 % o picos > 150 % YoY |
| Reconocer el 100 % de la I+D (restando siempre SBC) separa negocios escalables en fase de inversión de negocios estructuralmente malos y equilibra entrenamiento y prueba | Nuevas métricas de catálogo `pre_rnd_operating_margin_ttm`, `pre_rnd_maintenance_fcf_ttm` y `pre_rnd_maintenance_fcf_to_ev` |
| En el pilar de inflexión, curvas sin techo hacían que empresas maduras de margen altísimo desplazaran a escaladores cerca del *breakeven* | Curvas con techo en `inflection` (`pre_rnd_operating_margin_ttm` y `maintenance_fcf_margin`) |
| Servicios sin COGS ni I+D (`TWFG`, `AGX`) quedaban penalizados en economía unitaria (`25–26` pts) | Se añade `asset_turnover` (15 %, cobertura 99 %) y suelo de 45 pts en `rnd_intensity = 0 %` |
| La dilución y la SBC excesiva son los principales destructores de valor en small/micro caps | Límite de dilución `≤ 6 %` YoY en mandato y `sbc_to_gross_profit_ttm` (válida también en prerrentables) |

---

## 3. FAST (`SMALL_CAP_ASYMMETRY 4.0.0`)

- **Universo e higiene:** EE. UU., `50–4.400 M$` (incluye micro caps). Excluye `REIT`, `SPAC`, `FUND`, `NO_COMMON`,
  `BANK`, `INSURANCE`, `BIOTECH`, `COMMODITY`, `CYCLICAL`, más `exclude_sic_when` para `SIC 2834/2835/2836` en pérdidas
  o con volatilidad/picos extremos de ingresos.
- **Mandato económico (abierto a prerrentables):** ingresos TTM `≥ 5 M$`, crecimiento interanual `≥ 12 %`, dilución
  `diluted_shares_growth_yoy ≤ 6 %`, `operating_margin_ttm ≥ −20 %` **o** `maintenance_fcf_margin ≥ −15 %`; solvencia:
  `deuda neta / EBIT ≤ 4×` si es rentable, o `deuda neta ≤ 0`, `cash_runway_months ≥ 18` meses o `fcf_ttm ≥ 0` (no quema caja) si tiene pérdidas (4.4.3).
- **Calidad (4 pilares):** `growth_quality` (**28 %**), `inflection` (**22 %**, curvas con techo), `unit_economics`
  (**25 %**, incluye `asset_turnover` y suelo 45 en `rnd_intensity`), `discipline` (**25 %**: dilución en serie,
  `sbc_to_gross_profit_ttm`, `net_cash_to_assets`, cambio de `current_ratio`).
- **Valoración (`Q^0,75 × V^0,25`):** `50 %` `pre_rnd_maintenance_fcf_to_ev` + `50 %` `implied_return` sobre
  `pre_rnd_maintenance_fcf_ttm` (100 % I+D reconocido, −SBC; `fade_years: 7`, `max_growth: 0,30`,
  `terminal_growth: 0,025`).
- **Puerta FAST → DEEP:** `≥ 80` automático / `75–80` manual / `< 75` bloqueada desde FAST `4.2.0`, con el umbral de
  entrada aprobado en el estudio comparativo (`config/studies/strategy_comparison.json`, `combined ≥ 80`).
- **Métricas nuevas añadidas al catálogo común (`src/financials/metrics.py`):** `pre_rnd_operating_margin_ttm`,
  `pre_rnd_maintenance_fcf_ttm`, `pre_rnd_maintenance_fcf_to_ev`, `sbc_to_gross_profit_ttm`, `net_cash_to_assets`,
  `revenue_growth_volatility`.
- **Prueba histórica con el motor real (`2012–2025`, top 15, rebalanceo anual, con registro único de splits):**
  **19,6 % CAGR** (**+4,7 %** anual vs `SPY`, 64 % de años ganados; frente a `IWM` +8,2 % anual).
  - *Solape en el corte `2026-11-22` (`1.173` universo → `145` supervivientes):* `0` en Top-20 con `mid_large`, `1`
    (`FHI`) con `value_investing`.

*(Con la reconstrucción bajo el registro único de splits, `growth_persistence/backtest.md` 2011–2025 queda en:
`MID_LARGE_COMPOUNDER 4.0.0` **22,2 %** / +8,0 % vs `SPY`, y `VALUE_INVESTING 2.2.0` **23,7 %** / +9,5 % vs `SPY`.)*

---

## 4. DEEP (`SMALL_CAP_ASYMMETRY 2.0.0`)

- **Tasa de descuento:** **11 %** (`+1 pt` sobre `mid_large`, `+2 pts` sobre `value_investing`).
- **Métricas protagonistas:** `weighted_return` **y `asymmetry`** (mostradas en cabecera Markdown, pastilla HTML y
  columna del índice HTML cuando `asymmetry` figura en `primary_metrics`, sin nombres de estrategia en Python).
- **Escenarios (`recovery: true`, `growth_triangulation: true`, `smell_test: true`, `terminal_growth` entre `−3 %` y `+4 %`):**
  extremos plausibles honestos para medir asimetría real (bajista = la escala no cuaja, caídas plausibles de −35 % a
  −65 %; alcista = apalancamiento operativo convergiendo hacia el margen pre-I+D o cuartil alto comparable).
- **DCF inverso para prerrentables (`reverse_dcf_implied_margin`):** mejora genérica del motor DEEP
  (`src/deep/valuation.py`, `src/deep/run.py`, `src/deep/report.py`, `src/deep/write.py`). Cuando el margen `FCF − SBC`
  de partida es `≤ 0`, Python resuelve por bisección qué **margen `FCF − SBC` en el año 5** descuenta el precio actual
  partiendo del margen real negativo y creciendo al ritmo de referencia (`run_rate` con vida media estándar de 4 años),
  y lo contrasta con `pre_rnd_operating_margin_ttm`.
- **10 preguntas propias:** (1) Negocio y repetibilidad del crecimiento · (2) Economía unitaria y palanca operativa ·
  (3) Fortaleza financiera y dilución · (4) Hueco para multiplicarse en 2–4 años · (5) Fragilidades propias de empresa
  pequeña · (6) Dirección, piel en el juego (`insider_ownership_share`) y guías · (7) Qué descuenta el precio y
  catalizadores a 1–3 años · (8) Caída en el escenario bajista · (9) ¿Compensa la asimetría? · (10) Hitos tempranos,
  invalidación y alternativas.
- **Lista de peligro por gravedad (`bajo ≤ 1`, `moderado ≤ 4`, `alto ≥ 5`, con `2 × rojas + ámbar`):**
  - *Críticas:* `dilution` (> 6 % rojo / > 3 % ámbar), `sbc_heavy` sobre beneficio bruto (> 20 % / > 12 %),
    `debt_burden` (`net_debt_to_operating_income_or_loss` > 3,5× / > 2×), `cash_runway_short` (< 18 / < 30 meses, solo
    cuando quema caja), `gross_margin_falling` (< −3 / < −1,5 pts si crece), `bought_growth` (> 35 % / > 15 %),
    `structural_slowdown` (> 1,5 / > 0,5) y `demanding_expectations` (> p95 / > p85).
  - *Avisos de contexto (9):* desaceleración trimestral, cartera/ingresos diferidos, capital circulante, concentración de
    clientes (máx. ámbar), fondo de comercio (máx. ámbar), reescritura 1A (máx. ámbar), relevo CEO/CFO o auditor, guía
    incumplida y mala asignación de capital.
- **5 fortalezas calibradas (compatibles con prerrentables y con `DEEP --no-llm`):**
  1. *Economía unitaria sana:* margen bruto `≥ 40 %` (o beneficio bruto/activos `≥ 35 %`) y `gross_margin_vs_3y ≥ −1 pt`.
  2. *Inflexión / motor subyacente rentable:* `pre_rnd_operating_margin_ttm ≥ 12 %` y margen operativo mejorando o `≥ 10 %`.
  3. *Crecimiento propio por acción:* ventas/acción `≥ 12 %` (3a), adquisiciones `≤ 15 %` de ventas y dilución `≤ 3 %`.
  4. *Balance con colchón:* caja neta `≥ 5 %` de activos, o deuda neta `≤ 1×` EBIT con caja de mantenimiento positiva.
  5. *Alineación o demanda visible:* `insider_ownership_share ≥ 5 %`, compras netas `≥ 100 k$` o cartera `≥` ventas.
- **Campos obligatorios de tesis:** `growth_engine`, `unit_economics_scale`, `runway`, `growth_synthesis`,
  `fragility_checks`, `catalysts` (+ `reinvestment_quality` condicional).

---

## 5. Casos de control históricos y verificación en vivo (capa determinista)

Los 8 casos históricos reales extraídos del panel (`companyfacts.zip` *point-in-time* + precios de la fecha):

| Caso | Tipo | FAST 4.0.0 | Riesgo · Rojas/Ámbar cr. · Fort. | Margen partida | DCF inverso / `m5` | 3a/año (vs `IWM`) |
|---|---|---|---|---:|---|---:|
| `APPS` 2018-06 | Éxito (inflexión micro) | **PASS** | **bajo** · 0/1 · 1/5 | +2,9 % | `g = +30,0 %` | **+269 %** (+256 %) |
| `JYNT` 2018-06 | Éxito (inflexión micro) | **PASS** | moderado · 0/2 · **3/5** | +0,4 % | `g = +103,8 %` | **+117 %** (+104 %) |
| `CELH` 2020-06 | Éxito (breakeven micro) | OUT (dilución +21 %) | moderado · 1/1 · 2/5 | n/d | n/d | **+133 %** (+122 %) |
| `IESC` 2022-06 | Éxito (escalador small) | **PASS** | moderado · 1/1 · 1/5 | **−2,3 %** | **`m5 = +3,3 %`** | **+114 %** (+104 %) |
| `PRPL` 2021-06 | Fracaso (pico + dilución) | **OUT** (emisión masiva) | moderado · 1/0 · 3/5 | n/d | n/d | **−66 %** (−63 %) |
| `GRWG` 2021-06 | Fracaso (boom + compras) | **OUT** (tamaño + dil. 41 %) | moderado · 1/1 · 1/5 | **−19,1 %** | **`m5 = +16,6 %`** | **−65 %** (−62 %) |
| `UPLD` 2021-06 | Fracaso (roll-up deuda) | **OUT** (dilución + deuda) | **alto** · **4/1** · **0/5** | +0,7 % | `g = +101,6 %` | **−61 %** (−58 %) |
| `PRTS` 2021-06 | Fracaso (sin ventaja) | **OUT** (dilución +7 %) | moderado · **2/0** · 3/5 | **−7,8 %** | **`m5 = +15,1 %`** | **−63 %** (−61 %) |

- **Separación:** FAST deja fuera **4/4 fracasos** y deja pasar **3/4 éxitos** (`CELH` queda fuera por su ampliación
  previa del +21 %, coste asumido del filtro de dilución ≤ 6 %). En DEEP, los **4 fracasos** disparan al menos 1 roja
  crítica (`UPLD` 4, `PRTS` 2); el nuevo `reverse_dcf_implied_margin` distingue al instante un escalador barato
  (`IESC`: exige solo **`m5 = +3,3 %`**) de burbujas en pérdidas (`GRWG`: **`+16,6 %`**, `PRTS`: **`+15,1 %`**).
- **Con 4.4.3 (revisión de 2026-12-18; la columna FAST 4.0.0 indica si pasa el mandato, no si llega a DEEP):**
  `APPS 2018` queda fuera del mandato por el filtro de picos de ventas añadido en 4.1.0: sus ventas TTM crecían un
  +86 %, 6,3 veces su ritmo sostenido de 3 años por acción, y la regla toma esa aceleración real por un pico.
  `JYNT` e `IESC` siguen pasando el mandato, pero su combinada en el panel del estudio (34 y 44) queda muy lejos de la
  zona manual (75); con la puerta de 4.0.0 (manual ≥ 80) tampoco habrían entrado. `CELH` sigue fuera por dilución.
  Los 4 fracasos siguen fuera por dilución, como en 4.0.0: el filtro de picos no elimina ninguno más (a `PRPL` solo le
  añade un segundo motivo). Con la solvencia de 4.4.3 (en pérdidas, vale no quemar caja), `UPLD` (deuda neta 334 M$,
  caja libre positiva) ya supera la solvencia y queda fuera solo por su dilución del +15 %.
- **Corte vivo `2026-11-22` (Top 15 + prerrentables):** 14 de los 15 primeros de FAST superan la puerta mecánica de
  `DEEP --no-llm` (ejemplos: `EVER` bajo 5/5, `PDEX` bajo 4/5, `CODA`/`ACAD`/`AGX`/`FHI` bajo 3/5, `FRSH` moderado 4/5,
  `TWFG` bajo 2/5). En prerrentables, `reverse_dcf_implied_margin` contrasta directamente lo que exige el precio con el
  margen antes de I+D (`NXDR`: `m5 = +11,7 %` vs `pre-I+D +34,0 %`; `CERS`: `+23,7 %` vs `+22,5 %`; `AMBA`: `+49,1 %`
  vs `+39,8 %`; `KRMD`: `+31,7 %` vs `+9,1 %`; `SRI`: 2 rojas críticas y 0/5 fortalezas).
- **Matices anotados para calibración futura (no modificados sin aprobación):** en `IESC 2022-06` (rentable
  operativamente, `+3,6 %`), un drenaje puntual de circulante dejó `cash_runway_short` en rojo (`2,2` meses); en `HRMY`
  (`2026-11-22`), `gross_margin_falling` (`−5 pts`) salta en rojo sobre un margen bruto muy elevado (~80 %, sin guardia
  relativa como la de `value_investing`).

---

## 6. Pendiente

- Ejecutar análisis DEEP completos con LLM (`deep-llm`) sobre 2 casos de control (`APPS 2018` / `IESC 2022` y
  `UPLD 2021` / `PRTS 2021`) y las candidatas elegidas del corte actual (`HRMY`, `CODA`, `TWFG`, `CERS`/`NXDR`).
- Umbral de entrada calibrado en el estudio comparativo de la Fase 7 (`combined ≥ 80`, ya en FAST `4.2.0`). La regla
  de salida aprobada en el estudio (calidad/mandato + valoración `vProf < 50` y cierre bajo la media de 40 semanas) y el
  veto de entrada con 0 rojas en `bought_growth`, `gross_margin_falling` y `structural_slowdown` aún no se aplican en
  la cadena diaria (seguimiento, técnico y cartera).
- Auditoría de cierre de la Fase 6 (`docs/audits/fase6_estrategias.md`) tras completar las probabilidades por empresa
  (6.2).
