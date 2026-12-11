# Alerta del tiempo · Paraguay

Página web que muestra, por departamento, un nivel de riesgo por tormentas calculado cruzando cuatro fuentes públicas:

| Fuente | Qué aporta | Frecuencia |
|---|---|---|
| **DMH** (alertas oficiales, formato CAP) | La alerta oficial vigente y su zona | cada 10 min |
| **Argentina (SMN) y Brasil (Defesa Civil)** | Alertas oficiales cerca de la frontera | cada 10 min |
| **Open-Meteo** (modelos de pronóstico) | Lluvia, ráfagas y tormentas previstas para 24 h | cada hora |
| **GOES-19, sensor GLM** (NOAA) | Rayos observados por satélite en los últimos 20 min | cada 10 min |

El nivel sube solo cuando varias fuentes coinciden:

- **Sin señales**: ninguna fuente marca peligro.
- **Atención**: una sola fuente marca peligro.
- **Aviso**: dos o más fuentes coinciden.
- **Alerta**: dos o más coinciden y hay rayos intensos, o el modelo prevé algo fuerte y ya hay rayos.

> Esta página **no es un servicio oficial**. Las alertas oficiales las emite la Dirección de Meteorología e Hidrología (DMH).

Todo funciona gratis con GitHub: un proceso automático (GitHub Actions) junta los datos cada 10 minutos y publica la página (GitHub Pages). No hace falta ningún servidor propio.

---

## Ponerla en línea (unos 15 minutos)

1. **Crea una cuenta** en [github.com](https://github.com) si todavía no tienes una.

2. **Crea un repositorio nuevo**: botón **New**, nombre `alerta-paraguay`, marca **Public** y luego **Create repository**.
   Tiene que ser público: así GitHub Pages y los minutos de Actions son gratis.

3. **Sube los archivos**: en el repositorio vacío, entra en **uploading an existing file** (o **Add file → Upload files**). Arrastra todo el contenido de esta carpeta: `index.html`, `README.md` y las carpetas `data`, `scripts` e `instalar`. Después presiona **Commit changes**.

4. **Crea el proceso automático.** La carpeta `.github` suele estar oculta y muchas veces no se sube al arrastrar, así que conviene crearla a mano:
   **Add file → Create new file**. Como nombre escribe exactamente `.github/workflows/actualizar.yml`, pega el contenido de `instalar/actualizar.yml` y presiona **Commit changes**.

5. **Activa la página**: **Settings → Pages**. En **Build and deployment → Source**, elige **GitHub Actions**.

6. **Hazla correr por primera vez**: pestaña **Actions → Actualizar alertas → Run workflow**. A los 2 o 3 minutos, la página queda en:

   `https://TU-USUARIO.github.io/alerta-paraguay/`

Desde ese momento se actualiza sola cada 10 minutos.

### A tener en cuenta

- **Atrasos:** cuando GitHub tiene mucha carga, las corridas programadas pueden atrasarse unos minutos. Si los datos tienen más de 30 minutos, la página lo avisa en rojo.
- **60 días sin cambios:** en los repositorios públicos, GitHub apaga las tareas programadas si el repositorio pasa 60 días sin cambios. GitHub avisa por correo antes. Para evitarlo, haz cualquier cambio pequeño cada tanto (por ejemplo, editar este README) o vuelve a activar la tarea en **Actions**.
- **Uso no comercial:** el plan gratuito de Open-Meteo es solo para uso no comercial. Si la página llega a tener publicidad o cobro, hace falta su plan pago.
- **Si una fuente falla**, la página lo muestra en "Estado de las fuentes" y calcula el nivel con las que quedan.

---

## Antes de difundirla

1. Déjala funcionando unos días y compara sus niveles con lo que realmente pasó: noticias, reportes de bomberos y las alertas de la DMH.
2. Si da demasiadas alertas falsas o se le escapan tormentas, ajusta los umbrales (ver abajo).
3. Revisa en "Estado de las fuentes" que las cuatro respondan. Si Argentina o Brasil cambian el formato de su feed, esa fuente queda "Sin datos" y el resto sigue funcionando.

## Ajustar los umbrales

Están al principio de `scripts/actualizar.py`, en el diccionario `U`:

```python
U = {
    "lluvia24_1": 30, "lluvia24_2": 70,      # mm en 24 h
    "lluvia1h_1": 20, "lluvia1h_2": 40,      # mm en 1 h
    "rafaga_1": 60, "rafaga_2": 90,          # km/h
    "cape_1": 1000, "cape_2": 2500,          # J/kg
    "rayos_1": 3, "rayos_2": 40,             # rayos en 20 min dentro del departamento
    ...
}
```

El `_1` de cada par marca peligro moderado y el `_2` peligro fuerte. La sección "Cómo se calcula" de la página toma estos valores automáticamente.

## Probarla en tu computadora

Con Python 3.10 o más reciente:

```bash
pip install -r scripts/requirements.txt
python scripts/actualizar.py        # escribe data/alertas.json con datos reales
python -m http.server 8000          # luego abre http://localhost:8000
```

El `data/alertas.json` que viene en esta carpeta tiene **datos simulados** (la página muestra una franja amarilla que lo dice). La primera corrida real lo reemplaza.

## Archivos

| Archivo | Para qué sirve |
|---|---|
| `index.html` | La página: mapa, niveles, alertas y explicación |
| `data/departamentos.geojson` | Límites de los 17 departamentos y Asunción (geoBoundaries, simplificados) |
| `data/alertas.json` | Datos que genera el script; la página los lee |
| `scripts/actualizar.py` | Junta las cuatro fuentes y calcula los niveles |
| `.github/workflows/actualizar.yml` | Tarea automática cada 10 minutos |
| `instalar/actualizar.yml` | Copia visible de la tarea, para el paso 4 |

## Fuentes de datos

- DMH-DINAC, alertas CAP: `https://cap-sources.s3.amazonaws.com/py-dmh-es/rss.xml` (registrado en el Registro de Autoridades de Alerta de la OMM)
- Servicio Meteorológico Nacional (Argentina): `https://ssl.smn.gob.ar/CAP/AR.php`
- Defesa Civil (Brasil): `https://idapfile.mdr.gov.br/idap/api/rss/cap`
- Open-Meteo: `https://open-meteo.com` (datos CC BY 4.0)
- NOAA GOES-19 GLM: bucket público `noaa-goes19` en AWS Open Data
- Límites departamentales: geoBoundaries (gbOpen, PRY ADM1)

## Límites conocidos

- Los rayos confirman que hay tormenta eléctrica, pero no miden granizo ni cuánto llueve.
- El modelo tiene una resolución de decenas de kilómetros y no ve bien una tormenta aislada.
- Las alertas vecinas solo cuentan si son de severidad moderada o mayor y pasan a menos de 60 km.
- Nada de esto reemplaza a las alertas oficiales ni a los números de emergencia: **911** (Sistema 911), **132** (Bomberos Voluntarios), **141** (SEME).
