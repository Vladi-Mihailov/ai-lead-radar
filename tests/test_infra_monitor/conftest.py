from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from infra_monitor.engine import Engine
from infra_monitor.model import CheckSpec, PaymentItem, Result, Severity
from infra_monitor.report import daily_report
from infra_monitor.state import State

T0 = datetime(2026, 12, 24, 19, 50, tzinfo=timezone.utc)  # 23:50 Tbilisi


class Clock:
    def __init__(self, start: datetime = T0):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> datetime:
        self.now += timedelta(**kw)
        return self.now


def ge_specs() -> dict[str, CheckSpec]:
    specs = [
        CheckSpec("net.monitor", "Интернет сервера мониторинга", kind="network", group="Мониторинг"),
        CheckSpec("server.ge", "REDNET Georgia", kind="server", group="GE", depends_on=["net.monitor"],
                  affects=["ProtocolGEbot", "KGM", "SS.ge"]),
        CheckSpec("probe.ge", "Зонд на сервере REDNET Georgia", kind="monitor", depends_on=["server.ge"]),
        CheckSpec("ge.unit.georgia-collector", "police.ge коллектор", kind="service",
                  depends_on=["probe.ge"]),
        CheckSpec("ge.unit.kgm-relay", "KGM relay", kind="service", depends_on=["probe.ge"]),
        CheckSpec("server.de", "DE prod", kind="server", depends_on=["net.monitor"]),
        CheckSpec("de.timer.rent-backup", "Резервная копия рент-бота", kind="backup", depends_on=["server.de"]),
        CheckSpec("tls.osagogo24", "osagogo24.ru", kind="cert", fail_threshold=1, recover_threshold=1),
    ]
    return {s.id: s for s in specs}


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def sent():
    return []


@pytest.fixture
def engine(tmp_path, sent):
    state = State(tmp_path / "state.db")
    eng = Engine(specs=ge_specs(), state=state, send=sent.append,
                 payments=[PaymentItem("rednet", "REDNET Georgia", date(2027, 1, 25),
                                       amount="по счёту REDNET", where="личный кабинет REDNET")],
                 report_builder=daily_report)
    yield eng
    state.close()


def ok(cid: str, summary: str = "доступен") -> Result:
    return Result(cid, Severity.OK, summary)


def crit(cid: str, summary: str = "недоступен", detail: str = "") -> Result:
    return Result(cid, Severity.CRITICAL, summary, detail)


def warn(cid: str, summary: str = "деградация") -> Result:
    return Result(cid, Severity.WARNING, summary)
