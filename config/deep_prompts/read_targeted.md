RELECTURA DIRIGIDA · versión de lectura {version} · intento {attempt}
Documento: {form}, apartado {section}. Empresa: {company}. Presentado el {filed}. Periodo {period}.
Motivo: una lectura anterior de este fragmento devolvió listas vacías y el apartado es necesario para el análisis ({why}).

Instrucciones de extracción:
- Vuelve a leer el fragmento completo con el cuestionario de su tipo. Extrae los hechos y datos que de verdad contenga, cada uno con su cita literal.
- En las tablas, la escala y la unidad suelen estar solo en la cabecera. Contexto de tabla detectado en el fragmento: {table_context}. Copia en la cita la fila completa con su etiqueta; la cifra del dato debe aparecer en esa cita.
- Lee solo este fragmento. Un anexo y el cuerpo del documento son documentos distintos.
- No inventes. Si el fragmento no contiene nada pertinente para el cuestionario, devuelve listas vacías y explica el motivo en una frase en "empty_reason" (por ejemplo: «remite a la nota 12 sin dar cifras»).

Cuestionario original:
{questionnaire}

Responde SOLO con el JSON del cuestionario, con el campo adicional "empty_reason" (null si devuelves hechos o datos).
