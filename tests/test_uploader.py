from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from cctvai.errors import KitError
from cctvai.probe import ProbeError, StreamInfo, probe
from cctvai.sender import SendError
from cctvai.store import BROKEN, HELD, NEW, SENT, Store
from cctvai.uploader import CONFIG_PAUSE, HELD_RETRY_SECONDS, Uploader, caption_for, split_clip
from helpers import atom_order

T0 = datetime(2026, 12, 17, 9, 0, 0)
GB = 1024**3
INFO = StreamInfo("h264", 1280, 720, 15.0, False, None, 60.0, "avc1")
ARCHIVE, OWNER = -100123, 111


class FakeSender:
    def __init__(self):
        self.calls = 0
        self.videos = []
        self.messages = []
        self.errors = []

    def send_video(self, chat_id, path, caption="", duration=None, width=None, height=None):
        self.calls += 1
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        self.videos.append((chat_id, path.name, caption, duration, width, height))

    def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def make(tmp_path, **options):
    store = Store(tmp_path / "cctvai.db")
    sender = FakeSender()
    clock = Clock()
    options.setdefault("free_bytes", lambda folder: 100 * GB)
    options.setdefault("probe_fn", lambda target: INFO)
    uploader = Uploader(
        store, sender, ARCHIVE, {"depan": "Kamera Depan"}, tmp_path, notify_chat=OWNER, clock=clock, **options
    )
    return store, sender, clock, uploader


def add_clip(store, tmp_path, minute, size=1000):
    path = tmp_path / "klip" / "depan" / f"20261217-08{minute:02d}00.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return store.add_clip("depan", path, datetime(2026, 12, 17, 8, minute, 0), 60.0, size)


def even_splitter(sizes):
    """Pembelah tiruan: sizes(count) menentukan ukuran tiap bagian. Mencatat setiap panggilan."""
    calls = []

    def split(path, count, out_dir):
        calls.append(count)
        out_dir.mkdir(parents=True, exist_ok=True)
        for old in out_dir.glob("bagian-*.mp4"):
            old.unlink()
        parts = []
        for index in range(count):
            part = out_dir / f"bagian-{index:02d}.mp4"
            part.write_bytes(b"x" * sizes(count))
            parts.append(part)
        return parts

    return split, calls


def network_error():
    return SendError("network", "Internet atau Telegram sedang tidak terjangkau.")


def fail_times(method, times, error=None):
    """Buat satu cara kerja catatan gagal sekian kali dulu, seperti saat disk penuh atau catatan sedang terkunci."""
    left = [times]

    def wrapped(*args, **kwargs):
        if left[0] > 0:
            left[0] -= 1
            raise error or sqlite3.OperationalError("database or disk is full")
        return method(*args, **kwargs)

    return wrapped


def test_keterangan_klip():
    start = datetime(2026, 12, 17, 8, 1, 0)
    assert caption_for("Kamera Depan", start) == "Kamera Depan | 17 Des 2026 08:01:00"
    assert caption_for("Kamera Depan", start, 1, 2) == "Kamera Depan | 17 Des 2026 08:01:00 | bagian 1/2"
    assert caption_for("Kasir", datetime(2027, 8, 5, 23, 59, 9)) == "Kasir | 5 Agu 2027 23:59:09"


def test_klip_dikirim_berurutan_lalu_ditandai(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    for minute in (3, 1, 2):
        add_clip(store, tmp_path, minute)
    report = uploader.run_once()
    assert (report.sent, report.failed, report.blocked) == (3, 0, None)
    assert [video[1] for video in sender.videos] == ["20261217-080100.mp4", "20261217-080200.mp4", "20261217-080300.mp4"]
    assert sender.videos[0] == (ARCHIVE, "20261217-080100.mp4", "Kamera Depan | 17 Des 2026 08:01:00", 60, 1280, 720)
    assert store.counts() == {SENT: 3}
    assert uploader.run_once().sent == 0
    store.close()


def test_satu_putaran_dibatasi_supaya_program_tetap_tanggap(tmp_path):
    store, sender, clock, uploader = make(tmp_path, batch=2)
    for minute in (1, 2, 3):
        add_clip(store, tmp_path, minute)
    assert uploader.run_once().sent == 2
    assert uploader.run_once().sent == 1
    store.close()


def test_antrean_setelah_putus_dikirim_berurutan(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    for minute in (2, 3, 1):
        add_clip(store, tmp_path, minute)
    sender.errors = [network_error()]
    report = uploader.run_once()
    assert (report.sent, report.failed) == (0, 1)
    assert "Internet" in report.blocked and "klip tetap disimpan" in report.blocked
    assert store.counts() == {NEW: 3}
    assert store.pending_clips()[0].attempts == 0
    assert uploader.run_once().failed == 0
    assert sender.calls == 1
    clock.advance(5)
    assert uploader.run_once().sent == 3
    assert [video[1] for video in sender.videos] == ["20261217-080100.mp4", "20261217-080200.mp4", "20261217-080300.mp4"]
    assert uploader.blocked_reason is None
    store.close()


def test_jeda_jaringan_makin_panjang(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    add_clip(store, tmp_path, 1)
    sender.errors = [network_error(), network_error(), network_error()]
    uploader.run_once()
    clock.advance(5)
    uploader.run_once()
    assert sender.calls == 2
    clock.advance(14)
    uploader.run_once()
    assert sender.calls == 2
    clock.advance(1)
    uploader.run_once()
    assert sender.calls == 3
    clock.advance(30)
    assert uploader.run_once().sent == 1
    store.close()


def test_jeda_dari_telegram_dihormati(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    add_clip(store, tmp_path, 1)
    sender.errors = [SendError("flood", "Telegram meminta menunggu 40 detik.", retry_after=40)]
    assert uploader.run_once().failed == 1
    clock.advance(40)
    uploader.run_once()
    assert sender.calls == 1
    clock.advance(1)
    assert uploader.run_once().sent == 1
    assert store.get_clip(1).attempts == 0
    store.close()


@pytest.mark.parametrize("kind", ["token", "chat"])
def test_token_atau_chat_salah_tidak_mengulang_cepat(tmp_path, kind):
    store, sender, clock, uploader = make(tmp_path)
    clip = add_clip(store, tmp_path, 1)
    sender.errors = [SendError(kind, "Periksa pengaturan Telegram.")]
    report = uploader.run_once()
    assert report.failed == 1 and "Periksa pengaturan Telegram." in report.blocked
    for _ in range(14):
        clock.advance(20)
        uploader.run_once()
    assert sender.calls == 1
    current = store.get_clip(clip.id)
    assert (current.status, current.attempts) == (NEW, 0)
    assert clip.path.exists()
    clock.advance(CONFIG_PAUSE - 280)
    assert uploader.run_once().sent == 1
    store.close()


def reject_five_times(sender, clock, uploader):
    """Lima kali ditolak dengan alasan yang tidak dikenal, masing-masing setelah jedanya lewat."""
    sender.errors = [SendError("other", "Telegram menolak permintaan: tidak dikenal")] * 5
    for _ in range(5):
        assert uploader.run_once().failed == 1
        clock.advance(301)


def test_galat_lain_menahan_klip_setelah_lima_kali(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    bad = add_clip(store, tmp_path, 1)
    good = add_clip(store, tmp_path, 2)
    reject_five_times(sender, clock, uploader)
    held = store.get_clip(bad.id)
    assert held.status == HELD and "5 kali" in held.last_error
    assert bad.path.exists()
    assert len(sender.messages) == 1
    chat, text = sender.messages[0]
    assert chat == OWNER and "20261217-080100.mp4" in text and "tidak bisa dikirim" in text and "Kamera Depan" in text
    assert "tetap disimpan" in text and "masa simpan" not in text
    assert uploader.run_once().sent == 1
    assert store.get_clip(good.id).status == SENT
    store.close()


def test_klip_ditolak_telegram_tidak_dihapus_setelah_masa_simpan(tmp_path):
    store, sender, clock, uploader = make(tmp_path, keep_hours=24)
    clip = add_clip(store, tmp_path, 1)
    reject_five_times(sender, clock, uploader)
    sender.errors = [SendError("other", "Telegram menolak permintaan: tidak dikenal")] * 20
    clock.advance(25 * 3600)
    assert uploader.run_once().deleted == 0
    assert clip.path.exists()
    current = store.get_clip(clip.id)
    assert current.status == HELD and current.deleted_at is None
    store.close()


def test_klip_ditahan_dicoba_lagi_sejam_kemudian(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    clip = add_clip(store, tmp_path, 1)
    reject_five_times(sender, clock, uploader)
    assert store.get_clip(clip.id).status == HELD and sender.calls == 5
    assert uploader.run_once().sent == 0 and sender.calls == 5
    clock.advance(HELD_RETRY_SECONDS - 302)
    assert uploader.run_once().sent == 0 and sender.calls == 5
    clock.advance(1)
    assert uploader.run_once().sent == 1
    assert store.get_clip(clip.id).status == SENT
    store.close()


def test_klip_ditahan_dicoba_saat_program_dijalankan_lagi(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    clip = add_clip(store, tmp_path, 1)
    store.mark_held(clip.id, "ditolak kemarin")
    assert uploader.run_once().sent == 1
    assert store.get_clip(clip.id).status == SENT
    store.close()


def test_klip_ditahan_yang_gagal_lagi_tidak_menghambat_klip_baru(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    held = add_clip(store, tmp_path, 1)
    store.mark_held(held.id, "ditolak kemarin")
    sender.errors = [SendError("other", "Telegram menolak permintaan: tidak dikenal")]
    report = uploader.run_once()
    assert (report.sent, report.blocked) == (0, None)
    assert store.get_clip(held.id).status == HELD
    fresh = add_clip(store, tmp_path, 2)
    assert uploader.run_once().sent == 1
    assert store.get_clip(fresh.id).status == SENT and sender.calls == 2
    store.close()


@pytest.mark.parametrize(
    "error", [ProbeError("timeout"), ProbeError("invalid", "20261217-080100.mp4: Permission denied")], ids=["lambat", "terkunci"]
)
def test_gangguan_baca_sesaat_dicoba_lagi(tmp_path, error):
    answers = [error]

    def flaky(target):
        if answers:
            raise answers.pop()
        return INFO

    store, sender, clock, uploader = make(tmp_path, probe_fn=flaky)
    clip = add_clip(store, tmp_path, 1)
    assert uploader.run_once().failed == 1
    assert store.get_clip(clip.id).status == NEW
    clock.advance(301)
    assert uploader.run_once().sent == 1
    store.close()


def test_berkas_hilang_ditandai_rusak_dan_antrean_lanjut(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    gone = add_clip(store, tmp_path, 1)
    kept = add_clip(store, tmp_path, 2)
    gone.path.unlink()
    assert uploader.run_once().failed == 1
    assert store.get_clip(gone.id).status == BROKEN
    assert uploader.run_once().sent == 1
    assert store.get_clip(kept.id).status == SENT
    store.close()


def test_klip_tak_terbaca_ditandai_rusak(tmp_path):
    def unreadable(target):
        raise ProbeError("invalid", "moov atom not found")

    store, sender, clock, uploader = make(tmp_path, probe_fn=unreadable)
    clip = add_clip(store, tmp_path, 1)
    assert uploader.run_once().failed == 1
    assert store.get_clip(clip.id).status == BROKEN
    assert sender.calls == 0
    store.close()


def test_klip_besar_dibelah_dan_tiap_bagian_dikirim(tmp_path):
    split, calls = even_splitter(lambda count: 900)
    store, sender, clock, uploader = make(tmp_path, limit_bytes=1000, splitter=split)
    clip = add_clip(store, tmp_path, 1, size=2500)
    assert uploader.run_once().sent == 1
    assert calls == [3]
    assert [(video[1], video[2]) for video in sender.videos] == [
        ("bagian-00.mp4", "Kamera Depan | 17 Des 2026 08:01:00 | bagian 1/3"),
        ("bagian-01.mp4", "Kamera Depan | 17 Des 2026 08:01:00 | bagian 2/3"),
        ("bagian-02.mp4", "Kamera Depan | 17 Des 2026 08:01:00 | bagian 3/3"),
    ]
    assert store.get_clip(clip.id).status == SENT
    assert not (tmp_path / "bagian" / str(clip.id)).exists()
    assert clip.path.exists()
    store.close()


def test_kirim_bagian_dilanjutkan_dari_yang_belum_terkirim(tmp_path):
    split, calls = even_splitter(lambda count: 900)
    store, sender, clock, uploader = make(tmp_path, limit_bytes=1000, splitter=split)
    clip = add_clip(store, tmp_path, 1, size=2500)
    sender.errors = [None, network_error()]
    assert uploader.run_once().failed == 1
    assert store.get_value(f"parts_sent:{clip.id}") == "1"
    clock.advance(5)
    assert uploader.run_once().sent == 1
    assert [video[1] for video in sender.videos] == ["bagian-00.mp4", "bagian-01.mp4", "bagian-02.mp4"]
    assert calls == [3]
    assert store.get_value(f"parts_sent:{clip.id}") is None
    store.close()


def test_bagian_masih_terlalu_besar_dibelah_lebih_kecil(tmp_path):
    split, calls = even_splitter(lambda count: 1200 if count < 6 else 600)
    store, sender, clock, uploader = make(tmp_path, limit_bytes=1000, splitter=split)
    add_clip(store, tmp_path, 1, size=2500)
    assert uploader.run_once().sent == 1
    assert calls == [3, 6]
    assert len(sender.videos) == 6
    store.close()


def test_klip_yang_tidak_bisa_dikecilkan_dicatat_sebagai_gagal(tmp_path):
    split, calls = even_splitter(lambda count: 1200)
    store, sender, clock, uploader = make(tmp_path, limit_bytes=1000, splitter=split)
    clip = add_clip(store, tmp_path, 1, size=2500)
    report = uploader.run_once()
    assert report.failed == 1 and "terlalu besar" in report.blocked
    assert calls == [3, 6, 12]
    current = store.get_clip(clip.id)
    assert (current.status, current.attempts) == (NEW, 1)
    assert sender.calls == 0
    store.close()


def test_pembelah_gagal_dicatat_sebagai_gagal(tmp_path):
    def broken_split(path, count, out_dir):
        raise KitError("Gagal membelah klip.")

    store, sender, clock, uploader = make(tmp_path, limit_bytes=1000, splitter=broken_split)
    clip = add_clip(store, tmp_path, 1, size=2500)
    assert uploader.run_once().failed == 1
    assert store.get_clip(clip.id).attempts == 1
    store.close()


def test_klip_terkirim_dihapus_setelah_masa_simpan(tmp_path):
    store, sender, clock, uploader = make(tmp_path, keep_hours=24)
    sent = add_clip(store, tmp_path, 1)
    waiting = add_clip(store, tmp_path, 2)
    sender.errors = [None, network_error()]
    uploader.run_once()
    assert store.get_clip(sent.id).status == SENT and store.get_clip(waiting.id).status == NEW
    sender.errors = [network_error()] * 50
    clock.advance(23 * 3600)
    assert uploader.run_once().deleted == 0
    assert sent.path.exists()
    clock.advance(2 * 3600)
    assert uploader.run_once().deleted == 1
    assert not sent.path.exists()
    assert store.get_clip(sent.id).deleted_at == clock.now
    assert waiting.path.exists()
    assert uploader.run_once().deleted == 0
    store.close()


def test_penjaga_disk_menghapus_yang_terkirim_tertua_dulu(tmp_path):
    clips = []

    def free(folder):
        return 4 * GB + GB * sum(1 for clip in clips[:3] if not clip.path.exists())

    store, sender, clock, uploader = make(tmp_path, min_free_gb=5.5, free_bytes=free)
    clips.extend(add_clip(store, tmp_path, minute) for minute in (1, 2, 3, 4))
    for clip in clips[:3]:
        store.mark_sent(clip.id, T0)
    sender.errors = [network_error()]
    report = uploader.run_once()
    assert report.deleted == 2
    assert [clip.path.exists() for clip in clips] == [False, False, True, True]
    assert store.get_clip(clips[0].id).deleted_at == T0
    assert len(sender.messages) == 1
    chat, text = sender.messages[0]
    assert chat == OWNER and "hampir penuh" in text and "2 klip" in text and "tidak dihapus" in text
    assert uploader.run_once().deleted == 0
    assert len(sender.messages) == 1
    store.close()


def test_penjaga_disk_tidak_menghapus_yang_belum_terkirim(tmp_path):
    store, sender, clock, uploader = make(tmp_path, min_free_gb=5, free_bytes=lambda folder: 1 * GB)
    clips = [add_clip(store, tmp_path, minute) for minute in (1, 2, 3)]
    sender.errors = [network_error()] * 10
    report = uploader.run_once()
    assert report.deleted == 0
    assert all(clip.path.exists() for clip in clips)
    assert store.counts() == {NEW: 3}
    assert len(sender.messages) == 1 and "tidak ada klip terkirim yang bisa dihapus" in sender.messages[0][1]
    clock.advance(3600)
    uploader.run_once()
    assert len(sender.messages) == 1
    clock.advance(6 * 3600)
    uploader.run_once()
    assert len(sender.messages) == 2
    assert all(clip.path.exists() for clip in clips)
    store.close()


def test_catatan_gagal_ditulis_tidak_mengirim_ulang_klip_yang_sama(tmp_path):
    store, sender, clock, uploader = make(tmp_path)
    clip = add_clip(store, tmp_path, 1)
    store.mark_sent = fail_times(store.mark_sent, 2)
    for _ in range(2):
        with pytest.raises(sqlite3.OperationalError):
            uploader.run_once()
    assert uploader.run_once().sent == 1
    assert sender.calls == 1
    assert store.get_clip(clip.id).status == SENT
    store.close()


def test_catatan_bagian_gagal_ditulis_tidak_mengirim_ulang_bagian(tmp_path):
    split, calls = even_splitter(lambda count: 900)
    store, sender, clock, uploader = make(tmp_path, limit_bytes=1000, splitter=split)
    add_clip(store, tmp_path, 1, size=2500)
    store.set_value = fail_times(store.set_value, 1)
    with pytest.raises(sqlite3.OperationalError):
        uploader.run_once()
    assert uploader.run_once().sent == 1
    assert [video[1] for video in sender.videos] == ["bagian-00.mp4", "bagian-01.mp4", "bagian-02.mp4"]
    store.close()


def test_penjaga_disk_tetap_jalan_saat_catatan_kirim_gagal_ditulis(tmp_path):
    clips = []

    def free(folder):
        return 4 * GB + GB * sum(1 for clip in clips[:1] if not clip.path.exists())

    store, sender, clock, uploader = make(tmp_path, min_free_gb=4.5, free_bytes=free)
    clips.extend(add_clip(store, tmp_path, minute) for minute in (1, 2))
    store.mark_sent(clips[0].id, T0)
    store.mark_sent = fail_times(store.mark_sent, 1)
    with pytest.raises(sqlite3.OperationalError):
        uploader.run_once()
    assert [clip.path.exists() for clip in clips] == [False, True]
    store.close()


def test_peringatan_disk_tidak_berulang_saat_catatan_gagal_ditulis(tmp_path):
    store, sender, clock, uploader = make(tmp_path, min_free_gb=5, free_bytes=lambda folder: 1 * GB)
    store.set_value = fail_times(store.set_value, 99)
    with pytest.raises(sqlite3.OperationalError):
        uploader.run_once()
    for _ in range(2):
        clock.advance(5)
        uploader.run_once()
    assert len(sender.messages) == 1
    store.close()


def test_disk_kurang_tanpa_klip_terkirim_ditandai_untuk_menjeda_perekaman(tmp_path):
    space = [1 * GB]
    store, sender, clock, uploader = make(tmp_path, min_free_gb=5, free_bytes=lambda folder: space[0])
    add_clip(store, tmp_path, 1)
    sender.errors = [network_error()] * 10
    assert uploader.disk_low is False
    uploader.run_once()
    assert uploader.disk_low is True
    assert "perekaman dijeda" in sender.messages[0][1]
    space[0] = 6 * GB
    uploader.run_once()
    assert uploader.disk_low is False
    store.close()


def test_jeda_perekaman_dikabarkan_walau_peringatan_disk_baru_saja_dikirim(tmp_path):
    clips = []
    space = {"extra": 0}

    def free(folder):
        return 4 * GB + space["extra"] + GB * sum(1 for clip in clips[:1] if not clip.path.exists())

    store, sender, clock, uploader = make(tmp_path, min_free_gb=4.5, free_bytes=free)
    clips.extend(add_clip(store, tmp_path, minute) for minute in (1, 2))
    store.mark_sent(clips[0].id, T0)
    sender.errors = [network_error()] * 10
    uploader.run_once()
    assert len(sender.messages) == 1 and "perekaman dijeda" not in sender.messages[0][1]
    space["extra"] = -2 * GB
    clock.advance(60)
    uploader.run_once()
    assert len(sender.messages) == 2 and "perekaman dijeda" in sender.messages[1][1]
    store.close()


def test_pemberitahuan_gagal_tidak_menghentikan_pengunggah(tmp_path):
    store, sender, clock, uploader = make(tmp_path)

    def fail(chat_id, text):
        raise network_error()

    sender.send_message = fail
    assert uploader.notify("Kamera Depan putus.") is False
    store.close()


def test_tanpa_chat_pemberitahuan_tidak_ada_pesan(tmp_path):
    store = Store(tmp_path / "cctvai.db")
    sender = FakeSender()
    uploader = Uploader(store, sender, ARCHIVE, {}, tmp_path, free_bytes=lambda folder: 100 * GB)
    assert uploader.notify("apa saja") is False
    assert sender.messages == []
    store.close()


@pytest.mark.integrasi
def test_belah_klip_sungguhan(tools_ready, tmp_path):
    import subprocess

    source = tmp_path / "data uji \u00e9" / "20261217-080100.mp4"
    source.parent.mkdir(parents=True)
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15"]
    command += ["-t", "12", "-c:v", "libx264", "-preset", "ultrafast", "-g", "15", "-bf", "0", "-pix_fmt", "yuv420p"]
    command += ["-movflags", "+faststart", str(source)]
    subprocess.run(command, check=True, timeout=120)
    parts = split_clip(source, 3, tmp_path / "data uji \u00e9" / "bagian" / "1")
    assert len(parts) == 3
    assert [part.name for part in parts] == ["bagian-00.mp4", "bagian-01.mp4", "bagian-02.mp4"]
    assert all(atom_order(part)[:2] == ["ftyp", "moov"] for part in parts)
    assert abs(sum(probe(str(part)).duration for part in parts) - 12.0) < 0.5
    assert isinstance(source, Path) and source.exists()


def test_batas_bawaan_di_bawah_batas_telegram():
    """Telegram menolak berkas di atas 50 MB (pustaka menghitungnya 50.000.000 byte), jadi batas bawaan harus di bawahnya."""
    from telegram.constants import FileSizeLimit

    from cctvai.uploader import TELEGRAM_LIMIT_BYTES

    assert TELEGRAM_LIMIT_BYTES == 49_000_000
    assert TELEGRAM_LIMIT_BYTES < int(FileSizeLimit.FILESIZE_UPLOAD)
