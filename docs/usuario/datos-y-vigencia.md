# Datos, privacidad y vigencia

La aplicación y tu base de datos se alojan **en tu propio ordenador**. Honey Money consulta proveedores de datos externos. Si activas la IA, entrega las peticiones y sus evidencias al asistente de tu suscripción, que puede procesarlas en sus servidores. El modo mecánico evita esas peticiones al asistente.

---

## De dónde salen los datos

La aplicación combina varias fuentes gratuitas, cada una para lo que mejor hace:

| Tipo de dato | Fuente principal | Para qué se usa |
|---|---|---|
| **Cuentas financieras e informes oficiales** | SEC EDGAR (comisión del mercado de EE. UU.) | Balances, cuentas de resultados, flujos de caja, informes anuales (10-K), trimestrales (10-Q), hechos relevantes (8-K), operaciones de directivos (Form 4) y participaciones activistas (13D). FAST cruza los números con el último informe anual antes de seleccionar candidatas. |
| **Precios de mercado, splits y dividendos** | Yahoo Finance (y respaldo opcional Massive si añades clave gratuita) | Valoración en FAST, evolución diaria de Cartera y Watchlist, desdoblamientos de acciones y dividendos propuestos para confirmar en 1 clic. |
| **Histórico diario para Análisis técnico** | Twelve Data (con respaldo de Yahoo Finance) | Soportes, resistencias, tendencias, volatilidad y beta semanal frente al S&P 500. |
| **Clima Macro y tipo de cambio EUR/USD** | Reserva Federal de St. Louis (FRED) y Yahoo Finance | Bonos EE. UU. a 2 y 10 años, tipo real, diferenciales de crédito (High Yield, BBB, CCC), condiciones financieras, VIX, índices (SPY, QQQ, IWM) y tipo de cambio EUR/USD. |
| **Titulares y fechas de resultados** | Finnhub (plan gratuito) | Noticias filtradas por empresa (solo como contexto) y calendario de próximos resultados (distinguiendo siempre entre fecha *Confirmada* y *Estimada*). |

---

## Qué guarda tu base de datos local y qué se limpia

SQLite conserva tus operaciones, análisis y preferencias. Los borradores del Laboratorio, los JSON de estrategias propias, las series de precios y los informes del estudio histórico se guardan en archivos separados.

### Qué se conserva siempre
- Todas tus posiciones de **Cartera** (abiertas y cerradas), operaciones, dividendos, desdoblamientos y notas antiguas del **Diario**.
- Tu **Watchlist** activa y el historial de empresas archivadas.
- Todos los análisis **DEEP** terminados de empresas en Cartera o Watchlist (incluyendo versiones anteriores para poder comparar diferencias).
- Las lecturas de informes ya procesadas por el asistente de IA, para no repetir trabajo innecesario.
- El último corte **FAST** de cada estrategia y los cortes con selecciones que aparecen en el Registro del motor.
- Todo análisis **DEEP** que haya sido el vigente de su empresa y estrategia, aunque no la sigas: sus proyecciones son las predicciones originales que puntúa la calibración del Registro. De cada empresa, estrategia y periodo cuenta la primera predicción; una revisión posterior no la sustituye y solo añade los periodos que nadie había previsto. Una repetición con el mismo corte reemplaza a la anterior.

### Qué se limpia automáticamente
Para que la base de datos no crezca indefinidamente con datos que ya no usas, la limpieza automática aplica estos plazos (definidos en los ajustes de seguimiento):
- **A los 45 días:** se retiran las filas antiguas de empresas *sin seguimiento* en cortes FAST pasados, los análisis DEEP abandonados o sustituidos por otro más reciente de empresas que nunca seguiste y sus planes técnicos asociados (respetando siempre el análisis vigente y las referencias del Diario).
- **A los 90 días:** se retiran cortes Macro antiguos, protegiendo siempre el más reciente.
- **Cachés en disco (una vez por semana):** un mantenimiento automático revisa las carpetas de caché descargable y, si superan el límite configurable (por defecto `2.500 MB`), prioriza retirar generaciones antiguas de la extracción. El objetivo de `sec_facts` es 2.000 MB. Ajustes muestra el exceso que queda protegido. Se conservan las entradas necesarias sin conexión (protegiendo siempre las empresas en Cartera/Watchlist y sin tocar nunca `federales.db`, `companyfacts.zip`, tus estrategias, tus copias de seguridad ni los datos que solo se recuperan descargándolos de nuevo: el XBRL de los informes, los estados de los 10-K y el historial de desdoblamientos, que un FAST sin conexión necesita para repetir un corte, y los precios diarios de los estudios históricos y del Laboratorio).

### Copia de seguridad y restauración
En **Ajustes → Tus ajustes** tienes dos botones en un clic:
- **Copia SQLite (.db).** Incluye operaciones, posiciones, citas de los análisis, decisiones de calidad y preferencias. Las notas históricas se conservan. Las etiquetas aceptadas se aplican al catálogo al cargarlo.
- **Copia portátil (.zip).** Para cambiar de equipo, descarga este paquete desde Ajustes. Añade estrategias y perfiles propios, borradores y resultados del Laboratorio y resultados de estudios. No lleva credenciales, colas, tareas transitorias, registros ni cachés. Guarda el paquete en un lugar privado. Para repetir cálculos necesitarás las fuentes originales o conexión para recuperarlas.
- **Restaurar.** Comprueba los contenidos, tamaños y ausencias que muestra Ajustes. Cierra las tareas antes de confirmar. La aplicación valida y migra la copia en una carpeta temporal. El ZIP reemplaza también los recursos indicados, incluidos los que falten en la copia. Se guarda la base anterior junto a federales.db y, para el ZIP, un paquete de recuperación. En Ajustes puedes consultar las copias anteriores y eliminar cada una explícitamente.
- **Actualizaciones de la app:** cuando una versión nueva cambia la estructura de la base de datos, antes se guarda una copia automática (`federales.pre_migration_v<N>.bak`) junto a `federales.db`.

### Quién puede hablar con la app
La aplicación funciona en tu equipo, sin cuentas. Solo acepta cambios (operaciones, ajustes, restauraciones, tareas) enviados desde sus propias páginas, y solo responde a peticiones dirigidas a `localhost` o a una dirección IP. Así, otra web abierta en el mismo navegador no puede registrar movimientos ni descargar tu copia de seguridad. Si la abres desde otro equipo de tu red por un nombre, añádelo en `HONEY_MONEY_ALLOWED_HOSTS` dentro de `.env`.

---

## Cuándo caduca cada análisis

Cada pieza tiene un plazo de vigencia orientativo (configurable en los ajustes de seguimiento). Pasado ese plazo, la app te avisa en **Inicio** sin borrar ni bloquear el trabajo anterior:

| Análisis o dato | Vigencia orientativa |
|---|---:|
| **Macro** | **7 días** |
| **Análisis técnico** | **14 días** |
| **FAST** | **45 días** |
| **DEEP** (candidata sin seguir) | **90 días** |
| **DEEP** (empresa en Cartera) | **180 días** (6 meses) |
| **DEEP** (empresa en Watchlist) | **365 días** (1 año) |

### Vigencia de Macro y de los precios

Cada serie Macro guarda la fecha del dato, la publicación estimada y la descarga, y se compara con su propio calendario: sesiones bursátiles de EE. UU. en hora de Nueva York para las diarias (con el retraso de publicación de cada fuente), viernes para el índice semanal de condiciones financieras y trimestres para el PIB. Un festivo o un fin de semana no es una fuente atrasada, y un dato trimestral no se juzga con una norma diaria. La descarga intradía caduca al cierre real de la sesión aunque no hayan pasado doce horas.

Si no se puede probar que estén al día las series que deciden el nivel de aviso (VIX, VIX3M, SPY, QQQ, IWM y diferenciales HY y CCC), la nueva lectura se marca **incompleta**: se muestra, pero tramos, avisos, Dinero nuevo y la propuesta de FAST siguen el último cálculo completo, que aparece como histórico. Un dato ausente nunca cuenta como nivel cero y un VIX antiguo no se presenta como pánico actual. La tabla «Vigencia de cada serie» de la página Macro detalla cada fuente.

FAST y Cartera avisan cuando el precio tiene más de **5 sesiones**, y Cartera cuando el tipo EUR/USD tiene más de **7 días** o es el de tu última operación. Dinero nuevo sigue exigiendo un cierre reciente.

Además, un cambio relevante de versión de una estrategia FAST (por ejemplo, de `4.3` a `4.4`) marca el corte FAST anterior como desactualizado, y un cambio relevante en la configuración o el perfil de DEEP marca los análisis DEEP anteriores como revisables, siempre de forma independiente entre capas. Los pequeños ajustes de mantenimiento (`X.Y.Z`) no invalidan tu trabajo.

---

## Qué hechos piden revisar DEEP antes de que caduque

No hace falta esperar 6 o 12 meses para revisar una empresa. Durante la **Actualización general**, Honey Money vigila de forma automática seis disparadores objetivos (todos sin IA):

1. **Nuevos resultados oficiales:** llega un nuevo informe anual (`10-K`) o se acumulan **2** trimestrales (`10-Q`) desde el último DEEP.
2. **Desviación en el trimestre:** al comprobar tus reglas de seguimiento salta alerta nivel ≥ 2, se activa una regla de invalidación, vence un hito sin cumplirse o la evolución real cae hacia el camino bajista.
3. **Hechos relevantes críticos (8-K) o inversor activista (13D):** reexpresión contable, cambio de auditor, deterioro material de activos, reestructuración, evento de deuda, adquisición/desinversión relevante, entrada de inversor activista (`> 5 %`) o **relevo brusco de CEO o CFO** (un relevo ordenado o un cambio de consejero no ejecutivo se muestran solo como contexto).
4. **Ventas relevantes de directivos fuera de plan automático (Form 4):** en una ventana de 30 días, ventas discrecionales de CEO/CFO por `≥ 10 %` de su paquete y `≥ 250.000 $` (o `≥ 5 M$`), de otros ejecutivos por `≥ 25 %` y `≥ 1 M$`, o de 2 o más ejecutivos sumando `≥ 1 M$`. Las ventas de consejeros no ejecutivos y las compras en mercado abierto (`≥ 100.000 $`) aparecen como contexto.
5. **Caída relativa fuerte frente al S&P 500:** caída relativa de `≥ 20 %` desde el último DEEP o `≥ 15 %` en los últimos 30 días.
6. **Deterioro en FAST** (para empresas en Cartera): pérdida de los criterios de permanencia de su estrategia.

Los informes enmendados (`10-K/A`, `10-Q/A`) y las participaciones pasivas de más del 5 % (`13G`) se muestran como contexto, sin pedir revisión. Un 8-K ilegible sigue pendiente aunque se haya leído otro. Inicio muestra solo los avisos de empresas que sigues ahora (Cartera abierta o Watchlist activa); los demás se conservan en la ficha y vuelven a Inicio si reactivas el seguimiento. Descartar un aviso de empresa lo cierra en todas las estrategias que lo tenían pendiente, y puedes reabrirlo desde el historial de la ficha. Dos actualizaciones a la vez no se mezclan: la segunda espera a que termine la primera.

Cada aviso aparece una sola vez aunque repitas la actualización. Si sigues una empresa en dos estrategias, un hecho de la empresa (8-K, 13D o Form 4) se muestra una vez y queda pendiente en cada estrategia hasta que revisas su DEEP; no se pide a una estrategia cuyo DEEP ya es posterior al hecho. Las ventas de directivos solo se suman si caen dentro de 30 días entre sí. Si no se puede leer el texto de un 8-K de cambio en la dirección, aparece como «pendiente de lectura» y se vuelve a leer en la siguiente actualización.

> **Importante:** las **noticias** filtradas de Finnhub **nunca** disparan por sí solas una revisión de DEEP; sirven solo como contexto para ayudarte a entender movimientos de precio o titulares recientes.

Cuando decides pulsar **Revisar DEEP**, la aplicación ejecuta el análisis **a ciegas** (sin leer el anterior para evitar sesgo de anclaje) y después te muestra la pantalla de diferencias comparando tesis, supuestos, valoración, peligros, fortalezas e hitos frente a la versión previa.
