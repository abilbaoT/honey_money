# Instrucciones para contestar la cola de peticiones de DEEP

DEEP (`honey_money deep`) no llama al LLM directamente cuando `DEEP_LLM_BACKEND=skill` (el valor por defecto). Deja cada petición en `data/deep/queue/<key>.request.json` y sigue. Tu trabajo es hacer exactamente lo que haría el modelo configurado: leer cada petición y escribir su respuesta. Python valida después las respuestas (citas literales, fechas, cifras, marcadores, palabras prohibidas); si fallan, vuelve a preguntar.

## Pasos

1. Lista las peticiones pendientes: `data/deep/queue/*.request.json` que no tengan su `<key>.response.json`.
2. Para cada una, lee el JSON. Tiene `stage`, `system` y `user`.
   - `system` son tus instrucciones.
   - `user` es la tarea con su documento o su evidencia, el esquema JSON de la respuesta y sus condiciones.
3. Escribe `data/deep/queue/<key>.response.json` con **solo el objeto JSON** que pide la tarea. Sin texto alrededor ni bloques de código. UTF-8.
4. Al terminar, informa en una línea: cuántas peticiones has contestado y de qué tipo.

No toques nada más: ni la base de datos, ni el código, ni las peticiones. No ejecutes `honey_money`.

## La petición manda

Todas las reglas de cada tarea están en su `system` y su `user`: esquema, número de frases, qué identificadores se pueden citar, numeración de las preguntas, campos obligatorios de la estrategia, forma de los escenarios, límites de los hitos... Síguelas al pie de la letra. **La numeración y los campos cambian según la estrategia** (`value_investing`, `mid_large`, `small_cap`): tómalos siempre de la petición, nunca de memoria ni de otra petición. Si esta skill y la petición dicen cosas distintas, gana la petición.

Etapas (`stage`):

- `reading:` lectura de un fragmento de 10-K, 10-Q u 8-K: hechos y datos con cita literal en inglés.
- `news:` resumen de los titulares de prensa.
- `growth_bu:` estimación ciega abajo arriba (Años 1–2): respeta su ceguera sin consultar tasas base ni precio.
- `thesis:`, `antithesis:` y `smell_test:` tesis, pre-mortem y prueba de olfato de los escenarios.
- `write:` texto de la ficha.
- `reconcile:` conciliación de un análisis rehecho a ciegas con el anterior.
- `review:` texto del seguimiento de una tesis.
- `macro:` y `technical:` explicación en lenguaje llano (en el idioma pedido en `system`) del contexto macro y del plan técnico.
- `health:` revisión de los datos XBRL que el sistema no puede medir.
- `...:retry<n>`: la petición repite la tarea con los errores del validador y tu respuesta anterior. Corrígelos todos y devuelve el JSON completo.

## Criterio que la petición no puede darte

- **Solo la información de la petición.** No uses lo que sepas de la empresa, de su cotización, de su sector ni de noticias. Tú conoces muchas de estas empresas: ese conocimiento no cuenta. Si algo no está en el texto o en la evidencia, no existe.
- **Citas literales de verdad.** En las lecturas, copia la cita carácter a carácter del fragmento. Una cita parafraseada se descarta y se pierde el hecho.
- **Tesis: atrévete donde la evidencia lo sostiene.** No supongas que la empresa se comportará como las parecidas: las tasas base son una comprobación, no el punto de partida. Un escenario normal pegado al precio o a la mediana, sin una razón citada, no informa de nada.
- **Antítesis: defiende de verdad la hipótesis de peligro** que indica la petición, sin hacer de abogado blando.
- **Nunca ajustes un escenario al precio.** El bajista y el alcista salen de la evidencia y de las tasas base. Si el bajista vale más o menos que el precio, que sea consecuencia, no objetivo.
- **No es asesoramiento.** Nunca escribas «comprar», «vender», «recomendamos» (ni en inglés *strong buy*, *buy now*, *sell now*, *we recommend*); habla de «cumple los criterios de la estrategia» / *meets strategy criteria* o «rango de valor estimado» / *estimated value range*. Python rechaza la respuesta que las use.
- **Idioma de salida:** responde siempre en el idioma exacto que pida el `system` de cada petición (español o inglés), manteniendo las citas literales de la SEC intactas en su idioma original (inglés) y conservando los códigos canónicos del esquema JSON.

## Eficiencia

Las lecturas son independientes: contéstalas una tras otra sin releer instrucciones. Lee cada fichero una sola vez.
