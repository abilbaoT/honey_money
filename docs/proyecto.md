# Proyecto y hoja de ruta

Honey Money nació para poder responder a una pregunta concreta. Si cambio una regla de mi estrategia, ¿qué empresas entran o salen, en qué fecha y por qué? El [Laboratorio](crear_estrategia.md) permite experimentar con esa idea y el [Registro del motor](usuario/estrategias.md) separa las simulaciones de las predicciones que se podrán contrastar más adelante.

## Qué hace la versión 1.2

- **Datos y estrategias.** El motor identifica al emisor por su CIK y tiene en cuenta la clase de acción y las fechas disponibles. FAST filtra y puntúa. Los borradores del Laboratorio se mantienen separados de las tres estrategias incluidas.
- **Análisis.** DEEP combina cálculos en Python con una lectura opcional de informes. La Vista 360° permite revisar fuentes, supuestos y sensibilidad. Una cita localizada puede requerir interpretación. Si falta información material, revisa el aviso antes de usar las cifras.
- **Seguimiento.** Macro evalúa la vigencia de las series. Técnico propone tramos y muestra sus condiciones. Los avisos y los movimientos de cartera se registran por separado. La aplicación no envía órdenes.
- **Control de los datos.** La base es local. Ajustes permite crear una copia portátil que incluye las estrategias propias. Consulta [qué contiene y qué se envía a proveedores](usuario/datos-y-vigencia.md).

## Cómo interpretar las pruebas

La comparación semanal cubre 777 viernes de 2012 a 2026. Puedes comparar el umbral del estudio con el automático y observar la exposición y las semanas en liquidez. El histórico usa un universo reconstruido, contiene huecos y sirvió para ajustar las reglas. Las pérdidas supuestas para empresas desaparecidas permiten medir sensibilidad. No recuperan las cotizaciones que faltan.

Para contrastar un resultado, conserva la versión de la estrategia, la fecha de corte y las fuentes. Cambia una sola regla en un clon. Busca la primera empresa y fecha en que cambia el resultado. Una estrategia que pasa más tiempo en liquidez puede producir una curva muy distinta aun sin cambiar la valoración.

## Próximos pasos

| Prioridad | Trabajo previsto | Cómo evaluarlo |
|---|---|---|
| Alta | Reforzar las comprobaciones al reabrir fichas y al cambiar la configuración durante una lectura | Una ficha incompleta explica qué falta y cómo retomarla |
| Alta | Ampliar controles de caja financiera, software capitalizado y empresas con varias clases de acciones | Conciliar cada partida y comparar valores por acción sobre la misma base |
| Alta | Contrastar predicciones iniciales al publicarse las cuentas de los periodos previstos | Separar los avances intermedios del error anual y conservar la predicción original |
| Media | Mejorar la cobertura de precios de bajas y revisiones históricas de series económicas | Identificar qué observaciones se conocían en cada fecha |
| Media | Probar el recorrido con lectores de pantalla nativos | Completar con teclado la creación de una estrategia, su consulta y la exportación |
| En estudio | Avisos locales opcionales | Medir repeticiones y utilidad antes de añadir otro canal |

Estas prioridades pueden cambiar. El seguimiento del primer año depende de que se publiquen las cuentas correspondientes en 2027 o después. Las herramientas de importación de bróker, fiscalidad y ejecución automática de órdenes quedan fuera del alcance actual.

## Cómo contribuir

Prueba `honey_money demo` y describe en [GitHub](https://github.com/abilbaoT/honey_money/issues) los pasos, el resultado esperado, el observado, la versión y el idioma. Usa ejemplos ficticios. Evita adjuntar la base de datos, copias de seguridad, claves, extractos personales o capturas con posiciones reales.
