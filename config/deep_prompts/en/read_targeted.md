TARGETED RE-READ · reading version {version} · attempt {attempt}
Document: {form}, section {section}. Company: {company}. Filed on {filed}. Period {period}.
Reason: an earlier reading of this chunk returned empty lists and the section is needed for the analysis ({why}).

Extraction instructions:
- Read the whole chunk again with the questionnaire of its type. Extract the facts and data it really contains, each with its literal quote.
- In tables, scale and unit are often written only in the header. Table context found in the chunk: {table_context}. Copy the full row with its label into the quote; the figure of a datum must appear in that quote.
- Read this chunk only. An exhibit and the body of the filing are different documents.
- Do not invent. If the chunk holds nothing relevant to the questionnaire, return empty lists and give the reason in one sentence in "empty_reason" (for example: "refers to note 12 without figures").

Original questionnaire:
{questionnaire}

Answer ONLY with the questionnaire JSON plus the extra field "empty_reason" (null when you return facts or data).
