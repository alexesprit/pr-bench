"""Binary units for display only. Keep the original integers in evidence."""


def format_size(nbytes: int, *, signed: bool = False) -> str:
    sign = "+" if signed and nbytes > 0 else ""
    if abs(nbytes) < 1024:
        return f"{sign}{nbytes} B"
    if abs(nbytes) < 1024**2 and nbytes % 1024 == 0:
        return f"{sign}{nbytes // 1024} KiB"
    value = nbytes / 1024
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024:
            return f"{sign}{value:.2f} {unit}"
        value /= 1024
    return f"{sign}{value:.2f} PiB"
