# Guía de usuario de Honey Money

Esta página resume el uso habitual de **Honey Money** y conecta con los siete capítulos completos de la guía modular en [`docs/usuario/`](index.md).

---

## 1. El ciclo de una empresa (en 5 minutos)

1. **Clima de mercado (Macro):** consulta tipos, crédito, volatilidad y tendencia del S&P 500 para saber si el entorno está en calma o conviene repartir entradas con más prudencia.
2. **Búsqueda y filtrado inicial (`FAST`):** filtra las cotizadas estadounidenses con datos de SEC EDGAR y puntúa cada empresa por **Calidad** y **Precio**. Las mejores quedan disponibles para pasar al análisis en profundidad.
3. **Análisis en profundidad (`DEEP`):** responde diez preguntas clave antes de invertir, calcula escenarios DCF en Python (bajista, normal y alcista) y fija un **precio máximo aceptable** junto con reglas medibles de seguimiento e hitos.
4. **Análisis técnico:** sobre empresas ya analizadas en profundidad, define zonas de interés y entrada por tramos sin superar nunca el techo estimado en la valoración.
5. **Watchlist, Cartera y Diario:** sigues las candidatas en Watchlist, registras manualmente las operaciones que ejecutas en tu bróker habitual (con foto congelada de la tesis en el Diario) y dejas que el seguimiento automático vigile nuevos informes SEC, insiders, resultados y criterios de salida.

Detalle completo paso a paso: **[1. El recorrido de una empresa](usuario/recorrido.md)** y **[6. Guía de pantallas](usuario/pantallas.md)**.

---

## 2. Rutina semanal en calma

En una semana normal basta con **10–15 minutos**:

1. Abre la app con `honey_money ui` (al arrancar lanza en segundo plano la actualización de Macro y empresas seguidas, sin usar LLM).
2. Revisa en **Inicio** los bloques *Siguientes pasos recomendados*, *Requiere tu atención* y *Próximos 15 días*.
3. Si alguna empresa de Cartera o Watchlist tiene nuevos resultados SEC o un disparador objetivo abierto, entra en su **Vista 360°** (pestaña *Seguimiento*) y decide si corresponde lanzar **Revisar DEEP**.
4. Si tienes liquidez disponible, abre **Cartera → Dinero nuevo** para ordenar las oportunidades por rentabilidad anual esperada al precio de hoy, respetando pesos objetivo y alertas.

---

## 3. Días de volatilidad alta o caídas fuertes

Cuando el entorno Macro detecta tensión (VIX alto, ensanchamiento de crédito o caída del S&P 500 bajo la media de 200 sesiones):

- La barra **Contexto Macro** avisa en portada, Watchlist y *Dinero nuevo*.
- Si está activado en Ajustes, los niveles Tensión y Pánico aplican el reparto prudente (`34 / 33 / 33 %` por defecto).
- La regla de **doble confirmación cruzada** evita reacciones impulsivas: un solo aviso en seguimiento genera vigilancia (Nivel 1–2, bloquea promediar hasta comprobar el siguiente trimestre); solo el deterioro simultáneo de demanda y rentabilidad/caja dispara una alerta de tesis rota (Nivel 3).

Guía detallada de hábitos: **[5. Rutinas recomendadas](usuario/rutinas.md)**.

---

## 4. Flujo «Revisar DEEP» (sin sesgo de anclaje)

Cuando una empresa seguida publica un nuevo 10-K, acumula dos 10-Q, activa un disparador objetivo o caduca su análisis:

1. Lanzas **Revisar DEEP** desde la Vista 360° o la pantalla DEEP.
2. El análisis nuevo se ejecuta **a ciegas** con los datos recientes (sin leer el veredicto anterior para evitar sesgo de anclaje) y nunca sobrescribe el historial previo.
3. Si hay cambios materiales en valoración, peligros o tesis, puedes abrir la vista de **Diferencias** (`/deep/<id>/diff`) para comparar punto por punto qué ha cambiado.
4. Al terminar se cierran los avisos de esa estrategia hasta la fecha del análisis nuevo. Ocurre igual si repites DEEP desde un corte FAST más reciente o si continúas una revisión interrumpida. Sin IA, o si faltan documentos por leer, solo se cierran los avisos numéricos; los 8-K, 13D y ventas de directivos siguen abiertos.

---

## Índice completo de capítulos en `docs/usuario/`

- [Inicio de la guía modular](index.md)
- [1. El recorrido de una empresa](usuario/recorrido.md)
- [2. Las tres estrategias](usuario/estrategias.md)
- [3. Con LLM o en modo mecánico](usuario/ia-y-modo-mecanico.md)
- [4. Datos, privacidad y vigencia](usuario/datos-y-vigencia.md)
- [5. Rutinas recomendadas](usuario/rutinas.md)
- [6. Guía de pantallas](usuario/pantallas.md)
- [7. Glosario y limitaciones](usuario/glosario-y-limites.md)
