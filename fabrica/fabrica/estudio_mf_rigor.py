"""MARTÍN FIERRO — FRENTE E: rigor anti-sobreajuste (SOLO LECTURA, matemática pura).

Este módulo NO opera, NO toca producción y NO necesita velas: son funciones puras que los demás frentes
(A maker, B régimen, C momentum transversal, D cartera) usan para VALIDARSE. Sin esto, cualquier número
"fuera de muestra" que saquen los otros frentes no es confiable.

Aporta tres cosas que hoy la fábrica no tiene:

1) VENTANAS WALK-FORWARD PURGADAS (`ventanas_walkforward`): en vez de un único corte entrenamiento/examen,
   varios cortes caminando hacia adelante, con un EMBARGO (hueco) entre el final del entrenamiento y el inicio
   del examen para que una operación abierta a caballo de los dos no filtre información del futuro.

2) PBO — Probabilidad de Sobreajuste del Backtest (`pbo_cscv`), método CSCV de Bailey, Borwein, López de Prado
   y Zhu (2015). Responde: "de todas las formas de partir la historia, ¿con qué frecuencia la estrategia que
   parece mejor en la muestra de selección queda por debajo de la mediana fuera de muestra?" Un PBO alto (→0.5)
   significa que elegir 'la mejor' es básicamente tirar la moneda: sobreajuste. La vara de John es PBO < 0.20.

3) EL PROTOCOLO SIN REUTILIZACIÓN (documentado abajo y sostenido por estas funciones): se elige en
   ENTRENAMIENTO, se afina en VALIDACIÓN, y se MIDE UNA SOLA VEZ en un EXAMEN que nunca se volvió a tocar.
   No se puede "ajustar contra el examen y volver a presentar el mismo examen como prueba independiente".

La matemática del Sharpe deflado (DSR/PSR) ya vive en estudio_martin_fierro; acá está lo que falta.

EL PROTOCOLO (cómo lo usan A/B/C/D, para que la prueba fuera de muestra sea honesta):

    [--------- ENTRENAMIENTO ---------][-- VALIDACIÓN --][== EXAMEN (sellado) ==]
      generar y rankear candidatas      elegir 1 config     medir UNA vez; nunca
      (aquí vive el sobreajuste)         y sus parámetros    se usa para ajustar

  - Toda la BÚSQUEDA (generar familias, barrer parámetros, elegir titulares) ocurre en ENTRENAMIENTO.
  - La VALIDACIÓN elige entre un puñado chico de finalistas y fija parámetros. Su desempeño NO es la prueba.
  - El EXAMEN se mide una sola vez, al final, sobre el equipo ya congelado. Ese número es el que cuenta, y va
    acompañado del PBO (sobre entrenamiento+validación) y del Sharpe deflado. Si el examen se "mira" para
    cambiar algo, deja de ser examen: entonces el resultado se marca como NO independiente.
"""
import math
from itertools import combinations
from typing import Callable, Optional

import numpy as np


# ------------------------- desempeño por columna (estrategia) -------------------------
def sharpe_columnas(M: np.ndarray) -> np.ndarray:
    """Sharpe por operación (media/desvío, sin anualizar) de cada columna de M (filas = períodos/operaciones,
    columnas = estrategias). Columna con <2 datos o desvío ~0 → 0.0 (ni gana ni pierde por azar numérico)."""
    M = np.asarray(M, dtype=float)
    if M.ndim != 2:
        raise ValueError("M debe ser una matriz (períodos × estrategias)")
    n = M.shape[0]
    if n < 2:
        return np.zeros(M.shape[1])
    media = M.mean(axis=0)
    desvio = M.std(axis=0, ddof=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        sr = np.where(desvio > 1e-12, media / desvio, 0.0)
    return np.asarray(sr, dtype=float)


# ------------------------- PBO por CSCV -------------------------
def pbo_cscv(M: np.ndarray, S: int = 12, desempeno: Optional[Callable[[np.ndarray], np.ndarray]] = None) -> dict:
    """Probabilidad de Sobreajuste del Backtest (CSCV).

    M: matriz de retornos por período (filas) y estrategia (columna). Hace falta más de una estrategia: el PBO
       mide el riesgo de ELEGIR entre varias.
    S: cantidad de bloques temporales (par). Se prueban TODAS las formas C(S, S/2) de repartir la mitad de los
       bloques como muestra de selección (IS) y la otra mitad como fuera de muestra (OOS).

    Para cada reparto: se elige la mejor estrategia IS (por `desempeno`, Sharpe por defecto), se mira su rango
    OOS, ω = rango relativo en (0,1), y λ = logit(ω). PBO = fracción de repartos con λ ≤ 0 (la 'mejor' quedó
    en la mitad de abajo fuera de muestra). PBO bajo = elegir la mejor se sostiene fuera de muestra.
    """
    M = np.asarray(M, dtype=float)
    if M.ndim != 2:
        raise ValueError("M debe ser una matriz (períodos × estrategias)")
    T, N = M.shape
    if N < 2:
        return {"pbo": float("nan"), "n_comb": 0, "N": N, "S": S, "suficiente": False,
                "motivo": "se necesita más de una estrategia para medir sobreajuste de selección"}
    if S % 2 != 0:
        raise ValueError("S (cantidad de bloques) debe ser par para CSCV")
    if T < S * 2:
        return {"pbo": float("nan"), "n_comb": 0, "N": N, "S": S, "suficiente": False,
                "motivo": f"datos insuficientes: {T} períodos para {S} bloques (hacen falta al menos {S * 2})"}

    desempeno = desempeno or sharpe_columnas
    bloques = np.array_split(np.arange(T), S)
    lambdas = []
    eps = 1.0 / (N + 1.0)
    for IS in combinations(range(S), S // 2):
        IS = set(IS)
        fil_is = np.concatenate([bloques[b] for b in range(S) if b in IS])
        fil_oos = np.concatenate([bloques[b] for b in range(S) if b not in IS])
        r_is = np.asarray(desempeno(M[fil_is]), dtype=float)
        r_oos = np.asarray(desempeno(M[fil_oos]), dtype=float)
        n_star = int(np.argmax(r_is))
        # rango relativo OOS de la elegida: fracción de estrategias que NO la superan
        rango = float(np.mean(r_oos <= r_oos[n_star]))
        w = min(max(rango, eps), 1.0 - eps)
        lambdas.append(math.log(w / (1.0 - w)))
    lam = np.asarray(lambdas, dtype=float)
    return {
        "pbo": float(np.mean(lam <= 0.0)),
        "n_comb": int(len(lam)),
        "lambda_medio": float(lam.mean()),
        "N": N, "S": S, "suficiente": True,
    }


# ------------------------- ventanas walk-forward purgadas -------------------------
def ventanas_walkforward(n: int, n_bloques: int = 5, embargo_frac: float = 0.01) -> list:
    """Ventanas walk-forward de ventana creciente, con embargo (purga) entre entrenamiento y examen.

    n: cantidad de observaciones ordenadas en el tiempo (velas u operaciones).
    Devuelve una lista de (entrenamiento, examen), cada uno un par (desde, hasta) de índices [desde, hasta).
    El primer bloque queda como entrenamiento inicial; cada bloque siguiente es un examen, entrenando con todo
    lo anterior MENOS un embargo de `embargo_frac*n` observaciones pegado al examen (evita el filtrado del
    futuro por operaciones a caballo del corte)."""
    if n_bloques < 2:
        raise ValueError("n_bloques debe ser al menos 2")
    if n < n_bloques * 2:
        return []
    emb = int(round(embargo_frac * n))
    cortes = [int(round(n * i / n_bloques)) for i in range(n_bloques + 1)]
    ventanas = []
    for i in range(1, n_bloques):
        tr_fin = cortes[i]
        train = (0, max(0, tr_fin - emb))
        test = (cortes[i], cortes[i + 1])
        if train[1] - train[0] >= 1 and test[1] - test[0] >= 1:
            ventanas.append((train, test))
    return ventanas


# ------------------------- veredicto del rigor (puro, testeable) -------------------------
def aprueba_rigor(dsr_examen: float, pbo: float, dsr_min: float = 0.90, pbo_max: float = 0.20) -> dict:
    """La vara de John sobre el EXAMEN sellado: ventaja demostrada sii DSR ≥ 0.90 y PBO < 0.20.

    Devuelve {aprueba, motivos}. Si el PBO no se pudo medir (datos insuficientes), NO aprueba y lo dice: nunca
    se da por buena una ventaja que no se pudo validar."""
    motivos = []
    pbo_ok = (pbo == pbo) and pbo < pbo_max  # NaN falla
    dsr_ok = dsr_examen >= dsr_min
    if not (pbo == pbo):
        motivos.append("No se pudo medir el PBO (datos insuficientes): no se puede demostrar la ventaja.")
    else:
        motivos.append(f"PBO {pbo:.2f} {'<' if pbo_ok else '≥'} {pbo_max} "
                       f"({'bajo: elegir la mejor se sostiene' if pbo_ok else 'alto: riesgo de sobreajuste'}).")
    motivos.append(f"DSR examen {dsr_examen:.2f} {'≥' if dsr_ok else '<'} {dsr_min} "
                   f"({'sobrevive la deflación' if dsr_ok else 'no sobrevive la deflación'}).")
    return {"aprueba": bool(dsr_ok and pbo_ok), "motivos": motivos}
