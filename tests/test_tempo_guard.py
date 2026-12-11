import threading
import time

import pytest

from trace_lens.tempo_guard import TempoBusy, TempoGuard


def test_recorta_limit_spss_y_ventana():
    g = TempoGuard(max_limit=100, max_spss=20, max_window_s=3600)
    start, end, limit, spss = g.clamp_search(0, 10_000, 500, 300)
    assert (start, end, limit, spss) == (10_000 - 3600, 10_000, 100, 20)
    # Dentro de los topes no cambia nada.
    assert g.clamp_search(9_000, 10_000, 5, 3) == (9_000, 10_000, 5, 3)
    # Valores absurdos quedan en el mínimo.
    assert g.clamp_search(9_000, 10_000, 0, 0)[2:] == (1, 1)


def test_tempo_ocupado_espera_y_falla_si_no_se_libera():
    g = TempoGuard(max_concurrent=1, wait_s=0.05)
    release = threading.Event()

    def busy():
        with g.slot():
            release.wait(1)

    t = threading.Thread(target=busy)
    t.start()
    time.sleep(0.02)
    started = time.monotonic()
    with pytest.raises(TempoBusy), g.slot():
        pass
    assert time.monotonic() - started >= 0.04
    release.set()
    t.join()
    # Libre otra vez: entra.
    with g.slot():
        pass


def test_tempo_ocupado_es_un_oserror_para_que_las_rutas_respondan_502():
    assert issubclass(TempoBusy, OSError)


def test_cuenta_las_consultas_rechazadas():
    g = TempoGuard(max_concurrent=1, wait_s=0.01)
    with g.slot(), pytest.raises(TempoBusy), g.slot():
        pass
    assert g.stats()["rejected"] == 1
    assert g.stats()["in_flight"] == 0
