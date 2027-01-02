# TransTools

TransTools es una aplicacion de escritorio hecha con Python y Tkinter para llevar un seguimiento local, privado y practico durante la transicion. Reune en una sola app registros cotidianos, recordatorios basicos, un pequeno centro de acompanamiento personal y exportes locales.

La idea del proyecto es sencilla: que una persona pueda guardar informacion util para su proceso sin depender de una cuenta online, sin subir audios a servicios externos y sin tener que repartirse entre varias herramientas pequenas.

> **Estado del proyecto.** La version 0.3.0 se esta preparando; la ultima version publicada sigue siendo 0.2.2. La edicion de Microsoft Store se prepara por separado de la instalacion convencional.

## Que es hoy la aplicacion

TransTools esta orientada a uso personal y offline. Su intencion actual no es ser una plataforma clinica ni una red social, sino una herramienta local de apoyo y organizacion.

Hoy cubre estas areas:

- registro de voz con analisis local
- registro de medicacion
- registro de visitas y eventos libres
- diario de habitos adaptativo
- panel de acompanamiento con hoja de ruta, citas y bienestar
- vista unificada de datos con calendario, resumen diario y grafica semanal
- exportes locales
- directorio de contactos de apoyo
- configuracion basica de la app y transferencia completa del perfil local

## Funcionalidades actuales

### 1. Onboarding inicial

En el primer arranque la app abre un onboarding obligatorio de 3 pasos. Ahi se puede guardar:

- nombre o alias
- proxima medicacion
- frecuencia de medicacion
- dosis habitual
- proxima consulta medica
- proxima consulta de psicologia o especialista

Los datos de salud son opcionales; no es necesario usar tu nombre real. Los archivos locales del perfil activo no estan cifrados integramente. Las copias protegidas con contrasena son independientes del perfil activo.

Si se cierra ese onboarding sin completarlo, la aplicacion tambien se cierra. La intencion es que el perfil local quede inicializado desde el principio.

### 2. Registros diarios

Salvo la grabacion de voz, los demas registros trabajan con la fecha que elijas en la interfaz.

#### Registro de voz

- Solicita confirmacion antes de activar el microfono; se puede cancelar sin grabar.
- Permite elegir por separado si analizar y anadir metricas al historial o conservar el WAV.
- Solo analiza localmente cuando se solicita guardar metricas. Los indicadores automaticos de animo son aproximaciones acusticas, no mediciones del estado emocional ni diagnosticos.
- Cifra localmente las metricas sensibles de tono; el resto del perfil activo no esta cifrado integramente.
- Si solo se conserva el WAV, no se crea una entrada de historial y se muestra la ruta del archivo al terminar. Las grabaciones permanecen en la carpeta local de audio.

**Edicion Microsoft Store:** el punto de entrada protegido analiza las propiedades acusticas
de la voz (F0, variabilidad, rango y energia), sin estimar emociones ni mostrar los antiguos
indicadores automaticos en los resúmenes o informes. Los registros anteriores se conservan
en el perfil y las copias completas; no son mediciones emocionales validadas. El bienestar
autorreportado y la grabacion opcional se mantienen. Esta restriccion no cambia la
funcionalidad de la version convencional iniciada desde los lanzadores de desarrollo.

Importante: cuando se guardan metricas, se registran para el dia de hoy. El ajuste de audio solo preselecciona la opcion de conservar el WAV, sin omitir la confirmacion.

#### Registro de medicacion

- fecha
- hora opcional
- dosis opcional
- notas opcionales
- proxima fecha opcional
- check-in de bienestar opcional en el mismo guardado

Ademas, al arrancar la app puede avisar de fechas programadas sin una toma registrada. Los avisos se basan en tu calendario y tus registros; no son instrucciones sobre como tomar medicacion.

#### Otros registros

Hay dos bloques dentro del mismo dialogo:

- visitas medicas o de psicologia, con proxima cita opcional
- eventos o notas libres con categoria y etiquetas

Las visitas tambien pueden guardar un check-in de bienestar en el mismo paso.

#### Diario de habitos adaptativo

- La lista sugerida cambia segun el ritmo reciente de cumplimiento.
- La app muestra entre 3 y 8 habitos.
- El catalogo base esta pensado para ser ligero y de baja friccion.
- El progreso se guarda por fecha.

### 3. Mi acompanamiento

El modulo `Mi acompanamiento` es el centro mas orientado a seguimiento personal. Tiene cuatro pestanas:

- `Panel`: muestra siguiente accion sugerida, avisos, citas proximas y resumen semanal.
- `Hoja de ruta`: pasos editables por categorias como salud, voz, documentacion, entorno social, imagen y expresion, cirugias/recuperacion y bienestar.
- `Citas`: preparacion de citas con preguntas, temas a comentar, siguiente paso y notas posteriores.
- `Bienestar`: check-ins con animo, energia, sueno y notas.

Tambien permite cambiar la etapa del proceso entre:

- `Transicion activa`
- `Post-transicion`

Ese cambio ajusta la prioridad de algunos elementos mostrados en el panel.

### 4. Ver mis datos

La vista `Ver mis datos` reune lo mas util para revisar el historial sin ir modulo por modulo:

- pestana de informacion del usuario y salud
- calendario con marcas de actividad
- resumen diario no sensible
- grafica semanal de voz
- pestana de proceso con hoja de ruta y citas
- pestana de bienestar con los ultimos check-ins

La vista diaria no ensena tono de voz detallado. Ese dato se reserva para agregados semanales.

### 5. Exportes locales

Desde `Ver mis datos` se pueden exportar rangos de fechas a:

- `CSV`: resumen diario
- `XLSX`: tablas completas de exportacion
- `PDF`: informe compacto semanal
- `PNG`: grafica semanal de voz

La exportacion respeta la politica de privacidad de la aplicacion: el tono no sale como detalle diario.

### 6. Recursos y configuracion

#### Contactos

La app incluye un directorio de apoyo con:

- contactos nacionales
- contactos por comunidad autonoma

El dataset actual esta claramente orientado a Espana. Desde la tabla puede abrirse la web de un contacto con doble clic cuando existe.

#### Configuracion

Desde `Configuracion` se pueden cambiar:

- idioma (`es` o `en`)
- carpeta de datos
- guardado de audio por defecto
- duracion de grabacion
- nivel de log
- logs en consola
- modo visual (`dark` o `light`)
- tamano global de fuente

Tambien permite:

- crear una copia completa protegida con una contraseña de al menos 12 caracteres (`.ttbackup`)
- restaurar una copia protegida o, de forma explícita, una carpeta de exportación antigua
- borrar el perfil local completo

El borrado completo pide escribir `BORRAR` como confirmacion explicita. Elimina tambien el historial local heredado que podria restaurarse al iniciar la app. Las copias exportadas, los archivos compartidos y otros archivos ajenos al perfil no se eliminan automaticamente. Si el borrado de archivos gestionados falla, se informa del error.

## Privacidad y tratamiento de datos

Este es uno de los puntos mas importantes del proyecto.

- La app funciona sin conexion.
- No necesita cuenta de usuario.
- No usa servicios en la nube para analizar la voz.
- Las metricas sensibles de tono se cifran con una clave local.
- La vista diaria y el CSV no exponen tono detallado.
- Las tendencias semanales de voz solo se muestran si esa semana tiene muestras en al menos dos dias distintos.

La copia protegida cifra y autentica conjuntamente los JSON, la clave de voz y los audios guardados mediante AES-256-GCM y scrypt. Las copias anteriores en carpetas no están cifradas como conjunto; conserva la contraseña por separado y no compartas esas carpetas. Desde Configuración, selecciona Copia protegida, elige una carpeta y confirma la contraseña. Para restaurar, selecciona Restaurar perfil, elige el formato y confirma el reemplazo: una contraseña incorrecta o una copia alterada no reemplaza el perfil actual. El formato v1 admite un máximo de 128 MiB de datos y hasta 4000 archivos, con nombres de audio portables en la carpeta `audio/`. Si supera esos límites, informa del error sin crear una copia parcial. No se crea un ZIP sin cifrar durante la exportación; la restauración usa el área local de transacción ya existente. Los ficheros locales activos todavía no están cifrados íntegramente, y la protección no puede evitar el acceso con la contraseña, ni garantiza borrado seguro de copias antiguas o áreas temporales de recuperación.

## Donde se guardan los datos

Por defecto, TransTools usa una carpeta de usuario del sistema.

- Windows: `%APPDATA%\TransTools`
- Linux: `${XDG_DATA_HOME:-~/.local/share}/transtools`

Si `FILE_OUTPUT_DIR` esta vacio o vale `output`, la app usa esas rutas por usuario. Ese valor `output` ya no significa "guardar dentro del repo", sino "usar la ubicacion por defecto de la plataforma".

Si quieres una carpeta personalizada, define `FILE_OUTPUT_DIR` en `.env`.

Dentro de la carpeta de datos, los ficheros principales son:

- `patient_profile.json`: perfil, configuracion de salud, catalogo de habitos y metadatos
- `patient_history.json`: historial de voz, medicacion, visitas, eventos, habitos, hoja de ruta, citas y bienestar
- `.voice_metrics.key`: clave local de cifrado de voz
- `audio/`: audios WAV guardados, si existe

Si vienes de una version antigua que guardaba en `output/` dentro del proyecto, la app intenta migrar esos ficheros automaticamente al nuevo directorio de usuario.

## Instalacion y arranque

Version de esta rama: **0.3.0** (candidata). Requisitos Git, Python 3.12 o superior y Tkinter. El proyecto usa `.venv` para setup y los lanzadores. Para una instalacion nueva, se prefiere CPython 3.14 convencional si esta disponible; los scripts conservan alternativas compatibles y reutilizan una `.venv` existente sin migrarla automaticamente. CI comprueba 3.12 y 3.14 en Windows y Linux; el resultado de CI no sustituye la validacion nativa de Store.

### Windows PowerShell

```powershell
git clone https://github.com/DOKOS-TAYOS/TransTools.git
Set-Location TransTools
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
.\setup.bat --skip-shortcut
.\bin\run.bat --check
```

Para abrir la aplicacion usa `.\bin\run.bat`. El argumento `--console` permite ver la salida de diagnostico.

### Linux Bash

```bash
git clone https://github.com/DOKOS-TAYOS/TransTools.git
cd TransTools
if [ ! -e .env ]; then cp .env.example .env; fi
bash setup.sh
bash bin/run.sh --check
```

Para abrir la aplicacion usa `bash bin/run.sh`. El chequeo confirma la presencia del entorno y del punto de entrada, sin abrir la interfaz. Cierra la ventana para terminar.

### Primera sesion ficticia y aislada

Usa un clon nuevo sin una carpeta `output` heredada. Antes de abrir la app, elige una carpeta nueva y vacia para la prueba. En `.env` cambia `FILE_OUTPUT_DIR` por su ruta absoluta. Desactiva `SAVE_AUDIO` y no uses la grabacion de voz. Usa un nombre ficticio y datos de prueba en el onboarding.

Comprueba la ruta efectiva desde la raiz del proyecto con el entorno instalado.

```powershell
.\.venv\Scripts\python.exe -c "import sys; sys.path.insert(0, 'src'); from config.env import load_legacy_environment; from config.paths import get_output_dir; load_legacy_environment(); print(get_output_dir())"
.\bin\run.bat --check
.\bin\run.bat
```

```bash
.venv/bin/python -c "import sys; sys.path.insert(0, 'src'); from config.env import load_legacy_environment; from config.paths import get_output_dir; load_legacy_environment(); print(get_output_dir())"
bash bin/run.sh --check
bash bin/run.sh
```

La ruta impresa debe ser la carpeta de prueba elegida. Tras guardar un registro ficticio, comprueba que los archivos se crean alli. La app puede copiar archivos antiguos desde `output` del proyecto al inicializar el repositorio de datos, sin reemplazar destinos existentes. Si hay archivos heredados, detente y usa un clon limpio. Los registros de migracion indican origen, destino y cantidades copiadas u omitidas.

El arranque habitual (legacy) carga explícitamente `.env` con prioridad sobre las variables del proceso. Importar módulos no carga el archivo; los comandos de diagnóstico anteriores lo hacen explícitamente. Por eso se configura la ruta en el archivo antes de arrancar. No abras perfiles ni claves reales para esta prueba.

### Comprobaciones de desarrollo
Si vas a trabajar sobre el codigo del repo, puedes dejar la misma caja de herramientas que usa CI dentro de tu `.venv`. Los requisitos de ejecucion de `requirements.txt` deben coincidir con `project.dependencies` en `pyproject.toml`; CI comprueba esa paridad. La distribucion de Store tiene su propio conjunto de versiones y hashes revisados, no el entorno de desarrollo.

#### Windows (PowerShell)

```powershell
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
python -m pip check
ruff check .
pip-audit
pyright
pytest -q
```

#### Linux

```bash
source .venv/bin/activate
pip install -e ".[dev]"
python -m pip check
ruff check .
pip-audit
pyright
pytest -q
```

## Configuracion rapida (.env)

Variables mas importantes:

| Variable | Que controla | Valor por defecto |
| --- | --- | --- |
| `LANGUAGE` | Idioma de interfaz (`es`, `en`) | `es` |
| `UI_THEME_MODE` | Modo visual (`dark`, `light`) | `dark` |
| `UI_FONT_SIZE` | Tamano global del texto | `16` |
| `FILE_OUTPUT_DIR` | Carpeta de datos; `output` significa "ruta por usuario" | `output` |
| `SAVE_AUDIO` | Guardar audio por defecto | `false` |
| `RECORD_DURATION_SEC` | Duracion de grabacion | `5` |
| `LOG_LEVEL` | Nivel de detalle del log | `INFO` |
| `LOG_FILE` | Fichero de log (vacio desactiva el guardado) | vacio |
| `LOG_CONSOLE` | Tambien mostrar logs en consola | `true` |

Las instalaciones nuevas no guardan audio ni escriben logs en disco por defecto. El usuario puede habilitar el guardado de audio en la configuracion o en cada grabacion, y el log persistente mediante `LOG_FILE` en `.env`. Los valores elegidos previamente en `.env` se conservan. Antes de compartir diagnosticos, utiliza datos ficticios y elimina cualquier informacion personal. Los archivos producidos anteriormente no se borran automaticamente.

La configuracion tambien se puede cambiar desde la propia interfaz. Cuando se guarda desde la app, TransTools se reinicia para aplicar cambios.

## Flujo de uso recomendado

Una forma simple de entender la app es esta:

1. Completar el onboarding.
2. Registrar voz, medicacion, visitas o eventos segun haga falta.
3. Revisar `Mi acompanamiento` para saber que toca ahora.
4. Usar `Ver mis datos` para consultar calendario, resumen diario y evolucion semanal.
5. Exportar un rango de fechas si necesitas compartir o revisar informacion fuera de la app.

## Limites actuales

Conviene dejarlo claro:

- no es una historia clinica
- no sustituye atencion profesional
- no sincroniza entre dispositivos
- no trabaja con cuentas multiusuario
- no sube datos automaticamente a ningun servicio
- el directorio de contactos esta enfocado a recursos de Espana

## Estructura del repo

- `src/`: codigo principal de la aplicacion
- `src/frontend/`: interfaz Tkinter
- `src/core/`: logica de negocio, repositorio, privacidad y exportes
- `src/audio/`: grabacion y analisis
- `src/config/`: entorno, rutas y tema
- `src/locales/`: textos en espanol e ingles
- `src/data/contacts.json`: contactos de apoyo incluidos en la app
- `tests/`: pruebas automatizadas
- `docs/`: documentacion Sphinx
- `images/`: recursos graficos

## Licencias

- Proyecto: MIT ([LICENSE](LICENSE)); avisos y provenance: [NOTICE](NOTICE)
- Dependencias de terceros: [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)
- Citacion (opcional): [CITATION.cff](CITATION.cff)

## Nota importante

TransTools es una herramienta de apoyo personal. No sustituye evaluacion, seguimiento ni tratamiento sanitario profesional.
