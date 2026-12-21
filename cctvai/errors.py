from __future__ import annotations

LIBRARY_HINT = (
    "pustaka Python '{name}' belum terpasang atau versinya tidak cocok.\n"
    "Jalankan perintah ini di folder kit, lalu coba lagi:\n"
    "  python -m pip install -r requirements.txt"
)
DLL_HINT = (
    "Bila sudah dipasang tetapi tetap gagal di Windows, pasang Microsoft Visual C++ Redistributable (x64):\n"
    "  https://aka.ms/vs/17/release/vc_redist.x64.exe"
)


class KitError(Exception):
    """Galat yang pesannya ditujukan untuk pengguna: bahasa awam, tanpa jejak kode."""


def library_problem(exc: ImportError) -> str | None:
    """Petunjuk untuk pustaka luar yang gagal dimuat. None berarti galatnya ada di kode kit sendiri."""
    name = (exc.name or "").split(".")[0]
    if not name or name == __package__:
        return None
    hint = LIBRARY_HINT.format(name=name)
    return f"{hint}\n{DLL_HINT}" if "DLL load failed" in str(exc) else hint
