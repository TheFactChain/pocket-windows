"""Header pictures of the bot screens: assets/<key>.png, 1280x640. Run once with Pillow where the logos are saved
(the bot keeps them in <data>/emoji/<id>.png):  python banners.py <emoji folder> <out folder> [<Pocket Windows icon .ico>]
The pictures are generated, not stored in git."""
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

W, H = 1280, 640
FONTS = Path('/usr/share/fonts/truetype/roboto/unhinted')
RED, WHITE, INK = (255, 48, 72), (255, 255, 255), (12, 14, 20)
GREY = (176, 184, 198)
CHATGPT, CLAUDE, WINDOWS = '5246801734638002426', '5417984549642601364', '5249337925711196866'
USER, CHAT = '5258011929993026890', '5260535596941582167'
POCKET = 'pocket'  # the program's own icon, given as the third argument
TINTED = (USER, CHAT)  # one-colour interface icons: drawn white, as Telegram draws them in the dark theme
SCREENS = {  # key: (heading lines, subtitle, tiles)
    'home': (('FACTCHAIN', 'STORE'), 'Нейросети и всё для Pocket Windows', (CHATGPT, CLAUDE, WINDOWS, POCKET)),
    'catalog': (('КАТАЛОГ',), 'Выбери сервис', (CHATGPT, CLAUDE, WINDOWS, POCKET)),
    'chatgpt': (('CHATGPT',), 'Plus и Go на твой аккаунт', (CHATGPT,)),
    'claude': (('CLAUDE',), 'Pro на твой аккаунт', (CLAUDE,)),
    'windows': (('WINDOWS', '11 PRO'), 'Активация за пару минут', (WINDOWS,)),
    'proxy': (('PROXY ДЛЯ', 'POCKET WINDOWS'), 'Личное подключение к интернету', (POCKET,)),
    'profile': (('ПРОФИЛЬ',), 'Заказы и бонусный баланс', (USER,)),
    'support': (('ПОМОЩЬ', 'И ПРАВИЛА'), 'Ответим прямо в чате', (CHAT,)),
    'referral': (('РЕФЕРАЛЬНАЯ', 'СИСТЕМА'), 'Бонусы за покупки друзей', ()),
}


def font(name, size):
    for path in (FONTS / name, FONTS / 'RobotoTTF' / name):
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    raise FileNotFoundError(name)


def background():
    """Near black with a deep red light behind the tiles and a faint one bottom left."""
    image = Image.new('RGB', (W, H), INK)
    glow = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(glow)
    draw.ellipse((700, -160, 1420, 560), fill=(200, 20, 45, 200))
    draw.ellipse((880, 120, 1280, 520), fill=(255, 60, 90, 110))
    draw.ellipse((-260, 420, 380, 980), fill=(160, 20, 40, 120))
    glow = glow.filter(ImageFilter.GaussianBlur(130))
    image.paste(glow, (0, 0), glow)
    return image


def gradient_text(image, xy, text, size):
    """White at the top turning red at the bottom, with a dark shadow: the big heading."""
    face = font('RobotoCondensed-Bold.ttf', size)
    mask = Image.new('L', image.size, 0)
    ImageDraw.Draw(mask).text(xy, text, font=face, fill=255)
    shadow = mask.filter(ImageFilter.GaussianBlur(12)).point(lambda v: int(v * 0.6))
    image.paste(Image.new('RGB', (W - 6, H - 10), (0, 0, 0)), (6, 10), shadow.crop((0, 0, W - 6, H - 10)))
    box = mask.getbbox() or (0, 0, W, H)
    fill = Image.new('RGB', image.size, WHITE)
    paint = ImageDraw.Draw(fill)
    for y in range(box[1], box[3]):
        t = max(0.0, (y - box[1]) / max(1, box[3] - box[1]) - 0.45) / 0.55
        paint.line([(0, y), (W, y)], fill=tuple(round(d + (r - d) * t) for d, r in zip(WHITE, RED)))
    image.paste(fill, (0, 0), mask)


M = 56  # transparent margin around a tile: room for its blurred shadow


def glass(size, radius):
    """Dark glass: a smoky body, a thin light rim, a faint gloss on the upper half and a deep shadow under it."""
    tile = Image.new('RGBA', (size + 2 * M, size + 2 * M), (0, 0, 0, 0))
    shade = Image.new('L', tile.size, 0)
    ImageDraw.Draw(shade).rounded_rectangle((M + 4, M + 16, M + size - 4, M + size + 12), radius, fill=170)
    tile.putalpha(shade.filter(ImageFilter.GaussianBlur(16)))
    body = Image.new('RGBA', tile.size, (0, 0, 0, 0))
    ImageDraw.Draw(body).rounded_rectangle((M, M, M + size, M + size), radius, fill=(30, 30, 40, 215),
                                           outline=(255, 255, 255, 60), width=2)
    shape = Image.new('L', tile.size, 0)
    ImageDraw.Draw(shape).rounded_rectangle((M + 3, M + 3, M + size - 3, M + size - 3), radius - 3, fill=255)
    fade = Image.new('L', tile.size, 0)  # the gloss fades out smoothly down to the middle, no hard edge
    for y in range(M, M + size):
        ImageDraw.Draw(fade).line([(0, y), (tile.width, y)], fill=max(0, round(34 * (1 - (y - M) / (size * 0.6)))))
    gloss = ImageChops.multiply(shape, fade)
    body.alpha_composite(Image.merge('RGBA', (*Image.new('RGB', tile.size, (255, 255, 255)).split(), gloss)))
    return Image.alpha_composite(tile, body)


def picture(name, side, icons, pocket):
    path = Path(pocket) if name == POCKET else Path(icons) / ('%s.png' % name)
    if not pocket and name == POCKET or not path.is_file():
        return None
    image = Image.open(path)
    if path.suffix.lower() == '.ico':
        image.size = max(image.info.get('sizes') or [image.size])  # the largest picture inside the icon
        image.load()
    image = image.convert('RGBA').resize((side, side), Image.LANCZOS)
    if name in TINTED:
        image = Image.merge('RGBA', (*Image.new('RGB', image.size, WHITE).split(), image.getchannel('A')))
    return image


def tiles(image, names, icons, pocket):
    side = 300 if len(names) == 1 else 170
    gap = 26
    columns = 1 if len(names) == 1 else 2
    rows = (len(names) + columns - 1) // columns
    left = W - 90 - columns * side - (columns - 1) * gap
    top = (H - rows * side - (rows - 1) * gap) // 2
    for number, name in enumerate(names):
        row, column = divmod(number, columns)
        tile = glass(side, side // 5)
        mark = picture(name, side * 62 // 100, icons, pocket)
        if mark is not None:
            tile.alpha_composite(mark, (M + (side - mark.width) // 2, M + (side - mark.height) // 2))
        image.paste(tile, (left + column * (side + gap) - M, top + row * (side + gap) - M), tile)


def levels(image):
    """The three bonus levels of the referral program as glass cards, the top one bigger and red."""
    cards = (('3%', 'сразу', 170, 720), ('5%', 'от 7 друзей', 170, 905), ('7%', 'от 15 друзей', 220, 1115))
    for pct, label, side, center in cards:
        tile = glass(side, 40)
        draw = ImageDraw.Draw(tile)
        face = font('RobotoCondensed-Bold.ttf', side * 40 // 100)
        draw.text((M + (side - draw.textlength(pct, font=face)) / 2, M + side * 14 // 100), pct, font=face,
                  fill=RED if pct == '7%' else WHITE)
        small = font('Roboto-Medium.ttf', 20 if side < 200 else 24)
        draw.text((M + (side - draw.textlength(label, font=small)) / 2, M + side * 70 // 100), label, font=small, fill=GREY)
        image.paste(tile, (center - side // 2 - M, (H - side) // 2 - M + (25 if side < 200 else 0)), tile)


def banner(key, icons, pocket):
    heading, subtitle, names = SCREENS[key]
    image = background()
    limit = 560 if len(names) > 1 or key == 'referral' else 640
    size = 150
    while max(font('RobotoCondensed-Bold.ttf', size).getlength(line) for line in heading) > limit or size * 0.92 * len(heading) > 380:
        size -= 6
    line_height = int(size * 0.92)
    block = line_height * len(heading)
    top = (H - block - 70) // 2
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((84, top - 44, 148, top - 36), 4, fill=RED)
    for number, line in enumerate(heading):
        gradient_text(image, (80, top + number * line_height - int(size * 0.12)), line, size)
    ImageDraw.Draw(image).text((86, top + block + 22), subtitle, font=font('Roboto-Medium.ttf', 32), fill=GREY)
    if key == 'referral':
        levels(image)
    else:
        tiles(image, names, icons, pocket)
    return image


def main():
    out = Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    pocket = sys.argv[3] if len(sys.argv) > 3 else ''
    for key in SCREENS:
        banner(key, sys.argv[1], pocket).save(out / ('%s.png' % key), optimize=True)
        print(out / ('%s.png' % key))


if __name__ == '__main__':
    main()
