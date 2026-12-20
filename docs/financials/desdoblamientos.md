# Desdoblamientos de acciones en la extracción: problema, arreglo provisional y arreglo definitivo

Estado: **arreglo definitivo implementado** (`src/financials/splits.py`, `src/fetch/splits.py`,
`data/corporate_actions/splits.json`, `config/financial_data.json` v9; `src/screening/split_normalizer.py` eliminado).
Este documento describe el problema, el parche provisional anterior, las decisiones aprobadas y la solución definitiva.

---

## 1. El problema

### Qué se ve

Las series de acciones de algunas empresas mezclan bases distintas: unos ejercicios antes de un desdoblamiento y otros
después. Ejemplo real, Copart (CPRT) con corte 2017-06-30, acciones diluidas medias anuales según la extracción:

| Ejercicio | 2011 | 2013 | 2014 | 2015 | 2016 |
|---|---:|---:|---:|---:|---:|
| Antes del arreglo (millones) | 153 | **260** | 131 | **263** | 122 |
| Después del arreglo | 307 | 260 | 262 | 263 | 244 |

Lo mismo en Under Armour (dividendo en acciones de clase C de 2016), Monster (anuncio en julio de 2026 y cambio
efectivo en agosto) y, en menor medida, cualquier empresa con desdoblamientos anteriores a ~2020.

### Por qué importa

Todo lo que se calcula **por acción** o con el **número de acciones** hereda el error:

- **FAST:** dilución (penalización `extreme_dilution` y métricas de calidad), crecimiento de ventas y de FCF por acción,
  capitalización cuando cae al respaldo de las acciones diluidas, y por tanto la valoración. Caso medido: CRVL tenía
  calidad 52 en value por una dilución ficticia; con el arreglo, 83.
- **DEEP:** `share_count_change` (dilución), recompras netas, BPA y PER de los escenarios, señal de dilución de la lista
  de peligros.
- **Estudio histórico y backtests:** el panel usa la misma extracción.

### Causa

La extracción (`src/financials/facts.py`) recibe las acciones de cada periodo tal como se presentaron, en la base de
acciones vigente el día de cada informe. Para llevarlas todas a la base de la fecha de corte necesita conocer los
desdoblamientos con su **fecha efectiva** y su **proporción**. `split_normalizer.discover_split_events` los obtenía de
dos sitios:

1. **Etiquetas XBRL de proporción** (`StockholdersEquityNoteStockSplitConversionRatio[1]`). Fiables, pero muchas empresas
   no las usan, sobre todo antes de ~2020 (CPRT solo las tiene desde 2022), y la fecha que llevan a menudo es la del
   **anuncio o aprobación**, no la del cambio efectivo (Monster: 2026-07-08 frente a un 10-Q del 2026-08-07 aún en la
   base antigua).
2. **Deducción a partir de las reexpresiones** (un periodo publicado otra vez, en un informe posterior, con sus acciones
   multiplicadas por una proporción redonda). Esta vía tenía dos defectos:
   - juntaba **todos** los saltos de la empresa en un único desdoblamiento con una fecha arbitraria (CPRT: uno «de 2016»
     que mezclaba los de 2012 y 2017);
   - solo se ejecutaba si **no había ningún** desdoblamiento etiquetado, así que con datos actuales las etiquetas de
     2022–2023 de CPRT impedían ver los de 2012 y 2017.

El fondo del problema es que **la extracción adivina los desdoblamientos a partir de los mismos datos que tiene que
corregir**, sin una fuente independiente de eventos corporativos.

---

## 2. El arreglo provisional (lo que hay ahora)

En `src/screening/split_normalizer.py`:

- **Un evento por cada cambio de base.** Los saltos (periodo reexpresado × proporción redonda: 2, 3, 4, 5, 10, 1,5,
  0,5, 0,2, 0,1) se agrupan por proporción y por la fecha del informe que reexpresa (ventana de 200 días).
- **Fecha efectiva** = el día siguiente al último informe todavía en la base antigua. Se toma del último par de
  informes consecutivos cuyo periodo más reciente salta en la proporción; si no lo hay, del informe anterior a la
  primera reexpresión.
- **Exigencia:** dos periodos reexpresados, o uno solo si lo confirma ese salto entre informes consecutivos.
- **Siempre se ejecuta**, y se combina con las etiquetas: cerca de un desdoblamiento etiquetado (400 días) no se añade
  otro deducido (así no aparecen «desdoblamientos» que son la suma de dos reales); solo se corrige la fecha del
  etiquetado si los informes muestran que el cambio fue hasta 120 días después (anuncio frente a cambio efectivo).
- `config/financial_data.json` sube a la versión 8 para invalidar la caché de extracción.

Comprobado con CPRT (2012, 2017, 2022, 2023), MNST (2011, 2016, 2023, 2026), NVDA (2021, 2024), AAPL (2014, 2020) y
UAA (2012, 2014, 2016). Tests de `tests/unit/test_split_normalization.py`, `tests/financials` y `tests/screening` en
verde; en value cambian 6 de 636 empresas y el top 15 no cambia.

**Parches relacionados que dependen de esto:**

- En DEEP `mid_large`, la señal crítica de dilución solo puede ponerse en rojo con una causa económica (SBC ≥ 25 % del
  FCF o adquisiciones ≥ 10 % de las ventas: `red_requires` en `config/deep_strategies/mid_large.json`). Se añadió porque
  la dilución daba rojos falsos por desdoblamientos.
- Las salidas a bolsa siguen dando saltos de acciones que no son desdoblamientos (Zoom: +56 % anual en 3 años por la
  conversión de preferentes). Hoy no se distinguen.

**Por qué es un parche:**

- Sigue siendo una deducción con umbrales elegidos a mano (3 %, 5 %, 120, 200 y 400 días, proporciones «redondas»).
- No distingue un desdoblamiento de una reexpresión por otra causa (dividendos en acciones de otra clase, cambios en el
  método de cálculo, errores de etiquetado) salvo por la proporción.
- Una empresa que hace un desdoblamiento y no reexpresa los comparativos en el periodo visible a la fecha de corte
  queda sin ajustar.
- La fecha efectiva es aproximada (día después del último informe en base antigua), no la real.
- La cartera (Fase 3) ya guarda desdoblamientos de Yahoo en la tabla `corporate_split`, y esa fuente no se cruza con la
  extracción: hay **dos verdades** sobre el mismo hecho.

---

## 3. Cómo arreglarlo de forma definitiva

### 3.1. Principio

Separar **qué desdoblamientos hubo** (un registro de eventos corporativos, con fuente y fecha efectiva) de **cómo se
ajustan las acciones** (una regla mecánica sencilla). La extracción no debería adivinar eventos a partir de los datos
que corrige.

**Regla de ajuste propuesta** (más simple que la actual): un dato presentado el día F está en la base vigente ese día;
para llevarlo a la base del corte se multiplica por todos los desdoblamientos con fecha efectiva en (F, corte]. Las
normas contables obligan a reexpresar los comparativos de los informes publicados después del desdoblamiento (también si
ocurre entre el cierre del periodo y la publicación), así que con fechas efectivas correctas esta regla no necesita
detectar si un dato «ya está reexpresado».

### 3.2. Qué hay que consultar

| Fuente | Qué aporta | Limitaciones |
|---|---|---|
| Etiquetas XBRL de proporción (`companyfacts.zip`) | Proporción declarada por la empresa | Poco usadas antes de ~2020; la fecha puede ser la del anuncio |
| Historial de desdoblamientos de Yahoo (`Stock Splits` en `yfinance`, ya lo usan `src/fetch/market_data.py`, `src/study/prices.py` y la cartera en `corporate_split`) | Fecha efectiva de mercado (ex-date) y proporción exactas | Solo valores que cotizan hoy (no las empresas desaparecidas del estudio histórico); a veces registra también dividendos en acciones |
| 8-K de la SEC (apartados 5.03 —cambio de estatutos— y 8.01) y texto de 10-K/10-Q («stock split», «stock dividend») | Confirmación documental, fecha de aprobación y de distribución | Requiere lectura (texto libre); el LLM solo podría proponer, con cita |
| Reexpresiones de los comparativos (lo que usa hoy el parche) | Funciona para cualquier empresa, también las desaparecidas | Es una deducción; sirve mejor como **comprobación** que como fuente |
| (Opcional) Bolsas o proveedores de eventos corporativos | Fuente externa adicional | Fuera del principio de herramienta gratuita, salvo fuentes públicas |

### 3.3. Decisiones que hay que tomar (del usuario)

1. **Fuente de verdad y precedencia.** Propuesta: Yahoo para la fecha efectiva y la proporción de las empresas que
   cotizan; etiquetas XBRL para confirmar la proporción; deducción por reexpresiones solo para las empresas sin historial
   de mercado (desaparecidas) y como comprobación cruzada del resto. Hay que decidir qué hacer cuando discrepan (por
   ejemplo: bloquear la empresa en `DATA_QUALITY`, avisar en `honey_money health` o elegir una fuente).
2. **Un único registro para todo el proyecto.** Que FAST, DEEP, el estudio y la cartera lean la misma tabla de eventos
   (por ejemplo, un fichero producido por `honey_money fetch splits` o la tabla `corporate_split` ampliada con la fuente).
   Implica decidir si la cartera pasa a usar ese registro.
3. **Qué cuenta como desdoblamiento.** Contrasplits (proporción < 1), dividendos en acciones de otra clase (Under Armour,
   Alphabet 2014), dividendos en acciones pequeños (5 %), escisiones (no son desdoblamientos: cambian el negocio), y
   conversión de preferentes en salidas a bolsa (no es un desdoblamiento, pero rompe las series de acciones de los años
   anteriores).
4. **Punto en el tiempo.** Un desdoblamiento se conoce desde su anuncio, pero ajusta los datos desde su fecha efectiva.
   Para los backtests, decidir desde qué fecha se considera conocido (propuesta: la efectiva, que es cuando cambian los
   precios y los informes).
5. **Salidas a bolsa.** Si las series de acciones anteriores a la salida a bolsa se excluyen de las métricas por acción
   y de la dilución (propuesta: sí, desde el primer 10-K como cotizada).
6. **Qué hacer con los parches cuando exista el registro.** Revisar si la condición «dilución con causa» de DEEP sigue
   siendo una regla económica deseada o solo un parche (propuesta: mantener la idea de que la dilución por SBC o compras
   es la relevante, pero medirla sobre acciones bien ajustadas).

### 3.4. Plan de implementación (cuando se decida)

1. **Productor de eventos:** `honey_money fetch splits` que construye el registro con las fuentes elegidas, su fuente y la
   fecha de consulta (caché local; para Yahoo se reutiliza la descarga de precios).
2. **Normalizador simplificado:** sustituir la detección actual por la regla de 3.1 leyendo el registro; la deducción
   por reexpresiones queda como comprobación cruzada y como fuente solo para empresas sin historial de mercado.
3. **Controles:** discrepancias entre fuentes y series con saltos de base residuales en `honey_money health`, con su causa.
4. **Tests de comportamiento** con casos reales conocidos: CPRT, MNST, NVDA, AAPL, UAA, GOOGL (clase C), una contrasplit
   y una salida a bolsa (ZM).
5. **Comparación con la referencia:** ejecuciones completas de value y `mid_large`, y reconstrucción del panel del
   estudio (`honey_money study growth-persistence --rebuild`) y del backtest, explicando cada diferencia (las diferencias
   buscadas requieren tu aprobación).
6. **Borrar el código sustituido** (la deducción como fuente principal y, si se decide, el `red_requires` de la
   dilución), sin dejar versiones paralelas.

Dónde encaja: es un cambio de la extracción común (afecta a todas las estrategias), así que debería ir en una tarea propia
del roadmap con su auditoría, no dentro de una estrategia.

---

## 4. Decisiones aprobadas y solución definitiva implementada

Aprobado por el usuario (2026-12-03):

1. **Fuente de verdad y discrepancias:** Yahoo aporta fecha efectiva y listado base en empresas cotizadas, filtrado y confirmado frente a etiquetas XBRL y reexpresiones comparativas SEC (gana la proporción exacta de SEC/XBRL en dividendos de otra clase como `GOOGL` `2,0` frente a `1,998`). Las empresas desaparecidas sin historial en Yahoo usan XBRL y reexpresiones comparativas. Las discrepancias no bloquean en `DATA_QUALITY`: se registran en `honey_money health` (`honey_money health --splits`).
2. **Registro único y cartera:** `honey_money fetch splits` produce `data/corporate_actions/splits.json` (`src/fetch/splits.py`, leído por `src/financials/splits.py`). La cartera (`src/portfolio/store.py`, `src/portfolio/metrics.py`) lee el mismo registro aplicando solo eventos de la misma clase y emitiendo aviso en dividendos de otra clase o escisiones (respetando correcciones manuales en `corporate_split`).
3. **Qué cuenta como desdoblamiento:** splits, contrasplits y dividendos en acciones pequeños (confirmados) aplican en SEC y Cartera; dividendos en acciones de otra clase (`other_class_dividend`) aplican en SEC y generan aviso en Cartera; escisiones (`spinoff`) se excluyen del ajuste de acciones en ambos.
4. **Punto en el tiempo:** fecha efectiva (ex-date), con la regla simple de multiplicar cada dato presentado el día `F` por los desdoblamientos SEC con fecha efectiva en `(F, corte]`.
5. **Salidas a bolsa:** se excluyen de las series de acciones todos los periodos cuyo inicio es anterior a `ipo_date` (incluidos el trimestre y ejercicio parciales de la IPO), preservando el Q4 derivado del año de salida y las escisiones con acciones homogéneas.
6. **DEEP `mid_large`:** retirada la condición `red_requires` de la señal `dilution` en `config/deep_strategies/mid_large.json` (`v2.1.1`).
7. **Sin legado:** eliminado `src/screening/split_normalizer.py` y subida `config/financial_data.json` a v9 (invalidación automática por CIK en `FactsCache`).
