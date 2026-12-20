# Preguntas frecuentes (FAQ)

Respuestas directas a las dudas más habituales al instalar y usar **Honey Money**. Para más detalle, consulta [Datos, privacidad y vigencia](usuario/datos-y-vigencia.md) y [Glosario y limitaciones](usuario/glosario-y-limites.md).

---

### ¿Puedo probar la app sin configurar nada ni descargar datos de la SEC?
Sí. Una vez instalada, ejecuta:

```bash
honey_money demo            # en español
honey_money demo --lang en  # en inglés
```

Crea una base SQLite temporal con cuatro empresas ficticias (`ALDR`, `VLTR`, `KSTR` y `BORL`), abre la web en local con el aviso de **MODO DEMO** y no requiere internet ni claves. Si ya tenías una base de datos real, permanece intacta.

---

### ¿Cómo la instalo de la forma más sencilla posible?
El instalador del repositorio prepara el entorno automáticamente.
- **Windows:** doble clic en `instalar.bat`.
- **macOS / Linux:** `bash install.sh`.

Ambos utilizan `uv` para descargar Python 3.12 automáticamente e instalar `honey_money` aislado, manteniendo tus datos personales en la carpeta de datos de tu usuario (`%LOCALAPPDATA%\HoneyMoney\data` en Windows, `~/Library/Application Support/HoneyMoney/data` en macOS, `~/.local/share/honey-money/data` en Linux).

---

### ¿Está disponible en inglés?
Sí. Desde la barra superior puedes alternar **ES / EN** en un clic (o en **Ajustes → Interfaz**). Cambian todos los menús, pantallas, tablas, gráficos, formatos numéricos/divisas y prompts LLM para los análisis nuevos. Los informes antiguos ya guardados en SQLite conservan el idioma en que se generaron.

---

### ¿Puedo crear mi propia estrategia sin programar?
Sí. En **Análisis → Laboratorio (`/lab`)** puedes clonar una estrategia existente o empezar desde cero eligiendo entre 155 métricas contables y de mercado, auto-calibrar los tramos de puntuación, probarla hoy empresa a empresa, lanzar un estudio histórico 2012–2026 y activarla para que aparezca en toda la app. Más detalle en [Laboratorio y creación de estrategias](crear_estrategia.md).

---

### ¿Por qué solo cubre empresas de Estados Unidos?
Porque toda la capa fundamental se apoya en **SEC EDGAR** (`companyfacts.zip` y los informes oficiales `10-K`, `10-Q`, `8-K`, `Form 4` y `13D/G`), que ofrecen datos estandarizados, gratuitos y con histórico profundo desde 2011.

---

### ¿Hace falta pagar alguna API de inteligencia artificial?
No. Honey Money **no usa APIs de pago** y ofrece dos modos en **Ajustes**:

1. **Modo mecánico (sin LLM):** 100 % gratuito y determinista en Python. Calcula filtros FAST, escenarios DEEP por tasas base, plan técnico, cartera, seguimiento numérico y calendario. Los análisis DEEP se etiquetan claramente como *«Mecánico · fiabilidad baja»* porque no leen los informes textuales.
2. **Con asistente de tu suscripción:** si ya tienes **Codex**, **Antigravity** o **Claude Code**, Honey Money escribe cada petición en una cola local (`data/deep/queue/`) y lanza tu asistente en segundo plano limpiando las variables de API para no consumir saldo de pago.

---

### ¿Cuánto tarda la primera ejecución real (`honey_money run`)?
La primera ejecución descarga `companyfacts.zip` de la SEC y prepara la caché de precios. Reserva varios minutos y espacio para la descarga y su extracción. Las siguientes ejecuciones aprovechan los datos que sigan vigentes.

---

### ¿Dónde se guardan mis datos? ¿Se limpia la caché sola?
La base de datos y los archivos se guardan en tu equipo. La aplicación consulta proveedores externos de precios e informes. Si activas la IA, el asistente recibe las instrucciones y la evidencia necesaria.

- Base de datos principal: `data/federales.db` (cartera, Watchlist, análisis DEEP, notas del Diario y ajustes).
- Estrategias creadas en `/lab`: `data/custom_strategies/`.
- Copias de seguridad: descargables y restaurables en un clic desde **Ajustes**, y exportación de operaciones/dividendos a **CSV** (Excel español o Portfolio Performance) desde **Cartera**.
- **Limpieza automática de cachés:** cada 7 días la app poda automáticamente ficheros antiguos regenerables respetando un tope configurable y protegiendo siempre las empresas en Cartera y Watchlist, sin tocar nunca `federales.db`, `companyfacts.zip` ni los datos que un FAST sin conexión necesita para repetir un corte (XBRL de los informes, estados de los 10-K e historial de desdoblamientos).

---

### ¿Honey Money calcula impuestos o importa CSV de brókers?
No. Lleva el control de rentabilidad real en EUR y USD (TWR, TIR, dividendos y efecto divisa) y te permite **exportar tus movimientos a CSV** para llevarlos a tu hoja fiscal o a Portfolio Performance, pero el cálculo fiscal y la importación desde brókers quedan fuera de alcance.

En Portfolio Performance, separa las filas por tipo. Importa las compras y ventas como **movimientos de valores** y los dividendos como **movimientos de cuenta**. Para un título en USD y una cuenta en EUR, el cambio del CSV expresa EUR por USD. Revisa la divisa, las comisiones y la retención en la vista previa antes de guardar. Excel conserva la cotización original en USD por EUR.

---

### ¿Puedo añadir una empresa que ya tengo en mi bróker aunque no haya pasado FAST/DEEP?
Sí. En **Cartera** puedes registrar empresas estadounidenses externas (`EXTERNAL`) en una tabla separada para no mezclarlas con las analizadas por tus estrategias.
