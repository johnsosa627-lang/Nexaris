import pytest

from fabrica import estudio_freno_empates as S


def test_el_dia_16_12_con_la_regla_actual_frena_y_con_25pct_no():
    dia = [-1.0, -0.007, 1.5]  # stop completo, BTC -0,11 USDT (casi empate), y una que habría ganado
    actual = S.simular_dia(dia, 0.0, "ignora")
    assert actual["freno"] == "seguidas" and actual["omitidas"] == 1
    nueva = S.simular_dia(dia, 0.25, "ignora")
    assert nueva["freno"] == "" and nueva["tomadas"] == dia


def test_ignora_sigue_frenando_dos_perdidas_de_verdad_separadas_por_un_empate():
    dia = [-1.0, -0.05, -1.0, 2.0]
    assert S.simular_dia(dia, 0.25, "ignora")["omitidas"] == 1
    assert S.simular_dia(dia, 0.25, "reinicia")["omitidas"] == 0  # la permisiva deja pasar la tercera


def test_freno_por_perdida_del_dia_en_R():
    assert S.simular_dia([-1.0, 0.5, -1.0, 0.5, -1.0], 0.25, "ignora", limite_dia_R=2.0)["freno"] == "perdida_dia"


def test_comparar_mide_las_operaciones_extra():
    dias = [[-1.0, -0.007, 1.5], [0.5, -1.0, -1.0, 3.0]]
    res = S.comparar(dias, umbrales=[0.25], politicas=["ignora"])
    assert set(res) == {"actual", "25% ignora"}
    a, n = res["actual"], res["25% ignora"]
    assert a["dias_freno"] == 2 and n["dias_freno"] == 1
    assert n["extra_ops"] == 1 and n["extra_R"] == pytest.approx(1.5)
    assert a["operaciones"] + a["omitidas"] == n["operaciones"] + n["omitidas"] == 7


def test_sinteticos_reproducibles_y_con_casi_empates():
    d1 = S.dias_sinteticos(200, semilla=1)
    assert d1 == S.dias_sinteticos(200, semilla=1)
    todas = [r for d in d1 for r in d]
    empates = sum(-0.15 <= r <= 0.05 for r in todas) / len(todas)
    assert 0.15 < empates < 0.30


def test_lee_operaciones_reales_por_cuenta_y_dia(tmp_path):
    ruta = tmp_path / "operaciones.csv"
    ruta.write_text(
        "fecha,bot,rol,modo,simbolo,tf,lado,entrada,salida,cantidad,r,pnl_usdt,motivo\n"
        "2026-12-16T14:26:00+00:00,b1,titular,testnet,BTC,15m,LONG,1,1,1,-0.007,-0.11,stop\n"
        "2026-12-16T05:00:00+00:00,b2,titular,testnet,ADA,15m,SHORT,1,1,1,-1.0,-14.0,stop\n"
        "2026-12-16T06:00:00+00:00,b3,suplente,papel,ADA,15m,SHORT,1,1,1,-1.0,-14.0,stop\n"
        "2026-12-16T07:00:00+00:00,b4,titular,real,XRP,1h,SHORT,1,1,1,0.9,0.7,tp\n", encoding="utf-8")
    d = S.dias_de_csv(str(ruta))
    assert d["practica"] == [[-1.0, -0.007]]  # ordenadas por hora, sin suplentes
    assert d["real"] == [[0.9]]


def test_main_sintetico_corre(capsys):
    S.main(["--sintetico"])
    out = capsys.readouterr().out
    assert "25% ignora" in out and "actual" in out
