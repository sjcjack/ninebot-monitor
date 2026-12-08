"""生成托盘/任务栏图标：深色圆角底 + 绿色电池。多尺寸 ico。

小尺寸（<=20px）单独特化：加粗轮廓、去掉凸点、填充更满，
否则缩到 16px 后电池会糊成一个绿点。
"""
from PIL import Image, ImageDraw

BG   = (30, 30, 38, 255)
EDGE = (72, 72, 86, 255)
GREEN = (52, 208, 88, 255)


def render(size: int) -> Image.Image:
    S = size * 4
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    tiny = size <= 20

    r = int(S * (0.28 if tiny else 0.23))
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=r, fill=BG,
                        outline=EDGE, width=max(1, S // 64))

    if tiny:
        bw = int(S * 0.54)
        bh = int(S * 0.64)
        by = int(S * 0.24)
        stroke = max(3, int(S * 0.085))
        br = int(bw * 0.34)
        fill_ratio = 0.86
        pad = stroke + max(1, int(S * 0.02))
        nub = None
    else:
        bw = int(S * 0.46)
        bh = int(S * 0.62)
        by = int(S * 0.20)
        stroke = max(2, int(S * 0.052))
        br = int(bw * 0.30)
        fill_ratio = 0.70
        pad = stroke + max(2, int(S * 0.035))
        nw = int(bw * 0.34)
        nh = max(2, int(S * 0.055))
        nub = ((S - nw) // 2, by - nh, (S - nw) // 2 + nw, by + 1, max(1, nh // 2))

    bx = (S - bw) // 2
    d.rounded_rectangle([bx, by, bx + bw, by + bh], radius=br, outline=GREEN, width=stroke)
    if nub:
        x0, y0, x1, y1, nr = nub
        d.rounded_rectangle([x0, y0, x1, y1], radius=nr, fill=GREEN)

    # 电量块四周留出深色空隙，否则缩到 24px 就成了一块实心绿方块，
    # 看不出"电池"的外框和内腔
    inset_x = int(bw * (0.20 if tiny else 0.22))
    inset_y = int(bh * (0.12 if tiny else 0.14))
    fx0 = bx + inset_x
    fx1 = bx + bw - inset_x
    fy0 = by + inset_y
    fy1 = by + bh - inset_y
    if fx1 > fx0 and fy1 > fy0:
        fh = int((fy1 - fy0) * fill_ratio)
        d.rounded_rectangle([fx0, fy1 - fh, fx1, fy1],
                            radius=max(1, (fx1 - fx0) // 4), fill=GREEN)

    return img.resize((size, size), Image.LANCZOS)


sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
frames = [render(s) for s in sizes]
frames[-1].save("icon.ico", format="ICO", sizes=[(s, s) for s in sizes],
                append_images=frames[:-1])
frames[6].save("icon.png")
print("生成完成:", [f.size for f in frames])
