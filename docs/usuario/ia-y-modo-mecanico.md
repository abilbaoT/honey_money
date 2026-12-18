# Con LLM o en modo mecánico

Honey Money puede funcionar de dos formas: apoyándose en **el asistente de IA de una suscripción que ya tengas** (sin pagar APIs por uso) o en **modo mecánico puro** (100 % sin IA). Puedes cambiar de modo en cualquier momento desde **Ajustes → Tus ajustes**.

---

## Qué añade el asistente de IA (y cómo funciona sin coste extra)

La aplicación **no usa claves de API de pago**. Cuando lanzas una tarea con IA, Honey Money guarda las peticiones en una cola local y lanza en segundo plano —sin abrir ventanas ni pedir confirmaciones— el asistente de tu suscripción:

- **Codex** (suscripción de ChatGPT, opción por defecto)
- **Antigravity** (suscripción de Google)
- **Claude Code** (suscripción de Claude)

El asistente utiliza un modelo más ligero para lecturas de documentos y noticias, y uno más capaz para tesis, antítesis, escenarios, revisión de diferencias, lectura narrativa de Macro y comentarios técnicos.

### Qué aporta la IA y qué calcula siempre la aplicación
- **Qué hace la IA:** lee los informes reales de la empresa (informe anual 10-K, trimestrales 10-Q, hechos relevantes 8-K y titulares recientes), extrae hechos con **citas textuales verificadas**, redacta las diez preguntas en lenguaje llano (en español o inglés según tu idioma configurado), plantea la tesis y la antítesis (el caso contrario), detecta fragilidades cualitativas (concentración de producto, vencimiento de patentes, cambios de dirección, presión de precios) y propone los supuestos razonados de crecimiento y margen.
- **Qué calcula siempre la aplicación (sin IA):** todas las cifras finales —flujos de caja descontados, DCF inverso, valor por escenario, probabilidades dinámicas, rentabilidad anual esperada, planes técnicos, métricas de cartera y disparadores objetivos— se calculan de forma determinista. La IA nunca inventa una valoración final ni puede saltarse las reglas de riesgo.

---

## Cómo comprobar las fuentes de una ficha DEEP

Python comprueba que la cita aparece en el fragmento leído y contrasta las cifras estructuradas con su unidad y escala. Una cita literal puede explicar solo parte de una frase. Si ves **«Revisar las citas»**, abre la fuente indicada y comprueba la empresa, el periodo, la columna y la unidad. En una tabla, la escala puede aparecer solo en el encabezado. El aviso también puede señalar una cita incompleta.

**«Lectura incompleta»** señala documentos o secciones sin respaldo suficiente. **«Sin evidencia documental verificada»** significa que la ficha no contiene hechos ni datos documentales verificados. Las señales numéricas siguen disponibles. Quedan por contrastar cuestiones como la concentración de clientes y los litigios. En fichas antiguas la aplicación avisa si la tesis y la antítesis carecen de referencias documentales. Estos avisos no modifican el historial.

Al continuar una tarea se reutilizan las respuestas válidas a peticiones idénticas. Si cambias de idioma, las instrucciones cambian y el asistente puede necesitar otra lectura. Una revisión forzada conserva la ficha terminada mientras se prepara la nueva. Si falta el ejecutable, la solicitud queda pendiente.

---

## Qué hace el modo mecánico (sin IA) y cómo leer su fiabilidad

Si desactivas la IA en **Ajustes**, ninguna etapa genera peticiones para el asistente:

- **FAST, Cartera, Watchlist, Asistente de dinero nuevo, Calendario, Noticias y Actualización general** funcionan exactamente igual, porque no usan IA.
- **Macro y Análisis técnico** calculan todos sus indicadores, niveles de alerta, reparto y tramos normalmente; solo omiten el bloque de lectura narrativa escrita por IA (mostrando un aviso claro).
- **DEEP en modo mecánico:** calcula todas las señales numéricas, alertas críticas y fortalezas, y —cuando hay datos financieros suficientes— usa los percentiles P25, P50 y P75 del modelo calibrado de crecimiento y margen `FCF − SBC`. Si faltan esas estimaciones, intenta usar tasas base históricas. Python calcula las probabilidades y el DCF. El contraste completo de las tres vías requiere el análisis documental.

### Cómo leer la insignia «Mecánico · fiabilidad baja»
Un análisis mecánico sirve para tener un orden de magnitud rápido del techo de valoración y la rentabilidad esperada, pero lleva siempre la insignia **«Mecánico · fiabilidad baja»** porque **no ve**:
- cambios cualitativos en el negocio, competencia o disrupción tecnológica;
- concentración en un cliente, producto o patente con vencimiento próximo;
- si las ventas crecen por volumen real o solo subiendo precios;
- el cumplimiento real de las guías publicadas por la dirección ni partidas extraordinarias explicadas solo en notas.

En algunos casos (por ejemplo, si faltan datos suficientes para proyectar flujos), el modo mecánico genera solo una **ficha de señales** sin valoración utilizable; en ese caso la aplicación te avisa del motivo y no habilita el plan técnico hasta contar con escenarios válidos.

---

## Qué pasa si cambias de modo a mitad de camino

La configuración global de Ajustes gobierna los análisis nuevos, sin destruir nunca lo que ya tenías terminado:

1. **Si pasas de Con IA a Mecánico:**
   - Un análisis con IA que estaba a medias queda **en pausa** («Requiere IA para continuar») y no se degrada a mecánico.
   - Tus fichas DEEP ya terminadas con IA siguen vigentes y el seguimiento numérico (precios, hitos, reglas de invalidación) continúa funcionando sin IA.
   - Si aparece un evento que exige leer documentos (por ejemplo, un hecho relevante crítico), queda señalado como **«Revisión pendiente: necesita IA»**.
2. **Si pasas de Mecánico a Con IA:**
   - Las fichas mecánicas vigentes muestran la opción **«Revisar DEEP con IA»** en la Vista 360° y en DEEP.
   - Al lanzarla, el análisis documental empieza desde cero mientras la ficha anterior sigue visible hasta que el nuevo análisis termine.

---

## Qué análisis manda cuando coexisten ambos

En el historial de una empresa (para una misma estrategia) pueden coexistir análisis con IA y análisis mecánicos sin sobrescribirse nunca. Para elegir el **análisis vigente** se aplica siempre esta regla en dos pasos:

1. **Los resultados financieros más recientes ganan siempre.** Si la empresa publica nuevos resultados trimestrales o anuales y haces un análisis mecánico actualizado, ese análisis pasa a ser el vigente (en lugar de mostrar una valoración con IA sobre cuentas antiguas), conservando el análisis con IA en el historial.
2. **Sobre los mismos resultados financieros, manda siempre el análisis con IA.** Un análisis mecánico sobre las mismas cuentas nunca sustituye a uno con IA.
