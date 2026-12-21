# Glosario y limitaciones

## Glosario corto

- **Asimetría:** relación entre lo que puedes ganar en el escenario alcista y lo que puedes perder en el escenario bajista realista. Es una métrica protagonista en *Small Caps*.
- **Caja de mantenimiento (tras SBC):** flujo de caja operativo menos el capex necesario para mantener el negocio (limitado a la amortización) y menos la remuneración en acciones (SBC). Evita castigar a negocios sanos que están invirtiendo fuerte para expandirse.
- **CIK:** número identificador permanente que asigna la SEC a cada empresa estadounidense. A diferencia del *ticker* (símbolo bursátil), que puede cambiar tras fusiones o renombrados, el CIK identifica siempre a la misma compañía.
- **DCF y DCF inverso:** el **DCF** (descuento de flujos de caja) estima cuánto vale hoy un negocio según la caja futura que proyectas y la tasa de descuento que exiges (`9 % / 10 % / 11 %`). El **DCF inverso** hace la pregunta al revés: dado el precio de hoy, ¿qué ritmo de crecimiento (o qué margen en el año 5, si la empresa aún no gana dinero) está descontando el mercado?
- **Doble confirmación cruzada:** regla de seguimiento de la tesis que exige deterioro simultáneo en dos grupos distintos (**Demanda** + **Rentabilidad/Caja**) para declarar una tesis *rota* (Nivel 3). Si falla un solo grupo, genera un aviso de vigilancia que bloquea promediar hasta comprobar si es un bache temporal.
- **Media semanal (SMA 40s / 50s):** precio medio de cierre de las últimas 40 o 50 semanas (aproximadamente 9–12 meses). Se utiliza como una de las referencias de tendencia en empresas caras para no salir antes de tiempo mientras la tendencia siga sana.
- **ROIIC:** retorno aproximado sobre el capital *nuevo* que la empresa ha reinvertido en los últimos 3 años. Clave en *Compounders* para ver si cada dólar reinvertido sigue rindiendo por encima del coste de capital.
- **SBC (*Stock-Based Compensation*):** remuneración a empleados y directivos pagada en acciones. Aunque en contabilidad no salga como efectivo, diluye al accionista; por eso Honey Money la descuenta siempre de la caja libre.
- **Score combinado (FAST):** nota de 0 a 100 que une la puntuación de **Calidad** y la de **Valoración** con los pesos propios de cada estrategia (`65/35` en Value, `85/15` en Compounders, `75/25` en Small Caps).
- **Techo DEEP (precio máximo aceptable):** precio límite por encima del cual no conviene abrir nuevas entradas ni ampliar. Toma el menor entre el extremo bajo del escenario normal y el valor ponderado.
- **TWR y TIR (MWR):** el **TWR** mide cómo ha rendido tu selección de inversiones aislando cuándo metiste o sacaste dinero (es la medida justa para compararte con el S&P 500). La **TIR** refleja tu experiencia real como ahorrador teniendo en cuenta el tamaño y la fecha de cada aportación o retirada.
- **vProf:** puntuación de valoración (0 a 100, más baja = más cara) comparada exclusivamente entre empresas **rentables** del universo de la estrategia: margen operativo de los últimos 12 meses mayor que cero, la misma definición del estudio que fijó los umbrales. Sirve para detectar sobreextensión (`< 35` en Compounders, `< 50` en Small Caps).

---

## Limitaciones conocidas

Conocer los límites de la herramienta es tan importante como conocer sus fortalezas:

1. **Solo empresas de Estados Unidos (y divisa USD / cartera en EUR).** Las empresas europeas o de otros mercados fuera de SEC EDGAR no están cubiertas todavía (las posiciones externas no estadounidenses/multidivisa quedan para una fase futura).
2. **Fuentes gratuitas con retrasos o huecos puntuales.** Yahoo Finance, Twelve Data, Finnhub y los archivos XBRL de la SEC pueden presentar retrasos, límites diarios o etiquetas contables propias de alguna empresa. FAST y el contraste automático con el 10-K reducen estos errores, pero conviene comprobar siempre la fecha del dato antes de decidir.
3. **El pasado simulado no garantiza el futuro.** La simulación histórica 2012–2026 incluye años usados durante el diseño de las estrategias y no puede reproducir la lectura cualitativa de informes de un asistente de IA; además, las empresas desaparecidas sin precios en Yahoo se evalúan mediante pruebas de estrés (`0 %`, `−50 %`, `−100 %`). La prueba definitiva sin sesgo es el **Seguimiento real** hacia adelante en **Registro del motor**.
4. **Sensibilidad de cualquier valoración.** Pequeños cambios en el crecimiento esperado, el margen futuro o la tasa de descuento mueven mucho el valor estimado. Por eso Honey Money muestra siempre **rangos** (bajista, normal y alcista) y tabla de sensibilidad, nunca un «precio objetivo exacto».
5. **Análisis mecánico sin lectura documental.** En modo sin IA, la aplicación no lee informes anuales ni trimestrales ni noticias: úsalo como orientación preliminar de «fiabilidad baja», no como sustituto de leer la empresa.
6. **Sin cálculo fiscal.** La herramienta no calcula plusvalías fiscales ni lotes FIFO ni la regla española de los dos meses; eso corresponde a tu gestor o hoja fiscal aparte.

---

## Calibración prevista con el uso real

La plataforma opera ya con todas las reglas principales cerradas (reparto Macro sin termómetro interno, salida por sobreextensión en 2 escalones con enlace a Análisis técnico, vigilancia multi-estrategia coherente en Watchlist y Vista 360°, y caducidad independiente de versiones FAST y DEEP). Quedan como seguimiento natural conforme acumules historial real:

- **Calibración con uso real:** revisar tras varios meses de cartera real si los umbrales de caída relativa frente al S&P 500 (`−15 %` en 30 días / `−20 %` desde DEEP) generan demasiado ruido en acciones volátiles, y poblar la calibración de proyecciones DEEP en **Registro del motor** conforme cierren los primeros ejercicios anuales (desde septiembre de 2027).
