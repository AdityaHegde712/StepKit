"""`GET /guides/{id}/qr.png`: the last link in the walking skeleton's thread.

**Every behavioural probe here decodes the PNG back to a string.** A test that asserts
"the status is 200" or "the bytes start with the PNG signature" cannot tell a correct URL
from a wrong one, and a wrong URL is the only failure of this route that matters -- it is
printed on furniture and discovered by a person with a phone. `docs/LESSONS.md` L-003 and
`HANDOFF.md` section 5 record nine instances of asserting the outcome rather than the
mechanism; a QR probe that never reads the code back would be the tenth.

**The decoder below is written out rather than installed.** No QR *reader* exists in this
dependency set -- `qrcode` encodes only -- and adding `pyzbar` or `opencv` for a test
helper is a hard stop (a ZBar DLL and a 60 MB wheel to read 40 bytes). It reads the
pixels: it locates the symbol, derives the module pitch from the top-left finder, reads
the format information, un-masks, walks the zigzag, de-interleaves the Reed-Solomon
blocks and parses the byte-mode segment. It borrows two *structural tables* from
`qrcode` -- `rs_blocks` and `pattern_position` -- because transcribing them by hand is
how a decoder acquires a bug that looks like a defect in the thing under test; it borrows
no encoding. A wrong payload in the PNG decodes to a wrong string, which is the whole
point.
"""

from __future__ import annotations

import inspect
import io
import math
import re
import uuid
from collections.abc import Awaitable, Callable

import pytest
import qrcode
import qrcode.base
import qrcode.util
from fastapi.routing import APIRoute
from httpx import AsyncClient
from PIL import Image
from pydantic import SecretStr, ValidationError
from qrcode import constants as qr_constants

from stepkit_api.routers import page, player, qr
from stepkit_api.settings import ApiSettings
from stepkit_core.domain import Guide
from stepkit_core.domain.slug import (
    PUBLIC_SLUG_PATTERN,
    SLUG_ALPHABET,
    SLUG_LENGTH,
    generate_public_slug,
)

integration = pytest.mark.integration

GuideFactory = Callable[..., Awaitable[Guide]]

#: A base URL that is emphatically not this machine. AC4's real requirement is that the
#: encoded origin comes from configuration, and the only way to observe that is to
#: configure something a hardcoded default could never produce.
ELSEWHERE = "https://stepkit.example.net"


# ---------------------------------------------------------------------------
# A QR reader, in about a hundred lines. See the module docstring.
# ---------------------------------------------------------------------------

#: ISO/IEC 18004 format-information mask, applied to the 15 BCH-coded bits.
FORMAT_INFO_MASK = 0b101010000010010

#: The two-bit error-correction indicator, as the standard encodes it. `qrcode`'s own
#: `ERROR_CORRECT_*` constants carry exactly these values, so the mapping is a rename.
EC_LEVEL_NAMES = {
    qr_constants.ERROR_CORRECT_M: "M",
    qr_constants.ERROR_CORRECT_L: "L",
    qr_constants.ERROR_CORRECT_H: "H",
    qr_constants.ERROR_CORRECT_Q: "Q",
}

MaskFunc = Callable[[int, int], bool]

#: The eight data masks, in the order the three mask-pattern bits select them.
MASK_FUNCS: list[MaskFunc] = [
    lambda i, j: (i + j) % 2 == 0,
    lambda i, j: i % 2 == 0,
    lambda i, j: j % 3 == 0,
    lambda i, j: (i + j) % 3 == 0,
    lambda i, j: (i // 2 + j // 3) % 2 == 0,
    lambda i, j: (i * j) % 2 + (i * j) % 3 == 0,
    lambda i, j: ((i * j) % 2 + (i * j) % 3) % 2 == 0,
    lambda i, j: ((i + j) % 2 + (i * j) % 3) % 2 == 0,
]

BYTE_MODE = 0b0100


class DecodedQr:
    """What a scanner would see: the payload, the EC level, and the symbol's shape."""

    def __init__(self, payload: str, ec_level: str, version: int, modules: int) -> None:
        self.payload = payload
        self.ec_level = ec_level
        self.version = version
        self.modules = modules


def _matrix(png: bytes) -> list[list[bool]]:
    """The module grid, sampled from the pixels -- no knowledge of the renderer's scale.

    The quiet zone is whitespace, so the dark bounding box *is* the symbol. The first run
    of dark pixels along its top edge is the top-left finder pattern, which is seven
    modules wide by definition, and that is what fixes the pitch.
    """
    image = Image.open(io.BytesIO(png)).convert("L")
    width, height = image.size
    raw = image.tobytes()

    def dark(x: int, y: int) -> bool:
        return raw[y * width + x] < 128

    columns = [x for x in range(width) for y in range(height) if dark(x, y)]
    rows = [y for y in range(height) for x in range(width) if dark(x, y)]
    left, right, top = min(columns), max(columns), min(rows)
    run = 0
    while left + run <= right and dark(left + run, top):
        run += 1
    pitch = run / 7
    size = round((right - left + 1) / pitch)
    return [
        [
            dark(int(left + (col + 0.5) * pitch), int(top + (row + 0.5) * pitch))
            for col in range(size)
        ]
        for row in range(size)
    ]


def _function_modules(size: int, version: int) -> list[list[bool]]:
    """Every module that carries structure rather than data.

    Built in the order the standard places them: finders and separators, then alignment
    patterns (which are skipped where a finder already sits), then timing, then the
    version blocks and the lone dark module. The order is load-bearing -- placing timing
    first makes row 6 look occupied and silently drops the alignment patterns that sit
    on it, which costs three modules per symbol from version 7 up.
    """
    reserved = [[False] * size for _ in range(size)]
    for row0, col0 in ((0, 0), (0, size - 8), (size - 8, 0)):
        for row in range(row0, row0 + 9):
            for col in range(col0, col0 + 9):
                if 0 <= row < size and 0 <= col < size:
                    reserved[row][col] = True
    centres = qrcode.util.pattern_position(version)
    for row in centres:
        for col in centres:
            if reserved[row][col]:
                continue
            for d_row in range(-2, 3):
                for d_col in range(-2, 3):
                    reserved[row + d_row][col + d_col] = True
    for index in range(size):
        reserved[6][index] = True
        reserved[index][6] = True
    if version >= 7:
        for index in range(18):
            row, col = index // 3, index % 3 + size - 11
            reserved[row][col] = True
            reserved[col][row] = True
    reserved[size - 8][8] = True
    return reserved


def decode_qr(png: bytes) -> DecodedQr:
    """Read a pristine QR PNG. No error correction: a rendered symbol has no damage."""
    matrix = _matrix(png)
    size = len(matrix)
    version = (size - 17) // 4
    bits = 0
    for index in range(15):
        row = index if index < 6 else index + 1 if index < 8 else size - 15 + index
        if matrix[row][8]:
            bits |= 1 << index
    info = (bits ^ FORMAT_INFO_MASK) >> 10
    ec_indicator, mask_pattern = info >> 3, info & 0b111
    reserved = _function_modules(size, version)
    unmask = MASK_FUNCS[mask_pattern]

    stream: list[int] = []
    column, step, row = size - 1, -1, size - 1
    while column > 0:
        if column == 6:
            column -= 1
        while True:
            for col in (column, column - 1):
                if not reserved[row][col]:
                    stream.append(int(matrix[row][col] != unmask(row, col)))
            row += step
            if row < 0 or row >= size:
                row -= step
                step = -step
                break
        column -= 2

    whole = len(stream) // 8 * 8
    codewords = [int("".join(map(str, stream[at : at + 8])), 2) for at in range(0, whole, 8)]
    data_counts = [block.data_count for block in qrcode.base.rs_blocks(version, ec_indicator)]
    blocks: list[list[int]] = [[] for _ in data_counts]
    taken = 0
    for position in range(max(data_counts)):
        for index, count in enumerate(data_counts):
            if position < count:
                blocks[index].append(codewords[taken])
                taken += 1
    body = "".join(f"{word:08b}" for block in blocks for word in block)

    mode = int(body[0:4], 2)
    if mode != BYTE_MODE:
        raise AssertionError(f"the symbol is not a byte-mode segment: mode bits {mode:04b}")
    count_bits = 8 if version < 10 else 16
    length = int(body[4 : 4 + count_bits], 2)
    payload = body[4 + count_bits :]
    text = bytes(int(payload[at * 8 : at * 8 + 8], 2) for at in range(length)).decode("utf-8")
    return DecodedQr(text, EC_LEVEL_NAMES[ec_indicator], version, size)


def test_the_decoder_reads_back_what_the_encoder_wrote() -> None:
    """The reader's own control. Without it, a green probe below could mean either
    "the route encoded the right URL" or "the decoder is returning its own input".

    Covers every error-correction level and a span of versions, because the format bits
    and the Reed-Solomon block split are exactly where a reader goes subtly wrong -- a
    single-block version hides every de-interleaving bug.
    """
    samples = ["x", "https://stepkit.example.net/player/" + "a" * 16, "q" * 140]
    for text in samples:
        for level in EC_LEVEL_NAMES:
            code = qrcode.QRCode(error_correction=level, box_size=4, border=4)
            code.add_data(text)
            code.make(fit=True)
            buffer = io.BytesIO()
            code.make_image().save(buffer, format="PNG")
            decoded = decode_qr(buffer.getvalue())
            assert decoded.payload == text
            assert decoded.ec_level == EC_LEVEL_NAMES[level]
            assert decoded.version == code.version


# ---------------------------------------------------------------------------
# AC1 and AC4 -- what the code actually says.
# ---------------------------------------------------------------------------


@integration
async def test_the_png_decodes_to_the_player_address_of_this_guides_slug(
    client: AsyncClient, api_settings: ApiSettings, make_guide: GuideFactory
) -> None:
    """AC1. The payload names the slug, on the configured origin, at the player path.

    Fails if the route encodes the guide id, a different guide's slug, a bare slug, or
    the `/g/{slug}` route that nothing serves until P0-13.
    """
    guide = await make_guide()

    response = await client.get(f"/guides/{guide.id}/qr.png")

    assert response.status_code == 200, response.text
    decoded = decode_qr(response.content)
    assert decoded.payload == f"{api_settings.player_base_url}/g/{guide.public_slug}"
    assert str(guide.id) not in decoded.payload


@integration
async def test_the_encoded_origin_comes_from_settings_and_is_never_localhost(
    client_at: Callable[[str], AsyncClient], make_guide: GuideFactory
) -> None:
    """AC4, read out of the PNG rather than inferred from a 200.

    A phone cannot reach `localhost`, so a response hardcoded to it is a QR code that is
    scannable and useless -- the exact failure that cannot be caught by any assertion
    about status codes or content types.
    """
    guide = await make_guide()

    async with client_at(ELSEWHERE) as http:
        response = await http.get(f"/guides/{guide.id}/qr.png")

    assert response.status_code == 200, response.text
    decoded = decode_qr(response.content)
    assert decoded.payload == f"{ELSEWHERE}/g/{guide.public_slug}"
    assert "localhost" not in decoded.payload
    assert "127.0.0.1" not in decoded.payload


@integration
async def test_the_response_declares_itself_a_png_and_is_one(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """The weakest claim on this page, kept because a wrong content type makes a correct
    payload unreachable -- a browser that is handed `application/json` saves the file."""
    guide = await make_guide()

    response = await client.get(f"/guides/{guide.id}/qr.png")

    assert response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG\r\n\x1a\n")


# ---------------------------------------------------------------------------
# AC3 -- error correction level M, and a symbol that survives a 3 cm print.
# ---------------------------------------------------------------------------


@integration
async def test_the_symbol_carries_error_correction_level_m(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """AC3's first half, read out of the format-information bits of the real response.

    Not asserted against the constant in `qr.py`: a test that compares the module's
    constant to itself is green whatever the renderer did with it.
    """
    guide = await make_guide()

    response = await client.get(f"/guides/{guide.id}/qr.png")

    assert decode_qr(response.content).ec_level == "M"


@integration
async def test_the_symbol_is_coarse_enough_to_scan_at_three_centimetres(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """AC3's second half, as the only property a test can hold: module pitch.

    "Scannable at 3 cm" is a statement about how wide one module is once printed, which
    is `30 mm / (modules + quiet zone)`. Below roughly half a millimetre a phone camera
    stops resolving the grid at a comfortable distance, so the symbol's module count is
    what has to be bounded -- and it grows with the length of the configured base URL,
    which is why `ApiSettings` refuses a base that would push it over.
    """
    guide = await make_guide()

    response = await client.get(f"/guides/{guide.id}/qr.png")

    decoded = decode_qr(response.content)
    printed = decoded.modules + 2 * qr.QUIET_ZONE_MODULES
    assert qr.PRINTED_WIDTH_MM / printed >= qr.MIN_MODULE_MM, (
        f"a version {decoded.version} symbol is {printed} modules wide with its quiet zone; "
        f"at {qr.PRINTED_WIDTH_MM} mm that is "
        f"{qr.PRINTED_WIDTH_MM / printed:.3f} mm per module"
    )


@integration
async def test_the_rendered_symbol_carries_the_quiet_zone_a_scanner_needs(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """Four modules of white on every side, per ISO/IEC 18004 -- a symbol rendered flush
    to the edge of the image is unreadable against a dark surface, and nothing about the
    payload or the EC level would say so."""
    guide = await make_guide()

    response = await client.get(f"/guides/{guide.id}/qr.png")

    image = Image.open(io.BytesIO(response.content)).convert("L")
    width, _ = image.size
    raw = image.tobytes()
    modules = decode_qr(response.content).modules
    pitch = width / (modules + 2 * qr.QUIET_ZONE_MODULES)
    margin = math.floor(pitch * qr.QUIET_ZONE_MODULES)
    assert margin >= 1, "the renderer produced fewer than one pixel of quiet zone"
    border = [raw[y * width + x] for y in range(margin) for x in range(width)]
    assert min(border) >= 128, "the symbol is rendered without its full quiet zone"


def test_a_base_url_whose_symbol_would_not_print_at_three_centimetres_is_refused() -> None:
    """The bound sits where it can see the whole property it governs.

    The symbol's version is decided by the length of `{base}/player/{slug}`. The slug's
    length is a constant; the base is configuration. So the only place that can judge
    "will this deployment's codes be scannable" is the place the base is loaded, and a
    check inside the handler would refuse one guide at a time, in production, with a
    printed code already in somebody's hand.
    """
    with pytest.raises(ValidationError) as caught:
        ApiSettings(
            database_url=SecretStr("postgresql+asyncpg://u:p@h/d"),
            player_base_url="https://" + "a" * 160 + ".example.net",
        )
    assert "scann" in str(caught.value).lower()


@pytest.mark.parametrize("base", ["stepkit.example.net", "ftp://stepkit.example.net", "/player"])
def test_a_base_url_a_phone_cannot_open_is_refused(base: str) -> None:
    """A QR code is resolved by a camera app, which opens `http`/`https` and nothing else.
    A scheme-less or `ftp://` base encodes a string no phone will navigate to, and the
    only person who finds out is holding the printed label."""
    with pytest.raises(ValidationError):
        ApiSettings(database_url=SecretStr("postgresql+asyncpg://u:p@h/d"), player_base_url=base)


def test_the_path_the_code_encodes_is_one_this_service_actually_serves() -> None:
    """The constant and the route table must agree, whichever path the constant names.

    Flipped to `/g/{slug}` on 2026-11-10, once `routers/page.py` served a real page
    there. The assertion did not change shape and was never about a particular path: it
    is that whatever `PLAYER_PATH_TEMPLATE` says is a path this service answers. A QR
    code encoding a dead link defeats the entire reason this task was pulled forward
    (`docs/LESSONS.md` L-005), and no probe that only reads the payload back could tell
    the difference -- both are well-formed strings.

    **The served set spans both routers**, which is the half that was wrong rather than
    the assertion. `/g/{slug}` lives in `page.router` and `/player/{slug}` in
    `player.router`; reading only the latter made this guard blind to exactly the flip it
    exists to police -- it would have failed a correct change and passed a route that was
    deleted from under it.

    Fails if the constant names a path no router serves.
    """
    served = {
        route.path
        for router in (page.router, player.router)
        for route in router.routes
        if isinstance(route, APIRoute)
    }
    assert qr.PLAYER_PATH_TEMPLATE in served, (
        f"the QR encodes {qr.PLAYER_PATH_TEMPLATE}, which this service does not serve; "
        f"it serves {sorted(served)}"
    )


# ---------------------------------------------------------------------------
# AC2 -- the slug this route publishes.
# ---------------------------------------------------------------------------


def test_the_slug_carries_at_least_sixty_four_bits_of_entropy() -> None:
    """AC2, asserted against the shipped generator rather than re-implemented.

    `generate_public_slug` moved into `domain/slug.py` during P0-10 (D-025.5), which
    TASKS P0-14 note 2a anticipated. This is the assertion that was owed to it.
    """
    alphabet = set(SLUG_ALPHABET)
    assert len(alphabet) == len(SLUG_ALPHABET), "the alphabet repeats a symbol"
    entropy = SLUG_LENGTH * math.log2(len(alphabet))
    assert entropy >= 64, f"a slug carries {entropy:.1f} bits, under AC2's 64"


def test_a_slug_is_drawn_from_the_csprng_and_not_from_the_guide_it_names() -> None:
    """AC2's second half: not sequential, not derivable from the guide id.

    The generator takes no arguments, so there is nothing about the guide it *could*
    encode -- that is asserted on the signature rather than inferred, because a
    statistical probe cannot tell "unrelated" from "related by a function I did not
    think to try". What a sample can show is that the values are neither sequential nor
    repeating, and that every one of them satisfies the charset contract every consumer
    relies on.
    """
    assert not inspect.signature(generate_public_slug).parameters, (
        "the generator accepts an argument; a slug derived from anything about the guide "
        "makes the corpus enumerable from one published code"
    )
    pattern = re.compile(PUBLIC_SLUG_PATTERN)
    slugs = [generate_public_slug() for _ in range(512)]
    assert len(set(slugs)) == len(slugs)
    assert all(pattern.fullmatch(slug) for slug in slugs)
    assert sorted(slugs) != slugs
    # Every position must vary. A generator that fixed a character -- a prefix, a
    # checksum, a tenant marker -- spends entropy AC2 counted.
    for position in range(SLUG_LENGTH):
        assert len({slug[position] for slug in slugs}) > 1


def test_the_guide_id_this_route_trades_for_a_slug_is_itself_unguessable() -> None:
    """The enumeration question this route raises, pinned.

    `GET /guides/{id}/qr.png` is, by construction, an oracle that turns a guide id into
    the unguessable slug -- that is its entire purpose. It is safe only while the id is
    at least as hard to guess as the slug it reveals, and `GET /guides/{id}` already
    withholds the slug on exactly that reasoning. A `uuid4` carries 122 random bits
    against the slug's 82.7; a sequential or time-ordered id (uuid7, a bigserial) would
    make the whole corpus walkable from one upload, with no change to this route.
    """
    factory = Guide.model_fields["id"].default_factory
    assert factory is uuid.uuid4, f"guide ids are minted by {factory!r}, not uuid4"
    assert all(uuid.uuid4().version == 4 for _ in range(32))


# ---------------------------------------------------------------------------
# Refusals and repeat scans.
# ---------------------------------------------------------------------------


@integration
async def test_a_guide_that_does_not_exist_has_no_code(client: AsyncClient) -> None:
    guide_id = uuid.uuid4()

    response = await client.get(f"/guides/{guide_id}/qr.png")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


@integration
async def test_a_malformed_guide_id_is_refused_before_it_becomes_a_query(
    client: AsyncClient,
) -> None:
    response = await client.get("/guides/not-a-uuid/qr.png")

    assert response.status_code == 422


@integration
async def test_a_repeat_scan_is_answered_without_rendering_the_symbol_again(
    client: AsyncClient, make_guide: GuideFactory
) -> None:
    """A printed code is scanned many times and never changes.

    The slug is immutable and the origin is deployment configuration, so this response is
    the same bytes for the life of the guide. The conditional request is what keeps a
    wall full of labels from costing a render each.
    """
    guide = await make_guide()

    first = await client.get(f"/guides/{guide.id}/qr.png")
    assert first.status_code == 200
    validator = first.headers["etag"]

    second = await client.get(f"/guides/{guide.id}/qr.png", headers={"If-None-Match": validator})

    assert second.status_code == 304
    assert second.content == b""
    assert second.headers["etag"] == validator


@integration
async def test_two_guides_never_share_a_code(client: AsyncClient, make_guide: GuideFactory) -> None:
    """The validator is derived from the payload, so it cannot collapse two guides into
    one cached image -- which an ETag computed from a constant, or from the route name,
    silently would."""
    one, two = await make_guide(), await make_guide()

    first = await client.get(f"/guides/{one.id}/qr.png")
    second = await client.get(f"/guides/{two.id}/qr.png")

    assert decode_qr(first.content).payload != decode_qr(second.content).payload
    assert first.headers["etag"] != second.headers["etag"]

    crossed = await client.get(
        f"/guides/{two.id}/qr.png", headers={"If-None-Match": first.headers["etag"]}
    )
    assert crossed.status_code == 200
