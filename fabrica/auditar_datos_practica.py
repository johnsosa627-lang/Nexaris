"""AUDITORÍA DE DATOS (SOLO LECTURA) para el estudio de umbral de práctica en vivo.

Mide qué datos REALES de práctica existen en `operaciones.csv`, que es un registro append-only de TODAS
las operaciones de TODOS los bots (incluidos los que después se descartaron) → fuente libre de sesgo de
supervivencia. Responde si hay datos suficientes para comparar umbrales de 5/10/15/20 prácticas.

No toca estado, config, estrategias ni riesgo. Solo lee y cuenta.
"""
import csv
import json
import os
from collections import Counter, defaultdict

from fabrica.config import cargar_config


def main():
    cfg = cargar_config()
    carpeta = cfg["datos"]["carpeta"]
    ruta = os.path.join(carpeta, "operaciones.csv")
    print("🔎 AUDITORÍA DE DATOS — estudio de umbral de práctica en vivo (SOLO LECTURA)")
    if not os.path.exists(ruta):
        print(f"⚠️ No existe {ruta}. Sin registro de operaciones no se puede hacer el estudio.")
        return
    with open(ruta, encoding="utf-8") as fh:
        filas = list(csv.DictReader(fh))
    print(f"Archivo: {ruta}")
    print(f"Operaciones registradas: {len(filas)}")
    if not filas:
        print("Vacío: sin datos.")
        return

    fechas = sorted(f["fecha"] for f in filas if f.get("fecha"))
    print(f"Rango de fechas: {fechas[0][:10]} a {fechas[-1][:10]}")

    porbot = defaultdict(list)
    for f in filas:
        porbot[f["bot"]].append(f)
    for b in porbot:
        porbot[b].sort(key=lambda x: x.get("fecha", ""))
    print(f"Bots distintos en el registro: {len(porbot)}")

    # Operaciones de PRÁCTICA = rol 'suplente'.
    practica = {b: [f for f in fs if f.get("rol") == "suplente"] for b, fs in porbot.items()}

    print("\n¿Cuántos bots alcanzan cada umbral de práctica, y cuántos datos quedan DESPUÉS para validar?")
    for N in (5, 10, 15, 20):
        bots_N = [b for b, p in practica.items() if len(p) >= N]
        post = []
        for b in bots_N:
            fecha_N = practica[b][N - 1].get("fecha", "")
            despues = [x for x in porbot[b] if x.get("fecha", "") > fecha_N]
            post.append(len(despues))
        con_post = sum(1 for x in post if x > 0)
        post.sort()
        mediana = post[len(post) // 2] if post else 0
        total_post = sum(post)
        print(f"  Umbral {N:2d}: {len(bots_N):3d} bots llegan a {N} prácticas · "
              f"{con_post} con operaciones DESPUÉS · mediana post = {mediana} · total post = {total_post}")

    # Chequeo de supervivencia: bots del registro que YA NO están en el estado.
    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    ruta_e = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if ruta_e and os.path.exists(ruta_e):
        est = json.load(open(ruta_e, encoding="utf-8"))
        en_estado = set(est.get("bots", {}))
        descartados = [b for b in porbot if b not in en_estado]
        print(f"\nBots en el registro que YA NO están en el estado (descartados): {len(descartados)} de {len(porbot)}")
        print("  → El registro SÍ conserva los descartados: el estudio puede evitar el sesgo de supervivencia.")
    else:
        print("\n⚠️ No encontré el estado en vivo para el chequeo de supervivencia (uso solo el registro igual).")

    modos = Counter(f.get("modo") for f in filas)
    roles = Counter(f.get("rol") for f in filas)
    print(f"\nOperaciones por modo: {dict(modos)}")
    print(f"Operaciones por rol: {dict(roles)}")

    print("\n━━━ LECTURA ━━━")
    print("Para que el estudio sea confiable en un umbral N hacen falta BASTANTES bots que lleguen a N prácticas")
    print("Y que además tengan suficientes operaciones DESPUÉS (validación). Si para 15-20 hay pocos bots o poco")
    print("'post', esos umbrales no darán una conclusión estadísticamente confiable (condición #9), y lo diré claro.")


if __name__ == "__main__":
    main()
