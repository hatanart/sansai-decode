"""Decode Sans AI text by recognising glyph shapes (no OCR, no drawing).

Sans AI builds a new font for every document: new private codes and
slightly redrawn outlines. The letters are still the same typewriter
letters, so each glyph can be recognised from its shape.

Each glyph is measured outline by outline: how many outlines it has,
and for each its length, centre, width and height, slant, and which way
its centre leans. Accents are outlines of their own, so they count too
(e has one outline, \u00e9 two). Those numbers are compared with a
built-in table.

Also reads the "social" version (no font; Cyrillic look-alike letters)
and Sans AI PDFs: they draw every letter separately in shuffled order;
older ones add invisible decoy letters (text render mode 3). The PDF
reader keeps only visible glyphs and sorts them back into lines.

The table holds 8 rounded numbers per outline: far too little to
rebuild the font from, but enough to tell the letters apart.

        python sansai_match_decode.py page.html
        python sansai_match_decode.py document.pdf
        python sansai_match_decode.py social.txt

No other files are needed or read. Only if Sans AI ever changes its
letters, learn a new table from a text you protected yourself:

        python sansai_match_decode.py --learn protected.html original.txt new.json
        python sansai_match_decode.py page.html --ref new.json

Needs nothing but Python 3, except pypdf for PDFs (pip install pypdf).
"""
import base64, html, itertools, json, math, re, struct, sys
from operator import sub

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
            tables[family] = match(html_shapes(base64.b64decode(fonts[family])), ref)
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
# Reading the font (TrueType; Sans AI fonts are simple, no composite glyphs)

def font_tables(data):
    n = struct.unpack(">H", data[4:6])[0]
    t = {}
    for i in range(n):
        rec = data[12 + 16 * i:28 + 16 * i]
        off, length = struct.unpack(">II", rec[8:16])
        t[rec[:4].decode("latin-1")] = data[off:off + length]
    return t


def read_font(data):
    """-> (units per em, advance widths, glyph outlines reader)."""
    t = font_tables(data)
    head, hhea, maxp, hmtx, loca, glyf = (t[k] for k in ("head", "hhea", "maxp", "hmtx", "loca", "glyf"))
    upem = struct.unpack(">H", head[18:20])[0]
    count = struct.unpack(">H", maxp[4:6])[0]
    metrics = struct.unpack(">H", hhea[34:36])[0]
    advances = [struct.unpack(">H", hmtx[4 * min(i, metrics - 1):4 * min(i, metrics - 1) + 2])[0]
                for i in range(count)]
    if struct.unpack(">h", head[50:52])[0]:
        offsets = struct.unpack(f">{count + 1}I", loca[:4 * (count + 1)])
    else:
        offsets = [2 * o for o in struct.unpack(f">{count + 1}H", loca[:2 * (count + 1)])]

    def points(gid):
        """[[(x, y, on_curve), ...], ...]: the glyph's contours."""
        g = glyf[offsets[gid]:offsets[gid + 1]]
        if len(g) < 10:
            return []
        n = struct.unpack(">h", g[:2])[0]
        if n <= 0:
            return []
        ends = struct.unpack(f">{n}H", g[10:10 + 2 * n])
        p = 10 + 2 * n
        p += 2 + struct.unpack(">H", g[p:p + 2])[0]   # skip hinting instructions
        flags = []
        while len(flags) <= ends[-1]:
            f = g[p]
            p += 1
            flags.append(f)
            if f & 8:   # repeated flag
                flags.extend([f] * g[p])
                p += 1
        coords = []
        for short, same in ((2, 16), (4, 32)):
            v, axis = 0, []
            for f in flags:
                if f & short:
                    v += g[p] if f & same else -g[p]
                    p += 1
                elif not f & same:
                    v += struct.unpack(">h", g[p:p + 2])[0]
                    p += 2
                axis.append(v)
            coords.append(axis)
        out, start = [], 0
        for end in ends:
            out.append([(coords[0][i], coords[1][i], flags[i] & 1) for i in range(start, end + 1)])
            start = end + 1
        return out

    return upem, advances, points


def font_cmap(data):
    """Character code -> glyph number (cmap formats 4 and 12)."""
    cmap = font_tables(data)["cmap"]
    out = {}
    for i in range(struct.unpack(">H", cmap[2:4])[0]):
        o = struct.unpack(">I", cmap[8 + 8 * i:12 + 8 * i])[0]
        fmt = struct.unpack(">H", cmap[o:o + 2])[0]
        if fmt == 4:
            seg = struct.unpack(">H", cmap[o + 6:o + 8])[0] // 2
            ends = struct.unpack(f">{seg}H", cmap[o + 14:o + 14 + 2 * seg])
            starts = struct.unpack(f">{seg}H", cmap[o + 16 + 2 * seg:o + 16 + 4 * seg])
            deltas = struct.unpack(f">{seg}H", cmap[o + 16 + 4 * seg:o + 16 + 6 * seg])
            at = o + 16 + 6 * seg
            ranges = struct.unpack(f">{seg}H", cmap[at:at + 2 * seg])
            for k in range(seg):
                for c in range(starts[k], ends[k] + 1):
                    if c == 0xFFFF:
                        continue
                    if ranges[k] == 0:
                        gid = (c + deltas[k]) & 0xFFFF
                    else:
                        a = at + 2 * k + ranges[k] + 2 * (c - starts[k])
                        gid = struct.unpack(">H", cmap[a:a + 2])[0]
                        gid = (gid + deltas[k]) & 0xFFFF if gid else 0
                    if gid:
                        out[c] = gid
        elif fmt == 12:
            for k in range(struct.unpack(">I", cmap[o + 12:o + 16])[0]):
                a, b, g0 = struct.unpack(">III", cmap[o + 16 + 12 * k:o + 28 + 12 * k])
                for c in range(a, b + 1):
                    out[c] = g0 + c - a
    return out


# ---------------------------------------------------------------------------
# Glyph shapes: a few numbers per outline

CURVE_STEPS = [((1 - t) ** 2, 2 * (1 - t) * t, t * t) for t in (0.5, 1.0)]   # each curve: 2 lines
LEAN_WEIGHT = 6   # lean counts 6x: it alone tells { from }, ( from ), « from »


def flatten(contour):
    """Contour points -> polygon, quadratic curves cut into short lines.
    (Sans AI splits curves at random; the flattened outline stays the same.)"""
    pts = contour
    if not pts[0][2]:   # start on an on-curve point
        k = next((i for i, p in enumerate(pts) if p[2]), None)
        if k is None:
            a, b = pts[0], pts[1 % len(pts)]
            pts = [((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, 1)] + pts
        else:
            pts = pts[k:] + pts[:k]
    n = len(pts)
    x, y = pts[0][0], pts[0][1]
    poly, j = [(x, y)], 1
    while j <= n:
        px, py, on = pts[j % n]
        if on:
            poly.append((px, py))
            x, y = px, py
            j += 1
            continue
        qx, qy, qon = pts[(j + 1) % n]   # (px, py) is a curve's control point
        if not qon:
            qx, qy = (px + qx) / 2, (py + qy) / 2
        for a, b, c in CURVE_STEPS:
            poly.append((a * x + b * px + c * qx, a * y + b * py + c * qy))
        x, y = qx, qy
        j += 2 if qon else 1
    return poly


def shape(contours, advance, upem):
    """Per outline, in thousandths of an em: length, centre x (from the
    middle of the letter) and y (from the baseline), width, height, slant
    (/ or \\), and which way the centre leans from the middle of the
    outline's box (x, y). Longest outline first."""
    s = 1000 / upem
    out = []
    for contour in contours:
        poly = flatten(contour)
        total = sx = sy = sxy = 0.0
        x0, y0 = poly[-1]
        for x1, y1 in poly:
            length = math.hypot(x1 - x0, y1 - y0)
            mx, my = (x0 + x1) / 2, (y0 + y1) / 2
            total += length
            sx += length * mx
            sy += length * my
            sxy += length * mx * my
            x0, y0 = x1, y1
        if not total:
            continue
        cx, cy = sx / total, sy / total
        xs, ys = [p[0] for p in poly], [p[1] for p in poly]
        left, right, low, high = min(xs), max(xs), min(ys), max(ys)
        w, h = right - left, high - low
        slant = (sxy / total - cx * cy) / max(w * h, 1) * 1000
        out.append((total * s, (cx - advance / 2) * s, cy * s, w * s, h * s, slant,
                    (cx - (left + right) / 2) * s * LEAN_WEIGHT, (cy - (low + high) / 2) * s * LEAN_WEIGHT))
    return sorted(out, reverse=True)


def font_shapes(data, codes):
    """codes: private code -> glyph number. Returns code -> shape."""
    upem, advances, points = read_font(data)
    out = {}
    for code, gid in codes.items():
        if gid == 0 or gid >= len(advances):   # glyph 0 is the font's "missing" box
            continue
        sh = shape(points(gid), advances[gid], upem)
        if sh:
            out[code] = sh
    return out


def html_shapes(data):
    return font_shapes(data, {chr(c): g for c, g in font_cmap(data).items() if 0xE000 <= c <= 0xF8FF})


# ---------------------------------------------------------------------------
# Matching

TRY_ORDERS = 5     # the best few candidates are compared again with every pairing of outlines
LENGTH_WINDOW = 0.05   # candidates: letters whose longest outline is within 5% as long (fonts differ by < 2%)
REF_PATH = None    # set only by --ref


def flat(sh):
    return tuple(v for outline in sh for v in outline)


def shape_dist(a, b):
    """Difference of two shapes with the same number of outlines; outlines of
    about the same length may come in either order, so small glyphs try all."""
    if len(a) > 4:
        return sum(map(abs, map(sub, flat(a), flat(b))))
    fa = flat(a)
    return min(sum(map(abs, map(sub, fa, flat(order)))) for order in itertools.permutations(b))


def orders(sh):
    """The letter's numbers in every outline order that could happen: only
    outlines of about the same length (within 30%) can swap places."""
    n = len(sh)
    if n > 4:
        return [flat(sh)]
    close = lambda i, j: abs(sh[i][0] - sh[j][0]) <= 0.3 * max(sh[i][0], sh[j][0])
    return [flat([sh[i] for i in perm]) for perm in itertools.permutations(range(n))
            if all(close(k, i) for k, i in enumerate(perm))]


def match(shapes, ref):
    """Private code -> letter. Each glyph is judged on its own, so a PDF
    font holding only some letters works too; a letter claimed twice
    goes to the better fit and the other glyph takes its next choice."""
    by_count = {}
    for letter, sh in ref.items():
        by_count.setdefault(len(sh), []).append((letter, orders(sh)))
    choice = {}
    for c, sh in shapes.items():
        fs = flat(sh)
        near = [(letter, ords) for letter, ords in by_count.get(len(sh), ())
                if abs(ords[0][0] - fs[0]) <= LENGTH_WINDOW * fs[0]]   # longest outline about as long
        cands = sorted((sum(map(abs, map(sub, fs, ords[0]))), letter, ords)
                       for letter, ords in near or by_count.get(len(sh), ()))
        best = sorted((min(sum(map(abs, map(sub, fs, o))) for o in ords), letter)
                      for _, letter, ords in cands[:TRY_ORDERS])
        choice[c] = best + [(d, letter) for d, letter, _ in cands[TRY_ORDERS:6]]
    table, owner, nxt = {}, {}, dict.fromkeys(choice, 0)
    pending = list(choice)
    while pending:
        c = pending.pop()
        while nxt[c] < len(choice[c]):
            d, letter = choice[c][nxt[c]]
            if letter not in owner:
                owner[letter] = (d, c)
                table[c] = letter
                break
            if d < owner[letter][0]:
                other = owner[letter][1]
                owner[letter] = (d, c)
                table[c] = letter
                del table[other]
                nxt[other] += 1
                pending.append(other)
                break
            nxt[c] += 1
    return table


# ---------------------------------------------------------------------------
# Tables: built in, or learned with --learn

def tables_from(samples):
    """samples: [(shapes, {code: letter})] -> {letter: "numbers"}, averaged
    over the samples (outlines paired up the same way in each)."""
    seen = {}
    for shapes, truth in samples:
        for c, letter in truth.items():
            if c in shapes:
                seen.setdefault(letter, []).append(shapes[c])
    table = {}
    for letter, shs in seen.items():
        counts = [len(sh) for sh in shs]
        n = max(set(counts), key=counts.count)
        shs = [sh for sh in shs if len(sh) == n]
        if n <= 4:
            first = flat(shs[0])
            shs = [min(itertools.permutations(sh), key=lambda o: sum(map(abs, map(sub, first, flat(o)))))
                   for sh in shs]
        mean = [[round(sum(sh[i][k] for sh in shs) / len(shs)) for k in range(8)] for i in range(n)]
        table[letter] = "; ".join(" ".join(map(str, outline)) for outline in mean)
    return table


def parse(table):
    return {letter: [tuple(map(int, o.split())) for o in v.split("; ")] for letter, v in table.items()}


def load_ref():
    table = dict(LETTERS)
    if REF_PATH:
        try:
            mine = json.load(open(REF_PATH, encoding="utf-8"))
            ok = isinstance(mine, dict) and isinstance(mine.get("letters"), dict) and all(
                re.fullmatch(r"-?\d+( -?\d+){7}(; -?\d+( -?\d+){7})*", v) for v in mine["letters"].values())
        except (OSError, ValueError) as e:
            sys.exit(f"Can't read {REF_PATH}: {e}")
        if not ok:
            sys.exit(f"{REF_PATH} is not a table made by --learn.")
        table.update(mine["letters"])   # your letters replace the built-in ones
    return parse(table)


def learn(protected, original, out_path):
    """Line up a protected file with its original text: each private
    code then has a known letter. Save the shape numbers of every letter."""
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
    shapes = html_shapes(base64.b64decode(fonts[family]))
    letters = tables_from([(shapes, pairs)])
    with open(out_path, "w", encoding="utf-8") as out:
        json.dump({"letters": letters}, out, ensure_ascii=False)
    print(f"Learned {len(letters)} of {len(shapes)} letters -> {out_path}")
    if len(letters) < len(shapes):
        print(f"{len(shapes) - len(letters)} letters never appeared in your text; the built-in "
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
                    gid_to_pua = {int(g, 16): chr(int(u, 16))
                                  for g, u in re.findall(r"<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]{4})>", tu)}
                    table = match(font_shapes(data, {p: g for g, p in gid_to_pua.items()}), ref)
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
# Built-in table, learned from texts protected with Sans AI 6.0.0 (it also
# fits older versions: the letters themselves didn't change). Per letter, one
# group of 8 numbers per outline (see shape()), outlines separated by "; ".

LETTERS = {
    "!": "924 -1 402 56 429 0 0 0; 509 1 66 165 159 0 -2 1",
    "\"": "687 71 474 113 294 -1 -1 47; 687 -98 474 113 294 -1 1 46",
    "#": "2809 -15 294 441 533 0 -2 -5; 661 -15 292 156 178 0 -1 -1",
    "$": "3376 14 293 430 626 9 29 -48; 289 10 -78 50 98 -1 -1 -3; 288 10 680 50 98 -1 1 -1",
    "%": "1376 0 298 328 574 37 1 1; 641 31 251 204 206 0 -2 1; 637 -30 343 203 204 0 7 -1; 342 -30 343 108 110 1 -1 0; 337 31 251 108 107 0 1 -2",
    "&": "2247 5 264 439 610 -22 -8 -236; 656 -55 166 199 229 -2 -58 -83; 463 -33 477 135 160 5 -17 43",
    "'": "685 1 474 115 294 1 0 46",
    "(": "1740 -1 272 184 779 0 -101 -1",
    ")": "1740 1 272 183 779 0 103 -3",
    "*": "1397 0 430 267 308 0 4 3",
    "+": "1518 0 286 382 381 0 -1 -1",
    ",": "886 -4 -5 166 303 18 -26 10",
    "-": "676 -1 263 307 57 0 2 -1",
    ".": "511 -1 66 165 160 1 -2 0",
    "/": "1669 0 284 324 730 29 1 -1",
    "0": "1601 0 280 406 587 0 -1 2; 1263 0 280 298 482 0 1 1",
    "1": "2198 -14 239 407 560 -27 -122 -243",
    "2": "2888 -6 271 400 578 13 1 -89",
    "3": "2987 26 215 397 743 3 219 71",
    "4": "2887 -1 174 408 698 -14 58 -126",
    "5": "3148 4 242 399 720 -9 -31 252",
    "6": "2451 -5 380 414 746 11 -49 128; 981 3 202 299 322 -1 6 3",
    "7": "2534 9 323 422 709 14 0 700",
    "8": "2026 0 350 405 736 0 2 -29; 972 0 197 297 315 0 -2 -4; 787 0 540 235 260 0 5 7",
    "9": "2451 7 180 413 747 11 51 -122; 981 -1 358 299 323 -1 -5 -5",
    ":": "511 -1 66 166 159 0 2 0; 511 0 366 165 160 1 -2 0",
    ";": "887 -1 -4 167 303 18 -28 8; 512 1 366 166 160 1 -1 1",
    "<": "1622 21 286 362 420 1 137 -1",
    "=": "785 0 358 357 54 0 1 -1; 784 0 214 356 54 0 -2 -1",
    ">": "1624 -21 286 363 421 -2 -138 -1",
    "?": "1651 20 447 358 424 -5 119 292; 509 1 66 164 160 1 0 1",
    "@": "3167 6 263 476 571 1 36 -44; 679 -6 268 217 217 0 3 -3; 391 -6 268 124 124 0 1 4",
    "A": "2346 1 216 495 616 0 -1 -541; 893 1 362 177 341 -1 4 -180",
    "B": "2188 -21 298 506 601 -5 -102 -14; 1012 16 175 321 240 2 -110 4; 861 -3 447 276 201 2 -92 7",
    "C": "2858 -12 316 421 628 11 -19 89",
    "D": "2067 -25 302 489 602 1 -133 7; 1421 12 301 305 495 2 -138 10",
    "E": "3947 -13 297 484 603 -5 -38 -16",
    "F": "3434 -35 352 500 602 30 -151 311",
    "G": "3452 12 297 473 630 0 -21 -27",
    "H": "4026 0 302 506 603 0 2 10",
    "I": "2626 0 300 408 601 0 1 -1",
    "J": "2595 14 297 476 613 46 10 15",
    "K": "3939 -19 302 512 603 -4 -157 9",
    "L": "2759 -51 246 473 602 -37 -256 -323",
    "M": "4813 0 312 559 603 -1 -1 71",
    "N": "4104 -3 304 496 611 8 -32 55",
    "O": "1753 0 300 466 629 0 2 1; 1411 0 300 358 520 1 1 1",
    "P": "2251 -36 303 440 602 26 -269 22; 844 30 437 254 219 0 -95 -1",
    "Q": "2311 43 214 499 736 -31 165 -195; 1489 3 313 358 486 -6 18 -28; 414 -24 92 141 119 -14 12 -40",
    "R": "2974 0 267 510 603 -10 -100 -199; 857 15 447 274 199 1 -89 3",
    "S": "3370 14 293 429 627 9 27 -45",
    "T": "3368 4 356 495 602 0 2 337",
    "U": "3337 -9 327 531 615 0 1 200",
    "V": "3127 -4 367 571 616 0 -21 436",
    "W": "4090 7 306 555 618 0 2 82",
    "X": "3572 -8 302 495 604 0 1 14",
    "Y": "3049 -8 344 502 602 -1 15 264",
    "Z": "3105 -1 294 395 600 -16 -23 -41",
    "[": "2234 -28 272 216 746 0 -250 1",
    "\\": "1670 0 284 324 730 -29 0 2",
    "]": "2234 29 272 217 746 0 252 1",
    "^": "918 0 498 338 175 0 0 -63",
    "_": "960 1 -110 445 54 1 3 -1",
    "`": "398 -27 574 121 147 -36 6 -9",
    "a": "2333 11 217 463 467 -16 -51 -9; 691 -23 124 260 158 32 28 31",
    "b": "2187 -64 302 474 644 -34 -178 -19; 1012 9 217 281 354 0 2 2",
    "c": "2320 -8 220 402 465 1 -34 10",
    "d": "2285 43 290 461 641 13 203 -104; 1012 -27 217 282 354 0 -1 1",
    "e": "2097 -9 192 406 464 0 -35 -151; 701 1 319 289 123 5 13 -85",
    "f": "2841 11 328 454 626 38 -134 95",
    "g": "2778 6 151 510 638 18 -62 112; 875 -4 -54 369 151 -2 -19 23; 677 -41 293 219 209 0 1 2",
    "h": "3351 -26 264 519 630 -28 -183 -297",
    "i": "1966 -14 186 408 437 -29 -136 -191; 431 -5 560 140 135 2 1 0",
    "j": "2247 -11 113 304 603 35 257 -109; 431 62 561 139 135 -1 1 1",
    "k": "3463 -37 254 504 630 -20 -209 -354",
    "l": "2351 -21 274 405 630 -24 -107 -239",
    "m": "3694 -3 224 549 451 -8 -19 1",
    "n": "2874 -4 220 512 451 -14 -99 -24",
    "o": "1428 0 218 439 463 0 1 -1; 1087 0 218 332 355 0 1 2",
    "p": "2347 -46 137 454 624 19 -246 -2; 1010 29 217 281 355 0 1 3",
    "q": "2254 47 126 449 626 -28 216 -78; 1011 -20 218 282 356 0 -1 1",
    "r": "2552 1 251 481 449 33 -121 170",
    "s": "2805 2 219 364 464 5 -29 -9",
    "t": "2448 -33 266 421 600 -23 -49 -98",
    "u": "2625 9 198 497 446 -18 17 -97",
    "v": "2371 2 263 497 442 0 -8 309",
    "w": "3338 -4 230 517 440 0 18 109",
    "x": "2957 0 216 496 433 2 14 -2",
    "y": "3125 -31 176 496 600 30 -201 263",
    "z": "2793 -5 212 388 433 -20 -41 -26",
    "{": "2030 -1 272 227 750 0 -18 0",
    "|": "1692 0 275 58 792 0 -1 1",
    "}": "2029 1 272 226 750 0 22 -1",
    "~": "903 0 300 391 109 -40 -8 -1",
    "¡": "923 2 61 56 430 0 0 1; 511 0 397 164 160 0 1 1",
    "¢": "2319 -8 220 403 463 1 -35 13; 268 -2 513 45 92 -2 -1 -1; 268 -2 -77 46 92 -2 0 0",
    "£": "3028 -10 277 412 610 16 -69 -165",
    "¤": "716 1 300 228 228 0 4 0; 427 0 300 136 137 0 -2 3; 274 0 300 97 96 1 0 1; 272 60 300 97 95 2 1 0; 269 30 270 95 96 0 2 2; 266 -89 330 93 94 -1 -1 0",
    "¥": "3166 0 321 412 603 -1 1 123",
    "§": "3004 -2 261 370 746 -6 -14 -19; 628 0 263 229 174 -2 3 -1",
    "«": "987 -87 250 204 323 2 105 3; 988 115 249 204 325 -1 108 0",
    "°": "602 0 520 192 193 0 0 0; 328 0 520 104 103 1 1 0",
    "±": "1325 0 350 334 334 0 2 1; 761 0 96 344 54 1 1 1",
    "·": "403 0 260 129 128 1 0 0",
    "»": "991 -115 250 205 324 -1 -107 0; 986 87 250 205 324 -3 -109 -1",
    "¿": "1650 -20 10 358 424 -5 -120 -290; 511 0 391 164 160 0 0 -1",
    "À": "2345 1 216 495 617 0 3 -542; 893 1 362 177 342 -2 1 -181; 348 -26 693 122 116 -39 4 -7",
    "Á": "2344 1 216 496 616 0 -1 -543; 891 0 362 176 342 0 0 -180; 347 28 692 122 115 33 -4 -7",
    "Â": "2352 1 215 497 617 0 -1 -548; 892 1 362 178 341 1 -2 -180; 686 1 695 290 108 0 1 -41",
    "Ã": "2347 1 216 496 615 -1 -1 -544; 893 0 362 177 341 4 2 -179; 756 2 704 315 108 -37 -5 1",
    "Ä": "2344 1 216 495 617 0 0 -545; 892 0 362 178 341 -1 -1 -180; 321 89 706 103 102 0 0 -1; 321 -87 706 102 102 0 0 3",
    "Å": "2348 1 216 496 616 0 0 -545; 893 0 362 178 341 2 1 -180; 404 1 712 129 129 1 -1 2; 167 1 712 52 52 0 1 0",
    "Æ": "3018 135 296 265 602 -5 -22 -20; 1941 -143 232 255 616 1 3 -447; 786 -143 374 91 342 -3 0 -105",
    "Ç": "2860 -12 316 421 630 11 -20 87; 559 -1 -110 125 141 10 7 -56",
    "È": "3944 -14 297 484 603 -4 -38 -15; 347 -40 693 122 116 -35 3 -9",
    "É": "3949 -14 297 483 602 -5 -39 -18; 348 13 692 122 117 34 -3 -8",
    "Ê": "3949 -13 297 484 603 -5 -38 -18; 688 -14 696 291 110 0 0 -43",
    "Ë": "3947 -14 297 484 602 -5 -38 -16; 321 74 706 102 103 -1 0 1; 322 -102 706 103 102 1 0 3",
    "Ì": "2625 0 300 409 602 0 0 -2; 350 -26 693 123 116 -38 4 -8",
    "Í": "2628 0 300 408 603 0 -1 -1; 348 27 692 122 116 32 -4 -6",
    "Î": "2625 0 300 407 602 0 0 -3; 686 0 695 291 107 2 0 -40",
    "Ï": "2626 0 300 408 603 0 -2 3; 321 -88 706 102 103 1 4 -1; 322 88 706 102 103 1 0 -2",
    "Ð": "1884 -6 300 439 602 0 -38 0; 1477 14 299 241 486 -1 -129 -4",
    "Ñ": "4104 -3 305 496 612 10 -31 56; 755 4 704 314 107 -37 -4 2",
    "Ò": "1751 0 300 466 627 0 3 2; 1411 0 300 359 520 1 0 1; 346 -26 693 121 115 -35 4 -8",
    "Ó": "1752 0 300 467 629 0 1 0; 1411 0 300 358 519 0 0 0; 345 27 693 121 115 31 -4 -9",
    "Ô": "1753 0 300 467 629 0 4 3; 1411 0 301 358 520 0 -1 1; 685 1 695 291 108 0 -2 -42",
    "Õ": "1751 0 301 466 627 0 2 4; 1412 0 300 358 521 0 3 -3; 757 2 704 315 108 -36 -6 2",
    "Ö": "1753 0 300 465 629 0 1 1; 1410 0 300 359 519 0 2 5; 321 89 706 102 102 1 -1 0; 322 -87 706 103 102 0 0 0",
    "×": "1516 0 286 305 306 0 -2 0",
    "Ø": "1752 1 300 466 628 0 4 0; 1411 0 300 359 519 0 2 0; 277 236 652 99 93 29 -1 0; 275 -236 -52 98 92 28 -2 1",
    "Ù": "3335 -9 327 531 615 0 2 199; 350 -35 692 123 116 -40 4 -7",
    "Ú": "3335 -9 327 532 615 0 0 200; 348 18 693 122 116 38 -4 -8",
    "Û": "3335 -9 327 530 614 0 -1 195; 684 -9 695 290 107 0 2 -43",
    "Ü": "3338 -9 328 531 615 0 1 199; 322 -97 706 102 102 1 0 0; 321 79 706 102 102 0 1 2",
    "Ý": "3048 -8 345 502 602 -1 15 264; 349 16 693 122 116 38 -3 -9",
    "Þ": "1761 -36 310 355 602 12 -391 61; 751 12 341 227 200 1 -99 3",
    "ß": "3405 0 302 361 636 6 -97 -44",
    "à": "2338 11 217 463 468 -17 -47 -9; 691 -24 124 260 158 32 27 26; 348 -37 544 121 115 -34 5 -7",
    "á": "2338 11 217 464 467 -16 -52 -8; 692 -24 124 260 159 33 27 31; 350 16 545 123 116 35 -5 -9",
    "â": "2338 11 217 463 469 -17 -52 -11; 690 -23 124 260 159 32 29 26; 670 -11 549 278 111 0 0 -44",
    "ã": "2335 12 217 462 467 -16 -48 -12; 736 -10 556 303 109 -36 -4 1; 691 -24 124 260 159 32 28 32",
    "ä": "2334 11 217 463 467 -17 -50 -10; 691 -23 124 260 158 32 27 30; 322 77 558 103 102 0 2 -2; 321 -99 558 102 102 0 -1 1",
    "å": "2337 11 217 464 468 -16 -49 -9; 691 -23 124 260 159 32 26 31; 402 -11 564 127 129 0 2 0; 167 -11 564 53 52 1 -1 2",
    "æ": "1781 -146 217 253 467 -15 -18 -6; 1636 126 195 252 464 1 -44 -137; 509 136 320 178 123 3 10 -80; 488 -167 123 141 159 33 13 27",
    "ç": "2319 -8 220 402 466 1 -33 11; 558 5 -111 125 140 11 11 -55",
    "è": "2095 -9 192 406 463 0 -34 -151; 701 1 319 288 122 4 12 -86; 348 2 545 122 116 -37 4 -7",
    "é": "2097 -9 192 406 464 0 -33 -150; 700 1 319 289 122 3 11 -85; 346 54 545 120 116 32 -3 -9",
    "ê": "2097 -9 192 406 464 0 -34 -150; 701 1 319 288 124 4 10 -90; 672 28 549 278 112 1 1 -46",
    "ë": "2096 -9 192 405 464 0 -34 -152; 697 1 320 287 122 4 12 -88; 322 116 558 102 103 0 1 1; 322 -60 558 102 103 1 2 1",
    "ì": "1967 -14 186 406 437 -29 -136 -191; 351 -32 545 123 117 -34 5 -5",
    "í": "1968 -14 186 407 437 -29 -138 -191; 346 22 544 120 116 33 -4 -6",
    "î": "1967 -14 185 407 437 -29 -138 -192; 671 -5 549 280 111 1 2 -46",
    "ï": "1966 -14 185 406 437 -29 -137 -192; 322 83 558 101 103 1 1 3; 321 -93 558 103 103 0 2 0",
    "ð": "2418 21 339 401 635 12 151 199; 876 -11 188 264 284 -3 -18 10",
    "ñ": "2876 -4 220 512 451 -14 -99 -25; 734 -24 556 302 108 -36 -6 0",
    "ò": "1427 0 218 440 461 0 1 0; 1086 0 218 332 355 0 0 1; 348 -27 545 122 117 -32 2 -9",
    "ó": "1426 0 218 439 461 0 -1 1; 1087 0 218 332 355 0 1 0; 348 26 545 121 116 41 -4 -8",
    "ô": "1428 0 218 440 462 0 -3 0; 1087 0 218 332 354 0 3 1; 671 0 549 279 111 -1 0 -44",
    "õ": "1427 0 218 440 462 0 -1 -2; 1086 1 218 332 354 0 4 1; 735 1 556 302 108 -37 -6 0",
    "ö": "1427 0 218 441 462 0 -2 0; 1086 0 218 332 354 0 0 3; 322 -87 558 103 102 0 -1 1; 321 88 558 103 101 1 0 1",
    "÷": "784 0 286 358 54 0 2 -1; 358 1 446 113 114 0 3 1; 360 0 126 114 115 1 5 1",
    "ø": "1428 0 218 440 462 0 -1 -1; 1087 0 218 332 354 0 0 -1; 275 -224 -51 99 92 25 -2 -1; 272 224 487 98 91 27 -1 2",
    "ù": "2631 9 198 495 445 -18 13 -98; 346 -56 544 121 115 -40 4 -7",
    "ú": "2629 9 198 497 446 -18 17 -94; 345 -3 545 120 116 34 -3 -8",
    "û": "2622 9 197 497 445 -18 18 -97; 671 -30 549 278 111 0 3 -46",
    "ü": "2622 9 198 496 445 -18 16 -96; 321 -118 558 102 102 1 -2 -1; 322 58 558 102 102 0 3 1",
    "ý": "3125 -30 176 496 600 29 -198 262; 349 30 545 122 117 34 -4 -7",
    "þ": "2184 -43 224 352 786 0 -387 1; 947 9 220 226 346 0 -65 -1",
    "ÿ": "3123 -31 176 497 600 30 -203 262; 322 -85 558 102 102 1 2 1; 320 91 558 103 103 1 0 2",
    "Ā": "2347 0 216 497 616 0 -2 -543; 892 1 362 177 341 0 2 -180; 709 1 688 321 53 0 -1 1",
    "ā": "2335 11 217 463 467 -17 -49 -8; 691 -23 124 261 158 32 29 29; 679 -11 538 307 52 1 0 1",
    "Ă": "2347 1 216 496 616 0 2 -543; 890 1 362 176 340 1 0 -179; 721 1 693 268 98 0 1 -21",
    "ă": "2337 11 217 463 466 -16 -49 -10; 697 -11 546 255 98 0 -1 -16; 688 -23 124 260 157 32 30 28",
    "Ą": "2350 1 215 495 616 1 5 -545; 893 0 362 177 341 -2 0 -178; 456 172 -98 111 134 -42 -35 -49",
    "ą": "2336 11 217 463 468 -17 -51 -6; 691 -24 124 260 158 33 24 33; 456 172 -106 111 133 -41 -36 -51",
    "Ć": "2858 -12 316 420 629 11 -21 82; 347 49 693 122 115 39 -5 -5",
    "ć": "2314 -8 220 403 463 1 -35 11; 348 49 545 122 116 39 -4 -7",
    "Ĉ": "2860 -12 316 421 630 11 -20 88; 684 22 695 290 108 0 -3 -42",
    "ĉ": "2319 -8 220 402 463 1 -33 13; 673 23 549 278 112 -1 1 -44",
    "Ċ": "2862 -12 316 420 629 11 -21 86; 332 22 706 107 106 0 0 0",
    "ċ": "2319 -8 220 402 463 1 -37 9; 332 23 558 106 106 0 1 0",
    "Č": "2858 -12 316 421 629 11 -18 83; 652 22 712 268 106 0 0 65",
    "č": "2315 -8 220 402 465 1 -37 9; 632 23 563 255 107 0 0 66",
    "Ď": "2065 -25 301 489 602 1 -131 8; 1420 13 302 306 493 2 -140 7; 650 -25 711 268 107 -1 0 68",
    "ď": "2291 6 290 460 643 13 205 -97; 1012 -64 217 281 355 0 3 5; 358 249 565 62 148 32 -21 23",
    "Đ": "2064 -25 301 489 603 1 -134 9; 1420 12 301 305 492 2 -136 10; 285 -316 312 112 46 1 0 2",
    "đ": "2288 44 291 462 641 13 206 -102; 1011 -26 217 281 354 0 0 1; 511 98 679 224 46 0 3 0",
    "Ē": "3945 -13 297 485 602 -5 -40 -17; 708 -14 688 321 51 0 0 -1",
    "ē": "2096 -9 192 406 463 0 -34 -147; 701 0 319 289 124 5 9 -86; 683 28 538 308 52 0 1 -1",
    "Ĕ": "3947 -13 297 484 603 -5 -37 -19; 719 -14 693 268 97 0 -1 -23",
    "ĕ": "2098 -9 192 405 463 0 -34 -150; 700 0 319 287 123 4 10 -87; 694 28 546 255 98 0 -2 -17",
    "Ė": "3950 -13 297 483 602 -5 -42 -19; 333 -14 706 107 106 1 5 1",
    "ė": "2099 -9 192 406 463 0 -34 -152; 698 1 319 287 123 4 12 -87; 332 28 558 106 106 -1 2 -1",
    "Ę": "3951 -13 297 485 603 -5 -39 -17; 451 170 -98 110 133 -42 -38 -49",
    "ę": "2094 -9 192 406 464 0 -37 -152; 699 1 319 286 124 4 11 -88; 456 135 -106 112 133 -41 -35 -49",
    "Ě": "3948 -13 297 484 601 -5 -42 -18; 650 -14 711 268 107 2 0 69",
    "ě": "2095 -9 192 406 462 0 -34 -150; 700 1 319 288 123 3 13 -86; 637 28 563 258 106 -1 -1 68",
    "Ĝ": "3449 12 297 475 630 0 -19 -22; 685 19 695 290 107 -1 2 -41",
    "ĝ": "2778 6 150 511 638 18 -60 109; 874 -4 -54 369 150 -2 -21 22; 676 -41 294 219 207 0 1 2; 669 33 549 279 111 0 -2 -45",
    "Ğ": "3449 12 297 473 630 0 -24 -25; 720 20 693 268 98 0 1 -21",
    "ğ": "2783 6 151 510 640 18 -61 112; 874 -4 -54 369 151 -2 -21 24; 698 33 546 257 98 0 1 -15; 677 -41 293 219 208 0 0 0",
    "Ġ": "3449 12 297 476 630 0 -22 -22; 334 19 706 107 106 0 2 1",
    "ġ": "2782 6 151 511 638 18 -58 115; 874 -3 -54 369 150 -2 -17 26; 677 -42 294 218 209 1 1 2; 333 33 558 106 106 0 2 3",
    "Ģ": "3448 12 297 474 630 0 -23 -27; 560 22 -111 124 141 10 6 -56",
    "ģ": "2780 6 151 510 638 18 -63 110; 875 -4 -54 369 151 -2 -20 28; 676 -42 293 219 208 0 -1 1; 347 60 545 121 116 37 -4 -7",
    "Ĥ": "4041 0 302 506 603 0 -3 11; 684 0 695 290 107 0 0 -42",
    "ĥ": "3352 -26 265 518 630 -28 -185 -294; 684 -116 701 290 108 1 0 -44",
    "Ħ": "4034 0 302 506 602 0 1 12; 510 0 652 224 46 0 1 -2",
    "ħ": "3352 -26 265 518 631 -28 -180 -296; 513 -130 680 225 47 -1 1 1",
    "Ĩ": "2627 0 300 408 602 0 1 -2; 757 1 704 315 109 -36 -5 1",
    "ĩ": "1968 -14 186 408 437 -29 -137 -191; 734 -4 556 302 108 -36 -6 3",
    "Ī": "2627 0 300 408 602 0 0 1; 629 0 688 281 53 0 -2 -1",
    "ī": "1967 -14 185 406 437 -29 -135 -193; 628 -5 538 281 52 0 1 1",
    "Ĭ": "2625 0 300 407 602 0 -1 2; 718 1 693 267 98 0 3 -22",
    "ĭ": "1966 -14 185 407 437 -29 -139 -193; 694 -5 546 256 98 1 0 -16",
    "Į": "2628 0 300 409 602 0 0 1; 455 139 -98 112 134 -40 -34 -49",
    "į": "1968 -14 186 407 437 -29 -137 -190; 453 147 -98 110 135 -40 -33 -49; 430 -5 559 139 134 0 -3 1",
    "İ": "2628 0 300 408 602 0 1 0; 333 0 706 105 106 0 2 3",
    "ı": "1965 -14 185 407 437 -29 -135 -191",
    "Ĳ": "2080 140 288 264 613 42 12 -36; 2077 -144 300 255 603 0 0 -1",
    "ĳ": "1929 131 111 189 602 35 184 -120; 1542 -156 193 254 438 -25 -73 -147; 351 -153 560 87 135 -1 2 -1; 351 172 560 86 135 0 0 4",
    "Ĵ": "2595 15 297 477 614 46 9 19; 686 78 695 290 107 0 0 -41",
    "ĵ": "2246 -11 113 305 601 35 255 -112; 669 -10 549 278 112 0 -1 -46",
    "Ķ": "3942 -20 301 511 603 -5 -157 9; 558 14 -102 125 141 9 6 -55",
    "ķ": "3459 -37 255 504 629 -20 -211 -351; 557 6 -103 126 141 11 8 -54",
    "ĸ": "3171 -14 223 449 447 -4 -124 8",
    "Ĺ": "2754 -51 246 472 603 -37 -254 -323; 350 -89 693 122 116 36 -4 -8",
    "ĺ": "2348 -22 273 405 629 -24 -106 -242; 349 -62 698 123 115 29 -3 -8",
    "Ļ": "2759 -51 246 473 602 -37 -256 -322; 560 0 -102 125 141 10 10 -57",
    "ļ": "2351 -21 274 406 630 -24 -104 -238; 558 4 -103 125 141 11 10 -55",
    "Ľ": "2757 -77 246 472 603 -37 -255 -325; 359 249 564 62 148 28 -18 18",
    "ľ": "2350 -21 274 405 629 -24 -104 -239; 356 247 565 61 147 29 -24 24",
    "Ŀ": "2758 -113 246 473 602 -37 -254 -325; 320 234 312 102 101 1 1 -2",
    "ŀ": "2353 -54 274 406 629 -24 -108 -238; 320 234 326 101 103 1 -2 -1",
    "Ł": "2759 -51 246 473 602 -37 -254 -325; 288 -314 312 114 46 0 0 1",
    "ł": "2348 -21 273 405 629 -24 -108 -241; 289 -276 326 113 46 -1 1 0",
    "Ń": "4107 -3 305 496 612 8 -32 54; 349 30 693 122 117 30 -5 -7",
    "ń": "2873 -4 220 510 450 -14 -97 -23; 350 2 545 122 117 38 -5 -8",
    "Ņ": "4105 -3 305 495 612 11 -30 56; 558 11 -107 125 141 10 8 -53",
    "ņ": "2874 -4 220 511 452 -14 -97 -28; 557 21 -103 124 141 10 10 -53",
    "Ň": "4101 -3 305 497 612 10 -35 55; 650 3 712 268 106 -4 1 66",
    "ň": "2873 -4 220 511 451 -14 -101 -25; 633 -25 563 257 107 1 0 65",
    "ŉ": "2682 47 220 429 451 -14 -79 -27; 496 -224 513 82 211 -1 0 35",
    "Ŋ": "4956 8 230 496 815 -4 33 216",
    "ŋ": "3606 1 144 436 660 -20 158 148",
    "Ō": "1752 0 300 466 627 0 2 4; 1410 0 301 357 520 0 1 -1; 709 1 688 320 52 1 0 -1",
    "ō": "1427 0 218 441 462 0 -1 0; 1085 0 218 332 354 0 4 0; 682 0 538 307 53 0 1 0",
    "Ŏ": "1752 0 300 467 627 0 -1 3; 1412 0 300 357 520 0 -1 1; 719 1 693 268 97 -1 1 -21",
    "ŏ": "1426 0 218 439 463 0 0 2; 1088 0 218 333 354 0 1 2; 695 0 546 256 96 1 -1 -19",
    "Ő": "1752 0 300 465 628 0 0 3; 1412 0 300 358 521 0 1 4; 348 -29 693 121 117 31 -2 -8; 347 83 693 121 116 38 -5 -7",
    "ő": "1427 0 218 439 463 0 1 -1; 1087 0 218 332 355 0 3 2; 350 -30 545 122 117 33 -2 -9; 347 83 545 122 115 35 -4 -9",
    "Œ": "3021 135 297 265 602 -5 -22 -20; 1463 -143 300 254 628 0 1 -2; 1194 -143 301 195 520 0 3 3",
    "œ": "1635 125 195 253 463 1 -45 -136; 1154 -143 218 253 461 0 0 0; 882 -143 218 192 354 0 -1 -1; 507 136 320 177 124 4 9 -81",
    "Ŕ": "2979 0 266 510 603 -10 -103 -200; 858 15 447 274 200 0 -90 2; 350 19 693 123 116 33 -4 -6",
    "ŕ": "2553 1 251 481 448 33 -117 167; 348 54 545 122 116 40 -4 -7",
    "Ŗ": "2979 0 266 510 602 -10 -103 -200; 857 15 447 275 200 1 -91 0; 557 26 -103 126 141 10 8 -54",
    "ŗ": "2552 0 251 480 449 33 -122 165; 559 28 -103 125 141 11 9 -55",
    "Ř": "2978 0 267 510 603 -10 -102 -201; 859 15 447 275 199 1 -88 2; 651 -8 711 268 107 2 2 69",
    "ř": "2551 0 251 481 450 33 -122 166; 635 27 564 257 106 -1 1 64",
    "Ś": "3370 14 293 430 626 9 30 -45; 347 40 693 121 116 36 -4 -7",
    "ś": "2796 2 219 364 464 5 -31 -14; 348 23 545 122 116 31 -2 -11",
    "Ŝ": "3370 14 293 430 627 9 28 -47; 684 14 695 290 108 0 1 -42",
    "ŝ": "2800 2 219 365 464 5 -29 -12; 669 -3 549 278 111 0 1 -44",
    "Ş": "3367 14 293 429 626 9 31 -47; 555 18 -109 123 141 10 12 -55",
    "ş": "2800 2 219 364 464 5 -30 -13; 556 16 -108 125 140 11 9 -57",
    "Š": "3369 14 293 430 626 9 29 -47; 653 13 712 269 106 -4 0 68",
    "š": "2803 2 219 365 464 5 -31 -12; 630 -3 563 255 106 2 1 67",
    "Ţ": "3368 4 356 496 602 0 2 343; 557 11 -103 124 140 11 7 -58",
    "ţ": "2448 -33 267 421 598 -23 -52 -99; 556 -16 -114 124 141 10 7 -55",
    "Ť": "3366 4 357 495 602 0 3 342; 649 4 712 268 106 1 0 68",
    "ť": "2446 -33 266 420 599 -23 -52 -100; 357 233 565 63 147 28 -21 21",
    "Ŧ": "3366 4 357 495 603 0 1 339; 510 4 652 225 46 -1 2 -2",
    "ŧ": "2439 -33 266 420 599 -23 -51 -97; 511 -130 634 225 46 1 2 1",
    "Ũ": "3336 -9 327 531 615 0 -3 200; 757 -9 704 315 109 -37 -7 -1",
    "ũ": "2626 9 198 497 445 -18 15 -99; 737 -29 556 303 109 -36 -6 3",
    "Ū": "3338 -9 327 531 615 0 1 200; 710 -9 688 320 52 0 0 0",
    "ū": "2627 9 198 495 446 -18 17 -96; 681 -30 538 306 53 0 2 0",
    "Ŭ": "3334 -9 327 531 615 0 0 198; 722 -9 693 268 98 0 -2 -20",
    "ŭ": "2623 9 197 496 445 -18 16 -99; 696 -31 546 256 97 -1 -1 -18",
    "Ů": "3335 -9 327 531 615 0 -3 199; 403 -9 712 127 129 0 3 1; 168 -9 712 52 53 0 -1 3",
    "ů": "2628 9 198 496 445 -17 16 -95; 404 -30 564 130 128 1 0 2; 166 -30 564 53 53 1 2 0",
    "Ű": "3332 -9 327 532 614 0 -2 200; 350 -39 692 123 116 35 -2 -7; 349 74 693 122 116 36 -5 -6",
    "ű": "2624 9 198 496 445 -18 15 -100; 349 53 545 122 115 37 -5 -8; 348 -59 545 122 115 38 -5 -7",
    "Ų": "3333 -9 327 531 615 0 2 199; 457 172 -105 111 134 -40 -33 -48",
    "ų": "2626 9 198 497 445 -18 15 -96; 454 172 -100 111 133 -41 -36 -51",
    "Ŵ": "4092 8 307 556 618 0 1 84; 683 8 696 290 107 -1 0 -40",
    "ŵ": "3337 -4 230 517 442 -1 17 111; 670 -7 548 278 110 0 -2 -42",
    "Ŷ": "3045 -8 345 502 602 -1 13 268; 684 -10 696 290 108 -1 1 -42",
    "ŷ": "3125 -30 176 496 600 30 -201 261; 673 3 549 279 112 0 0 -44",
    "Ÿ": "3048 -8 345 502 603 -1 17 266; 320 -98 706 101 101 -1 2 -1; 321 78 706 101 103 1 1 2",
    "Ź": "3104 -1 294 394 600 -14 -24 -43; 347 21 692 122 116 32 -2 -7",
    "ź": "2792 -5 212 387 433 -19 -38 -23; 350 12 545 122 117 44 -3 -8",
    "Ż": "3103 -1 294 396 599 -17 -22 -42; 334 -5 706 107 105 0 -2 1",
    "ż": "2795 -5 212 388 434 -19 -40 -23; 334 -14 558 106 107 -1 3 3",
    "Ž": "3109 -1 294 395 600 -14 -18 -41; 650 -5 711 267 107 3 1 67",
    "ž": "2796 -5 212 388 434 -21 -41 -26; 629 -14 564 254 107 2 0 69",
    "ſ": "1651 -1 359 243 636 49 -340 249",
    "Ḏ": "2069 -25 301 489 602 1 -138 3; 1422 13 302 304 494 2 -136 11; 660 -2 -98 296 52 -1 -2 -2",
    "ḏ": "2289 44 291 461 642 13 204 -91; 1012 -26 217 279 357 0 4 0; 662 10 -97 299 52 1 -1 1",
    "Ḻ": "2758 -51 246 472 601 -37 -256 -327; 661 -8 -98 298 52 0 3 -1",
    "ḻ": "2347 -21 274 405 630 -24 -108 -238; 659 -3 -98 296 51 0 -1 0",
    "Ṉ": "4101 -3 305 497 612 10 -31 54; 660 3 -98 297 51 0 4 0",
    "ṉ": "2878 -4 220 513 450 -14 -103 -20; 661 13 -98 297 52 0 1 0",
    "Ṝ": "2977 0 267 510 602 -11 -105 -198; 855 15 447 274 199 1 -90 3; 707 -8 688 322 52 0 -1 -2; 333 18 -97 105 106 1 3 -1",
    "ṝ": "2549 0 251 480 448 33 -123 167; 681 27 538 306 52 1 1 0; 335 21 -98 107 107 2 3 0",
    "Ṟ": "2976 0 266 510 602 -10 -99 -200; 856 15 447 272 200 1 -87 3; 659 18 -98 295 54 -1 3 1",
    "ṟ": "2550 0 251 481 448 33 -121 170; 660 21 -98 296 52 0 1 -2",
    "Ṯ": "3369 4 356 494 602 0 0 338; 658 5 -98 296 53 -1 0 4",
    "ṯ": "2450 -33 267 421 599 -23 -47 -96; 661 -24 -98 298 52 0 1 0",
    "–": "899 0 263 413 57 0 2 1",
    "—": "1075 0 263 507 56 0 1 0",
    "‘": "887 4 462 166 304 18 29 -8",
    "’": "887 -3 466 167 303 17 -26 7",
    "“": "888 115 462 167 303 18 27 -5; 887 -115 462 166 304 18 30 -6",
    "”": "888 115 465 167 305 18 -24 7; 886 -115 466 166 303 18 -29 6",
    "•": "622 0 286 198 199 0 2 0",
    "…": "368 -182 43 118 116 0 0 -2; 367 0 43 119 114 1 0 0; 368 182 43 119 115 1 -3 -1",
    "€": "3506 -15 300 426 623 0 -23 4",
}


if __name__ == "__main__":
    main()
