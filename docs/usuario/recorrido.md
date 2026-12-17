# El recorrido de una empresa

Honey Money funciona como un **embudo ordenado**: empieza mirando el entorno general del mercado, filtra miles de empresas estadounidenses con números objetivos, estudia en profundidad solo unas pocas y acompaña después cada posición con reglas claras hasta el día en que decides salir.

---

## Las siete etapas

| Etapa | Qué ves en la app | Qué decides tú |
|---|---|---|
| **1. Macro** | Clima del mercado (tipos de interés, diferenciales de crédito, volatilidad VIX y tendencia de los índices) y un reparto orientativo para el **dinero nuevo** entre las tres estrategias. | En qué estrategia tiene más sentido buscar oportunidades hoy y cuánta liquidez quieres conservar. Macro nunca propone vender lo que ya tienes. |
| **2. FAST** | Lista filtrada de empresas estadounidenses que cumplen los requisitos de la estrategia, con nota de **Calidad**, nota de **Valoración** y nota **Combinada** (de 0 a 100), más una etiqueta de puerta: *Automática*, *Manual* o *Bloqueada*. | Qué candidatas merecen un análisis profundo. La puerta *Automática* señala las que pasan por defecto; la zona *Manual* te permite estudiar otras empresas que siguen cumpliendo la calidad mínima, cobertura de datos y contraste con el informe anual. |
| **3. DEEP** | Análisis completo organizado en **diez preguntas antes de invertir**: qué hace la empresa, si tiene ventaja, qué descuenta el precio actual, peligros y fortalezas, escenarios bajista/normal/alcista con rango de valor estimado, rentabilidad anual esperada y reglas de seguimiento. | Si entiendes el negocio, si los supuestos te parecen creíbles y si el precio ofrece margen de seguridad suficiente. |
| **4. Análisis técnico** | Relación entre el precio actual y el **techo de valoración de DEEP**, soportes y resistencias, tendencia, fechas próximas (resultados) y un **mapa de zonas de interés por tramos**. | Cuándo entrar y cómo repartir tu aportación por tramos sin pagar nunca por encima del techo de DEEP. |
| **5. Watchlist o Cartera** | En **Watchlist** sigues empresas ya estudiadas en FAST y DEEP (sin exigir técnico hasta que se acerquen al techo). En **Cartera** registras tus operaciones reales del bróker, con empresas estudiadas (exigen FAST + DEEP + Técnico) y un apartado separado para posiciones externas sin análisis. | Qué empresas vigilar esperando mejor precio y qué operaciones reales registrar. El botón de pasar a Cartera se oculta si el precio supera el techo de DEEP. |
| **6. Seguimiento** | La **Actualización general** (sin IA) actualiza precios, divisa, avisos de zonas técnicas alcanzadas, nuevos informes SEC, operaciones de directivos, noticias relevantes y la comprobación trimestral de tus reglas e hitos. | Si basta con el ajuste de precio o si algún hecho objetivo (nuevo informe anual, dos trimestrales, desviación de resultados, venta relevante de directivos o caída fuerte) justifica pulsar **Revisar DEEP**. |
| **7. Salida** | Avisos claros separando dos motivos distintos: **deterioro del negocio** (pérdida de calidad/mandato o reglas de tesis rotas) frente a **sobreextensión de precio** (valoración muy exigente acompañada de debilidad técnica). | Si la razón por la que invertiste sigue viva o ha llegado el momento de reducir o cerrar la posición. Al registrar una venta, el Diario te pide elegir el motivo para aprender de tus decisiones con el tiempo. |

---

## Cómo se conectan DEEP y Análisis técnico

Para que el análisis fundamental y el técnico nunca se contradigan, la aplicación traduce automáticamente los escenarios de DEEP en límites concretos para el plan técnico (según las reglas de valoración vigentes):

- **Precio máximo aceptable (techo DEEP):** toma el valor más bajo entre el extremo inferior del escenario normal y el valor ponderado de los tres escenarios. El plan técnico **nunca** propondrá abrir un tramo, promediar ni piramidar por encima de ese techo.
- **Rango atractivo:** va desde el valor central del escenario bajista hasta el 80 % del valor ponderado (sin superar nunca el techo).
- **Tramos de referencia (2 tramos con caducidad):** por defecto el plan propone repartir la entrada en **50 % / 50 %** del peso objetivo de la empresa, con un plazo de caducidad por estrategia (**4 semanas** en *Compounders* y **8 semanas** en *Value* y *Small Caps*) para evitar capital parado indefinidamente. Si el entorno entra en alerta Macro *Tensión* o *Pánico* (si tienes esa opción activada en Ajustes) o si la acción está en cuchillo extremo (`caída 52s ≤ −30 %` y `ATR ≥ 2,7 %`), el plan cambia a **3 tramos prudentes (`34 % / 33 % / 33 %`, 4 y 8 semanas)** para no agotar la liquidez antes de tiempo.
- **Zonas de interés, no rigidez mecánica:** el plan técnico es un mapa inicial de referencia y te avisa cuando el precio alcanza una zona interesante; no exige que ejecutes al milímetro el 100 % del plan. Si ya tienes parte comprada, el Tramo 1 muestra si está *Parcial* o *Cubierto*.

---

## Reglas de disciplina: promediar, piramidar y doble confirmación

### Cuándo se puede promediar a la baja (y cuándo no)
- **Tesis intacta (Nivel 0):** permitido en soportes válidos por debajo del techo DEEP.
- **Tesis intacta con aviso leve (Nivel 1):** permitido en modo cautela (tramos prudentes) siempre bajo el techo DEEP.
- **Tesis debilitada (desde Nivel 1) o rota (Nivel ≥ 2), o con revisión DEEP pendiente:** **prohibido promediar a la baja** y abrir tramos nuevos hasta completar la revisión y confirmar que el negocio sigue sano.

### Cuándo se puede piramidar (añadir al alza)
Solo se habilita si se cumplen **las tres condiciones a la vez**:
1. Confirmación fundamental: tesis en estado **reforzada** (hitos cumplidos) y alerta en **Nivel 0**.
2. Confirmación técnica: tendencia alcista o rango sano, sin sobreextensión extrema.
3. Precio todavía **por debajo del techo máximo aceptable de DEEP** y con espacio libre hasta tu peso objetivo.

### Doble confirmación en el seguimiento de la tesis
Cada análisis DEEP define reglas concretas para esa empresa (ingresos, margen bruto, margen operativo, caja libre o cartera de pedidos), repartidas en dos grupos: **Demanda** y **Rentabilidad/Caja**.

- Si se rompe **un solo grupo** (por ejemplo, frenazo puntual de ingresos pero márgenes intactos), aparece un aviso de vigilancia y la tesis pasa a *debilitada* (bloquea promediar hasta comprobar qué pasa, pero no dicta una ruptura definitiva).
- Si se rompen **Demanda y Rentabilidad/Caja a la vez** (**doble confirmación cruzada**), la alerta sube a **Nivel 3 (`tesis rota`)** —o **Nivel 4** si además hay hitos incumplidos o varios trimestres por debajo del escenario bajista—. Esta regla se calibró sobre 20 casos históricos reales (2012–2026) para adelantarse a deterioros verdaderos sin precipitar ventas en baches temporales.

---

## Cómo leer la rentabilidad esperada y las probabilidades

En DEEP, Cartera, Watchlist y Dinero nuevo verás una **rentabilidad anual esperada** recalculada al precio actual. Sale de proyectar los flujos de caja de los tres escenarios (bajista, normal y alcista) y ponderarlos con sus probabilidades.

Las probabilidades parten de **25 % bajista / 50 % normal / 25 % alcista** y se ajustan de forma automática según la calidad observada de la empresa:
- Señales críticas en rojo o ámbar desplazan peso hacia el escenario bajista.
- Un margen operativo estable durante 5 años y un historial limpio cumpliendo sus previsiones refuerzan el escenario normal; márgenes muy volátiles o previsiones incumplidas suman peso al bajista.
- Cumplir 4 o 5 fortalezas sin alertas críticas desplaza un ligero peso hacia el alcista.

Los pesos quedan siempre acotados (**bajista entre 15 % y 45 %**, **alcista entre 10 % y 35 %**, **normal al menos 20 %**) para evitar extremos irreales. Léelos como un contrapeso disciplinado de tus supuestos, no como una certeza estadística.

---

## Empresas presentes en dos estrategias

Una misma compañía (por ejemplo, una empresa consolidada que todavía crece con fuerza) puede superar FAST y tener análisis DEEP y plan técnico en **dos estrategias distintas** a la vez.

- En la **Vista 360°** de la empresa tienes un selector arriba para cambiar entre estrategias y ver la ficha DEEP, el techo y el seguimiento propios de cada una sin mezclarlos.
- En **Cartera**, sin embargo, **solo puede haber una posición abierta por empresa**, asignada a una única estrategia dominante. Esa estrategia es la que gobierna el peso en cartera y las reglas de salida.
- **Watchlist y peso real en multi-estrategia:** cuando una empresa ya está abierta en Cartera bajo una estrategia y la sigues en Watchlist bajo otra, la fila secundaria muestra **«Ver en Cartera (<estrategia>)»** en lugar de ofrecer abrir una segunda posición, y el peso de la empresa en cartera se calcula siempre sobre tu posición real independientemente de la estrategia que estés consultando.
