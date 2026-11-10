"""Seed the running stack with a demo guide and write its QR code.

`uv run poe demo` from a clean checkout: generates an assembly manual, pushes it through
the real API, waits for the worker to drive it to DRAFTED, saves the QR code and prints
the URL to open on a phone.

**Why this exists.** The demo used to be a guide sitting in a Docker volume and a PNG in
a temp directory. `docker compose down -v` killed it and left a QR code pointing at
nothing, with no way to rebuild it that anyone had written down. A demo that cannot be
regenerated is a screenshot.

**D-010: no copyrighted manual ever enters this repository.** The PDF is drawn here from
primitives at run time and written to `data/`, which is gitignored in full. Nothing in
`build_manual` is traced, copied or derived from a real manual.

**No new dependency.** PyMuPDF and httpx are both already workspace dependencies, and
the QR comes from the API's own route rather than from a second encoder -- so this
script proves the route a phone will actually hit, instead of agreeing with it.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pymupdf

A4 = (595.0, 842.0)
INK = (0.10, 0.10, 0.12)
RULE = (0.62, 0.64, 0.68)
ACCENT = (0.16, 0.44, 0.86)
WASH = (0.93, 0.94, 0.96)

#: One page per step; the Phase 0 segmenter is one-page-one-step.
STEPS: tuple[tuple[str, str, str], ...] = (
    (
        "Identify the panels",
        "Lay out all six panels on a soft surface. Check each letter.",
        "panels",
    ),
    ("Fit the cam bolts", "Thread four cam bolts into panel A. Hand-tighten only.", "bolts"),
    ("Join side to base", "Stand panel B upright and slide it onto panel A.", "join"),
    ("Lock the cams", "Turn each cam disc a half turn clockwise.", "cam"),
    ("Attach the back", "Slide panel E into the groove. Do not force it.", "back"),
    ("Fit the shelf", "Rest panel D on the four shelf pins.", "shelf"),
    ("Secure the top", "Lower panel C and lock the remaining four cams.", "top"),
    ("Final check", "Tighten every cam a quarter turn. Stand the unit against a wall.", "check"),
)


def _panel(page: pymupdf.Page, rect: pymupdf.Rect, label: str, *, hatch: bool = False) -> None:
    page.draw_rect(rect, color=INK, width=1.4, fill=(0.98, 0.98, 0.99))
    if hatch:
        x = rect.x0 + 11.0
        while x < rect.x1:
            page.draw_line(
                pymupdf.Point(x, rect.y0),
                pymupdf.Point(max(rect.x0, x - rect.height), rect.y1),
                color=(0.84, 0.86, 0.90),
                width=0.5,
            )
            x += 11.0
        page.draw_rect(rect, color=INK, width=1.4)
    page.insert_text(
        (rect.x0 + rect.width / 2 - 6, rect.y0 + rect.height / 2 + 6),
        label,
        fontsize=19,
        fontname="hebo",
        color=INK,
    )


def _callout(page: pymupdf.Page, at: pymupdf.Point, to: pymupdf.Point, text: str) -> None:
    page.draw_line(at, to, color=ACCENT, width=0.9)
    page.draw_circle(at, 3.2, color=ACCENT, fill=ACCENT)
    if text:
        page.insert_text((to.x + 6, to.y + 3), text, fontsize=9, color=ACCENT)


def _cam_bolt(page: pymupdf.Page, at: pymupdf.Point) -> None:
    shaft = pymupdf.Rect(at.x - 3, at.y, at.x + 3, at.y + 46)
    page.draw_rect(shaft, color=INK, width=1.0, fill=(0.88, 0.89, 0.92))
    page.draw_circle(pymupdf.Point(at.x, at.y), 9, color=INK, width=1.2, fill=(0.80, 0.82, 0.86))
    for i in range(1, 5):
        y = at.y + 10.0 * i
        page.draw_line(
            pymupdf.Point(shaft.x0, y), pymupdf.Point(shaft.x1, y), color=RULE, width=0.5
        )


def _diagram(page: pymupdf.Page, kind: str) -> None:
    page.draw_rect(
        pymupdf.Rect(48, 120, A4[0] - 48, 560),
        color=(0.90, 0.91, 0.94),
        width=0.8,
        dashes="[3 3] 0",
    )
    if kind == "panels":
        for i, label in enumerate("ABCDEF"):
            col, row = i % 3, i // 3
            _panel(
                page,
                pymupdf.Rect(80 + col * 150, 160 + row * 190, 198 + col * 150, 310 + row * 190),
                label,
                hatch=label in {"E", "F"},
            )
    elif kind == "bolts":
        _panel(page, pymupdf.Rect(90, 170, 330, 500), "A")
        for i in range(4):
            head = pymupdf.Point(392, 192 + i * 76)
            _callout(page, pymupdf.Point(330, 206 + i * 76), pymupdf.Point(head.x - 13, head.y), "")
            _cam_bolt(page, head)
            page.insert_text(
                (head.x + 16, head.y + 4), f"cam bolt {i + 1}", fontsize=9, color=ACCENT
            )
    elif kind in {"join", "cam"}:
        _panel(page, pymupdf.Rect(90, 230, 300, 500), "A")
        _panel(page, pymupdf.Rect(300, 150, 430, 500), "B", hatch=kind == "cam")
        page.draw_line(pymupdf.Point(300, 230), pymupdf.Point(300, 500), color=ACCENT, width=2.0)
        if kind == "cam":
            page.draw_circle(pymupdf.Point(365, 300), 24, color=ACCENT, width=2.0)
            page.draw_line(
                pymupdf.Point(365, 300), pymupdf.Point(383, 288), color=ACCENT, width=2.0
            )
            _callout(page, pymupdf.Point(389, 300), pymupdf.Point(450, 280), "half turn")
    elif kind == "back":
        _panel(page, pymupdf.Rect(110, 170, 420, 500), "E", hatch=True)
        _callout(page, pymupdf.Point(265, 180), pymupdf.Point(330, 140), "groove")
    elif kind == "shelf":
        _panel(page, pymupdf.Rect(100, 180, 430, 300), "D")
        for x in (140, 240, 300, 400):
            page.draw_circle(pymupdf.Point(x, 330), 5, color=ACCENT, width=1.4)
        _callout(page, pymupdf.Point(240, 330), pymupdf.Point(300, 380), "shelf pin x4")
    elif kind == "top":
        _panel(page, pymupdf.Rect(100, 160, 440, 250), "C")
        _panel(page, pymupdf.Rect(130, 280, 410, 500), "A")
        for i in range(4):
            page.draw_circle(pymupdf.Point(160 + i * 80, 265), 6, color=ACCENT, width=1.4)
    else:
        _panel(page, pymupdf.Rect(150, 150, 420, 520), "SK-204")
        page.draw_line(pymupdf.Point(150, 300), pymupdf.Point(420, 300), color=RULE, width=1.0)
        _callout(page, pymupdf.Point(285, 300), pymupdf.Point(440, 270), "shelf level")


def build_manual(path: Path) -> Path:
    """Draw an assembly manual from primitives. Nothing here is copied (D-010)."""
    doc = pymupdf.open()
    total = len(STEPS)
    for ordinal, (title, body, kind) in enumerate(STEPS, start=1):
        page = doc.new_page(width=A4[0], height=A4[1])
        page.draw_rect(pymupdf.Rect(0, 0, A4[0], 86), color=None, fill=WASH)
        page.insert_text((48, 44), f"STEP {ordinal}", fontsize=26, fontname="hebo", color=ACCENT)
        page.insert_text((48, 68), title, fontsize=15, color=INK)
        page.insert_text((A4[0] - 110, 44), f"{ordinal} / {total}", fontsize=12, color=RULE)
        page.draw_line(pymupdf.Point(0, 86), pymupdf.Point(A4[0], 86), color=RULE, width=0.8)
        _diagram(page, kind)
        page.insert_textbox(pymupdf.Rect(48, 580, A4[0] - 48, 660), body, fontsize=12, color=INK)
        page.draw_line(
            pymupdf.Point(48, A4[1] - 60),
            pymupdf.Point(A4[0] - 48, A4[1] - 60),
            color=RULE,
            width=0.5,
        )
        page.insert_text((48, A4[1] - 44), "STEPKIT DEMO - MODEL SK-204", fontsize=7.5, color=RULE)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path), deflate=True)
    doc.close()
    return path


def seed(api: str, pdf: Path, qr_out: Path, timeout_s: float) -> dict[str, Any]:
    """Upload, wait for DRAFTED, save the QR. Raises with a reason rather than hanging."""
    with httpx.Client(base_url=api, timeout=30.0) as http:
        files = {"file": (pdf.name, pdf.read_bytes(), "application/pdf")}
        created = http.post("/guides", files=files)
        created.raise_for_status()
        guide_id = created.json()["guide_id"]

        deadline = time.monotonic() + timeout_s
        status = "RECEIVED"
        while time.monotonic() < deadline:
            body = http.get(f"/guides/{guide_id}").json()
            status = body["status"]
            if status == "DRAFTED":
                break
            if status == "FAILED":
                raise SystemExit(f"the pipeline failed this guide: {body.get('last_error')}")
            time.sleep(0.5)
        else:
            raise SystemExit(f"guide {guide_id} was still {status} after {timeout_s:.0f}s")

        png = http.get(f"/guides/{guide_id}/qr.png")
        png.raise_for_status()
        qr_out.parent.mkdir(parents=True, exist_ok=True)
        qr_out.write_bytes(png.content)

        return {"guide_id": guide_id, "qr": qr_out}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="seed-demo", description=__doc__)
    parser.add_argument("--api", default="http://localhost:8000", help="where the API is listening")
    parser.add_argument("--timeout", type=float, default=180.0, help="seconds to wait for DRAFTED")
    parser.add_argument(
        "--out", type=Path, default=Path("data/demo"), help="where the PDF and the QR are written"
    )
    args = parser.parse_args(argv)

    pdf = build_manual(args.out / "sk204-manual.pdf")
    result = seed(args.api, pdf, args.out / "demo-qr.png", args.timeout)

    print(f"guide    {result['guide_id']}  DRAFTED, {len(STEPS)} steps")
    print(f"qr code  {result['qr'].resolve()}")
    print()
    print("Scan that PNG with a phone on the same network.")
    print("If it opens localhost, set PLAYER_BASE_URL to this machine's LAN address in")
    print(".env and restart the api container -- a phone resolves localhost to itself.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
