#!/usr/bin/env python3
"""
Alerta del tiempo · Paraguay
----------------------------
Junta datos de cuatro fuentes, los cruza por departamento y escribe
data/alertas.json para la página.

Fuentes:
  1. DMH (alertas oficiales en formato CAP)
  2. Alertas oficiales de Argentina (SMN) y Brasil (Defesa Civil), formato CAP
  3. Modelo de pronóstico (Open-Meteo, próximas 24 h)
  4. Rayos observados por satélite (GOES-19, sensor GLM, últimos 20 min)

El nivel de cada departamento sube solo cuando varias fuentes coinciden.
Ningún nivel es una alerta oficial.

Uso:  python scripts/actualizar.py
Variables opcionales:  SALIDA (ruta del JSON), CACHE (carpeta para guardar el modelo entre corridas)
"""
import datetime as dt
import io
import json
import math
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPTOS_GEOJSON = os.path.join(RAIZ, "data", "departamentos.geojson")
SALIDA = os.environ.get("SALIDA", os.path.join(RAIZ, "data", "alertas.json"))
CACHE = os.environ.get("CACHE", os.path.join(RAIZ, ".cache"))

FEED_DMH = "https://cap-sources.s3.amazonaws.com/py-dmh-es/rss.xml"
FEEDS_VECINOS = [
    ("Argentina · SMN", "https://ssl.smn.gob.ar/CAP/AR.php"),
    ("Brasil · Defesa Civil", "https://idapfile.mdr.gov.br/idap/api/rss/cap"),
]
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
GLM_BUCKET = "https://noaa-goes19.s3.amazonaws.com"
GLM_PREFIJO = "GLM-L2-LCFA"

# Caja de Paraguay (lat, lon) y caja ampliada para lo que pasa cerca de la frontera
PY_CAJA = (-27.7, -19.2, -62.7, -54.2)
CERCA_CAJA = (-29.5, -17.5, -64.5, -52.5)

MINUTOS_RAYOS = 20          # ventana de rayos
MODELO_VALIDO_MIN = 55      # cada cuánto se vuelve a pedir el modelo
PASO_GRILLA = 0.75          # grados entre puntos del modelo

# Umbrales del índice (ajustables)
U = {
    "lluvia24_1": 30, "lluvia24_2": 70,      # mm en 24 h
    "lluvia1h_1": 20, "lluvia1h_2": 40,      # mm en 1 h
    "rafaga_1": 60, "rafaga_2": 90,          # km/h
    "cape_1": 1000, "cape_2": 2500,          # J/kg, solo cuenta si el modelo prevé tormenta
    "rayos_1": 3, "rayos_2": 40,             # rayos dentro del depto en 20 min
    "salto_min": 10,                         # rayos en los últimos 10 min para hablar de "salto"
    "cerca_1": 10,                           # rayos a menos de ~40 km del depto
    "vecino_km": 60,                         # distancia para considerar cercana una alerta vecina
}

# Punto de referencia de cada departamento (su capital)
CAPITALES = {
    "PY-ASU": (-25.29, -57.60), "PY-1": (-23.406, -57.434), "PY-2": (-24.093, -57.083),
    "PY-3": (-25.386, -57.141), "PY-4": (-25.75, -56.43), "PY-5": (-25.445, -56.44),
    "PY-6": (-26.195, -56.368), "PY-7": (-27.336, -55.866), "PY-8": (-26.669, -57.146),
    "PY-9": (-25.62, -57.145), "PY-10": (-25.516, -54.616), "PY-11": (-25.313, -57.385),
    "PY-12": (-26.857, -58.30), "PY-13": (-22.547, -55.733), "PY-14": (-24.06, -54.309),
    "PY-15": (-25.093, -57.524), "PY-19": (-22.35, -60.03), "PY-16": (-21.04, -57.87),
}

AHORA = dt.datetime.now(dt.timezone.utc)
UA = "alerta-paraguay/1.0 (+https://github.com)"


# ---------------------------------------------------------------- utilidades
def log(*a):
    print(*a, file=sys.stderr, flush=True)


def descargar(url, timeout=40):
    """Descarga una URL (con 2 reintentos). Se reemplaza en las pruebas."""
    ultimo = None
    for _ in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            ultimo = e
    raise RuntimeError(f"No se pudo descargar {url}: {ultimo}")


def iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def fecha(s):
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    try:
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def dentro(lat, lon, anillo):
    """Punto en polígono (anillo = [[lat, lon], ...])."""
    c = False
    n = len(anillo)
    j = n - 1
    for i in range(n):
        yi, xi = anillo[i]
        yj, xj = anillo[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
            c = not c
        j = i
    return c


def caja(anillos):
    lats = [p[0] for a in anillos for p in a]
    lons = [p[1] for a in anillos for p in a]
    return (min(lats), max(lats), min(lons), max(lons))


def cajas_tocan(a, b, margen=0.0):
    return not (a[1] + margen < b[0] or b[1] + margen < a[0] or a[3] + margen < b[2] or b[3] + margen < a[2])


def en_caja(lat, lon, c, margen=0.0):
    return c[0] - margen <= lat <= c[1] + margen and c[2] - margen <= lon <= c[3] + margen


def sin_ns(tag):
    return tag.rsplit("}", 1)[-1]


def hijo(el, nombre):
    for h in el:
        if sin_ns(h.tag) == nombre:
            return h
    return None


def texto(el, nombre):
    h = hijo(el, nombre)
    return (h.text or "").strip() if h is not None and h.text else ""


# ---------------------------------------------------------------- departamentos
def cargar_deptos():
    gj = json.load(open(DEPTOS_GEOJSON, encoding="utf-8"))
    deptos = []
    for f in gj["features"]:
        anillos = []  # solo anillos exteriores, en [lat, lon]
        for poli in f["geometry"]["coordinates"]:
            anillos.append([[y, x] for x, y in poli[0]])
        d = {"id": f["properties"]["id"], "nombre": f["properties"]["nombre"], "anillos": anillos}
        d["caja"] = caja(anillos)
        ref = CAPITALES.get(d["id"])
        if not ref or not d_contiene(d, *ref):
            a = max(anillos, key=len)
            ref = (sum(p[0] for p in a) / len(a), sum(p[1] for p in a) / len(a))
        d["ref"] = ref
        deptos.append(d)
    return deptos


def d_contiene(d, lat, lon):
    return en_caja(lat, lon, d["caja"]) and any(dentro(lat, lon, a) for a in d["anillos"])


def depto_de(deptos, lat, lon):
    for d in deptos:
        if d_contiene(d, lat, lon):
            return d
    return None


def poligono_toca_depto(polis, d):
    """¿Algún polígono de la alerta se superpone con el departamento? (aproximado)"""
    for poli in polis:
        c = caja([poli])
        if not cajas_tocan(c, d["caja"]):
            continue
        if dentro(d["ref"][0], d["ref"][1], poli):
            return True
        for a in d["anillos"]:
            paso = max(1, len(a) // 40)
            if any(dentro(p[0], p[1], poli) for p in a[::paso]):
                return True
        paso = max(1, len(poli) // 60)
        if any(d_contiene(d, p[0], p[1]) for p in poli[::paso]):
            return True
    return False


def km(a, b):
    dla = (a[0] - b[0]) * 111.2
    dlo = (a[1] - b[1]) * 111.2 * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot(dla, dlo)


def poligono_cerca_de_depto(polis, d, km_max):
    """¿La alerta toca el departamento o pasa a menos de km_max de su borde?"""
    if poligono_toca_depto(polis, d):
        return True
    margen = km_max / 100
    for poli in polis:
        if not cajas_tocan(caja([poli]), d["caja"], margen):
            continue
        for a in d["anillos"]:
            borde = a[::max(1, len(a) // 80)]
            if any(km(p, q) <= km_max for p in poli for q in borde):
                return True
    return False


# ---------------------------------------------------------------- CAP
def enlaces_feed(xml):
    """Devuelve las URLs de un feed RSS o Atom, o None si el documento ya es un CAP."""
    raiz = ET.fromstring(xml)
    if sin_ns(raiz.tag) == "alert":
        return None
    urls = []
    for el in raiz.iter():
        n = sin_ns(el.tag)
        if n == "item":
            link = texto(el, "link")
            if not link:
                for h in el:
                    if sin_ns(h.tag) == "enclosure" and h.get("url"):
                        link = h.get("url")
            if link:
                urls.append(link)
        elif n == "entry":
            elegido = None
            for h in el:
                if sin_ns(h.tag) == "link" and h.get("href"):
                    tipo = (h.get("type") or "") + (h.get("rel") or "")
                    if elegido is None or "cap" in tipo or "xml" in tipo:
                        elegido = h.get("href")
            if elegido:
                urls.append(elegido)
    return urls


def leer_cap(xml, fuente):
    """Convierte un mensaje CAP en una lista de alertas (una por bloque <info>)."""
    raiz = ET.fromstring(xml)
    if sin_ns(raiz.tag) != "alert":
        return [], []
    ident = texto(raiz, "identifier")
    tipo = texto(raiz, "msgType") or "Alert"
    estado = texto(raiz, "status") or "Actual"
    enviado = fecha(texto(raiz, "sent"))
    refs = [r.split(",")[1] for r in texto(raiz, "references").split() if r.count(",") >= 2]
    if estado != "Actual":
        return [], []
    if tipo == "Cancel":
        return [], refs
    alertas = []
    infos = [h for h in raiz if sin_ns(h.tag) == "info"]
    # Si hay varios idiomas, preferimos español
    es = [i for i in infos if texto(i, "language").lower().startswith("es")]
    for n, info in enumerate(es or infos[:1]):
        polis, areas = [], []
        for area in info:
            if sin_ns(area.tag) != "area":
                continue
            areas.append(texto(area, "areaDesc"))
            for h in area:
                if sin_ns(h.tag) == "polygon" and h.text:
                    pts = []
                    for par in h.text.split():
                        try:
                            la, lo = par.split(",")[:2]
                            pts.append([round(float(la), 3), round(float(lo), 3)])
                        except ValueError:
                            pass
                    if len(pts) >= 3:
                        polis.append(pts)
        desde = fecha(texto(info, "onset")) or fecha(texto(info, "effective")) or enviado
        hasta = fecha(texto(info, "expires"))
        alertas.append({
            "id": f"{ident}#{n}",
            "ident": ident,
            "fuente": fuente,
            "emisor": texto(info, "senderName") or fuente,
            "evento": texto(info, "event"),
            "titular": texto(info, "headline"),
            "severidad": texto(info, "severity"),
            "urgencia": texto(info, "urgency"),
            "certeza": texto(info, "certainty"),
            "enviado": iso(enviado),
            "desde": iso(desde),
            "hasta": iso(hasta),
            "descripcion": texto(info, "description"),
            "instruccion": texto(info, "instruction"),
            "web": texto(info, "web"),
            "area": "; ".join(a for a in areas if a),
            "poligonos": polis,
        })
    return alertas, refs


def alertas_de_feed(url, fuente, maximo, filtro=None):
    xml = descargar(url)
    urls = enlaces_feed(xml)
    mensajes = [xml] if urls is None else []
    if urls:
        urls = urls[:maximo]
        with ThreadPoolExecutor(8) as ex:
            for r in ex.map(lambda u: _seguro(descargar, u), urls):
                if r is not None:
                    mensajes.append(r)
    todas, reemplazadas = [], set()
    for m in mensajes:
        try:
            a, refs = leer_cap(m, fuente)
        except ET.ParseError:
            continue
        todas += a
        reemplazadas.update(refs)
    vigentes = []
    for a in todas:
        if a["ident"] in reemplazadas:
            continue
        hasta = fecha(a["hasta"])
        if hasta and hasta < AHORA:
            continue
        if not hasta and (not a["enviado"] or fecha(a["enviado"]) < AHORA - dt.timedelta(hours=24)):
            continue
        if filtro and not filtro(a):
            continue
        vigentes.append(a)
    return vigentes, len(mensajes)


def _seguro(f, *a):
    try:
        return f(*a)
    except Exception as e:  # noqa: BLE001
        log("  aviso:", e)
        return None


# ---------------------------------------------------------------- modelo
def puntos_modelo(deptos):
    puntos = []
    la = PY_CAJA[0] + PASO_GRILLA / 2
    while la < PY_CAJA[1]:
        lo = PY_CAJA[2] + PASO_GRILLA / 2
        while lo < PY_CAJA[3]:
            d = depto_de(deptos, la, lo)
            if d:
                puntos.append((round(la, 3), round(lo, 3), d["id"]))
            lo += PASO_GRILLA
        la += PASO_GRILLA
    for d in deptos:
        puntos.append((round(d["ref"][0], 3), round(d["ref"][1], 3), d["id"]))
    return puntos


def pedir_modelo(deptos):
    puntos = puntos_modelo(deptos)
    stats = {d["id"]: {"lluvia24": 0.0, "lluvia1h": 0.0, "rafaga": 0.0, "cape": 0.0, "horasTormenta": 0} for d in deptos}
    for i in range(0, len(puntos), 50):
        trozo = puntos[i:i + 50]
        q = urllib.parse.urlencode({
            "latitude": ",".join(str(p[0]) for p in trozo),
            "longitude": ",".join(str(p[1]) for p in trozo),
            "hourly": "precipitation,wind_gusts_10m,cape,weather_code",
            "forecast_days": 2,
            "timezone": "GMT",
            "wind_speed_unit": "kmh",
        })
        datos = json.loads(descargar(f"{OPEN_METEO}?{q}"))
        if isinstance(datos, dict):
            datos = [datos]
        for p, loc in zip(trozo, datos):
            h = loc["hourly"]
            idx = [k for k, t in enumerate(h["time"])
                   if AHORA - dt.timedelta(hours=1) <= fecha(t + ":00Z" if len(t) == 16 else t) < AHORA + dt.timedelta(hours=24)]
            lluvia = [h["precipitation"][k] or 0 for k in idx]
            s = stats[p[2]]
            s["lluvia24"] = max(s["lluvia24"], round(sum(lluvia), 1))
            s["lluvia1h"] = max(s["lluvia1h"], round(max(lluvia or [0]), 1))
            s["rafaga"] = max(s["rafaga"], round(max([h["wind_gusts_10m"][k] or 0 for k in idx] or [0])))
            s["cape"] = max(s["cape"], round(max([h["cape"][k] or 0 for k in idx] or [0])))
            s["horasTormenta"] = max(s["horasTormenta"], sum(1 for k in idx if (h["weather_code"][k] or 0) >= 95))
    return stats, len(puntos)


def modelo_con_cache(deptos):
    ruta = os.path.join(CACHE, "modelo.json")
    try:
        prev = json.load(open(ruta, encoding="utf-8"))
        edad = AHORA - fecha(prev["hora"])
        if edad < dt.timedelta(minutes=MODELO_VALIDO_MIN):
            log(f"  modelo: uso el de hace {int(edad.total_seconds() // 60)} min")
            return prev["stats"], prev["hora"], prev["puntos"]
    except Exception:  # noqa: BLE001
        pass
    stats, n = pedir_modelo(deptos)
    os.makedirs(CACHE, exist_ok=True)
    json.dump({"hora": iso(AHORA), "stats": stats, "puntos": n}, open(ruta, "w", encoding="utf-8"))
    return stats, iso(AHORA), n


# ---------------------------------------------------------------- rayos (GOES-19 GLM)
PATRON_GLM = re.compile(r"_s(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})\d_")


def listar_glm(desde):
    claves = []
    horas = {desde.replace(minute=0, second=0, microsecond=0), AHORA.replace(minute=0, second=0, microsecond=0)}
    for h in sorted(horas):
        prefijo = f"{GLM_PREFIJO}/{h:%Y}/{h.timetuple().tm_yday:03d}/{h:%H}/"
        token = None
        while True:
            q = {"list-type": "2", "prefix": prefijo}
            if token:
                q["continuation-token"] = token
            raiz = ET.fromstring(descargar(f"{GLM_BUCKET}/?{urllib.parse.urlencode(q)}"))
            for c in raiz.iter():
                if sin_ns(c.tag) == "Key" and c.text:
                    m = PATRON_GLM.search(c.text)
                    if m:
                        a, doy, hh, mm, ss = map(int, m.groups())
                        t = dt.datetime(a, 1, 1, hh, mm, ss, tzinfo=dt.timezone.utc) + dt.timedelta(days=doy - 1)
                        if t >= desde:
                            claves.append((t, c.text))
            sig = [c.text for c in raiz.iter() if sin_ns(c.tag) == "NextContinuationToken"]
            if not sig:
                break
            token = sig[0]
    return sorted(claves)


def _variable(f, nombre):
    import numpy as np
    v = f[nombre]
    crudo = v[()]
    x = crudo
    if "true" in str(v.attrs.get("_Unsigned", "")).lower() and crudo.dtype.kind == "i":
        x = crudo.view(crudo.dtype.str.replace("i", "u"))
    x = x.astype("float64")
    malo = ~np.isfinite(x)
    fill = v.attrs.get("_FillValue")
    if fill is not None:
        malo |= crudo == np.asarray(fill).ravel()[0]
    esc = v.attrs.get("scale_factor")
    off = v.attrs.get("add_offset")
    if esc is not None:
        x = x * float(np.asarray(esc).ravel()[0])
    if off is not None:
        x = x + float(np.asarray(off).ravel()[0])
    return x, malo


def leer_glm(contenido):
    import h5py
    with h5py.File(io.BytesIO(contenido), "r") as f:
        if "flash_lat" not in f:
            return []
        la, m1 = _variable(f, "flash_lat")
        lo, m2 = _variable(f, "flash_lon")
        ok = ~(m1 | m2)
        if "flash_quality_flag" in f:
            ok &= f["flash_quality_flag"][()] == 0
        return [(float(a), float(b)) for a, b, k in zip(la, lo, ok) if k]


def pedir_rayos():
    desde = AHORA - dt.timedelta(minutes=MINUTOS_RAYOS)
    claves = listar_glm(desde)
    if not claves:
        raise RuntimeError("no hay archivos GLM recientes")

    def bajar(par):
        t, k = par
        return t, leer_glm(descargar(f"{GLM_BUCKET}/{urllib.parse.quote(k)}"))

    puntos = []
    with ThreadPoolExecutor(8) as ex:
        for t, rayos in ex.map(lambda p: _seguro(bajar, p) or (p[0], []), claves):
            edad = (AHORA - t).total_seconds() / 60
            for la, lo in rayos:
                if en_caja(la, lo, CERCA_CAJA):
                    puntos.append([round(la, 3), round(lo, 3), round(max(0, edad), 1)])
    ultimo = max(t for t, _ in claves)
    return puntos, len(claves), ultimo


# ---------------------------------------------------------------- índice
def calcular(deptos, modelo, rayos, oficiales, vecinos):
    salida = []
    for d in deptos:
        f = {"modelo": None, "rayos": None, "vecinos": None, "dmh": None}
        motivos = []
        datos = {}

        if modelo is not None:
            m = modelo[d["id"]]
            datos["modelo"] = m
            s = 0
            if m["lluvia24"] >= U["lluvia24_2"] or m["lluvia1h"] >= U["lluvia1h_2"]:
                s = 2
            elif m["lluvia24"] >= U["lluvia24_1"] or m["lluvia1h"] >= U["lluvia1h_1"]:
                s = 1
            if m["rafaga"] >= U["rafaga_2"]:
                s = 2
            elif m["rafaga"] >= U["rafaga_1"]:
                s = max(s, 1)
            if m["horasTormenta"] > 0 and m["cape"] >= U["cape_2"]:
                s = 2
            elif m["horasTormenta"] > 0 and m["cape"] >= U["cape_1"]:
                s = max(s, 1)
            f["modelo"] = s
            if s:
                partes = []
                if m["lluvia24"] >= U["lluvia24_1"] or m["lluvia1h"] >= U["lluvia1h_1"]:
                    partes.append(f"hasta {m['lluvia24']:.0f} mm en 24 h")
                if m["rafaga"] >= U["rafaga_1"]:
                    partes.append(f"ráfagas de {m['rafaga']:.0f} km/h")
                if m["horasTormenta"] and m["cape"] >= U["cape_2"]:
                    partes.append("tormentas fuertes")
                elif m["horasTormenta"] and m["cape"] >= U["cape_1"]:
                    partes.append("tormentas previstas")
                motivos.append("Modelo: " + ", ".join(partes))

        if rayos is not None:
            n_in = n_rec = n_ant = n_cerca = 0
            for la, lo, edad in rayos:
                if not en_caja(la, lo, d["caja"], 0.35):
                    continue
                if d_contiene(d, la, lo):
                    n_in += 1
                    if edad < 10:
                        n_rec += 1
                    else:
                        n_ant += 1
                else:
                    n_cerca += 1
            datos["rayos"] = {"dentro": n_in, "reciente": n_rec, "anterior": n_ant, "cerca": n_cerca}
            s = 2 if n_in >= U["rayos_2"] else 1 if n_in >= U["rayos_1"] else 0
            salto = n_rec >= U["salto_min"] and n_rec >= 2 * max(n_ant, 1)
            if salto:
                s = min(2, s + 1)
            por_cerca = s == 0 and n_cerca >= U["cerca_1"]
            if por_cerca:
                s = 1
            f["rayos"] = s
            if por_cerca:
                motivos.append(f"Rayos: {n_cerca} a menos de 40 km del límite")
            elif s:
                motivos.append(f"Rayos: {n_in} en 20 min" + (", en aumento" if salto else ""))

        if vecinos is not None:
            cerca = [a for a in vecinos if a["severidad"] in ("Moderate", "Severe", "Extreme")
                     and poligono_cerca_de_depto(a["poligonos"], d, U["vecino_km"])]
            f["vecinos"] = 1 if cerca else 0
            datos["vecinos"] = [a["id"] for a in cerca]
            if cerca:
                paises = sorted({a["fuente"].split(" ·")[0] for a in cerca})
                motivos.append("Alerta vigente cerca, en " + " y ".join(paises))

        if oficiales is not None:
            toca = [a for a in oficiales if poligono_toca_depto(a["poligonos"], d)]
            f["dmh"] = 1 if toca else 0
            datos["dmh"] = [a["id"] for a in toca]
            if toca:
                motivos.append("Alerta oficial de la DMH vigente")

        activas = sum(1 for v in f.values() if v)
        intensos = datos.get("rayos", {}).get("dentro", 0) >= U["rayos_2"]
        if activas == 0:
            nivel = 0
        elif activas == 1:
            nivel = 1
        elif intensos or ((f["modelo"] or 0) == 2 and (f["rayos"] or 0) >= 1):
            nivel = 3
        else:
            nivel = 2
        salida.append({"id": d["id"], "nombre": d["nombre"], "nivel": nivel, "fuentes": f,
                       "activas": activas, "motivos": motivos, **datos})
    return salida


# ---------------------------------------------------------------- principal
def main():
    log(f"Actualizando {iso(AHORA)}")
    deptos = cargar_deptos()
    fuentes = {}
    oficiales = vecinos = modelo = rayos = None
    rayos_info = {}

    log("· DMH")
    try:
        oficiales, n = alertas_de_feed(FEED_DMH, "DMH", 20)
        fuentes["dmh"] = {"ok": True, "detalle": f"{len(oficiales)} vigentes de {n} mensajes leídos"}
    except Exception as e:  # noqa: BLE001
        fuentes["dmh"] = {"ok": False, "detalle": str(e)[:200]}

    log("· Países vecinos")
    vecinos, detalles, alguno = [], [], False

    def cerca_de_py(a):
        return any(cajas_tocan(caja([p]), PY_CAJA, 1.5) for p in a["poligonos"])

    for nombre, url in FEEDS_VECINOS:
        try:
            v, n = alertas_de_feed(url, nombre, 60, cerca_de_py)
            vecinos += v
            alguno = True
            detalles.append(f"{nombre}: {len(v)} cerca")
        except Exception as e:  # noqa: BLE001
            detalles.append(f"{nombre}: sin datos")
            log("  ", nombre, e)
    fuentes["vecinos"] = {"ok": alguno, "detalle": "; ".join(detalles)}
    if not alguno:
        vecinos = None

    log("· Modelo")
    try:
        modelo, hora, n = modelo_con_cache(deptos)
        fuentes["modelo"] = {"ok": True, "detalle": f"Open-Meteo, {n} puntos, próximas 24 h", "hora": hora}
    except Exception as e:  # noqa: BLE001
        fuentes["modelo"] = {"ok": False, "detalle": str(e)[:200]}

    log("· Rayos")
    try:
        rayos, n, ultimo = pedir_rayos()
        rayos_info = {"archivos": n, "ultimo": iso(ultimo)}
        fuentes["rayos"] = {"ok": True, "detalle": f"GOES-19 GLM, {n} archivos, últimos {MINUTOS_RAYOS} min",
                            "hora": iso(ultimo)}
    except Exception as e:  # noqa: BLE001
        fuentes["rayos"] = {"ok": False, "detalle": str(e)[:200]}

    resultado = calcular(deptos, modelo, rayos, oficiales, vecinos)
    datos = {
        "generado": iso(AHORA),
        "ejemplo": False,
        "umbrales": U,
        "fuentes": fuentes,
        "oficiales": oficiales or [],
        "vecinos": vecinos or [],
        "rayos": {"puntos": sorted(rayos or [], key=lambda r: r[2])[:4000], **rayos_info},
        "deptos": resultado,
    }
    os.makedirs(os.path.dirname(SALIDA), exist_ok=True)
    with open(SALIDA, "w", encoding="utf-8") as fh:
        json.dump(datos, fh, ensure_ascii=False, separators=(",", ":"))
    for k, v in fuentes.items():
        log(f"  {k}: {'ok' if v['ok'] else 'FALLÓ'} · {v['detalle']}")
    log("Niveles:", {d["nombre"]: d["nivel"] for d in resultado if d["nivel"]})
    ok = sum(1 for v in fuentes.values() if v["ok"])
    if ok == 0:
        sys.exit("Ninguna fuente respondió")


if __name__ == "__main__":
    main()
