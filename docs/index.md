# Guía de usuario de Honey Money

> **Para empezar:** instala en 1 clic con `instalar.bat` (Windows) o `./install.sh` (macOS/Linux), arranca con `honey_money ui`, o prueba la demostración sin red ni claves con `honey_money demo` (`--lang en` para inglés). Tus datos se guardan exclusivamente en tu ordenador.

---

## Qué es Honey Money (y qué no es)

**Honey Money** es una aplicación local, gratuita y bilingüe (**Español / English**) para inversores particulares que quieren **diseñar, probar y seguir estrategias de inversión fundamental** sobre empresas cotizadas de Estados Unidos, estimar rangos de valor con rigor y llevar el control ordenado de su cartera y lista de vigilancia.

![Demo interactiva de Honey Money](images/demo.gif)

La herramienta te ayuda a responder cuatro preguntas prácticas:

1. **¿Qué criterio fundamental funciona de verdad?** Con el **Laboratorio de estrategias (`/lab`)** puedes crear tus propias estrategias sobre más de 155 métricas SEC/mercado y contrastarlas con el simulador histórico 2012–2026 sin sesgo de supervivencia.
2. **¿Encaja esta empresa en una de mis estrategias?** (calidad del negocio, balance, crecimiento y precio razonable).
3. **¿Qué tiene que ocurrir para justificar su precio actual?** (rango de valor estimado bajo tres escenarios explícitos: bajista, normal y alcista, apoyado en 3 vías independientes de crecimiento y margen `FCF − SBC`).
4. **¿Qué hechos concretos me avisarían de que la tesis ya no se sostiene?** (reglas medibles de seguimiento y criterios de salida calibrados por estrategia).

### Lo que Honey Money NO es

- **No es asesoramiento financiero.** La aplicación no conoce tu situación personal, tus impuestos ni tu tolerancia al riesgo. Nunca te dirá «compra X» ni «vende Y».
- **Lenguaje honesto.** En toda la app verás expresiones como *«cumple los criterios de la estrategia»*, *«rango de valor estimado»* o *«conviene revisar la posición»*. Toda decisión de inversión es tuya y conlleva riesgo de pérdida de capital.
- **No es un bróker.** No ejecuta órdenes ni se conecta a tu cuenta bancaria: tú operas en tu bróker habitual y registras tus operaciones aquí (puedes exportar todo a CSV para Excel o Portfolio Performance).
- **Solo empresas de Estados Unidos.** Los datos contables proceden de la comisión del mercado estadounidense (SEC), por lo que la cobertura está centrada en compañías que presentan informes allí.

---

## Cómo usar esta guía

| Capítulo | Qué encontrarás dentro |
|---|---|
| [El recorrido de una empresa](usuario/recorrido.md) | Las siete etapas de principio a fin: Macro, FAST, DEEP, Análisis técnico, Watchlist o Cartera, Seguimiento y Salida. |
| [Las tres estrategias](usuario/estrategias.md) | *Value Investing*, *Compounders* y *Small Caps*: qué buscan, cómo se calibraron con el estudio histórico 2012–2026 (y su aviso de sobreajuste) y cuándo proponen revisar la salida. |
| [Laboratorio y creación de estrategias](crear_estrategia.md) | Cómo diseñar, clonar, auto-calibrar, evaluar hoy y validar en 2012–2026 tu propia estrategia desde `/lab`, sin programar Python. |
| [Con LLM o en modo mecánico](usuario/ia-y-modo-mecanico.md) | Qué aporta el asistente de IA de tu suscripción (Codex, Antigravity o Claude Code, sin API de pago) frente al modo mecánico en Python. |
| [Datos, privacidad y vigencia](usuario/datos-y-vigencia.md) | Fuentes gratuitas, base SQLite local, limpieza automática de cachés, copias de seguridad y plazos de vigencia. |
| [Rutinas recomendadas](usuario/rutinas.md) | Qué hacer en una semana tranquila y cómo actuar con disciplina en días de volatilidad alta. |
| [Guía de pantallas](usuario/pantallas.md) | Mapa de todas las pantallas, incluyendo `/lab`, la pestaña **Escenarios** de Vista 360° y la exportación CSV. |
| [Glosario y limitaciones](usuario/glosario-y-limites.md) | Explicación sencilla de términos (CIK, vProf, DCF inverso, doble confirmación, TWR, TIR…) y límites conocidos. |
| [Preguntas frecuentes](faq.md) | Respuestas directas a las dudas habituales de instalación, idioma, modo demo y privacidad. |
