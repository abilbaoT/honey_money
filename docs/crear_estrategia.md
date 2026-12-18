# Laboratorio y creación de estrategias

Uno de los pilares de **Honey Money** es darte libertad para investigar, construir y poner a prueba tus propios criterios de inversión fundamental, sin quedar atado a una única fórmula cerrada.

Desde la versión `v1.2.0`, las estrategias son **100 % dinámicas** y cuentan con un **Laboratorio visual integrado en la web (`/lab`)**: cualquier estrategia que crees o clones aparece automáticamente en FAST, Macro, Watchlist, Cartera, Seguimiento y el Asistente de dinero nuevo, sin tocar código Python.

![Laboratorio de estrategias en Honey Money](images/demo_lab.png)

---

## El Laboratorio de estrategias (`/lab`) en 6 pestañas

Dentro del menú **Análisis → Laboratorio** encontrarás un flujo guiado pensado para diseñar con rigor sin abrumarte con JSONs:

1. **Mis estrategias:** lista tus borradores y las estrategias activas. Puedes **clonar** *Value Investing*, *Compounders* o *Small Caps* como punto de partida, o empezar un borrador desde cero.
2. **Universo y filtro (FAST):** defines el tamaño de empresa (capitalización), sectores o códigos SIC excluidos/incluidos y el mandato económico mínimo (crecimiento, margen, caja positiva, dilución o deuda máxima).
3. **Puntuación y calibración:** eliges las variables de calidad y precio entre un catálogo de **más de 155 métricas contables (SEC XBRL) y de mercado**, agrupadas por pilares con sus pesos. Incluye **auto-calibración automática (`P10 → P98`)** sobre el universo real estadounidense para proponer curvas de puntuación sin tener que inventar escalas a mano.
4. **DEEP y salidas:** configuras la tasa de descuento exigida, el enfoque de crecimiento (`largo plazo` o `corto plazo / tendencia`), los criterios de salida por deterioro y los umbrales de salida técnica por sobreextensión. También incluye un visor/editor JSON avanzado por si prefieres ajustar detalles directamente.
5. **Probar hoy (evaluación en vivo):** ejecuta tu borrador contra el universo actual (reutilizando la caché SEC local y extrayendo automáticamente desde `companyfacts.zip` cualquier métrica nueva que hayas elegido) con un **inspector por empresa** para ver qué compañías pasan, qué nota saca cada pilar y por qué se descartan las demás. Aplica los mismos pasos que FAST, incluidos el bloqueo por dificultad financiera y las penalizaciones contables cuando la instantánea documental de ese corte está en disco. Solo falta el contraste con el 10-K, que FAST hace con las candidatas automáticas.
6. **Estudio histórico (2012–2026):** el modo **rápido** simula la entrada solo con FAST sobre cotizadas con informes anuales. El **completo** añade cortes trimestrales y una variante con DEEP mecánico en la entrada. Ambos aplican las reglas de salida de tu borrador, igual que el seguimiento de la app: deterioro, caída de calidad, regla ágil de Small Caps y salida por sobreextensión en uno o dos escalones. El modo completo aplica también el veto de entrada por alertas letales si lo activas. El coste por operación es el de la estrategia de la que clonaste el borrador en el estudio histórico (15 pb en Value y Compounders, 40 pb en Small Caps). Ambos comparan la liquidez en `BIL` y en `SPY`. Las curvas del borrador están expuestas a sesgo de supervivencia. Si faltan precios diarios en la caché, se descargan solo los que faltan.

La tabla de referencia muestra la política aprobada de cada estrategia en el estudio guardado, con su propio umbral de entrada y DEEP mecánico. Una diferencia frente a ella mezcla reglas, umbral y modo: para comparar un cambio, prueba antes el clon sin tocar y después cambia una sola regla.

Cuando el resultado te convence, el botón **Activar en la app** guarda la estrategia en tu carpeta de estrategias de usuario (`custom_strategies/`), la registra en SQLite y la habilita de inmediato en todas las pantallas. No se puede activar un borrador cuyo identificador, clave o alias coincida con una estrategia instalada. Si vuelves a activarlo con reglas distintas, se publica con una versión nueva, para que cada corte FAST diga con qué reglas se hizo.

---

## Buenas prácticas para evitar estrategias «demasiado bonitas en papel»

El simulador histórico es una herramienta muy potente, pero también es fácil engañarse a uno mismo si se abusa de él:

- **Empieza con una tesis económica, no buscando correlaciones al azar.** Escribe en un párrafo qué tipo de empresa buscas, cuál es su peligro principal y qué tendría que ocurrir para salir.
- **Vigila el sobreajuste (*overfitting*).** Si pruebas decenas de combinaciones de pesos y umbrales sobre el periodo 2012–2026 hasta maximizar el resultado pasado, parte de esa mejora será ruido histórico. Prefiere reglas sencillas, pocos parámetros y umbrales que funcionen razonablemente bien en un rango amplio (no solo en un punto exacto).
- **Revisa el tiempo en liquidez y la concentración.** Una estrategia con 95 de corte puede sacar una cifra brillante con 3 operaciones en 14 años y dejar el dinero parado el 85 % del tiempo.
- **Revisa el efecto de las empresas desaparecidas.** El Registro del motor muestra pruebas de estrés con pérdidas del `50 %` o del `100 %` para las estrategias de referencia. El Laboratorio no aplica esas pérdidas a la curva de tu borrador.
- **Pruébala primero en modo mecánico** sobre unas pocas candidatas reales antes de pasar a la lectura documental con LLM.

---

## ¿Y si necesito una métrica que no existe en el catálogo?

El catálogo ya cubre más de 155 variables contables y de mercado (`src/financials/metrics.py`). Solo si necesitas un concepto XBRL de la SEC que ninguna métrica actual extrae:

1. Añade la etiqueta o patrón en `config/financial_data.json`.
2. Registra el cálculo determinista en `src/financials/metrics.py` devolviendo siempre su fecha y motivo cuando falte.
3. A partir de ahí, la nueva variable aparece automáticamente disponible en el desplegable del **Laboratorio (`/lab`)** y en el motor histórico.

---

## Plantillas de referencia

Las tres estrategias incluidas en Honey Money sirven como plantillas completas listas para clonar en `/lab` o revisar en el repositorio:

- [`config/strategies/`](https://github.com/abilbaoT/honey_money/tree/main/config/strategies) y [`config/deep_strategies/`](https://github.com/abilbaoT/honey_money/tree/main/config/deep_strategies)
- [Las tres estrategias y su calibración histórica](usuario/estrategias.md)
