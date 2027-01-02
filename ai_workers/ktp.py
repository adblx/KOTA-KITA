
from __future__ import annotations

import re
import io
import logging
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps


BASE_DIR = Path(__file__).resolve().parent.parent

OUTPUT_WIDTH = 1600
OUTPUT_HEIGHT = 900
SCALE = 2
W = OUTPUT_WIDTH * SCALE
H = OUTPUT_HEIGHT * SCALE

FONT_REGULAR = BASE_DIR / "assets" / "DejaVuSans.ttf"
FONT_BOLD = BASE_DIR / "assets" / "DejaVuSans-Bold.ttf"

COLORS = {
    "background_top": (12, 34, 67),
    "background_bottom": (30, 79, 132),
    "panel": (12, 29, 53),
    "panel_inner": (18, 42, 71),
    "border": (53, 101, 151),
    "white": (242, 248, 255),
    "muted": (157, 184, 211),
    "blue": (93, 183, 239),
    "cyan": (105, 215, 232),
    "gold": (255, 211, 135),
}


def _p(value: int | float) -> int:
    return int(round(value * SCALE))


def _font(size: int, bold: bool = False):
    candidates = [
        FONT_BOLD if bold else FONT_REGULAR,
        Path(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            if bold else
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        ),
        Path(
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"
            if bold else
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"
        ),
    ]

    for path in candidates:
        try:
            if path.exists():
                return ImageFont.truetype(str(path), _p(size))
        except OSError:
            continue

    return ImageFont.load_default()


def _fit_font(draw, text, max_width, size, min_size=12, bold=False):
    for current_size in range(size, min_size - 1, -1):
        font = _font(current_size, bold)

        if draw.textbbox((0, 0), str(text), font=font)[2] <= _p(max_width):
            return font

    return _font(min_size, bold)


def _panel(draw, box, radius=24, fill=None):
    x1, y1, x2, y2 = (_p(v) for v in box)

    draw.rounded_rectangle(
        (x1, y1, x2, y2),
        radius=_p(radius),
        fill=fill or COLORS["panel"],
        outline=COLORS["border"],
        width=_p(2),
    )


def _label_value(
    draw,
    x,
    y,
    label,
    value,
    max_width=500,
    value_size=25,
):
    draw.text(
        (_p(x), _p(y)),
        label.upper(),
        font=_font(13, True),
        fill=COLORS["muted"],
    )

    value = str(value or "-")

    draw.text(
        (_p(x), _p(y + 23)),
        value,
        font=_fit_font(draw, value, max_width, value_size, 15, True),
        fill=COLORS["white"],
    )


def _rounded_avatar(image, size):
    avatar = ImageOps.fit(
        image.convert("RGB"),
        (size, size),
        centering=(0.5, 0.42),
    ).convert("RGBA")

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse(
        (0, 0, size - 1, size - 1),
        fill=255,
    )

    avatar.putalpha(mask)
    return avatar


def _format_joined_at(member):
    joined_at = getattr(member, "joined_at", None)

    if joined_at is None:
        return "Tidak tersedia"

    try:
        return joined_at.strftime("%d-%m-%Y")
    except (AttributeError, ValueError):
        return "Tidak tersedia"


def _clean_role_name(name):
    name = re.sub(
        r"[^\w\s]",
        "",
        str(name),
        flags=re.UNICODE,
    )
    name = name.replace("_", "")

    return " ".join(name.split()).strip()


def _draw_progress(
    draw,
    box,
    label,
    points,
    accent,
    calculate_level,
):
    x1, y1, x2, y2 = box

    _panel(
        draw,
        box,
        radius=22,
        fill=COLORS["panel_inner"],
    )

    level, level_start, next_total = calculate_level(points)

    span = max(1, next_total - level_start)
    earned = max(0, points - level_start)
    progress = min(1.0, earned / span)
    remaining = max(0, next_total - points)

    draw.text(
        (_p(x1 + 28), _p(y1 + 24)),
        f"PROGRESS {label}",
        font=_font(18, True),
        fill=COLORS["white"],
    )

    draw.text(
        (_p(x2 - 28), _p(y1 + 24)),
        f"{progress * 100:.1f}%",
        font=_font(18, True),
        fill=accent,
        anchor="ra",
    )

    bar = (
        _p(x1 + 28),
        _p(y1 + 66),
        _p(x2 - 28),
        _p(y1 + 84),
    )

    draw.rounded_rectangle(
        bar,
        radius=_p(9),
        fill=(37, 59, 82),
    )

    fill_width = int((bar[2] - bar[0]) * progress)

    if fill_width > 0:
        draw.rounded_rectangle(
            (
                bar[0],
                bar[1],
                bar[0] + fill_width,
                bar[3],
            ),
            radius=_p(9),
            fill=accent,
        )

    draw.text(
        (_p(x1 + 28), _p(y1 + 105)),
        f"LEVEL {level}",
        font=_font(16, True),
        fill=COLORS["white"],
    )

    draw.text(
        (_p(x2 - 28), _p(y1 + 105)),
        f"Kurang {remaining:,} poin",
        font=_font(15),
        fill=COLORS["muted"],
        anchor="ra",
    )


def _draw_profile_details(
    draw,
    profile,
    gender_verified=False,
):
    profile = profile or {}

    gender = str(profile.get("gender") or "").strip()
    description = str(profile.get("description") or "").strip()

    family = profile.get("family") or []
    relationships = profile.get("relationships") or []

    if not isinstance(family, (list, tuple)):
        family = []

    if not isinstance(relationships, (list, tuple)):
        relationships = []

    # PANEL PROFIL WARGA
    _panel(
        draw,
        (1050, 190, 1505, 450),
        radius=22,
        fill=COLORS["panel_inner"],
    )

    # GENDER
    if gender.lower() == "nona":
        gender_text = (
            "Nona • VERIFIED"
            if gender_verified
            else "Nona • UNVERIFIED"
        )
    elif gender.lower() == "tuan":
        gender_text = "Tuan"
    else:
        gender_text = "Belum diisi"

    draw.text(
        (_p(1080), _p(210)),
        "GENDER",
        font=_font(11, True),
        fill=COLORS["muted"],
    )

    draw.text(
        (_p(1080), _p(230)),
        gender_text,
        font=_fit_font(
            draw,
            gender_text,
            180,
            15,
            10,
            True,
        ),
        fill=COLORS["white"],
    )

    # HUBUNGAN
    relation_lines = []

    for item in relationships[:4]:
        if not isinstance(item, dict):
            continue

        relation = str(
            item.get("type") or item.get("label") or ""
        ).strip()

        name = str(item.get("name") or "").strip()

        if relation and name:
            relation_lines.append(f"{relation}: {name}")

    relation_text = (
        " • ".join(relation_lines)
        if relation_lines
        else "Belum diisi"
    )

    draw.text(
        (_p(1280), _p(210)),
        "HUBUNGAN",
        font=_font(11, True),
        fill=COLORS["muted"],
    )

    draw.text(
        (_p(1280), _p(230)),
        relation_text,
        font=_fit_font(
            draw,
            relation_text,
            195,
            13,
            8,
            False,
        ),
        fill=COLORS["white"],
    )

    # KELUARGA
    family_names = []

    for person in family[:2]:
        if isinstance(person, dict):
            name = person.get("name")
        else:
            name = person

        if name:
            family_names.append(str(name))

    family_text = (
        ", ".join(family_names)
        if family_names
        else "Belum diisi"
    )

    draw.text(
        (_p(1080), _p(280)),
        "KELUARGA",
        font=_font(11, True),
        fill=COLORS["muted"],
    )

    draw.text(
        (_p(1080), _p(300)),
        family_text,
        font=_fit_font(
            draw,
            family_text,
            395,
            13,
            9,
            True,
        ),
        fill=COLORS["white"],
    )

    # DESKRIPSI
    description_text = description or "Belum ada deskripsi"
    description_text = description_text[:90]

    draw.text(
        (_p(1080), _p(360)),
        "DESKRIPSI",
        font=_font(11, True),
        fill=COLORS["muted"],
    )

    draw.text(
        (_p(1080), _p(380)),
        description_text,
        font=_fit_font(
            draw,
            description_text,
            395,
            13,
            9,
            False,
        ),
        fill=COLORS["white"],
    )


def _draw_total_points(draw, total_points):
    """
    Kotak Total Poin menyesuaikan lebar teks angka.
    Lebar bertambah otomatis ketika jumlah digit bertambah.
    """

    label = "TOTAL POIN"
    value = f"{total_points:,}"

    label_font = _font(13, True)
    value_font = _font(32, True)

    label_width = draw.textbbox(
        (0, 0),
        label,
        font=label_font,
    )[2]

    value_width = draw.textbbox(
        (0, 0),
        value,
        font=value_font,
    )[2]

    horizontal_padding = _p(16)

    content_width = max(label_width, value_width)
    box_width = content_width + (horizontal_padding * 2)

    # Sisi kanan tetap, sisi kiri menyesuaikan jumlah digit.
    box_right = _p(755)
    box_left = box_right - box_width

    box_top = _p(545)
    box_bottom = _p(665)

    draw.rounded_rectangle(
        (
            box_left,
            box_top,
            box_right,
            box_bottom,
        ),
        radius=_p(16),
        fill=COLORS["panel"],
        outline=COLORS["border"],
        width=_p(2),
    )

    center_x = (box_left + box_right) // 2

    draw.text(
        (center_x, _p(568)),
        label,
        font=label_font,
        fill=COLORS["muted"],
        anchor="mt",
    )

    draw.text(
        (center_x, _p(598)),
        value,
        font=value_font,
        fill=COLORS["gold"],
        anchor="mt",
    )


def generate_ktp(
    member,
    chat_points: int,
    voice_points: int,
    avatar_bytes: bytes | None,
    badge_bytes: bytes | None,
    calculate_level,
    rank_name: str,
    profile: dict | None = None,
    gender_verified: bool = False,
    overlay: bool = False,
):
    """
    Membuat gambar KTP warga.

    Data profil diterima dari bot/camat.py.
    Renderer ini tidak membaca atau mengubah database.
    """

    profile = profile or {}

    chat_points = max(0, int(chat_points))
    voice_points = max(0, int(voice_points))

    total_points = chat_points + voice_points
    total_level = calculate_level(total_points)[0]

    vertical = Image.linear_gradient("L").resize(
        (W, H),
        Image.Resampling.BICUBIC,
    )

    horizontal = vertical.rotate(
        90,
        expand=True,
    ).resize(
        (W, H),
        Image.Resampling.BICUBIC,
    )

    diagonal = ImageChops.blend(
        vertical,
        horizontal,
        0.5,
    )

    image = ImageOps.colorize(
        diagonal,
        black=COLORS["background_top"],
        white=COLORS["background_bottom"],
    ).convert("RGBA")

    draw = ImageDraw.Draw(image, "RGBA")

    draw.polygon(
        [
            (_p(0), _p(0)),
            (_p(500), _p(0)),
            (_p(0), _p(270)),
        ],
        fill=(67, 143, 197, 24),
    )

    draw.polygon(
        [
            (_p(1600), _p(900)),
            (_p(1160), _p(900)),
            (_p(1600), _p(650)),
        ],
        fill=(67, 143, 197, 22),
    )

    if overlay:  # latar dari Pengaturan: buang latar bawaan
        image = Image.new("RGBA", (W, H), (0, 0, 0, 60))
        draw = ImageDraw.Draw(image, "RGBA")

    # HEADER
    draw.text(
        (_p(800), _p(42)),
        "KOTA KITA",
        font=_font(72, True),
        fill=COLORS["white"],
        anchor="mt",
    )

    draw.text(
        (_p(800), _p(111)),
        "KARTU IDENTITAS WARGA",
        font=_font(17, True),
        fill=COLORS["cyan"],
        anchor="mt",
    )

    draw.text(
        (_p(1530), _p(64)),
        "IDENTITAS DIGITAL",
        font=_font(14, True),
        fill=COLORS["muted"],
        anchor="ra",
    )

    # PANEL UTAMA
    _panel(
        draw,
        (55, 155, 1545, 485),
        radius=28,
    )

    # AVATAR
    avatar_x = _p(90)
    avatar_y = _p(205)
    avatar_size = _p(220)

    draw.ellipse(
        (
            avatar_x - _p(7),
            avatar_y - _p(7),
            avatar_x + avatar_size + _p(7),
            avatar_y + avatar_size + _p(7),
        ),
        fill=COLORS["blue"],
        outline=COLORS["cyan"],
        width=_p(3),
    )

    try:
        if not avatar_bytes:
            raise ValueError("Avatar kosong")

        avatar = Image.open(
            io.BytesIO(avatar_bytes)
        )

        image.alpha_composite(
            _rounded_avatar(avatar, avatar_size),
            (avatar_x, avatar_y),
        )

    except Exception:
        logging.exception("Gagal memuat avatar KTP.")

        draw.ellipse(
            (
                avatar_x,
                avatar_y,
                avatar_x + avatar_size,
                avatar_y + avatar_size,
            ),
            fill=(35, 70, 100),
        )

        draw.text(
            (
                avatar_x + avatar_size // 2,
                avatar_y + avatar_size // 2,
            ),
            "?",
            font=_font(70, True),
            fill=COLORS["white"],
            anchor="mm",
        )

    display_name = (
        getattr(member, "display_name", None)
        or getattr(member, "name", None)
        or "Warga"
    )

    username = getattr(member, "name", display_name)
    member_id = str(getattr(member, "id", "-"))

    # JUDUL PROFIL WARGA
    draw.text(
        (_p(365), _p(175)),
        "PROFIL WARGA",
        font=_font(15, True),
        fill=COLORS["cyan"],
    )

    _label_value(
        draw,
        365,
        205,
        "Nama warga",
        display_name,
        620,
        38,
    )

    _label_value(
        draw,
        365,
        300,
        "Username",
        f"@{username}",
        620,
        25,
    )

    _label_value(
        draw,
        365,
        390,
        "ID warga",
        member_id,
        620,
        22,
    )

    # PANEL BADGE WARGA
    _panel(
        draw,
        (55, 515, 785, 695),
        radius=22,
        fill=COLORS["panel_inner"],
    )

    badge_size = _p(115)
    badge_x = _p(85)
    badge_y = _p(547)

    if badge_bytes:
        try:
            badge = Image.open(
                io.BytesIO(badge_bytes)
            ).convert("RGBA")

            badge = ImageOps.contain(
                badge,
                (badge_size, badge_size),
                method=Image.Resampling.LANCZOS,
            )

            image.alpha_composite(
                badge,
                (
                    badge_x + (badge_size - badge.width) // 2,
                    badge_y + (badge_size - badge.height) // 2,
                ),
            )

        except Exception:
            logging.exception(
                "Gagal memuat badge rank untuk KTP."
            )

    draw.text(
        (_p(225), _p(535)),
        "LEVEL WARGA",
        font=_font(14, True),
        fill=COLORS["muted"],
    )

    draw.text(
        (_p(225), _p(588)),
        str(rank_name).upper(),
        font=_fit_font(
            draw,
            str(rank_name).upper(),
            410,
            27,
            16,
            True,
        ),
        fill=COLORS["white"],
    )

    draw.text(
        (_p(225), _p(630)),
        f"LEVEL {total_level}",
        font=_font(17, True),
        fill=COLORS["gold"],
    )

    # TOTAL POIN - KOTAK DINAMIS
    _draw_total_points(draw, total_points)

    # ==================================================
    # PANEL KEANGGOTAAN
    # ==================================================
    # Hanya ada satu blok Keanggotaan.
    # Posisi konten disusun agar lebih seimbang di tengah kotak.

    _panel(
        draw,
        (815, 515, 1545, 695),
        radius=22,
        fill=COLORS["panel_inner"],
    )

    # JUDUL
    draw.text(
        (_p(845), _p(540)),
        "KEANGGOTAAN",
        font=_font(15, True),
        fill=COLORS["cyan"],
    )

    # TANGGAL BERGABUNG
    _label_value(
        draw,
        845,
        565,
        "Bergabung sejak",
        _format_joined_at(member),
        520,
        18,
    )

    highest_roles = sorted(
        [
            role for role in member.roles
            if role != member.guild.default_role
        ],
        key=lambda role: role.position,
        reverse=True,
    )[:3]

    # ROLE TERTINGGI
    draw.text(
        (_p(845), _p(625)),
        "ROLE TERTINGGI",
        font=_font(11, True),
        fill=COLORS["muted"],
    )

    role_colors = [
        (25, 105, 180, 255),
        (24, 135, 115, 255),
        (125, 85, 175, 255),
    ]

    badge_x = _p(845)
    badge_y = _p(645)
    badge_w = _p(125)
    badge_h = _p(17)
    badge_gap = _p(8)

    if highest_roles:
        for index, role in enumerate(highest_roles):
            x = badge_x + index * (badge_w + badge_gap)
            clean_name = _clean_role_name(role.name)

            draw.rounded_rectangle(
                (
                    x,
                    badge_y,
                    x + badge_w,
                    badge_y + badge_h,
                ),
                radius=_p(6),
                fill=role_colors[index],
                outline=(255, 255, 255, 80),
                width=_p(1),
            )

            role_font = _fit_font(
                draw,
                clean_name,
                105,
                10,
                8,
                True,
            )

            draw.text(
                (
                    x + badge_w // 2,
                    badge_y + badge_h // 2,
                ),
                clean_name,
                font=role_font,
                fill=COLORS["white"],
                anchor="mm",
            )

    else:
        draw.text(
            (_p(845), _p(647)),
            "Belum memiliki role",
            font=_font(10),
            fill=COLORS["muted"],
        )

    # DATA PROFIL TAMBAHAN
    _draw_profile_details(
        draw,
        profile,
        gender_verified=gender_verified,
    )

    # PROGRESS CHAT DAN VOICE
    _draw_progress(
        draw,
        (55, 705, 785, 845),
        "CHAT",
        chat_points,
        COLORS["cyan"],
        calculate_level,
    )

    _draw_progress(
        draw,
        (815, 705, 1545, 845),
        "VOICE",
        voice_points,
        COLORS["blue"],
        calculate_level,
    )

    # FOOTER
    draw.text(
        (_p(800), _p(872)),
        "KOTA KITA  •  KARTU IDENTITAS DIGITAL WARGA",
        font=_font(12, True),
        fill=(194, 215, 235),
        anchor="mm",
    )

    if overlay:
        return image.resize((OUTPUT_WIDTH, OUTPUT_HEIGHT), Image.Resampling.LANCZOS)

    final_image = image.convert("RGB").resize(
        (OUTPUT_WIDTH, OUTPUT_HEIGHT),
        Image.Resampling.LANCZOS,
    )

    output = io.BytesIO()
    final_image.save(
        output,
        format="PNG",
        optimize=True,
    )

    output.seek(0)
    return output
