from trace_lens.app import background_jobs
from trace_lens.config import Settings


def _settings(**kw):
    return Settings(prometheus_url="http://p", tempo_url="http://t", **kw)


def test_por_defecto_corren_detector_y_anatomia():
    assert background_jobs(_settings()) == ["detector", "anatomy"]


def test_con_hosts_de_la_ec2_vieja_corre_su_muestra():
    assert background_jobs(_settings(legacy_hosts="msprod.internal-utn.org")) == ["detector", "anatomy", "legacy"]
    assert background_jobs(_settings(legacy_hosts="msprod.internal-utn.org", legacy_seconds=0)) == [
        "detector",
        "anatomy",
    ]
    assert background_jobs(_settings(legacy_hosts="x", poll_seconds=0)) == []


def test_poll_cero_apaga_todo_y_solo_responde_consultas():
    assert background_jobs(_settings(poll_seconds=0)) == []
    assert background_jobs(_settings(poll_seconds=0, anatomy_seconds=900)) == []


def test_anatomia_apagada():
    assert background_jobs(_settings(anatomy_seconds=0)) == ["detector"]
