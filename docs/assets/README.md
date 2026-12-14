# Logo

| File | Use |
| --- | --- |
| `evalry-logo.svg` | The mark and the name with dark text, for light backgrounds (the README's default image) |
| `evalry-logo-dark.svg` | The same with light text, for dark backgrounds (the README picks it when the reader's theme is dark) |
| `evalry-mark.svg` | The mark alone: a favicon, an avatar, a social image |
| `make_logo.py` | Regenerates all three: `uv run --no-project --with matplotlib python docs/assets/make_logo.py docs/assets` |

The mark is a check (a pass) that rises like a trend line, over a thin line for the gate. The colour is `#4F46E5`. The name is drawn as
outlines of DejaVu Sans Bold (a free font whose licence allows this), so it looks the same everywhere and needs no font installed.

Two fixed-colour files are used instead of one image that switches theme by itself, because a theme rule inside an image follows the
reader's operating system, not the page, and can leave the text invisible when the two differ.
