"""One-off generator for the Evalry logo SVGs. The wordmark is converted to outlines so it looks the same on every machine.

Run: uv run --no-project --with matplotlib python make_logo.py <output dir>
"""

import sys
from pathlib import Path

from matplotlib.font_manager import FontProperties
from matplotlib.path import Path as MPath
from matplotlib.textpath import TextPath

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)

INDIGO = "#4F46E5"

# The mark: a rounded badge holding a check (pass) that rises like a trend line, over a thin threshold line (the gate).
MARK_BODY = f'''<rect width="64" height="64" rx="15" fill="{INDIGO}"/>
  <path d="M16.5 33.5 L27 44 L47.5 20.5" fill="none" stroke="#fff" stroke-width="6.5" stroke-linecap="round" stroke-linejoin="round"/>
  <path d="M15 52 H49" fill="none" stroke="#fff" stroke-opacity=".5" stroke-width="3" stroke-linecap="round"/>'''


def outline(text: str, size: float, x: float, baseline: float, weight: str = "bold") -> tuple[str, float]:
    """The text as one SVG path (y flipped, positioned at x and baseline) and its width."""
    tp = TextPath((0, 0), text, size=size, prop=FontProperties(family="DejaVu Sans", weight=weight))
    out: list[str] = []
    verts, codes = tp.vertices, tp.codes
    i = 0
    while i < len(codes):
        c = codes[i]

        def pt(k: int) -> str:
            return f"{x + verts[k][0]:.2f} {baseline - verts[k][1]:.2f}"

        if c == MPath.MOVETO:
            out.append(f"M{pt(i)}")
            i += 1
        elif c == MPath.LINETO:
            out.append(f"L{pt(i)}")
            i += 1
        elif c == MPath.CURVE3:
            out.append(f"Q{pt(i)} {pt(i + 1)}")
            i += 2
        elif c == MPath.CURVE4:
            out.append(f"C{pt(i)} {pt(i + 1)} {pt(i + 2)}")
            i += 3
        elif c == MPath.CLOSEPOLY:
            out.append("Z")
            i += 1
        else:
            raise ValueError(f"unexpected path code {c}")
    width = float(tp.vertices[:, 0].max())
    return "".join(out), width


def write(name: str, svg: str) -> None:
    (OUT / name).write_text(svg)
    print("wrote", OUT / name, len(svg), "bytes")


# --- the mark on its own (favicon, avatar) ---
write(
    "evalry-mark.svg",
    f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64" role="img" aria-label="Evalry">\n'
    f"  <title>Evalry</title>\n  {MARK_BODY}\n</svg>\n",
)

# --- the horizontal lockups: mark, then the wordmark. Two fixed-colour files, because a theme rule inside an image follows the
# operating system, not the page (GitHub's own theme can differ), and would leave the text invisible. The README picks by theme. ---
SIZE = 40
path, width = outline("Evalry", SIZE, 82, 45)
total = 82 + width + 6
NL = "\n"


def lockup(fill: str) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total:.0f} 64" width="{total:.0f}" height="64" role="img" aria-label="Evalry">{NL}'
        f"  <title>Evalry</title>{NL}"
        f"  {MARK_BODY}{NL}"
        f'  <path fill="{fill}" d="{path}"/>{NL}'
        f"</svg>{NL}"
    )


write("evalry-logo.svg", lockup("#1f2328"))  # dark text, for light backgrounds
write("evalry-logo-dark.svg", lockup("#f0f3f6"))  # light text, for dark backgrounds
