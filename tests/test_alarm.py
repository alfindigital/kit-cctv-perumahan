"""Tes alarm jam tutup: hanya orang yang mulai di jam tutup, dengan jeda per kamera."""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from cctvai.alarm import ALARM_LABEL, Alarm, format_hours, in_closed_hours
from cctvai.config import CameraConfig, Config, DetectConfig, TelegramConfig, RecordConfig
from cctvai.events import END, START, Change
from cctvai.store import Event

from helpers import fake_token

NIGHT = (21 * 60, 6 * 60)
DAY = (9 * 60, 17 * 60)


class FakeOutbox:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple] = []
        self.fail = fail

    def put_photo(self, chat_id, photo, caption, kind) -> bool:
        if self.fail:
            raise RuntimeError("antrean rusak")
        self.calls.append((chat_id, photo, caption, kind))
        return True


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_config(tmp_path: Path, closed=NIGHT, chat_owner: int | None = 42, chat_alarm: int | None = None, gap: int = 120) -> Config:
    return Config(
        path=tmp_path / "pengaturan.ini",
        data_dir=tmp_path,
        telegram=TelegramConfig(token=fake_token(), chat_owner=chat_owner, chat_archive=None, chat_alarm=chat_alarm, chat_recap=None),
        cameras=(),
        record=RecordConfig(),
        later={},
        detect=DetectConfig(closed_hours=closed, alarm_gap_seconds=gap),
    )


def camera(key: str = "depan", name: str = "Kamera Depan") -> CameraConfig:
    return CameraConfig(key=key, name=name, rtsp_main="rtsp://127.0.0.1/" + key)


def make_event(label: str = "orang", at: datetime | None = None, score: float = 0.874, camera_key: str = "depan") -> Event:
    at = at or datetime(2026, 12, 19, 23, 14, 5)
    return Event(id=1, camera=camera_key, label=label, started_at=at, last_seen_at=at, ended_at=None, score=score, photo=Path("kejadian/a.jpg"))


def start(label: str = "orang") -> Change:
    return Change(START, label, 0.0, 0.87)


def test_jam_tutup_melewati_tengah_malam():
    assert in_closed_hours(datetime(2026, 12, 19, 23, 0), NIGHT)
    assert in_closed_hours(datetime(2026, 12, 19, 2, 0), NIGHT)
    assert not in_closed_hours(datetime(2026, 12, 19, 12, 0), NIGHT)


def test_jam_tutup_dalam_satu_hari():
    assert in_closed_hours(datetime(2026, 12, 19, 10, 0), DAY)
    assert not in_closed_hours(datetime(2026, 12, 19, 20, 0), DAY)


def test_batas_jam_mulai_masuk_dan_jam_selesai_tidak():
    assert in_closed_hours(datetime(2026, 12, 19, 21, 0, 0), NIGHT)
    assert not in_closed_hours(datetime(2026, 12, 19, 20, 59, 59), NIGHT)
    assert not in_closed_hours(datetime(2026, 12, 19, 6, 0, 0), NIGHT)
    assert in_closed_hours(datetime(2026, 12, 19, 5, 59, 59), NIGHT)
    assert in_closed_hours(datetime(2026, 12, 19, 9, 0, 0), DAY)
    assert not in_closed_hours(datetime(2026, 12, 19, 17, 0, 0), DAY)


def test_tanpa_jam_tutup_tidak_pernah_masuk():
    assert not in_closed_hours(datetime(2026, 12, 19, 23, 0), None)


def test_format_hours():
    assert format_hours(NIGHT) == "21:00-06:00"
    assert format_hours((9 * 60 + 5, 17 * 60 + 30)) == "09:05-17:30"


def test_orang_di_jam_tutup_memicu_alarm_dengan_keterangan(tmp_path):
    outbox = FakeOutbox()
    alarm = Alarm(make_config(tmp_path), outbox, clock=Clock())
    event = make_event()
    assert alarm.on_event(camera(), start(), event) is True
    chat, photo, caption, kind = outbox.calls[0]
    assert chat == 42
    assert photo == event.photo
    assert kind == "alarm"
    assert caption == "Ada orang di Kamera Depan pukul 23:14:05 (jam tutup 21:00-06:00). Skor 87%."
    assert ALARM_LABEL == "orang"


def test_tujuan_memakai_chat_alarm_bila_ada(tmp_path):
    outbox = FakeOutbox()
    alarm = Alarm(make_config(tmp_path, chat_alarm=77), outbox, clock=Clock())
    assert alarm.on_event(camera(), start(), make_event())
    assert outbox.calls[0][0] == 77


def test_di_luar_jam_tutup_tidak_ada_alarm(tmp_path):
    outbox = FakeOutbox()
    alarm = Alarm(make_config(tmp_path), outbox, clock=Clock())
    assert alarm.on_event(camera(), start(), make_event(at=datetime(2026, 12, 19, 12, 0))) is False
    assert outbox.calls == []


def test_kelas_lain_tidak_memicu(tmp_path):
    outbox = FakeOutbox()
    alarm = Alarm(make_config(tmp_path), outbox, clock=Clock())
    assert alarm.on_event(camera(), start("mobil"), make_event(label="mobil")) is False
    assert outbox.calls == []


def test_selesai_tidak_memicu(tmp_path):
    outbox = FakeOutbox()
    alarm = Alarm(make_config(tmp_path), outbox, clock=Clock())
    assert alarm.on_event(camera(), Change(END, "orang", 0.0, 0.9), make_event()) is False
    assert outbox.calls == []


def test_jeda_per_kamera_kamera_kedua_tetap_dapat_alarm(tmp_path):
    outbox = FakeOutbox()
    clock = Clock()
    alarm = Alarm(make_config(tmp_path, gap=120), outbox, clock=clock)
    assert alarm.on_event(camera(), start(), make_event())
    clock.now += 30
    assert alarm.on_event(camera(), start(), make_event()) is False
    assert alarm.on_event(camera("kasir", "Kamera Kasir"), start(), make_event(camera_key="kasir"))
    assert len(outbox.calls) == 2


def test_sesudah_jeda_lewat_alarm_lagi(tmp_path):
    outbox = FakeOutbox()
    clock = Clock()
    alarm = Alarm(make_config(tmp_path, gap=120), outbox, clock=clock)
    assert alarm.on_event(camera(), start(), make_event())
    clock.now += 119
    assert alarm.on_event(camera(), start(), make_event()) is False
    clock.now += 1
    assert alarm.on_event(camera(), start(), make_event())
    assert len(outbox.calls) == 2


def test_tanpa_jam_tutup_tidak_ada_alarm(tmp_path):
    outbox = FakeOutbox()
    alarm = Alarm(make_config(tmp_path, closed=None), outbox, clock=Clock())
    assert alarm.on_event(camera(), start(), make_event()) is False
    assert outbox.calls == []


def test_tanpa_chat_tidak_ada_alarm_dan_dicatat_sekali(tmp_path, caplog):
    outbox = FakeOutbox()
    alarm = Alarm(make_config(tmp_path, chat_owner=None), outbox, clock=Clock())
    with caplog.at_level(logging.WARNING, logger="cctvai.alarm"):
        assert alarm.on_event(camera(), start(), make_event()) is False
        assert alarm.on_event(camera(), start(), make_event()) is False
    assert outbox.calls == []
    assert len([r for r in caplog.records if r.name == "cctvai.alarm"]) == 1


def test_galat_outbox_tidak_lolos_keluar(tmp_path, caplog):
    alarm = Alarm(make_config(tmp_path, gap=10), FakeOutbox(fail=True), clock=Clock())
    with caplog.at_level(logging.WARNING, logger="cctvai.alarm"):
        assert alarm.on_event(camera(), start(), make_event()) is False
        assert alarm.on_event(camera("kasir", "Kamera Kasir"), start(), make_event(camera_key="kasir")) is False
    assert len([r for r in caplog.records if r.name == "cctvai.alarm"]) == 1
    assert all(ord(ch) < 128 for r in caplog.records for ch in r.getMessage())


def test_alarm_gagal_tidak_memakai_jeda(tmp_path):
    outbox = FakeOutbox(fail=True)
    alarm = Alarm(make_config(tmp_path), outbox, clock=Clock())
    assert alarm.on_event(camera(), start(), make_event()) is False
    outbox.fail = False
    assert alarm.on_event(camera(), start(), make_event()) is True
