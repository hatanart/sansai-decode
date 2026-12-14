"""Decode Sans AI text by matching glyph shapes (no OCR).

Sans AI builds a new font for every document: new private codes and
slightly redrawn outlines. The letters are still the same typewriter
letters, so each glyph can be recognised from its shape.

Since version 6.0.0 the font hides 319 characters (accented letters
and symbols too), so some glyphs differ only by a small accent. In
this font an accent is drawn as its own outline: the script splits
every glyph into its body (the letter) and its marks, recognises the
body from a smudge and each mark from where it sits and its shape,
and puts the letter together again (u + diaeresis above = ü).

Also reads the "social" version (no font; Cyrillic look-alike letters)
and Sans AI PDFs: they draw every letter separately in shuffled order;
older ones add invisible decoy letters (text render mode 3). The PDF
reader keeps only visible glyphs and sorts them back into lines.

The script carries only smudges: 6 x 8 pixels in 16 shades per letter
(48 hex digits) and 8 x 8 per accent mark, far too little to rebuild
the font from, but enough to tell the letters apart.

        python sansai_match_decode.py page.html
        python sansai_match_decode.py document.pdf
        python sansai_match_decode.py social.txt

No other files are needed or read. Only if Sans AI ever changes its
letters, learn a new table from a text you protected yourself:

        python sansai_match_decode.py --learn protected.html original.txt new.json
        python sansai_match_decode.py page.html --ref new.json
Needs:  pip install fonttools pillow   (and pypdf for PDFs)
"""
import base64, html, io, json, re, sys, unicodedata
from operator import sub

from fontTools.ttLib import TTFont
from PIL import Image, ImageChops, ImageDraw, ImageFilter

NOISE = set("\u2066\u202e\u202c\u2069\u2060\u2063\u200d\u200c\u034f\ufeff\u200b")
FONT_FACE = re.compile(
    r"font-family:\s*['\"]?(SansAI\w+)['\"]?\s*;\s*src:\s*url\(['\"]?data:font/\w+;base64,([A-Za-z0-9+/=]+)")


def main():
    args = sys.argv[1:]
    if args[:1] == ["--learn"]:
        if len(args) != 4:
            sys.exit("Usage: python sansai_match_decode.py --learn protected.html original.txt new.json")
        return learn(*args[1:])
    global REF_PATH
    if "--ref" in args:
        i = args.index("--ref")
        if i + 1 >= len(args):
            sys.exit("--ref needs a file name")
        REF_PATH = args[i + 1]
        del args[i:i + 2]
    sys.argv[1:] = args
    if len(sys.argv) < 2:
        sys.exit("Usage: python sansai_match_decode.py page.html|document.pdf\n"
                 "Give a saved Sans AI page, copied HTML or Sans AI PDF to decode.")
    try:
        raw = open(sys.argv[1], "rb").read()
    except OSError as e:
        sys.exit(f"Can't open {sys.argv[1]}: {e.strerror}")
    if raw.startswith(b"%PDF"):
        return decode_pdf(sys.argv[1])
    page = raw.decode("utf-8", errors="replace")
    fonts = dict(FONT_FACE.findall(page))   # family name -> font data
    if not fonts:
        if any(0xE000 <= ord(c) <= 0xF8FF for c in page):
            sys.exit("This is the text-only version: it needs its font to decode. "
                     "Use the HTML or PDF version of the same text.")
        return decode_social(page)

    ref = load_ref()
    tables = {}  # one decoding table per font, built when first needed

    # Each protected block names its own font in its class
    for family, block in find_blocks(page):
        if family not in fonts:
            print(f"[block uses unknown font {family}, skipped]", file=sys.stderr)
            continue
        if family not in tables:
            tables[family] = match(html_glyphs(base64.b64decode(fonts[family])), ref)
        table = tables[family]
        text = unscramble(html.unescape(re.sub(r"<[^>]+>", "", block)))
        print("".join(table.get(c, c) for c in text))


# ---------------------------------------------------------------------------
# "Social" version and the backwards words

# Cyrillic look-alikes -> Latin
LOOKALIKE = dict(zip("аеосрѕіјухАВЕНІЈКМОРСТЅХѴ",
                     "aeocpsijyxABEHIJKMOPCTSXV"))
# Cyrillic letters that are NOT look-alikes: a word with one is real
# Russian etc. and is left alone (?) rule of thumb
# (х/Х sit inside ф-я/Ф-Я but are look-alikes, so the ranges skip them)
REAL_CYRILLIC = re.compile("[б-дж-нптфц-яБГДЖЗИЙЛПФЦ-Я]")


def decode_social(text):
    """No font: words are written backwards, padded with invisible
    characters and some letters swapped for Cyrillic look-alikes."""
    def fix(m):
        word = m.group(0)
        return word if REAL_CYRILLIC.search(word) else "".join(LOOKALIKE.get(c, c) for c in word)
    print(re.sub(r"\w+", fix, unscramble(text)), end="")


def unscramble(text):
    """Remove noise and undo the backwards words (text still in private codes)."""
    # A chunk ends at its closing marks; if those were lost (e.g. cut off when
    # copying), it ends at the end of the line, as it does in a browser.
    text = re.sub("\u2066\u202e([^\n]*?)(?:\u202c\u2069?|(?=\n)|$)", lambda m: m.group(1)[::-1], text)
    return "".join(c for c in text if c not in NOISE)


def find_blocks(page):
    """Yield (font family, inner HTML) for each Sans AI block.
    Counts <div> nesting so a block can contain other divs."""
    for m in re.finditer(r'<(\w+)[^>]*class="[^"]*\b(SansAI\w+)[^"]*"[^>]*>', page):
        tag, family, start = m.group(1), m.group(2), m.end()
        depth = 1
        for t in re.finditer(rf"<(/?){tag}\b[^>]*>", page[start:]):
            depth += -1 if t.group(1) else 1
            if depth == 0:
                yield family, page[start:start + t.start()]
                break


# ---------------------------------------------------------------------------
# Glyph outlines: draw a glyph, split it into body and marks

SIZE = 128            # glyphs are drawn this many pixels per em
FP_W, FP_H = 6, 8     # letter smudge
MW, MH = 8, 8         # mark smudge
MARK_AREA = 0.4       # a filled outline smaller than this share of the largest may be a mark


def outlines(glyph, glyf):
    """The glyph's contours as lists of (x, y), curves flattened."""
    if glyph.numberOfContours == 0:
        return []
    coords, ends, flags = glyph.getCoordinates(glyf)
    out, start = [], 0
    for end in ends:
        pts = [(coords[i][0], coords[i][1], flags[i] & 1) for i in range(start, end + 1)]
        start = end + 1
        if not pts[0][2]:   # start on an on-curve point
            k = next((i for i, p in enumerate(pts) if p[2]), None)
            if k is None:
                a, b = pts[0], pts[1 % len(pts)]
                pts.insert(0, ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, 1))
            else:
                pts = pts[k:] + pts[:k]
        poly, n, cur, j = [pts[0][:2]], len(pts), pts[0], 1
        while j <= n:
            p = pts[j % n]
            if p[2]:
                poly.append(p[:2]); cur = p; j += 1
                continue
            q = pts[(j + 1) % n]   # quadratic curve: p is the control point
            end_pt = q[:2] if q[2] else ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
            for t in (0.25, 0.5, 0.75, 1.0):
                a, b, c = (1 - t) ** 2, 2 * (1 - t) * t, t * t
                poly.append((a * cur[0] + b * p[0] + c * end_pt[0], a * cur[1] + b * p[1] + c * end_pt[1]))
            cur = (end_pt[0], end_pt[1], 1)
            j += 2 if q[2] else 1
        out.append(poly)
    return out


def area(poly):
    return sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(poly, poly[1:] + poly[:1])) / 2


def bounds(polys):
    xs = [x for p in polys for x, _ in p]
    ys = [y for p in polys for _, y in p]
    return min(xs), min(ys), max(xs), max(ys)


def pixels(img):
    get = getattr(img, "get_flattened_data", None) or img.getdata
    return get()


class Glyph:
    def __init__(self, polys, advance, upem):
        self.polys, self.advance, self.scale = polys, advance, SIZE / upem
        self.areas = [area(p) for p in polys]

    def draw(self, which):
        """Fill the chosen contours (even-odd, so holes stay open) on a
        fixed canvas: same baseline and centre for every glyph."""
        img = Image.new("1", (SIZE, int(SIZE * 1.4)), 0)
        for i in which:
            layer = Image.new("1", img.size, 0)
            pts = [(SIZE / 2 + (x - self.advance / 2) * self.scale, SIZE - y * self.scale)
                   for x, y in self.polys[i]]
            if len(pts) >= 3:
                ImageDraw.Draw(layer).polygon(pts, fill=1)
            img = ImageChops.logical_xor(img, layer)
        return img.convert("L")

    def split(self):
        """Body contours and mark groups [(place, contours)]. A mark is a
        small filled contour (with its holes); place is up, mid or down
        compared with the body."""
        if not self.polys:
            return [], []
        big = max(range(len(self.polys)), key=lambda i: abs(self.areas[i]))
        sign = 1 if self.areas[big] > 0 else -1
        filled = [i for i in range(len(self.polys)) if self.areas[i] * sign > 0]
        holes = [i for i in range(len(self.polys)) if self.areas[i] * sign <= 0]
        small = [i for i in filled if abs(self.areas[i]) < MARK_AREA * abs(self.areas[big])]
        body = [i for i in filled if i not in small]
        owner = {}
        for h in holes:   # a hole belongs to the filled contour around it
            hx0, hy0, hx1, hy1 = bounds([self.polys[h]])
            for f in filled:
                fx0, fy0, fx1, fy1 = bounds([self.polys[f]])
                if fx0 <= hx0 and fy0 <= hy0 and fx1 >= hx1 and fy1 >= hy1:
                    owner[h] = f
                    break
        body_all = body + [h for h, f in owner.items() if f in body]
        if not small:
            return body_all, []
        _, by0, _, by1 = bounds([self.polys[i] for i in body])
        groups = {}
        for i in small:
            _, y0, _, y1 = bounds([self.polys[i]])
            cy = (y0 + y1) / 2
            place = "up" if cy > by1 else "down" if cy < by0 else "mid"
            groups.setdefault(place, []).append(i)
        return body_all, [(place, idx + [h for h, f in owner.items() if f in idx])
                          for place, idx in groups.items()]


def smudge(img):
    """Blur, shrink to FP_W x FP_H, keep 16 shades: a smudge, not a letter."""
    small = blur(img, SIZE / 32).resize((FP_W, FP_H), Image.BOX)
    return bytes(round(v / 17) for v in pixels(small))


def blur(img, radius):
    """Gaussian blur of only the inked area plus a margin wider than the
    blur reaches; the rest of the canvas stays 0. Same result, less work."""
    box = img.getbbox()
    if not box:
        return img.copy()
    m = int(radius * 4) + 4
    x0, y0 = max(box[0] - m, 0), max(box[1] - m, 0)
    x1, y1 = min(box[2] + m, img.width), min(box[3] + m, img.height)
    out = Image.new(img.mode, img.size, 0)
    out.paste(img.crop((x0, y0, x1, y1)).filter(ImageFilter.GaussianBlur(radius)), (x0, y0))
    return out


def mark_smudge(img):
    """A mark cropped to a square and shrunk to MW x MH."""
    box = img.getbbox()
    if not box:
        return None
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    side = max(w, h, 6)
    sq = Image.new("L", (side, side), 0)
    sq.paste(img.crop(box), ((side - w) // 2, (side - h) // 2))
    small = sq.filter(ImageFilter.GaussianBlur(side / 16)).resize((MW, MH), Image.BOX)
    return bytes(round(v / 17) for v in pixels(small))


def font_glyphs(font, names):
    """names: private code -> glyph name. Returns code -> (whole smudge,
    contour count, body smudge or None, [(place, mark smudge)])."""
    glyf, hmtx, upem = font["glyf"], font["hmtx"], font["head"].unitsPerEm
    out = {}
    for code, name in names.items():
        g = Glyph(outlines(glyf[name], glyf), hmtx[name][0], upem)
        if not g.polys:
            continue
        body, groups = g.split()
        out[code] = (smudge(g.draw(range(len(g.polys)))), len(g.polys),
                     smudge(g.draw(body)) if groups else None,
                     [(place, mark_smudge(g.draw(idx))) for place, idx in groups])
    return out


def html_glyphs(font_bytes):
    font = TTFont(io.BytesIO(font_bytes))
    return font_glyphs(font, {chr(c): n for c, n in font.getBestCmap().items() if 0xE000 <= c <= 0xF8FF})


# ---------------------------------------------------------------------------
# Letters as body + marks

# Marks Unicode doesn't split off, written as names
STROKES = {"slash": "łŁøØ", "bar": "đĐħĦŧŦ", "middot": "ŀĿ"}
STROKE_OF = {ch: k for k, chars in STROKES.items() for ch in chars}
STROKE_BASE = dict(zip("łŁøØđĐħĦŧŦŀĿ", "lLoOdDhHtTlL"))


def parts(letter):
    """(base letter, [mark keys]) or (None, []). Mark keys are combining
    characters as 4 hex digits, or a stroke name."""
    if letter in STROKE_OF:
        return STROKE_BASE[letter], [STROKE_OF[letter]]
    if letter in "ij":
        return "\u0131\u0237"["ij".index(letter)], ["0307"]   # dotless i / j + dot
    if letter == "\u012f":
        return "\u0131", ["0307", "0328"]   # i with ogonek keeps its dot: dotless i + dot + ogonek
    d = unicodedata.normalize("NFD", letter)
    if len(d) == 1:
        return None, []
    base = d[0]
    if base in "ij" and "\u0328" not in d:   # ì í î ï ĩ ī ĭ ĵ sit on the dotless letter
        base = "\u0131\u0237"["ij".index(base)]
    return base, ["%04x" % ord(m) for m in d[1:]]


def default_place(key):
    ccc = unicodedata.combining(chr(int(key, 16))) if key not in STROKES else 0
    return "up" if ccc == 230 else "down" if ccc in (202, 220) else "mid"


def signature(letter, places):
    """How a letter's marks look: ('0301 up',) for é. PLACES lists the
    letters whose marks sit somewhere else than Unicode suggests."""
    if letter in places:
        return tuple(sorted(places[letter].split(", ")))
    base, keys = parts(letter)
    groups = {}
    for k in keys:
        groups.setdefault(default_place(k), []).append(k)
    return tuple(sorted(f"{'+'.join(sorted(ks))} {p}" for p, ks in groups.items()))


# ---------------------------------------------------------------------------
# Matching

SHAPE_OK = 12      # a letter put together from parts must also look like the whole glyph
MARK_WEIGHT = 0.1  # weight of a mark's distance next to the body's
CONTOURS = 8       # whole-glyph match: added when the number of contours differs
REF_PATH = None    # set only by --ref


def dist(a, b):
    return sum(map(abs, map(sub, a, b)))


class Bank:
    """Many smudges of one size, compared with one smudge at once: Pillow
    takes all the differences and adds up each row in one go."""

    def __init__(self, smudges):
        self.smudges = dict(smudges)
        self.keys = list(smudges)
        self.width = len(next(iter(smudges.values()), b"")) or 1
        self.uniform = bool(self.keys) and all(len(s) == self.width for s in self.smudges.values())
        if self.uniform:
            self.strip = Image.frombytes("L", (self.width, len(self.keys)), b"".join(self.smudges.values()))

    def dists(self, sm):
        n, w = len(self.keys), self.width
        if not self.uniform or len(sm) != w:
            return {k: dist(sm, s) for k, s in self.smudges.items()}   # odd sizes: one by one
        diff = ImageChops.difference(self.strip, Image.frombytes("L", (w, n), sm * n))
        if hasattr(diff, "reduce"):
            # row means as floats; each sum is at most 15 * 64, so mean * w is exact
            means = pixels(diff.convert("F").reduce((w, 1)))
            return {k: round(m * w) for k, m in zip(self.keys, means)}
        diff = diff.tobytes()
        return {k: sum(diff[i * w:(i + 1) * w]) for i, k in enumerate(self.keys)}


def match(glyphs, ref):
    """Private code -> letter. Each glyph is judged on its own, so a PDF
    font holding only some letters works too; a letter claimed twice
    goes to the better fit and the other glyph takes its next choice."""
    letters, bodies, marks, compose = ref
    letter_bank, body_bank = Bank({l: s for l, (s, _) in letters.items()}), Bank(bodies)
    mark_banks = {}
    for k, s in marks.items():
        mark_banks.setdefault(k.rsplit(" ", 1)[-1], {})[k] = s
    mark_banks = {place: Bank(ms) for place, ms in mark_banks.items()}
    choice = {}
    for c, (whole, ncont, body, groups) in glyphs.items():
        wd = letter_bank.dists(whole)
        for l, (s, n) in letters.items():
            if n != ncont:
                wd[l] += CONTOURS
        own = min(wd.values())
        opts = sorted((d, l) for l, d in wd.items())[:6]
        if groups:
            best = None
            body_opts = sorted((d, b) for b, d in body_bank.dists(body).items())[:4]
            mark_opts = [sorted((d, k) for k, d in mark_banks[place].dists(sm).items())[:3]
                         if place in mark_banks else [] for place, sm in groups]
            for bd, b in body_opts:
                for combo in combos(mark_opts):
                    l = compose.get((b, tuple(sorted(k for _, k in combo))))
                    if l is None or dist(whole, letters[l][0]) > own + SHAPE_OK:
                        continue
                    cost = bd + MARK_WEIGHT * sum(d for d, _ in combo)
                    if best is None or cost < best[0]:
                        best = (cost, l)
            if best:
                opts.insert(0, (best[0] - 1000, best[1]))   # body + marks beats a whole-glyph match
        choice[c] = opts
    table, owner, nxt = {}, {}, dict.fromkeys(choice, 0)
    pending = list(choice)
    while pending:
        c = pending.pop()
        while nxt[c] < len(choice[c]):
            d, l = choice[c][nxt[c]]
            if l not in owner:
                owner[l] = (d, c)
                table[c] = l
                break
            if d < owner[l][0]:
                other = owner[l][1]
                owner[l] = (d, c)
                table[c] = l
                del table[other]
                nxt[other] += 1
                pending.append(other)
                break
            nxt[c] += 1
    return table


def combos(lists):
    if not lists:
        yield ()
        return
    for first in lists[0]:
        for rest in combos(lists[1:]):
            yield (first,) + rest


# ---------------------------------------------------------------------------
# Tables: built in, or learned with --learn

def tables_from(samples):
    """samples: [(glyphs, {code: letter})] -> the four tables as strings,
    averaged over the samples."""
    letters, ncont, bodies, marks, places, warned = {}, {}, {}, {}, {}, set()
    for glyphs, truth in samples:
        found = {l: c for c, l in truth.items() if c in glyphs}
        for l, c in found.items():
            whole, n, body, groups = glyphs[c]
            letters.setdefault(l, []).append(whole)
            ncont.setdefault(l, []).append(n)
            base, keys = parts(l)
            if not base:
                continue
            if not groups:
                if l not in warned:
                    print(f"  {l}: no separate mark, matched as a whole", file=sys.stderr)
                    warned.add(l)
                continue
            if base not in found:   # e.g. dotless j: only seen inside j
                bodies.setdefault(base, []).append(body)
            byplace = {}
            for k in keys:
                byplace.setdefault(default_place(k), []).append(k)
            if len(groups) == 1:
                sig = [("+".join(sorted(keys)), groups[0][0], groups[0][1])]
            elif len(keys) == 1:   # one mark cut in pieces by the body (the slash of Ø)
                sig = [(keys[0], p, sm) for p, sm in groups]
            elif sorted(p for p, _ in groups) == sorted(byplace):
                sig = [("+".join(sorted(byplace[p])), p, sm) for p, sm in groups]
            else:
                if l not in warned:
                    print(f"  {l}: marks don't line up, matched as a whole", file=sys.stderr)
                    warned.add(l)
                continue
            for key, place, sm in sig:
                marks.setdefault(f"{key} {place}", []).append(sm)
            seen = ", ".join(sorted(f"{k} {p}" for k, p, _ in sig))
            if tuple(seen.split(", ")) != signature(l, {}):
                places[l] = seen
    hexes = lambda vs: "".join("%x" % round(sum(v) / len(v)) for v in zip(*vs))
    return ({l: f"{hexes(v)} {max(set(ncont[l]), key=ncont[l].count)}" for l, v in letters.items()},
            {b: hexes(v) for b, v in bodies.items()},
            {k: hexes(v) for k, v in marks.items()},
            places)


def parse(tables):
    letters, bodies, marks, places = tables
    unhex = lambda s: bytes(int(c, 16) for c in s)
    L = {l: (unhex(v.split()[0]), int(v.split()[1])) for l, v in letters.items()}
    B = {l: s for l, (s, _) in L.items() if not parts(l)[0]}
    B.update({b: unhex(v) for b, v in bodies.items()})
    compose = {}
    for l in L:
        base = parts(l)[0]
        if base:
            compose[(base, signature(l, places))] = l
    return L, B, {k: unhex(v) for k, v in marks.items()}, compose


def load_ref():
    tables = [dict(t) for t in (LETTERS, BODIES, MARKS, PLACES)]
    if REF_PATH:
        try:
            mine = json.load(open(REF_PATH, encoding="utf-8"))
            ok = isinstance(mine, dict) and all(isinstance(mine.get(k), dict) for k in ("letters", "bodies", "marks", "places"))
            ok = ok and all(re.fullmatch(r"[0-9a-f]{48} \d+", v) for v in mine["letters"].values())
            ok = ok and all(re.fullmatch(r"[0-9a-f]{48}", v) for v in mine["bodies"].values())
            ok = ok and all(re.fullmatch(r"[0-9a-f]{64}", v) for v in mine["marks"].values())
        except (OSError, ValueError) as e:
            sys.exit(f"Can't read {REF_PATH}: {e}")
        if not ok:
            sys.exit(f"{REF_PATH} is not a table made by --learn.")
        for t, k in zip(tables, ("letters", "bodies", "marks", "places")):
            t.update(mine[k])   # your letters replace the built-in ones
    return parse(tables)


def learn(protected, original, out_path):
    """Line up a protected file with its original text: each private
    code then has a known letter. Save the smudges of every letter."""
    page = open(protected, encoding="utf-8").read()
    fonts = dict(FONT_FACE.findall(page))
    blocks = list(find_blocks(page))
    if not fonts or not blocks:
        sys.exit("That file has no Sans AI font or block. Use the HTML version.")
    family, block = blocks[0]
    scrambled = unscramble(html.unescape(re.sub(r"<[^>]+>", "", block))).rstrip("\n")
    plain = open(original, encoding="utf-8").read().rstrip("\n")
    if len(scrambled) != len(plain):
        sys.exit(f"Texts don't line up ({len(scrambled)} vs {len(plain)} characters). "
                 "Is this exactly the text you protected?")
    pairs = {}
    for s_ch, p_ch in zip(scrambled, plain):
        if 0xE000 <= ord(s_ch) <= 0xF8FF:
            if pairs.setdefault(s_ch, p_ch) != p_ch:
                sys.exit(f"Code {ord(s_ch):X} matches both '{pairs[s_ch]}' and '{p_ch}': texts differ.")
        elif s_ch != p_ch:
            sys.exit(f"Texts differ at '{p_ch}' vs '{s_ch}'. Is this the right original?")
    glyphs = html_glyphs(base64.b64decode(fonts[family]))
    letters, bodies, marks, places = tables_from([(glyphs, pairs)])
    with open(out_path, "w", encoding="utf-8") as out:
        json.dump({"letters": letters, "bodies": bodies, "marks": marks, "places": places}, out, ensure_ascii=False)
    print(f"Learned {len(letters)} of {len(glyphs)} letters -> {out_path}")
    if len(letters) < len(glyphs):
        print(f"{len(glyphs) - len(letters)} letters never appeared in your text; the built-in "
              "table is used for those. Protect a text with every character to learn them all.")


# ---------------------------------------------------------------------------
# PDF

def decode_pdf(path):
    try:
        from pypdf import PdfReader
        from pypdf.generic import ContentStream
    except ImportError:
        sys.exit("PDF support needs pypdf: pip install pypdf")

    reader = PdfReader(path)
    ref = load_ref()
    known = {}   # font file + ToUnicode -> table: pages usually share one font
    for pdf_page in reader.pages:
        # 1. Per font: code in the PDF -> letter
        decoders = {}
        for name, fobj in pdf_page["/Resources"]["/Font"].items():
            f = fobj.get_object()
            if f.get("/Subtype") == "/Type0" and "SansAI" in f["/BaseFont"]:
                desc = f["/DescendantFonts"][0].get_object()["/FontDescriptor"].get_object()
                data = desc["/FontFile2"].get_object().get_data()
                # The PDF's ToUnicode map links glyph number -> private code
                tu = f["/ToUnicode"].get_object().get_data().decode("latin-1")
                if (data, tu) not in known:
                    font = TTFont(io.BytesIO(data))
                    order = font.getGlyphOrder()
                    gid_to_pua = {int(g, 16): chr(int(u, 16))
                                  for g, u in re.findall(r"<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]{4})>", tu)}
                    table = match(font_glyphs(font, {p: order[g] for g, p in gid_to_pua.items()}), ref)
                    known[data, tu] = {g: table.get(p, "?") for g, p in gid_to_pua.items()}  # (?) unknown
                decoders[name] = ("cid", known[data, tu])
            else:
                decoders[name] = ("plain", None)  # Courier for characters outside the font

        # 2. Walk the drawing commands, keep only visible glyphs
        glyphs, font, size, mode, tm = [], None, 11, 0, (1, 0, 0, 1, 0, 0)
        content = ContentStream(pdf_page.get_contents(), reader)
        for operands, op in content.operations:
            if op == b"Tf":
                font, size = operands[0], float(operands[1])
            elif op == b"Tr":
                mode = int(operands[0])
            elif op == b"Tm":
                tm = tuple(float(v) for v in operands)
            elif op == b"Tj" and mode not in (3, 7):  # 3/7 = invisible decoys (older versions)
                data = operands[0]
                data = data.original_bytes if hasattr(data, "original_bytes") else bytes(data)
                kind, gl = decoders.get(font, ("plain", None))
                if kind == "cid":
                    text = "".join(gl.get(int.from_bytes(data[i:i + 2], "big"), "?")
                                   for i in range(0, len(data), 2))
                else:
                    text = data.decode("latin-1")
                glyphs.append((tm[5], tm[4], text, 0.6 * size * tm[0], size * abs(tm[3] or 1)))

        # 3. Sort back into lines and words
        print_lines(glyphs, size)


def print_lines(glyphs, size):
    lines = []
    for y, x, text, w, em in sorted(glyphs, key=lambda g: (-g[0], g[1])):
        if lines and abs(lines[-1][0] - y) < size * 0.3:
            lines[-1][1].append((x, text, w, em))
        else:
            lines.append([y, [(x, text, w, em)]])
    gaps = sorted(lines[i][0] - lines[i + 1][0] for i in range(len(lines) - 1))
    step = gaps[len(gaps) // 4] if gaps else size  # normal line spacing
    prev_y = None
    for y, items in lines:
        if prev_y is not None and prev_y - y > step * 1.6:
            print()  # paragraph break
        out, end = "", None
        for x, text, w, em in sorted(items):
            # Each glyph is stretched to the original letter's width, so letters
            # of a word touch; a space leaves a gap of 0.25-0.6 of the font size.
            if end is not None and x - end > em * 0.15:
                out += " "
            out += text
            end = x + w
        print(out)
        prev_y = y


# ---------------------------------------------------------------------------
# Built-in tables, learned from texts protected with Sans AI 6.0.0
# (they also fit older versions: the letters themselves didn't change).
# LETTERS: 6 x 8 smudge (one hex digit per pixel, row by row) + number of contours.
# BODIES: letters seen only inside others (dotless j). MARKS: 8 x 8 smudge of
# an accent mark by combining character (hex) or stroke name, and its place.
# PLACES: letters whose marks sit somewhere else than Unicode suggests.

LETTERS = {
    "!": "000000000000002200003300003300005500000000000000 2",
    "\"": "000000000000017700006500000000000000000000000000 2",
    "#": "000000000000002300028810027810003400000000000000 2",
    "$": "000000001200016720016310012430027620001200000000 3",
    "%": "000000000000024300025500005520004520000000000000 5",
    "&": "000000000000016500019500035820016820000000000000 3",
    "'": "000000000000004400003300000000000000000000000000 1",
    "(": "000000000000002400004100005100003300000200000000 1",
    ")": "000000000000004200001400001500003300002000000000 1",
    "*": "000000000000002200005500000000000000000000000000 1",
    "+": "000000000000000000004400015510001100000000000000 1",
    ",": "000000000000000000000000001100005700003200000000 1",
    "-": "000000000000000000001100004400000000000000000000 1",
    ".": "000000000000000000000000001100005500000000000000 1",
    "/": "000000000000000500001500004200006000001000000000 1",
    "0": "000000000000004400023320032230015510000000000000 2",
    "1": "000000000000015200003300002300016610000000000000 1",
    "2": "000000000000015510011520015300026510000000000000 1",
    "3": "000000000000015500011510003710000420015400000000 1",
    "4": "000000000000002000005400015500026810000300000000 1",
    "5": "000000000000015510025200014530000420015300000000 1",
    "6": "000000001410006100037510033230015510000000000000 2",
    "7": "000000000000015520022510002400004200003000000000 1",
    "8": "000000003300014410017710032230015510000000000000 3",
    "9": "000000000000004400032330015730001610015200000000 2",
    ":": "000000000000000000005500001100005500000000000000 2",
    ";": "000000000000000000005500001100005700003200000000 2",
    "<": "000000000000000000004510016400000100000000000000 1",
    "=": "000000000000000000014410015510000000000000000000 2",
    ">": "000000000000000000015400004610001000000000000000 1",
    "?": "000000000000016610002610003300005500000000000000 2",
    "@": "000000000000003300035430045630014410000000000000 3",
    "A": "000000000000004400005500017710034430000000000000 2",
    "B": "000000000000036510025530024240036520000000000000 3",
    "C": "000000000000016720032110032110015610000000000000 1",
    "D": "000000000000036510014140014140036510000000000000 2",
    "E": "000000000000036520027410025320037530000000000000 1",
    "F": "000000000000037630017530015300036000000000000000 1",
    "G": "000000000000016720042220042540016720000000000000 1",
    "H": "000000000000035530027620025520035530000000000000 1",
    "I": "000000000000016610003300003300016610000000000000 1",
    "J": "000000000000003720000500022600026400000000000000 1",
    "K": "000000000000035620028400026600035530000000000000 1",
    "L": "000000000000036100014000014130037630000000000000 1",
    "M": "000000000000045540048740045540053350000000000000 1",
    "N": "000000000000035540028420025820045620000000000000 1",
    "O": "000000000000015510041140041140015510000000000000 2",
    "P": "000000000000027520006430006200028100000000000000 2",
    "Q": "000000000000015510041140044340016930000320000000 3",
    "R": "000000000000026520016530015520036240000000000000 2",
    "S": "000000000000006720016310021430036520000000000000 1",
    "T": "000000000000046640043340002300005600000000000000 1",
    "U": "000000000000044530032320033420016500000000000000 1",
    "V": "000000000000054540015510006600004400000000000000 1",
    "W": "00000000000005325003554002a920016610000000000000 1",
    "X": "000000000000036620006500006500035620000000000000 1",
    "Y": "000000000000035630006600004300006500000000000000 1",
    "Z": "000000000000016710012500006210027620000000000000 1",
    "[": "000000001100006300006000006000006100002300000000 1",
    "\\": "000000000000005000005100002400000600000100000000 1",
    "]": "000000001100003600000600000600001600003200000000 1",
    "^": "000000000000003400001100000000000000000000000000 1",
    "_": "000000000000000000000000000000000000024420000000 1",
    "`": "000000000000003100000000000000000000000000000000 1",
    "a": "000000000000000000016600026710025730000000000000 2",
    "b": "000000000000043000027510023230027510000000000000 2",
    "c": "000000000000000000015710033210016510000000000000 1",
    "d": "000000000000000610015810041410015730000000000000 2",
    "e": "000000000000000000015510036520016510000000000000 2",
    "f": "000000000000003650008320005100017400000000000000 1",
    "g": "000000000000000000025750026500046520025520000000 3",
    "h": "000000000000034000028610024330045540000000000000 1",
    "i": "000000000000004400016300002300016710000000000000 2",
    "j": "000000000000001700004600000600023600016300000000 2",
    "k": "000000000000033000024620029500035530000000000000 1",
    "l": "000000001000016300003300003300016610000000000000 1",
    "m": "000000000000000000057740044450044450000000000000 1",
    "n": "000000000000000000037610024330035440000000000000 1",
    "o": "000000000000000000015510041140015510000000000000 2",
    "p": "000000000000000000027520014140018510026000000000 2",
    "q": "000000000000000000015720031420015820000630000000 2",
    "r": "000000000000000000018650006120027300000000000000 1",
    "s": "000000000000000000016710016610017610000000000000 1",
    "t": "000000000000004000029400006100006610000000000000 1",
    "u": "000000000000000000033420023420016740000000000000 1",
    "v": "000000000000000000035530006600004400000000000000 1",
    "w": "000000000000000000054540038920017710000000000000 1",
    "x": "000000000000000000027620006600026620000000000000 1",
    "y": "000000000000000000036530006600025500036100000000 1",
    "z": "000000000000000000026800005410017620000000000000 1",
    "{": "000000000100003400004200005100003300001300000000 1",
    "|": "000000000000003300003300003300003300001100000000 1",
    "}": "000000001000004300002400001500003400003100000000 1",
    "~": "000000000000000000003100001300000000000000000000 1",
    "¡": "000000000000000000005500003300003300002200000000 2",
    "¢": "000000000000001100016710033210016610001100000000 3",
    "£": "000000000000004620017200018200017520000000000000 1",
    "¤": "000000000000000000005600006600000000000000000000 6",
    "¥": "000000000000014410007700019810002200000000000000 1",
    "§": "000000000000017500019600017810003810003300000000 2",
    "«": "000000000000000000003310026610001100000000000000 2",
    "°": "000000000000004400002200000000000000000000000000 2",
    "±": "000000000000001100006600003300004400000000000000 2",
    "·": "000000000000000000001100003300000000000000000000 1",
    "»": "000000000000000000013300017620001100000000000000 2",
    "¿": "000000000000000000005500003300016200015500000000 2",
    "À": "000000002100004400005500017710034430000000000000 3",
    "Á": "000000001200004400005500017710034430000000000000 3",
    "Â": "000000003300004500005500017710034430000000000000 3",
    "Ã": "000000003300004500005500017710034430000000000000 3",
    "Ä": "000000004400004400005500017710034430000000000000 4",
    "Å": "000000003300004400005500017710034430000000000000 4",
    "Æ": "000000000000013640023520035420044640000000000000 3",
    "Ç": "000000000000016720042110032110016610002300000000 2",
    "È": "000000003000037620027510025320037630000000000000 2",
    "É": "000000001200037620027510025320036530000000000000 2",
    "Ê": "000000004300037620027410025320037630000000000000 2",
    "Ë": "000000004400037620027410025320037630000000000000 3",
    "Ì": "000000002100016610003300003300016610000000000000 2",
    "Í": "000000001200016610003300003300016610000000000000 2",
    "Î": "000000003300016610003300003300016610000000000000 2",
    "Ï": "000000004400016710003300003300016610000000000000 3",
    "Ð": "000000000000006610016340016240006610000000000000 2",
    "Ñ": "000000003300035540028420025820035520000000000000 2",
    "Ò": "000000002100015510041140041140015510000000000000 3",
    "Ó": "000000001200015510041140041140015510000000000000 3",
    "Ô": "000000003400015510041140041140015510000000000000 3",
    "Õ": "000000003300015610041140041140015510000000000000 3",
    "Ö": "000000004400016610041140041140015510000000000000 4",
    "×": "000000000000000000005500005500000000000000000000 1",
    "Ø": "000000000010015520041140041140025510010000000000 4",
    "Ù": "000000002100044530032320033320016500000000000000 2",
    "Ú": "000000001200044530032320032420016500000000000000 2",
    "Û": "000000004300044530032320032420016500000000000000 2",
    "Ü": "000000004400054530032320032420016500000000000000 3",
    "Ý": "000000001200045630006600004300006500000000000000 2",
    "Þ": "000000000000005100016520018510004000000000000000 2",
    "ß": "000000000000006610016710016520016510000000000000 1",
    "à": "000000000000003100016600026710025730000000000000 3",
    "á": "000000000000001200016600026710025730000000000000 3",
    "â": "000000000000004400016600026710025730000000000000 3",
    "ã": "000000000000004300016600025710025730000000000000 3",
    "ä": "000000000000005500016600026710025730000000000000 4",
    "å": "000000000000003300016600026710025730000000000000 4",
    "æ": "000000000000000000044530046630046530000000000000 4",
    "ç": "000000000000000000015710033210016610002300000000 2",
    "è": "000000000000002200015510036420016510000000000000 3",
    "é": "000000000000000300015510036520016510000000000000 3",
    "ê": "000000000000003400015510036520016510000000000000 3",
    "ë": "000000000000005510015510036520016510000000000000 4",
    "ì": "000000000000003100016300002300016710000000000000 2",
    "í": "000000000000001200016300002300016610000000000000 2",
    "î": "000000000000004400016300002300016610000000000000 2",
    "ï": "000000000000005500016300002300016610000000000000 3",
    "ð": "000000000000004700005810033530015510000000000000 2",
    "ñ": "000000000000014300037610024330035440000000000000 2",
    "ò": "000000000000003100015510041140015510000000000000 3",
    "ó": "000000000000001300015510041140015510000000000000 3",
    "ô": "000000000000004400015510041140015510000000000000 3",
    "õ": "000000000000004300015510041140015510000000000000 3",
    "ö": "000000000000005500015510041140015510000000000000 4",
    "÷": "000000000000001100004400004400002200000000000000 3",
    "ø": "000000000000000010015520041140025510010000000000 4",
    "ù": "000000000000003000033420023420016730000000000000 2",
    "ú": "000000000000002200033420023420016740000000000000 2",
    "û": "000000000000004300033420023420016640000000000000 2",
    "ü": "000000000000015400033420023420016740000000000000 3",
    "ý": "000000000000001300036630006600024500036100000000 2",
    "þ": "000000000000015000018610015330018610014000000000 2",
    "ÿ": "000000000000005500036630006600024500036100000000 3",
    "Ā": "000000004400005500005500017710034430000000000000 3",
    "ā": "000000000000004400016600026710025730000000000000 3",
    "Ă": "000000003300005400005500017710034430000000000000 3",
    "ă": "000000000000004300016600026710025730000000000000 3",
    "Ą": "000000000000004400005500017710034540000220000000 3",
    "ą": "000000000000000000016600026710025730000220000000 3",
    "Ć": "000000000300016720032110032110015610000000000000 2",
    "ć": "000000000000000300016710033210016510000000000000 2",
    "Ĉ": "000000003400016730042110042110015510000000000000 2",
    "ĉ": "000000000000003400016710033210016510000000000000 2",
    "Ċ": "000000001300016720042110032110015610000000000000 2",
    "ċ": "000000000000002400016710033210016510000000000000 2",
    "Č": "000000002300016720042110032110015610000000000000 2",
    "č": "000000000000003400016710033210016510000000000000 2",
    "Ď": "000000004200037510014140014140036510000000000000 3",
    "ď": "000000000000001730035800050500025710000000000000 3",
    "Đ": "000000000000036510133140024140036510000000000000 3",
    "đ": "000000000310000710015810041410015730000000000000 3",
    "Ē": "000000004400037620027510025320037640000000000000 2",
    "ē": "000000000000004510016510036520015510000000000000 3",
    "Ĕ": "000000003300037620027510025320037630000000000000 2",
    "ĕ": "000000000000003400015510036520016510000000000000 3",
    "Ė": "000000003200037520027510015320036530000000000000 2",
    "ė": "000000000000001400015510036520015510000000000000 3",
    "Ę": "000000000000036520027510025320037640000220000000 2",
    "ę": "000000000000000000015510036520016610000310000000 3",
    "Ě": "000000003300037620027410025320036530000000000000 2",
    "ě": "000000000000002400015510036420016510000000000000 3",
    "Ĝ": "000000003400016720042220042540016720000000000000 2",
    "ĝ": "000000000000003410025750026500046520025520000000 4",
    "Ğ": "000000003300016720042220042540016720000000000000 2",
    "ğ": "000000000000003400025750026500046530025520000000 4",
    "Ġ": "000000002300016720042220042540016720000000000000 2",
    "ġ": "000000000000001400025750026500046530025520000000 4",
    "Ģ": "000000000000016720042220042540016720001400000000 2",
    "ģ": "000000000000000300025750036500046520035520000000 4",
    "Ĥ": "000000003300035530026620025520035530000000000000 2",
    "ĥ": "000000024100044000028610024330045540000000000000 2",
    "Ħ": "000000002200037630026620025520035530000000000000 2",
    "ħ": "000000023000044000028610024330045540000000000000 2",
    "Ĩ": "000000003300016610003300003300016610000000000000 2",
    "ĩ": "000000000000004300016300002300016710000000000000 2",
    "Ī": "000000004400017710003300003300016610000000000000 2",
    "ī": "000000000000005400016300002300016610000000000000 2",
    "Ĭ": "000000003300016610003300003300016610000000000000 2",
    "ĭ": "000000000000004300016300002300016710000000000000 2",
    "Į": "000000000000016610003300003300016710000310000000 2",
    "į": "000000000000005400016300002300016720000310000000 3",
    "İ": "000000002200016610003300003300016610000000000000 2",
    "ı": "000000000000000000016300002300016610000000000000 1",
    "Ĳ": "000000000000045340013120013320046610000000000000 2",
    "ĳ": "000000000000023230042420013120036420000510000000 4",
    "Ĵ": "000000001410003730000600022600026400000000000000 2",
    "ĵ": "000000000000004300004600000600023600016300000000 2",
    "Ķ": "000000000000035720028400026600036630002300000000 2",
    "ķ": "000000000000033000024720029500036630002300000000 2",
    "ĸ": "000000000000000000026610018400025520000000000000 1",
    "Ĺ": "000000003000037100014000014130036630000000000000 2",
    "ĺ": "000000003000017200003300003300016610000000000000 2",
    "Ļ": "000000000000036100014000014130037630002300000000 2",
    "ļ": "000000000000016200003300003300017710002300000000 2",
    "Ľ": "000000000000046020033000033220046620000000000000 2",
    "ľ": "000000000000016220003300003300016610000000000000 2",
    "Ŀ": "000000000000064000051030051320066600000000000000 2",
    "ŀ": "000000000000027100004130005110027500000000000000 2",
    "Ł": "000000000000036100134000024130036630000000000000 2",
    "ł": "000000001000016300023300003300016610000000000000 2",
    "Ń": "000000001200036540028420024820035520000000000000 2",
    "ń": "000000000000002200037610024330035440000000000000 2",
    "Ņ": "000000000000035540028420025820045620002300000000 2",
    "ņ": "000000000000000000037610024330035440002300000000 2",
    "Ň": "000000003300036540028520025820045620000000000000 2",
    "ň": "000000000000004300037610024330035440000000000000 2",
    "ŉ": "000000000000050000027620005140006250000000000000 2",
    "Ŋ": "000000000000035540028520024820036620003710000000 1",
    "ŋ": "000000000000000000037610024330036430003720000000 1",
    "Ō": "000000004400016610041140041140015510000000000000 3",
    "ō": "000000000000004400015510041140015510000000000000 3",
    "Ŏ": "000000003300016610041140041140015510000000000000 3",
    "ŏ": "000000000000003400015510041140015510000000000000 3",
    "Ő": "000000002400016610041140041140015510000000000000 4",
    "ő": "000000000000003400015510041140015510000000000000 4",
    "Œ": "000000000000034640032620032520034640000000000000 3",
    "œ": "000000000000000000034530033730034530000000000000 4",
    "Ŕ": "000000001200037520016530015520026240000000000000 3",
    "ŕ": "000000000000000300018650006120027200000000000000 2",
    "Ŗ": "000000000000036520016530015520036340001300000000 3",
    "ŗ": "000000000000000000017650006120027300001400000000 2",
    "Ř": "000000003300037520016530015520026240000000000000 3",
    "ř": "000000000000002400018650006120027200000000000000 2",
    "Ś": "000000000200016720016310021430036520000000000000 2",
    "ś": "000000000000001300016710016610017610000000000000 2",
    "Ŝ": "000000003400016730016310022430036520000000000000 2",
    "ŝ": "000000000000004400016710016610017610000000000000 2",
    "Ş": "000000000000016720016310012430026620002300000000 2",
    "ş": "000000000000000000016710016610017610002300000000 2",
    "Š": "000000003300016720016310022430036520000000000000 2",
    "š": "000000000000003300016710016610017610000000000000 2",
    "Ţ": "000000000000046640043340002300006600002300000000 2",
    "ţ": "000000000000004000029400005100006610003200000000 2",
    "Ť": "000000003300046640043340003300006600000000000000 2",
    "ť": "000000000000004020029400005100005510000000000000 2",
    "Ŧ": "000000002200048840043440002300005600000000000000 2",
    "ŧ": "000000011000016000029400006100006610000000000000 2",
    "Ũ": "000000003300044530032320032320016500000000000000 2",
    "ũ": "000000000000014300033420023420016630000000000000 2",
    "Ū": "000000004400045540032320032420016500000000000000 2",
    "ū": "000000000000014400033420023420016640000000000000 2",
    "Ŭ": "000000003300045530032320032420016500000000000000 2",
    "ŭ": "000000000000004300033420023420016640000000000000 2",
    "Ů": "000000003200044530032320033420016500000000000000 3",
    "ů": "000000000000004200032420023420016730000000000000 3",
    "Ű": "000000002300044540032320033420016500000000000000 3",
    "ű": "000000000000004300032420023420016630000000000000 3",
    "Ų": "000000000000044530032320032320016610000220000000 2",
    "ų": "000000000000000000032420023420016740000220000000 2",
    "Ŵ": "00000000340004325003553002a920016610000000000000 2",
    "ŵ": "000000000000004300044540028920017710000000000000 2",
    "Ŷ": "000000004300046630006600004300006500000000000000 2",
    "ŷ": "000000000000004400036530006600025500036100000000 2",
    "Ÿ": "000000004400046630006600004300006500000000000000 3",
    "Ź": "000000001200016710012500006210027620000000000000 2",
    "ź": "000000000000001200026810005410017620000000000000 2",
    "Ż": "000000003200016710012500005210017620000000000000 2",
    "ż": "000000000000003200026800005410018620000000000000 2",
    "Ž": "000000003300016710012500006210027620000000000000 2",
    "ž": "000000000000004300026810005410018620000000000000 2",
    "ſ": "000000000000003500005100005100004100000000000000 1",
    "Ḏ": "000000000000036510014140014140037510004400000000 3",
    "ḏ": "000000000000000610015810041410015730004400000000 3",
    "Ḻ": "000000000000036100014000014130037630004400000000 2",
    "ḻ": "000000000000016200003300003300016710004400000000 2",
    "Ṉ": "000000000000035540029420025820035620004400000000 2",
    "ṉ": "000000000000000000037610024330035440004400000000 2",
    "Ṝ": "000000004400037620016530015520026240002300000000 4",
    "ṝ": "000000000000004510018650006120027300002300000000 3",
    "Ṟ": "000000000000036520016530015520036240003400000000 3",
    "ṟ": "000000000000000000018650006120027300003400000000 2",
    "Ṯ": "000000000000046640043340002300006600004400000000 2",
    "ṯ": "000000000000004000029400005100006610004300000000 2",
    "–": "000000000000000000001100014410000000000000000000 1",
    "—": "000000000000000000001100024420000000000000000000 1",
    "‘": "000000000000003300006500000000000000000000000000 1",
    "’": "000000000000005500003400000000000000000000000000 1",
    "“": "000000000000015510039a20000000000000000000000000 2",
    "”": "000000000000029820016610000000000000000000000000 2",
    "•": "000000000000000000004400005500000000000000000000 1",
    "…": "000000000000000000000000000000045540000000000000 3",
    "€": "000000000000005510028400038400005510000000000000 1",
}

BODIES = {
    "ȷ": "000000000000000000004600000600023600016300000000",
}

MARKS = {
    "0300 up": "137810007bdc50006cffa30016dfe820017dfe710029ffc50004cdc800015643",
    "0301 up": "000297310016deb7003bffc6029efd7117efd7105cfe72008cdb300034640000",
    "0302 up": "00000000000110000136631026abba528a8448a8641001460000000000000000",
    "0303 up": "0000000000000000256300018998523652259a97000135410000000000000000",
    "0304 up": "0000000000000000122222219aaaaaa989999999122222210000000000000000",
    "0306 up": "0000000011000011751001579a4224a95baaaaa5134554310000000000000000",
    "0307 up": "149dd9305cfffeb4bfffffe9effffffceffffffbbfffffe84ceffea3149dc930",
    "0308 up": "000000000100001057411575ceb23becbea23aeb464014630000000000000000",
    "030a up": "049ee8304beddea49e945be9dd5007ecdd6118ec8dc88cd729eeed72038bb720",
    "030b up": "000000000021012104a725a729d75bc66d949d81794388201100110000000000",
    "030c mid": "002ad600004cc400005da200006d8100018d5000019c300002a9200003b60000",
    "030c up": "00000000110000116731147639a67a83039cc820002662000001000000000000",
    "0323 down": "149ed9415cfffec4afffffe9effffffbeffffffbcfffffe96dffffc415aeea41",
    "0327 down": "018c9200019eb300019ed8410159ceb511238ee65898bed68deeeda47abca631",
    "0327 up": "000298410016dec7003cffd6029efe8117efe8205cfe82008dec300047951000",
    "0328 down": "05bc600018ec30002be810003ce600005de921105cfda87216ceeec3016bbba3",
    "0331 down": "000000000000000022222222aaaaaaaa88888888122222210000000000000000",
    "bar mid": "0000000022222222acdddddcffffffffeeeeeeee688888870000000000000000",
    "bar up": "000000000000000023333333abbbbbbb9aaaaaa9111111110000000000000000",
    "middot mid": "15aee9316dfffec5cfffffebeffffffeeffffffeaeffffe95dfffeb417cfea41",
    "slash down": "0004a621003bfda6028effe817dffea35dffea418dffc41038cc610002562000",
    "slash mid": "00000000122222219bbbbbb9effffffddefeeeec688888860110001000000000",
    "slash up": "00049731003beeb7028effe817dffe926dffea308defb30027bc610002452000",
}

PLACES = {
    "Ø": "slash down, slash up",
    "ø": "slash down, slash up",
    "ď": "030c mid",
    "đ": "bar up",
    "ģ": "0327 up",
    "Ħ": "bar up",
    "ħ": "bar up",
    "Ľ": "030c mid",
    "ľ": "030c mid",
    "ť": "030c mid",
    "Ŧ": "bar up",
    "ŧ": "bar up",
}


if __name__ == "__main__":
    main()
