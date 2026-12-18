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
| **Salida por deterioro (calibrada)** | Nota combinada FAST `< 75` o fallo de mandato | Dos cortes FAST consecutivos con calidad `< 60` o fallo de mandato, o caída de calidad `≥ 18 pts` desde la entrada | Un corte FAST con calidad `< 55` o fallo de mandato, doble confirmación ágil o guarda de solvencia/dilución |
| **Salida por sobreextensión** | Integrada en combinada `< 75` | `vProf < 35` + 2 escalones semanales (`50 %` bajo `SMA 30s` / `50 %` bajo `SMA 50s`) | `vProf < 50` + 2 escalones semanales (`60 %` bajo `SMA 20s` / `40 %` bajo `SMA 40s`) |

*Cifras procedentes de la configuración vigente (`Value Investing 2.2.2 / DEEP 1.5.1`, `Compounders 4.2.3 / DEEP 2.2.1`, `Small Caps 4.4.3 / DEEP 2.2.1`). Tope de seguridad: **10** candidatas automáticas por estrategia.*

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
  - *Por deterioro:* la aplicación cuenta **dos cortes FAST consecutivos** con calidad `< 60` o fallo de mandato. También avisa ante una caída de calidad `≥ 18` puntos desde la entrada. El estudio cuenta nuevas publicaciones financieras. Dos ejecuciones FAST en fechas distintas pueden usar las mismas cuentas.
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

1. **En la app, la puerta automática se fija 5 puntos por encima** (`90` en Value, `85` en Compounders y Small Caps) para evitar análisis DEEP masivos cada semana.
2. **Toda la franja validada queda abierta en la puerta manual** (`80–90` en Value, `75–85` en Compounders y Small Caps), para que tú elijas qué empresas estudiar a fondo.
3. Con el **[Laboratorio (`/lab`)](../crear_estrategia.md)** puedes replicar este mismo proceso de diseño y validación para tus propias estrategias.
