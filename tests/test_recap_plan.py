from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from cctvai.recap_plan import (
    LEAD_SECONDS,
    MAX_SECONDS,
    MIN_SECONDS,
    NO_EVENTS,
    Highlight,
    choose_highlights,
    event_end,
    stamp,
    summarize,
)
from cctvai.store import Event

DAY = datetime(2026, 12, 18, 0, 0, 0)
CLOSED = (21 * 60, 6 * 60)
SINCE = datetime(2026, 12, 18, 22, 0, 0)
UNTIL = datetime(2026, 12, 19, 22, 0, 0)

_counter = [0]


def make(label, moment, camera="depan", length=3.0, score=0.8, open_end=False):
    _counter[0] += 1
    end = moment + timedelta(seconds=length)
    return Event(
        id=_counter[0],
        camera=camera,
        label=label,
        started_at=moment,
        last_seen_at=end,
        ended_at=None if open_end else end,
        score=score,
        photo=Path("foto.jpg"),
    )


def at(hour, minute=0, second=0, day=18):
    return datetime(2026, 12, day, hour, minute, second)


def test_tanpa_kejadian_tidak_ada_sorotan():
    assert choose_highlights([], CLOSED, 60) == []


def test_event_end_memakai_last_seen_bila_masih_berlangsung():
    done = make("orang", at(8), length=5)
    assert event_end(done) == at(8) + timedelta(seconds=5)
    running = make("orang", at(8), length=9, open_end=True)
    assert running.ended_at is None
    assert event_end(running) == at(8) + timedelta(seconds=9)


def test_durasi_empat_sampai_enam_detik_mulai_satu_detik_sebelum_kejadian():
    short = make("orang", at(8), length=0.5)
    medium = make("orang", at(10), length=3.0)
    long = make("orang", at(12), length=60.0)
    result = choose_highlights([short, medium, long], None, 600)
    by_id = {item.event_id: item for item in result}
    assert by_id[short.id].seconds == MIN_SECONDS == 4.0
    assert by_id[medium.id].seconds == 5.0
    assert by_id[long.id].seconds == MAX_SECONDS == 6.0
    for event in (short, medium, long):
        assert by_id[event.id].start == event.started_at - timedelta(seconds=LEAD_SECONDS)


def test_kejadian_berlangsung_memakai_last_seen_untuk_durasi():
    running = make("mobil", at(9), length=3.5, open_end=True)
    (item,) = choose_highlights([running], None, 60)
    assert item.seconds == 5.5


def test_prioritas_tiga_kelompok():
    closed_person = make("orang", at(23, 30))
    person = make("orang", at(12))
    car = make("mobil", at(14))
    # Tiap sorotan 5 detik: anggaran 5 hanya cukup untuk satu.
    only = choose_highlights([car, person, closed_person], CLOSED, 5)
    assert [item.event_id for item in only] == [closed_person.id]
    assert only[0].closed is True
    two = choose_highlights([car, person, closed_person], CLOSED, 10)
    assert {item.event_id for item in two} == {closed_person.id, person.id}
    three = choose_highlights([car, person, closed_person], CLOSED, 60)
    assert {item.event_id for item in three} == {closed_person.id, person.id, car.id}
    assert [item.start for item in three] == sorted(item.start for item in three)


def test_mobil_di_jam_tutup_bukan_prioritas_orang():
    night_car = make("mobil", at(23))
    person = make("orang", at(12))
    only = choose_highlights([night_car, person], CLOSED, 5)
    assert [item.event_id for item in only] == [person.id]
    assert choose_highlights([night_car], CLOSED, 60)[0].closed is True


def test_sorotan_tersebar_sepanjang_hari_dan_ambil_skor_tertinggi():
    events = []
    for index in range(30):
        hour = index * 24 // 30
        minute = (index * 24 % 30) * 2
        events.append(make("mobil", at(hour, minute), score=0.5))
    # Satu kejadian ber skor tinggi di tengah hari harus terpilih bila bagiannya cukup luas.
    best = make("mobil", at(12, 30, 0), score=0.99)
    events.append(best)
    result = choose_highlights(events, None, 60)
    assert 8 <= len(result) <= 15
    hours = [item.start.hour for item in result]
    assert max(hours.count(hour) for hour in set(hours)) <= 2
    assert min(hours) <= 3 and max(hours) >= 20
    assert sum(item.seconds for item in result) <= 60
    assert best.id in {item.event_id for item in result}


def test_kejadian_menumpuk_di_satu_jam_hanya_diwakili_satu_sorotan_per_bagian():
    burst = [make("mobil", at(17, 0, second), camera=f"k{second}") for second in range(0, 40, 4)]
    lone = make("mobil", at(6))
    result = choose_highlights(burst + [lone], None, 20)
    assert lone.id in {item.event_id for item in result}
    assert len(result) < len(burst) + 1


def test_data_bergerombol_tetap_memakai_hampir_seluruh_anggaran():
    events = [make("mobil", at(1), camera="awal"), make("mobil", at(23), camera="akhir")]
    for index in range(98):
        events.append(make("mobil", at(12, 0) + timedelta(seconds=5 * index), camera=f"k{index}"))
    result = choose_highlights(events, None, 60)
    assert sum(item.seconds for item in result) >= 50
    assert sum(1 for item in result if at(12) <= item.start < at(12, 10)) >= 5
    assert sum(item.seconds for item in result) <= 60


def test_tumpukan_di_kamera_sama_dilewati_di_kamera_lain_tidak():
    first = make("orang", at(8, 0, 0), camera="depan", score=0.9)
    near = make("orang", at(8, 0, 2), camera="depan", score=0.8)
    other = make("orang", at(8, 0, 2), camera="belakang", score=0.8)
    result = choose_highlights([first, near, other], None, 600)
    ids = {item.event_id for item in result}
    assert first.id in ids and other.id in ids
    assert near.id not in ids


def test_total_tidak_melewati_anggaran():
    events = [make("orang", at(hour), length=20) for hour in range(24)]
    for budget in (10, 13, 29, 60, 300):
        result = choose_highlights(events, CLOSED, budget)
        assert sum(item.seconds for item in result) <= budget
    assert choose_highlights(events, CLOSED, 3) == []


def test_sorotan_berisi_data_kejadian():
    event = make("orang", at(22, 5), camera="gudang", score=0.77)
    (item,) = choose_highlights([event], CLOSED, 60)
    assert isinstance(item, Highlight)
    assert (item.event_id, item.camera, item.label, item.score) == (event.id, "gudang", "orang", 0.77)
    assert item.closed is True


def test_stamp():
    assert stamp(datetime(2026, 12, 19, 23, 14, 5)) == "19 Des 2026 23:14:05"
    assert stamp(datetime(2027, 5, 1, 0, 0, 0)) == "1 Mei 2027 00:00:00"


def test_ringkasan_lengkap_sesuai_contoh():
    events = [make("orang", at(hour, minute)) for hour, minute in ((7, 12), (10, 0), (15, 0), (20, 59), (21, 40))]
    events += [make("mobil", at(17, minute)) for minute in range(9)]
    events += [make("mobil", at(2)), make("mobil", at(12)), make("mobil", at(19))]
    events += [make("motor", at(11)), make("motor", at(12)), make("motor", at(13))]
    text = summarize(events, CLOSED, SINCE, UNTIL)
    assert text == (
        "Rekap CCTV 18 Des 22:00 sampai 19 Des 22:00\n"
        "Kejadian: orang 5, mobil 12, motor 3.\n"
        "Orang pertama terlihat 07:12, terakhir 21:40.\n"
        "Jam tersibuk: 17:00-18:00 (9 kejadian).\n"
        "Jam tutup 21:00-06:00: 2 kejadian (orang 1, mobil 1).\n"
        "Hitungan di atas adalah jumlah kejadian, bukan jumlah orang atau kendaraan yang berbeda."
    )
    assert text.isascii()


def test_tanpa_kejadian_hanya_judul_dan_kalimat_kosong():
    text = summarize([], CLOSED, SINCE, UNTIL)
    assert text == "Rekap CCTV 18 Des 22:00 sampai 19 Des 22:00\n" + NO_EVENTS
    assert NO_EVENTS == "Tidak ada kejadian penting hari ini."


def test_tanpa_orang_baris_orang_pertama_hilang():
    text = summarize([make("mobil", at(9)), make("mobil", at(9, 30))], None, SINCE, UNTIL)
    assert "Orang pertama" not in text
    assert text.split("\n")[1] == "Kejadian: mobil 2."


def test_tanpa_jam_tutup_baris_jam_tutup_dilewati():
    text = summarize([make("orang", at(23))], None, SINCE, UNTIL)
    assert "Jam tutup" not in text


def test_jam_tutup_tanpa_kejadian():
    text = summarize([make("orang", at(12))], CLOSED, SINCE, UNTIL)
    assert "Jam tutup 21:00-06:00: tidak ada kejadian." in text.split("\n")


def test_jam_tutup_memakai_started_at_dan_batas_tepat():
    on_start = make("orang", at(21, 0, 0))
    on_end = make("orang", at(6, 0, 0))
    inside = make("mobil", at(5, 59, 59))
    text = summarize([on_start, on_end, inside], CLOSED, SINCE, UNTIL)
    assert "Jam tutup 21:00-06:00: 2 kejadian (orang 1, mobil 1)." in text.split("\n")
    day = (8 * 60, 17 * 60)
    text = summarize([make("orang", at(8)), make("orang", at(17))], day, SINCE, UNTIL)
    assert "Jam tutup 08:00-17:00: 1 kejadian (orang 1)." in text.split("\n")


def test_jam_tersibuk_seri_diambil_yang_paling_awal():
    events = [make("mobil", at(15, 5)), make("mobil", at(15, 6)), make("mobil", at(9, 1)), make("mobil", at(9, 2))]
    text = summarize(events, None, SINCE, UNTIL)
    assert "Jam tersibuk: 09:00-10:00 (2 kejadian)." in text.split("\n")


def test_jam_tersibuk_dua_puluh_tiga():
    text = summarize([make("mobil", at(23, 10))], None, SINCE, UNTIL)
    assert "Jam tersibuk: 23:00-00:00 (1 kejadian)." in text.split("\n")


def test_kelas_khusus_setelah_motor_menurut_abjad():
    events = [make("helm", at(9)), make("api", at(10)), make("motor", at(11)), make("orang", at(12)), make("mobil", at(13))]
    events += [make("api", at(14))]
    text = summarize(events, None, SINCE, UNTIL)
    assert text.split("\n")[1] == "Kejadian: orang 1, mobil 1, motor 1, api 2, helm 1."
