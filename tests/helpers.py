def row_for(text: str, key: str) -> list[str]:
    """Cells of the first table row that contains `key`."""
    line = next(ln for ln in text.splitlines() if ln.startswith("|") and key in ln)
    return [cell.strip() for cell in line.strip("|").split("|")]
