"""Crea los dos archivos pequeños de un día a partir del archivo grande (datos/AAAA-MM-DD.json).

  - datos/AAAA-MM-DD-indice.json: una línea por noticia, sin textos, y las recogidas (horas y fallos).
  - datos/AAAA-MM-DD-temas.json: las noticias agrupadas por tema (también entre idiomas),
    ordenadas de más periódicos a menos, marcando los periódicos que tienen el mismo texto.

Se ejecuta después de recoger.py. Si falla, la recogida no se estropea (el archivo grande ya está guardado).
Uso: python archivos_pequenos.py [AAAA-MM-DD]   (sin fecha = hoy, hora de Canarias)

Creado el 06-dic-2026 (mantenimiento semanal).
"""

import json
import re
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

ZONA = ZoneInfo("Atlantic/Canary")
DATOS = Path(__file__).parent / "datos"
MODELO = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DISTANCIA_TEMA = 0.35        # cuanto más baja, más estrictos son los temas (0 = idénticos). Ajustar tras ver resultados
PARECIDO_TEXTO = 0.5         # parte de frases compartidas para decir «mismo texto»


# ---------- Índice ----------

def hora_de(n):
    if n.get("publicada"):
        return n["publicada"], "publicada"
    return n.get("vista"), "vista"


def estado_corto(n):
    e = n.get("texto_estado") or "sin_texto"
    if e.startswith("no_descargado"):
        return "no_descargado"
    if e.startswith("cortado"):
        return "cortado"
    if e.startswith("no_pedido"):
        return "solo_titular"
    if e == "rss (puede estar incompleto)" or e.startswith("puede estar incompleto"):
        return "puede_estar_incompleto"
    if e == "rss":
        return "descargado"
    return e


def linea_indice(n):
    hora, tipo = hora_de(n)
    return {"periodico": n["fuente"], "bloque": n.get("bloque_principal") or n["bloque"],
            "titulo": n["titulo"], "hora": hora, "tipo_hora": tipo,
            "enlace": n["enlace"], "texto": estado_corto(n)}


def resumen_recogidas(datos):
    salida = []
    for r in datos["recogidas"]:
        salida.append({"hora": r["hora"], "noticias_nuevas": r.get("noticias_nuevas"),
                       "fallos": [f"{f['fuente']}: {f['error'][:80]}" for f in r["fallos"]]})
    return salida


# ---------- Temas ----------

def normalizar(texto):
    texto = unicodedata.normalize("NFKD", texto.lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9 ]+", " ", texto)


def frases(texto, n=6):
    palabras = normalizar(texto).split()
    return {" ".join(palabras[i:i + n]) for i in range(0, max(len(palabras) - n + 1, 0))}


def vectores(textos):
    """Devuelve (matriz normalizada, método). Usa el modelo multilingüe; si no está, uno simple."""
    try:
        from sentence_transformers import SentenceTransformer
        modelo = SentenceTransformer(MODELO, device="cpu")
        m = modelo.encode(textos, batch_size=64, normalize_embeddings=True, show_progress_bar=False)
        return np.asarray(m), "modelo multilingüe"
    except ImportError:
        from sklearn.feature_extraction.text import TfidfVectorizer
        m = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=2).fit_transform(textos)
        return m, "respaldo sin modelo (no junta idiomas distintos)"


def agrupar(m):
    from sklearn.cluster import AgglomerativeClustering
    if m.shape[0] < 2:
        return np.zeros(m.shape[0], dtype=int)
    parecido = m @ m.T                       # los vectores ya están normalizados
    parecido = parecido.toarray() if hasattr(parecido, "toarray") else np.asarray(parecido)
    distancia = np.clip(1 - parecido, 0, 2)
    np.fill_diagonal(distancia, 0)
    return AgglomerativeClustering(n_clusters=None, metric="precomputed", linkage="average",
                                   distance_threshold=DISTANCIA_TEMA).fit_predict(distancia)


def mismo_texto(noticias):
    """Grupos de periódicos distintos que publican el mismo texto (o el mismo título exacto)."""
    sets = [frases(n.get("texto") or "") for n in noticias]
    titulos = [normalizar(n["titulo"]).strip() for n in noticias]
    padre = list(range(len(noticias)))

    def raiz(i):
        while padre[i] != i:
            padre[i] = padre[padre[i]]
            i = padre[i]
        return i

    for i in range(len(noticias)):
        for j in range(i + 1, len(noticias)):
            if noticias[i]["fuente"] == noticias[j]["fuente"]:
                continue
            igual = titulos[i] and titulos[i] == titulos[j]
            a, b = sets[i], sets[j]
            if not igual and len(a) >= 20 and len(b) >= 20:
                igual = len(a & b) / min(len(a), len(b)) >= PARECIDO_TEXTO
            if igual:
                padre[raiz(i)] = raiz(j)
    grupos = {}
    for i in range(len(noticias)):
        grupos.setdefault(raiz(i), set()).add(noticias[i]["fuente"])
    return [sorted(g) for g in grupos.values() if len(g) > 1]


def titulo_tema(noticias):
    """Título del tema: el de un periódico en español si lo hay; si no, el primero que salió."""
    espanol = [n for n in noticias if n.get("bloque_principal") in ("España", "Canarias", "Fuerteventura")]
    elegida = min(espanol or noticias, key=lambda n: hora_de(n)[0] or "")
    return elegida["titulo"]


def crear_temas(datos, faltan):
    noticias = [n for n in datos["noticias"] if (n.get("texto_estado") or "") != "solo_video"]
    textos = [f"{n['titulo']}. {(n.get('resumen') or '')[:300]}" for n in noticias]
    m, metodo = vectores(textos)
    etiquetas = agrupar(m)
    por_tema = {}
    for n, e in zip(noticias, etiquetas):
        por_tema.setdefault(int(e), []).append(n)

    temas = []
    for lista in por_tema.values():
        if len({n["fuente"] for n in lista}) < 2:
            continue                       # las de un solo periódico ya están en el índice
        lista.sort(key=lambda n: hora_de(n)[0] or "")
        periodicos = sorted({n["fuente"] for n in lista})
        iguales = mismo_texto(lista)
        repetidos = sum(len(g) - 1 for g in iguales)
        temas.append({
            "titulo": titulo_tema(lista),
            "periodicos": len(periodicos),
            "fuentes_independientes": len(periodicos) - repetidos,
            "bloques": sorted({n.get("bloque_principal") or n["bloque"] for n in lista}),
            "mismo_texto": iguales,
            "articulos": [{"periodico": n["fuente"], "titulo": n["titulo"], "hora": hora_de(n)[0],
                           "enlace": n["enlace"]} for n in lista],
        })
    temas.sort(key=lambda t: (-t["periodicos"], -t["fuentes_independientes"],
                              -len(t["articulos"]), t["titulo"]))
    return {"fecha": datos["fecha"], "metodo": metodo, "faltan": faltan,
            "nota": ("«periodicos» cuenta periódicos distintos; «fuentes_independientes» cuenta como 1 "
                     "los que tienen el mismo texto. Solo hay temas de 2 o más periódicos: el resto está en el índice. Los periódicos de «faltan» no están en este archivo "
                     "(o fallaron alguna vez hoy): el número real puede ser mayor."),
            "temas": temas}


def periodicos_que_faltan(datos):
    faltan = {}
    for r in datos["recogidas"]:
        for c in r.get("leer_con_chrome", []):
            faltan[c["fuente"]] = "se lee con Chrome"
        for f in r["fallos"]:
            if faltan.get(f["fuente"]) != "se lee con Chrome":
                faltan[f["fuente"]] = "falló en alguna recogida"
    return [{"periodico": k, "motivo": v} for k, v in sorted(faltan.items())]


# ---------- Guardar ----------

def escribir_lineas(ruta, cabecera, clave, lineas):
    """JSON válido con una noticia (o un tema) por línea, para que se lea fácil."""
    partes = [json.dumps(cabecera, ensure_ascii=False)[:-1] + f', "{clave}": [']
    partes.append(",\n".join(json.dumps(x, ensure_ascii=False) for x in lineas))
    partes.append("]}\n")
    ruta.write_text("\n".join(partes), encoding="utf-8")


def main():
    dia = sys.argv[1] if len(sys.argv) > 1 else datetime.now(ZONA).date().isoformat()
    datos = json.loads((DATOS / f"{dia}.json").read_text(encoding="utf-8"))

    lineas = sorted((linea_indice(n) for n in datos["noticias"]), key=lambda x: x["hora"] or "")
    cabecera = {"fecha": dia, "zona_horaria": "Atlantic/Canary",
                "recogidas": resumen_recogidas(datos), "total_noticias": len(lineas)}
    escribir_lineas(DATOS / f"{dia}-indice.json", cabecera, "noticias", lineas)
    print(f"Índice: {len(lineas)} noticias.")

    t = crear_temas(datos, periodicos_que_faltan(datos))
    temas = t.pop("temas")
    escribir_lineas(DATOS / f"{dia}-temas.json", t, "temas", temas)
    print(f"Temas: {len(temas)} ({t['metodo']}). "
          f"Con 3 o más periódicos: {sum(1 for x in temas if x['periodicos'] >= 3)}.")


if __name__ == "__main__":
    main()
