"""VERIFICACIÓN (solo lectura): si subo max_titulares a 10, ¿qué 2 suplentes ascendería la liga DE VERDAD?

Replica la lógica real de `Liga.completar_titulares` + `Liga.elegible` sobre el estado en vivo guardado, SIN
instanciar la liga y SIN escribir nada (solo json.load). Así comparo lo que el código elegiría contra la
variante C del estudio (DOGE 4h + ATOM), que fue elegida con una regla de diversidad que el código NO tiene.

Reglas replicadas de elegible(): es suplente; si es 🧪 (exploración) tiene que estar probada_en_practica
(≥ exploracion_min_ops_titular ops y promedio de R > exploracion_min_r_titular); ≤ max_titulares_por_moneda
por moneda; correlación < max_correlacion contra los titulares. Orden de completar_titulares: estrictas antes
que 🧪, y dentro de cada grupo por fitness descendente.

NO se replican dos chequeos que dependen del mercado/estrategia en vivo: operable() (mínimo de Binance con el
capital actual) y _parecidas() (dos estrategias casi iguales). Se marcan como "no verificado aquí" — pueden
bloquear un ascenso, así que esto dice el CANDIDATO MÁS PROBABLE, no una certeza absoluta.

Uso en el servidor:
    curl -fsSL <raw-url>/fabrica/verificar_10.py | docker exec -i $(docker ps -q -f name=orangutanjh_fabrica | head -1) python -
"""
import json
import os

from fabrica.config import cargar_config
from fabrica import cuenta as C


def _moneda(simbolo):
    return simbolo.split("/")[0]


def main():
    cfg = cargar_config()
    L = cfg.get("liga") or {}
    max_corr = float(L.get("max_correlacion", 0.5))
    max_moneda = int(L.get("max_titulares_por_moneda", 2))
    min_ops = int(L.get("exploracion_min_ops_titular", 5))
    min_r = float(L.get("exploracion_min_r_titular", 0.0))
    objetivo = 10

    vivo = os.getenv("FABRICA_VIVO") or cfg["datos"].get("vivo") or ""
    ruta = os.path.join(vivo, "estado_liga.json") if vivo else ""
    if not ruta or not os.path.exists(ruta):
        print("⚠️ No encontré el estado en vivo. Corré esto en el servidor. No invento datos.")
        return
    estado = json.load(open(ruta, encoding="utf-8"))
    bots = list(estado.get("bots", {}).values())
    titulares = [b for b in bots if b.get("rol") == "titular"]
    suplentes = [b for b in bots if b.get("rol") == "suplente"]

    def probada(b):
        rs = [t["r"] for t in b.get("trades", [])]
        return len(rs) >= min_ops and (sum(rs) / len(rs) > min_r if rs else False)

    def rd(b):
        return b.get("retornos_diarios") or {}

    def elegible(b, equipo):
        if b.get("posicion") is not None:
            return False, "tiene posición abierta"
        if b.get("nivel") == "exploracion" and not probada(b):
            rs = [t["r"] for t in b.get("trades", [])]
            prom = (sum(rs) / len(rs)) if rs else 0.0
            return False, f"🧪 no probada en práctica ({len(rs)} ops, prom {prom:+.2f}R; pide ≥{min_ops} y >{min_r})"
        if sum(1 for t in equipo if t["simbolo"] == b["simbolo"]) >= max_moneda:
            return False, f"ya hay {max_moneda} de {_moneda(b['simbolo'])}"
        peor = max((abs(C.correlacion(rd(b), rd(t))) for t in equipo), default=0.0)
        if peor >= max_corr:
            return False, f"correlación {peor:.2f} ≥ {max_corr}"
        return True, f"OK (corr máx {peor:.2f})"

    # Orden real de completar_titulares: estrictas primero, después por fitness desc.
    candidatos = sorted(suplentes, key=lambda b: (b.get("nivel") != "exploracion", b.get("fitness", 0.0)), reverse=True)

    print("🔎 VERIFICACIÓN — ¿qué ascendería la liga de VERDAD al subir a 10? (solo lectura, no toca nada)")
    print(f"Titulares hoy: {len(titulares)} · suplentes: {len(suplentes)} · objetivo: {objetivo}")
    print(f"Reglas: ≤{max_moneda}/moneda · correlación<{max_corr} · 🧪 probada ≥{min_ops} ops y prom>{min_r}")
    print("Monedas de titulares hoy: " + ", ".join(sorted({_moneda(t['simbolo']) for t in titulares})))
    print("\nOrden de evaluación (estrictas primero, luego fitness desc). Ascienden los primeros elegibles:\n")

    equipo = list(titulares)
    ascendidos = []
    mostrados = 0
    for b in candidatos:
        if len(equipo) >= objetivo:
            break
        ok, motivo = elegible(b, equipo)
        nivel = "🧪" if b.get("nivel") == "exploracion" else "estricta"
        marca = "⬆️ ASCIENDE" if ok else "  —"
        if ok or mostrados < 12:  # muestra los elegibles y hasta 12 descartes para ver por qué no entran
            print(f"  {marca}  {b['id']} {_moneda(b['simbolo'])} {b['tf']} [{nivel}] fit={b.get('fitness',0):.3f} · {motivo}")
            mostrados += 1 if not ok else 0
        if ok:
            equipo.append(b)
            ascendidos.append(b)

    print("\n━━━ RESULTADO ━━━")
    if len(ascendidos) < objetivo - len(titulares):
        print(f"⚠️ Solo {len(ascendidos)} suplente(s) cumplen hoy. La liga NO llegaría a 10 ya mismo; entraría(n) "
              "cuando otras se prueben en práctica.")
    picks = ", ".join(f"{b['id']} {_moneda(b['simbolo'])} {b['tf']}" for b in ascendidos) or "ninguno"
    print(f"La liga ascendería: {picks}")
    print("Variante C del estudio quería: DOGE 4h (b1d7055047) + ATOM 1h (14f23fa1e9)")
    coincide = {b["id"] for b in ascendidos} == {"b1d7055047", "14f23fa1e9"}
    print(("✅ COINCIDE con la variante C." if coincide else
           "❌ NO coincide con C: subir el número NO reproduce la variante C. Para lograr C haría falta un cambio "
           "en la regla de selección (tope 1 DOGE / preferir moneda nueva), no solo cambiar max_titulares."))
    print("\n(Nota: no se verificó operable()=mínimo de Binance ni _parecidas(); podrían bloquear un ascenso. "
          "Esto es el candidato MÁS PROBABLE, no certeza absoluta.)")


if __name__ == "__main__":
    main()
