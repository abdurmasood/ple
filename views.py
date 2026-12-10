# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Shows the agent a PDF page or an image, whole or zoomed in (issue 4).

The agent's `view` tool (task-tools.ts) posts to the relay route `tools/view`.
The harness copies the file out of the task's container (`gate.Gate.fetch`),
renders the page with pypdfium2 or opens the image with Pillow, and returns a
picture at most `MAX_EDGE` pixels a side. Without a region it shows the whole
page with a grid whose labels sit in a margin outside the page: columns A, B,
C... and rows 1, 2, 3.... With a region, such as the cell "C4", the block
"C4:E5", a box of fractions "0.6,0.7,1,1" or "bottom-right", it renders only
that part at a higher resolution, so small text such as a dimension on a
drawing can be read. Nothing is written in the task's container.
"""

from __future__ import annotations

import asyncio
import base64
import io
import posixpath
import re
from typing import Any

import documents
import gate
import installed

try:
  from PIL import Image, ImageDraw, ImageFont, ImageOps  # pylint: disable=g-import-not-at-top
except ImportError:  # the tests of other parts may run without it
  Image = ImageDraw = ImageFont = ImageOps = None
try:
  import pypdfium2  # pylint: disable=g-import-not-at-top
except ImportError:
  pypdfium2 = None

# The longest side of a picture: what Claude takes without shrinking it, and a
# few tiles for Gemini.
MAX_EDGE = 1568
# The grid on a whole page: this many columns, and rows to make square-ish cells.
COLUMNS = 8
MIN_ROWS, MAX_ROWS = 2, 16
MARGIN = 26  # pixels around the page, for the grid's labels
# Context kept around a zoomed region, as a share of the page on each side.
PAD = 0.015
# The most a PDF is zoomed (pixels per point: 12 is 864 dpi), and an image.
MAX_SCALE = 12.0
MAX_UPSCALE = 3.0
# A picture is sent as PNG, or as JPEG when the PNG would be larger than this.
MAX_BYTES = 3_500_000
IMAGES = frozenset(".png .jpg .jpeg .gif .webp .bmp .tif .tiff".split())
NAMED = {
    "top-left": (0.0, 0.0, 0.5, 0.5),
    "top-right": (0.5, 0.0, 1.0, 0.5),
    "bottom-left": (0.0, 0.5, 0.5, 1.0),
    "bottom-right": (0.5, 0.5, 1.0, 1.0),
    "top": (0.0, 0.0, 1.0, 0.5),
    "bottom": (0.0, 0.5, 1.0, 1.0),
    "left": (0.0, 0.0, 0.5, 1.0),
    "right": (0.5, 0.0, 1.0, 1.0),
    "center": (0.25, 0.25, 0.75, 0.75),
    "centre": (0.25, 0.25, 0.75, 0.75),
}
REGIONS = (
    'a cell "C4", a block "C4:E5", a box of fractions from the top-left'
    ' "0.6,0.7,1,1", or top-left, top-right, bottom-left, bottom-right, center'
)
if Image is not None:
  Image.MAX_IMAGE_PIXELS = 300_000_000  # big scans, but not a memory bomb

Box = tuple[float, float, float, float]  # x0, y0, x1, y1 as page fractions


def grid(width: float, height: float) -> tuple[int, int]:
  """The grid for a page of this shape: `COLUMNS` columns, and rows."""
  rows = round(COLUMNS * height / width) if width > 0 else COLUMNS
  return COLUMNS, min(max(rows, MIN_ROWS), MAX_ROWS)


def parse_region(text: str | None, columns: int, rows: int) -> Box | None:
  """Reads a region: a cell, a block, a box of fractions or a named part.

  Args:
    text: What the agent asked for, or None for the whole page.
    columns: The grid's columns.
    rows: The grid's rows.

  Returns:
    The region as fractions of the page, or None for the whole page.

  Raises:
    ValueError: If the region is not understood or lies off the grid.
  """
  key = re.sub(r"[\s_]+", "-", (text or "").strip().lower())
  if key in ("", "all", "whole", "page", "full", "whole-page"):
    return None
  if key in NAMED:
    return NAMED[key]
  cells = re.fullmatch(r"([a-z])(\d+)(?:[-:]+([a-z])(\d+))?", key)
  if cells:
    c0, r0 = ord(cells[1]) - 97, int(cells[2]) - 1
    c1 = ord(cells[3]) - 97 if cells[3] else c0
    r1 = int(cells[4]) - 1 if cells[4] else r0
    c0, c1 = sorted((c0, c1))
    r0, r1 = sorted((r0, r1))
    if c1 >= columns or r1 >= rows or r0 < 0:
      raise ValueError(
          f'region "{text}" is off the grid, which has columns'
          f" A-{chr(64 + columns)} and rows 1-{rows}"
      )
    return (c0 / columns, r0 / rows, (c1 + 1) / columns, (r1 + 1) / rows)
  bits = [b for b in re.split(r"[,;\s]+", (text or "").strip()) if b]
  try:
    numbers = [float(b.rstrip("%")) for b in bits]
  except ValueError:
    numbers = []
  if len(numbers) == 4:
    if max(numbers) > 1:  # percentages
      numbers = [n / 100 for n in numbers]
    x0, y0, x1, y1 = numbers
    if 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1:
      return (x0, y0, x1, y1)
    raise ValueError(
        f'region "{text}" must be x0,y0,x1,y1 with 0 <= x0 < x1 <= 1 and'
        " 0 <= y0 < y1 <= 1, from the top-left"
    )
  raise ValueError(f'region "{text}" is not understood: give {REGIONS}')


def _padded(box: Box) -> Box:
  """`box` with `PAD` of context on each side, within the page."""
  x0, y0, x1, y1 = box
  return (max(0.0, x0 - PAD), max(0.0, y0 - PAD), min(1.0, x1 + PAD),
          min(1.0, y1 + PAD))


def _font(size: int):
  try:
    return ImageFont.load_default(size=size)
  except (TypeError, OSError):  # an old Pillow, or no FreeType
    return ImageFont.load_default()


def with_grid(picture, columns: int, rows: int):
  """`picture` in a white margin holding the grid's labels, with its lines."""
  width, height = picture.size
  canvas = Image.new("RGB", (width + 2 * MARGIN, height + 2 * MARGIN), "white")
  canvas.paste(picture, (MARGIN, MARGIN))
  layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
  draw = ImageDraw.Draw(layer)
  line, ink = (220, 30, 30, 110), (200, 20, 20, 255)
  for c in range(1, columns):
    x = MARGIN + round(c * width / columns)
    draw.line([(x, MARGIN), (x, MARGIN + height)], fill=line, width=1)
  for r in range(1, rows):
    y = MARGIN + round(r * height / rows)
    draw.line([(MARGIN, y), (MARGIN + width, y)], fill=line, width=1)
  draw.rectangle(
      [MARGIN - 1, MARGIN - 1, MARGIN + width, MARGIN + height], outline=line
  )
  font = _font(16)

  def label(x: float, y: float, text: str) -> None:  # centred on (x, y)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    draw.text(
        (x - (right - left) / 2 - left, y - (bottom - top) / 2 - top),
        text,
        fill=ink,
        font=font,
    )

  for c in range(columns):
    x = MARGIN + (c + 0.5) * width / columns
    for y in (MARGIN / 2, MARGIN + height + MARGIN / 2):
      label(x, y, chr(65 + c))
  for r in range(rows):
    y = MARGIN + (r + 0.5) * height / rows
    for x in (MARGIN / 2, MARGIN + width + MARGIN / 2):
      label(x, y, str(r + 1))
  return Image.alpha_composite(canvas.convert("RGBA"), layer).convert("RGB")


def _rgb(picture):
  """`picture` as RGB, transparent parts on white."""
  if picture.mode in ("RGBA", "LA") or "transparency" in picture.info:
    picture = picture.convert("RGBA")
    back = Image.new("RGB", picture.size, "white")
    back.paste(picture, mask=picture.getchannel("A"))
    return back
  return picture.convert("RGB")


def encode(picture) -> tuple[bytes, str]:
  """PNG bytes, or JPEG when the PNG is over `MAX_BYTES`, and the MIME type."""
  while True:
    out = io.BytesIO()
    picture.save(out, "PNG")
    if out.tell() <= MAX_BYTES:
      return out.getvalue(), "image/png"
    for quality in (88, 75):
      out = io.BytesIO()
      picture.save(out, "JPEG", quality=quality)
      if out.tell() <= MAX_BYTES:
        return out.getvalue(), "image/jpeg"
    picture = picture.resize(
        (max(1, picture.width * 3 // 4), max(1, picture.height * 3 // 4)),
        Image.LANCZOS,
    )


def _where(box: Box) -> str:
  x0, y0, x1, y1 = box
  return f"x {x0:.0%}-{x1:.0%}, y {y0:.0%}-{y1:.0%} of the page"


def _grid_note(columns: int, rows: int) -> str:
  return (
      f"The whole page, with the harness's grid: columns A-{chr(64 + columns)},"
      f" rows 1-{rows}, labelled in red in the margin (not part of the file)."
      f" To zoom in, call view again with region: {REGIONS}."
  )


def _pdf(data: bytes, page: int, region: str | None) -> tuple[Any, str]:
  """Renders a PDF page, whole with the grid or one region of it."""
  if pypdfium2 is None:
    raise documents.Unreadable("the harness has no PDF renderer (pypdfium2)")
  try:
    pdf = pypdfium2.PdfDocument(data)
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise documents.Unreadable(
        f"it does not open as a PDF ({str(exc)[:200]})"
    ) from None
  try:
    count = len(pdf)
    if not 1 <= page <= count:
      raise ValueError(
          f"page {page} is past the end: it has {count}"
          f" page{'s' if count != 1 else ''}"
      )
    pg = pdf[page - 1]
    try:
      width, height = pg.get_size()
      columns, rows = grid(width, height)
      box = parse_region(region, columns, rows)
      size = f"{width / 72:.1f} x {height / 72:.1f} in"
      head = f"page {page} of {count}, {size}."
      if box is None:
        scale = (MAX_EDGE - 2 * MARGIN) / max(width, height)
        picture = with_grid(_rgb(pg.render(scale=scale).to_pil()), columns, rows)
        return picture, f"{head} {_grid_note(columns, rows)}"
      x0, y0, x1, y1 = _padded(box)
      scale = min(MAX_SCALE, MAX_EDGE / max((x1 - x0) * width,
                                            (y1 - y0) * height))
      crop = (x0 * width, (1 - y1) * height, (1 - x1) * width, y0 * height)
      picture = _rgb(pg.render(scale=scale, crop=crop).to_pil())
      most = " (the most the harness zooms)" if scale >= MAX_SCALE else ""
      return picture, (
          f"{head} Region {region.strip()} ({_where((x0, y0, x1, y1))}) at"
          f" {scale * 72:.0f} dpi{most}."
      )
    finally:
      pg.close()
  finally:
    pdf.close()


def _image(data: bytes, frame: int, region: str | None) -> tuple[Any, str]:
  """Opens an image, whole with the grid or one region of it, zoomed."""
  if Image is None:
    raise documents.Unreadable("the harness has no image reader (Pillow)")
  try:
    picture = Image.open(io.BytesIO(data))
    frames = getattr(picture, "n_frames", 1)
    if not 1 <= frame <= frames:
      raise ValueError(
          f"frame {frame} is past the end: it has {frames}"
          f" frame{'s' if frames != 1 else ''}"
      )
    picture.seek(frame - 1)
    picture = _rgb(ImageOps.exif_transpose(picture))
  except ValueError:
    raise
  except Exception as exc:  # pylint: disable=broad-exception-caught
    raise documents.Unreadable(
        f"it does not open as an image ({type(exc).__name__}: {exc})"[:300]
    ) from None
  width, height = picture.size
  columns, rows = grid(width, height)
  box = parse_region(region, columns, rows)
  head = f"{width} x {height} px" + (
      f", frame {frame} of {frames}" if frames > 1 else ""
  ) + "."
  if box is None:
    fit = min(1.0, (MAX_EDGE - 2 * MARGIN) / max(width, height))
    if fit < 1:
      picture = picture.resize(
          (max(1, round(width * fit)), max(1, round(height * fit))),
          Image.LANCZOS,
      )
    return with_grid(picture, columns, rows), f"{head} {_grid_note(columns, rows)}"
  x0, y0, x1, y1 = _padded(box)
  left, top = round(x0 * width), round(y0 * height)
  right = max(left + 1, round(x1 * width))
  bottom = max(top + 1, round(y1 * height))
  part = picture.crop((left, top, right, bottom))
  factor = min(MAX_UPSCALE, MAX_EDGE / max(part.width, part.height))
  if abs(factor - 1) > 0.01:
    part = part.resize(
        (max(1, round(part.width * factor)), max(1, round(part.height * factor))),
        Image.LANCZOS,
    )
  return part, (
      f"{head} Region {region.strip()} ({_where((x0, y0, x1, y1))}),"
      f" {right - left} x {bottom - top} px shown at {factor:.1f}x."
  )


def view(
    path: str, data: bytes, page: int = 1, region: str | None = None
) -> tuple[str, bytes, str]:
  """Renders a PDF page or an image for the agent.

  Args:
    path: The file's path, as the agent gave it.
    data: The file's bytes.
    page: The PDF page, or the image's frame, from 1.
    region: The part to zoom into (see `parse_region`), or None for all.

  Returns:
    A line about what is shown, the picture's bytes and its MIME type.

  Raises:
    documents.Unreadable: If the file is not a PDF or an image it can open.
    ValueError: If the page or the region is not understood.
  """
  if not data:
    raise documents.Unreadable("the file is empty")
  ext = posixpath.splitext(path.lower())[1]
  if ext == ".pdf" or data[:5] == b"%PDF-":
    with documents.PDFIUM:
      picture, text = _pdf(data, page, region)
  elif ext in IMAGES or ext == "":
    picture, text = _image(data, page, region)
  else:
    raise documents.Unreadable(
        "view shows PDF pages and images (PNG, JPEG, GIF, WebP, BMP, TIFF);"
        " read_document reads the text of other documents"
    )
  image, mime = encode(picture)
  return f"{path}: {text}", image, mime


def routes(checks: gate.Gate) -> dict[str, Any]:
  """The relay route of the `view` tool, for `gate.GateRelay`."""

  async def show(fields: dict[str, Any]) -> dict[str, Any]:
    path = str(fields.get("path") or "").strip()
    region = fields.get("region")
    region = str(region) if region not in (None, "") else None
    try:
      page = int(fields.get("page") or 1)
    except (TypeError, ValueError):
      return {"ok": False, "error": f"page must be a number, not {fields.get('page')!r}"}
    if not path:
      return {"ok": False, "error": "give the path of the PDF or image to view"}
    try:
      data, reason = await checks.fetch(path)
      if data is None:
        if reason.startswith(gate.TOO_LARGE):
          reason = "it is too large for the harness to copy"
        raise documents.Unreadable(reason or "there is no file there")
      text, image, mime = await asyncio.to_thread(view, path, data, page, region)
    except (documents.Unreadable, ValueError) as exc:
      await installed.log(checks.session, f"view {path}: failed: {exc}"[:500])
      return {"ok": False, "error": f"{path}: {exc}"}
    except Exception as exc:  # pylint: disable=broad-exception-caught
      await installed.log(
          checks.session, f"view {path}: failed: {type(exc).__name__}: {exc}"[:500]
      )
      return {
          "ok": False,
          "error": f"{path} could not be shown ({type(exc).__name__}: {exc})"[:500],
      }
    await installed.log(
        checks.session,
        f"view {path}: page {page}, region {region or 'all'}, {len(image):,}"
        f" bytes {mime}"[:500],
    )
    return {
        "ok": True,
        "text": text,
        "image_b64": base64.b64encode(image).decode(),
        "mime": mime,
    }

  return {"tools/view": show}
