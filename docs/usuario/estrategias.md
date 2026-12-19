# Las tres estrategias

Honey Money incluye tres estrategias base listas para usar —y clonables en el [Laboratorio (`/lab`)](../crear_estrategia.md)— sobre empresas estadounidenses. Todas excluyen bancos, aseguradoras, inmobiliarias cotizadas (REIT), vehículos sin negocio operativo (SPAC, fondos), emisores extranjeros y sectores cuya contabilidad exige modelos propios (materias primas y biotecnología clínica en pérdidas).

---

## Comparativa rápida

| | Value Investing | Compounders | Small Caps |
|---|---|---|---|
| **Tamaño de empresa** | `≥ 3.600 M$` | `≥ 3.600 M$` | `50 M$ – 4.400 M$` (incluye *micro caps*) |
| **Qué busca** | Negocios consolidados de calidad comprados baratos frente a su caja actual. | Negocios medianos o grandes capaces de reinvertir a alto retorno y crecer muchos años. | Empresas pequeñas con potencial de multiplicarse en 2–4 años y buena asimetría alcista/bajista. |
| **Peligro principal** | **Trampa de valor:** parece barata por su pasado, pero el negocio se deteriora. | **El motor que se gasta:** se acaba la pista, cae el retorno de lo reinvertido o ya está todo pagado. | **Crecimiento frágil:** pico puntual, dilución, falta de caja o economía unitaria que no escala. |
| **Tasa exigida en DEEP** | **9 %** anual | **10 %** anual | **11 %** anual |
| **Puerta FAST → DEEP** | Auto `≥ 90` · Manual `80–90` (calidad `≥ 70`) | Auto `≥ 85` · Manual `75–85` (calidad `≥ 60`) | Auto `≥ 85` · Manual `75–85` (calidad `≥ 55`) |
| **Peso calidad / precio** | 65 % calidad / 35 % precio | 85 % calidad / 15 % precio | 75 % calidad / 25 % precio |
| **Salida por deterioro (calibrada)** | Nota combinada FAST `< 75` o fallo de mandato | Dos periodos financieros consecutivos con calidad `< 60` o fallo de mandato, o caída de calidad `≥ 18 pts` desde la entrada | Un corte FAST con calidad `< 55` o fallo de mandato, doble confirmación ágil o guarda de solvencia/dilución |
| **Salida por sobreextensión** | Integrada en combinada `< 75` | `vProf < 35` + 2 escalones semanales (`50 %` bajo `SMA 30s` / `50 %` bajo `SMA 50s`) | `vProf < 50` + 2 escalones semanales (`60 %` bajo `SMA 20s` / `40 %` bajo `SMA 40s`) |

*Cifras procedentes de la configuración vigente (`Value Investing 2.2.2 / DEEP 1.5.2`, `Compounders 4.2.4 / DEEP 2.2.2`, `Small Caps 4.4.4 / DEEP 2.2.2`). Tope de seguridad: **10** candidatas automáticas por estrategia.*

El valor de empresa nulo o negativo no sirve de denominador ni permite deducir una rentabilidad implícita. El suelo de valoración solo se aplica a valores positivos. En FAST, busca el símbolo exacto para ver la primera exclusión. Las posibles inflexiones por picos de ventas se muestran aparte y no abren la puerta a DEEP.

---

## 1. Value Investing

- **Qué busca:** empresas maduras, rentables y con caja recurrente que cotizan con descuento frente a un valor prudente sin exigir grandes crecimientos.
- **Filtro inicial:** beneficio operativo positivo, **caja de mantenimiento tras descontar la remuneración en acciones (SBC)** positiva hoy y en al menos el 80 % de los últimos 5 años, sin encogimiento sostenido.
- **Nota de calidad:** rentabilidad sostenida (**32 %**), estabilidad y balance (**28 %**), trato al accionista (**20 %**), crecimiento por acción y margen bruto (**12 %**) y conversión a caja (**8 %**), más penalizaciones por problemas contables, apalancamiento extremo o dilución.
- **Valoración y DEEP (tasa 9 %):** contrasta valor sin crecimiento al 9 %, beneficio operativo normalizado de 5 años y caja económica. En DEEP combina las **3 vías independientes de crecimiento** (abajo-arriba, modelo general calibrado y análogos históricos) y el modelo calibrado de margen `FCF − SBC`.
- **Salida:** cuando la nota combinada cae por debajo de **75** (captura a la vez deterioro o encarecimiento excesivo) o se activan las reglas de invalidación de la tesis.

---

## 2. Compounders (medianas y grandes en crecimiento)

- **Qué busca:** negocios de alta calidad que reinvierten sus beneficios a retornos elevados durante años sin depender de deuda ni de adquisiciones caras.
- **Filtro inicial:** crecimiento de ventas por acción de al menos el **8 % anual** a 3 años.
- **Nota de calidad (4 pilares iguales al 25 %):** *Rentabilidad del capital* (ROIC, ROIIC 3 años, margen de mantenimiento), *Ventaja competitiva* (margen bruto, estabilidad y beneficio bruto sobre activos), *Calidad del crecimiento* (orgánico y por acción) y *Balance*.
- **Valoración y DEEP (tasa 10 %):** comprueba si cada dólar reinvertido rinde por encima del 10 %, la pista de crecimiento y si el precio ya descuenta expectativas irreales.
- **Salida calibrada:**
  - *Por deterioro:* el primer periodo con calidad `< 60` o pérdida de mandato activa vigilancia. El segundo consecutivo confirma el deterioro. Cuentan los 10-Q y 10-K publicados tras la entrada, no las ejecuciones de FAST. Una enmienda corrige su periodo; un trimestre sin datos no confirma ni une dos trimestres separados. Una recuperación reinicia la racha. Una caída de al menos 18 puntos desde una calidad inicial conocida activa el aviso de inmediato, incluso por encima de 60. En 360° se distinguen corte, cierre fiscal y publicación. Las fichas antiguas sin periodo documentado no aportan una confirmación.
  - *Por sobreextensión:* cuando `vProf < 35`, activa la vigilancia técnica en **2 escalones semanales** (`50 %` bajo `SMA 30s` y `50 %` bajo `SMA 50s`, ajustado a la volatilidad de la acción).

---

## 3. Small Caps (asimetría en pequeñas y *micro caps*)

- **Qué busca:** empresas pequeñas (`50 M$` a `4.400 M$`) con crecimiento fuerte, buena economía unitaria y potencial asimétrico en 2–4 años, aceptando compañías cerca del equilibrio operativo si tienen colchón financiero.
- **Filtro inicial:** ingresos `≥ 5 M$`, crecimiento `≥ 12 %` (sin picos puntuales `> 2,5×`), dilución `≤ 6 %`, margen cercano al equilibrio y solvencia (caja neta o `≥ 18` meses de pista de caja).
- **Veto automático de entrada:** tres señales rojas letales bloquean la entrada antes de DEEP: **crecimiento comprado** (`> 35 %` de ventas en adquisiciones a 3 años), **margen bruto cayendo** (`< −3` pts frente a 3 años) y **frenazo estructural**.
- **Salida calibrada:**
  - *Por deterioro:* basta un corte FAST con calidad `< 55` o fallo de mandato. También se vigila el deterioro conjunto de demanda y margen o caja, y el riesgo de solvencia o dilución.
  - *Por sobreextensión:* cuando `vProf < 50`, activa **2 escalones técnicos semanales** (`60 %` bajo `SMA 20s` y `40 %` bajo `SMA 40s`).

---

## Cómo se calibraron las 3 estrategias con el estudio histórico (2012–2026)

Las cifras siguientes son la **referencia original**, no una previsión ni el resultado de reconstruir hoy los precios. El Registro distingue los umbrales del estudio (85/80/80) de los automáticos de FAST (90/85/85). Superar el mandato no basta para superar esas puertas. En FAST, sitúa el cursor sobre el nombre para ver las distancias, las penalizaciones y los cambios de pilares frente al corte anterior.

La reconstrucción semanal utiliza los precios recuperables y un universo reconstruido. El PIB sin revisiones fechadas se identifica como última versión con desfase estimado. El contraste documental del 10-K no se simula. Los avisos técnicos no son movimientos: sin media semanal completa, el soporte solo aporta contexto. El reparto histórico fijo y el adaptado por ATR se comparan por separado. El seguimiento de las predicciones originales de 2027 exige esperar a que venzan.

La tabla resume la **política aprobada** del estudio `strategy_comparison v1.3.0` (777 viernes del 06/01/2012 al 20/11/2026, revisión `2d7d807`). La simulación base usó 2.400 cotizadas con precios e historial XBRL. Otras 3.030 empresas desaparecidas o sin precio con datos de capital flotante sirvieron para pruebas de estrés separadas. Queda riesgo de sesgo de supervivencia. A1 asigna la liquidez a `BIL` y A2 a `SPY`.

| Política aprobada (calibrada `v1.3.0`) | Umbral validado | Rentabilidad anual histórica (A1 en `BIL`) | Caída máxima | Sharpe |
|---|---:|---:|---:|---:|
| **Value Investing** (`combined < 75`) | **`≥ 85`** | **15,7 %** | `−32,6 %` | `0,76` |
| **Compounders** (`S2 2T/ΔQ≥18` + `SMA 30s/50s`) | **`≥ 80`** | **20,1 %** | `−30,3 %` | `0,90` |
| **Small Caps** (`1T ágil + solvencia` + `SMA 20s/40s`) | **`≥ 80`** | **19,1 %** | `−45,8 %` | `0,92` |
| **Combinada Bandas Macro** | `85 / 80 / 80` | **19,1 %** *(21,2 % A2 en SPY)* | `−27,3 %` | `1,00` |
| *Referencia S&P 500 (`SPY`)* | — | *13,9 %* | *`−31,8 %`* | *`0,81`* |

!!! warning "Aviso importante sobre calibración histórica y sobreajuste"
    Las tres estrategias anteriores y sus reglas de salida fueron **calibradas sobre este mismo periodo histórico (2012–2026)**. Aunque se aplicó disciplina *point-in-time*, costes realistas y estrés explícito de empresas desaparecidas, **es esperable que parte del resultado histórico se deba a sobreajuste dentro de muestra (*in-sample overfitting*)**. Estos números sirven para comparar la coherencia relativa entre reglas, **no son una promesa ni una proyección de rentabilidad futura**. La comprobación real fuera de muestra se registra hacia adelante en la pantalla **Registro del motor (`/track-record`)**.

### De la simulación a las puertas de la app

`strategy_comparison 1.4.0` · 2012-01-06 – 2026-11-20 · 777 viernes

Universo reconstruido con sesgo de supervivencia residual. Sin contraste documental 10-K.

| Estrategia | Puerta | CAGR A1 | CAGR A2 | Exposición A1 | Posiciones medias | Semanas solo efectivo |
|---|---|---:|---:|---:|---:|---:|
| Value Investing | Automática ≥ 90 | 9,69 % | 16,19 % | 51,8 % | 4,07 | 0 |
| Value Investing | Estudio ≥ 85 | 15,78 % | 17,05 % | 93,4 % | 9,56 | 0 |
| Mid/Large Compounders | Automática ≥ 85 | 10,14 % | 17,62 % | 41,9 % | 3,12 | 0 |
| Mid/Large Compounders | Estudio ≥ 80 | 20,12 % | 22,06 % | 85,5 % | 8,01 | 0 |
| Small & Micro Caps | Automática ≥ 85 | 4,24 % | 15,66 % | 8,8 % | 0,75 | 392 |
| Small & Micro Caps | Estudio ≥ 80 | 21,66 % | 26,86 % | 70,7 % | 6,31 | 0 |

Tabla generada por `honey_money study compare --offline --rebuild` (`guide.es.md`, junto a `results.json`). Se comparan los umbrales, no la intervención personal ni la lectura de informes. La exposición es la fracción media invertida en empresas. Con una puerta más exigente se pasa más tiempo en el activo de liquidez: por ejemplo, Small Caps no tuvo posiciones en 392 de los 777 viernes con el umbral automático. No se eligieron umbrales por el resultado.

1. **En la app, la puerta automática se fija 5 puntos por encima** (`90` en Value, `85` en Compounders y Small Caps) para evitar análisis DEEP masivos cada semana.
2. **Toda la franja validada queda abierta en la puerta manual** (`80–90` en Value, `75–85` en Compounders y Small Caps), para que tú elijas qué empresas estudiar a fondo.
3. Con el **[Laboratorio (`/lab`)](../crear_estrategia.md)** puedes replicar este mismo proceso de diseño y validación para tus propias estrategias.
