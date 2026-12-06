"""Decode Sans AI text by matching glyph pictures (no OCR).

Sans AI builds a new font for every document: new private codes and
slightly redrawn outlines. The letters are still the same typewriter
letters, though, so a small picture of each glyph looks almost exactly
like the same letter in a reference font.

Also reads the "social" version (no font; Cyrillic look-alike letters)
and Sans AI PDFs: they draw every letter separately in shuffled
order and add invisible decoy letters (text render mode 3). The PDF
reader keeps only visible glyphs and sorts them back into lines.

The script carries only a smudge of each letter: 6 x 8 pixels in 16
shades (48 hex digits), far too little to rebuild the font from, but
enough to tell the 76 letters apart.

        python sansai_match_decode.py page.html
        python sansai_match_decode.py document.pdf
        python sansai_match_decode.py social.txt

No other files are needed or read. Only if Sans AI ever changes its
letters, learn a new table from a text you protected yourself:

        python sansai_match_decode.py --learn protected.html original.txt new.json
        python sansai_match_decode.py page.html --ref new.json
Needs:  pip install fonttools pillow   (and pypdf for PDFs)
"""
import base64, html, io, json, re, sys

from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFilter, ImageFont

NOISE = set("\u2066\u202e\u202c\u2069\u2060\u2063\u200d\u200c\u034f\ufeff\u200b")


def picture(ch, font, size):
    """Draw a glyph on a fixed baseline, so size and position count too."""
    img = Image.new("L", (size, int(size * 1.4)), 0)
    ImageDraw.Draw(img).text((size // 2, size), ch, font=font, fill=255, anchor="ms")
    return img


def fingerprint(img):
    """Blur, shrink to FP_W x FP_H, keep 16 shades: a smudge, not a letter."""
    small = img.filter(ImageFilter.GaussianBlur(1)).resize((FP_W, FP_H), Image.BOX)
    get = getattr(small, "get_flattened_data", None) or small.getdata
    return [round(v / 17) for v in get()]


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
    # Every @font-face rule: family name -> font data
    fonts = dict(re.findall(
        r"font-family:\s*['\"]?(SansAI\w+)['\"]?\s*;\s*src:\s*url\(['\"]?data:font/\w+;base64,([A-Za-z0-9+/=]+)",
        page))
    if not fonts:
        if any(0xE000 <= ord(c) <= 0xF8FF for c in page):
            sys.exit("This is the text-only version: it needs its font to decode. "
                     "Use the HTML or PDF version of the same text.")
        return decode_social(page)

    refs = load_refs()
    tables = {}  # one decoding table per font, built when first needed

    # Each protected block names its own font in its class
    for family, block in find_blocks(page):
        if family not in fonts:
            print(f"[block uses unknown font {family}, skipped]", file=sys.stderr)
            continue
        if family not in tables:
            tables[family] = build_table(base64.b64decode(fonts[family]), refs)
        table = tables[family]
        text = unscramble(html.unescape(re.sub(r"<[^>]+>", "", block)))
        print("".join(table.get(c, c) for c in text))


REF_SIZE = 32   # size glyphs are drawn at before shrinking
FP_W, FP_H = 6, 8
REF_PATH = None  # set only by --ref


def load_refs():
    table = REFERENCE
    if REF_PATH:
        try:
            mine = json.load(open(REF_PATH, encoding="utf-8"))
        except (OSError, ValueError) as e:
            sys.exit(f"Can't read {REF_PATH}: {e}")
        if not (isinstance(mine, dict) and mine and all(
                isinstance(v, str) and len(v) == FP_W * FP_H
                and all(c in "0123456789abcdef" for c in v) for v in mine.values())):
            sys.exit(f"{REF_PATH} is not a table made by --learn.")
        table = mine
    return {ch: [int(c, 16) for c in hexes] for ch, hexes in table.items()}


# "Social" version: Cyrillic look-alikes -> Latin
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
    text = re.sub("\u2066\u202e(.*?)\u202c\u2069", lambda m: m.group(1)[::-1], text, flags=re.S)
    return "".join(c for c in text if c not in NOISE)


def learn(protected, original, out_path):
    """Line up a protected file with its original text: each private
    code then has a known letter. Save a picture of every letter."""
    page = open(protected, encoding="utf-8").read()
    fonts = dict(re.findall(
        r"font-family:\s*['\"]?(SansAI\w+)['\"]?\s*;\s*src:\s*url\(['\"]?data:font/\w+;base64,([A-Za-z0-9+/=]+)",
        page))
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
    font_bytes = base64.b64decode(fonts[family])
    font = ImageFont.truetype(io.BytesIO(font_bytes), REF_SIZE)
    total = sum(1 for c in TTFont(io.BytesIO(font_bytes)).getBestCmap() if 0xE000 <= c <= 0xF8FF)
    ref = {letter: "".join("%x" % v for v in fingerprint(picture(code, font, REF_SIZE)))
           for code, letter in pairs.items()}
    with open(out_path, "w", encoding="utf-8") as out:
        json.dump(ref, out, ensure_ascii=False)
    print(f"Learned {len(ref)} of {total} letters -> {out_path}")
    if len(ref) < total:
        missing = total - len(ref)
        print(f"{missing} letters never appeared in your text; use a text with "
              "a-z, A-Z, 0-9 and . , ; : ! ? ' \" ‘ ’ “ ” - — to learn them all.")


def decode_pdf(path):
    try:
        from pypdf import PdfReader
        from pypdf.generic import ContentStream
    except ImportError:
        sys.exit("PDF support needs pypdf: pip install pypdf")
    from fontTools.ttLib import newTable
    from fontTools.ttLib.tables._c_m_a_p import cmap_format_4

    reader = PdfReader(path)
    refs = load_refs()
    for pageno, pdf_page in enumerate(reader.pages):
        # 1. Per font: code in the PDF -> letter
        decoders = {}
        for name, fobj in pdf_page["/Resources"]["/Font"].items():
            f = fobj.get_object()
            if f.get("/Subtype") == "/Type0" and "SansAI" in f["/BaseFont"]:
                desc = f["/DescendantFonts"][0].get_object()["/FontDescriptor"].get_object()
                font = TTFont(io.BytesIO(desc["/FontFile2"].get_object().get_data()))
                # The font has no character map; the PDF's ToUnicode map
                # links glyph number -> private code. Put it back in.
                tu = f["/ToUnicode"].get_object().get_data().decode("latin-1")
                order = font.getGlyphOrder()
                gid_to_pua = {int(g, 16): int(u, 16)
                              for g, u in re.findall(r"<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]{4})>", tu)}
                sub = cmap_format_4(4)
                sub.platformID, sub.platEncID, sub.language = 3, 1, 0
                sub.cmap = {pua: order[g] for g, pua in gid_to_pua.items()}
                cmap = newTable("cmap"); cmap.tableVersion = 0; cmap.tables = [sub]
                font["cmap"] = cmap
                buf = io.BytesIO(); font.save(buf)
                table = build_table(buf.getvalue(), refs)
                gid_letter = {g: table.get(chr(p), "?") for g, p in gid_to_pua.items()}  # (?) unknown
                decoders[name] = ("cid", gid_letter)
            else:
                decoders[name] = ("plain", None)  # e.g. Courier for uncovered characters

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
            elif op == b"Tj" and mode not in (3, 7):  # 3/7 = invisible decoys
                data = operands[0]
                data = data.original_bytes if hasattr(data, "original_bytes") else bytes(data)
                kind, gl = decoders.get(font, ("plain", None))
                if kind == "cid":
                    text = "".join(gl.get(int.from_bytes(data[i:i + 2], "big"), "?")
                                   for i in range(0, len(data), 2))
                else:
                    text = data.decode("latin-1")
                glyphs.append((tm[5], tm[4], text, 0.6 * size * tm[0]))

        # 3. Sort back into lines and words
        print_lines(glyphs, size)


def print_lines(glyphs, size):
    lines = []
    for y, x, text, w in sorted(glyphs, key=lambda g: (-g[0], g[1])):
        if lines and abs(lines[-1][0] - y) < size * 0.3:
            lines[-1][1].append((x, text, w))
        else:
            lines.append([y, [(x, text, w)]])
    gaps = sorted(lines[i][0] - lines[i + 1][0] for i in range(len(lines) - 1))
    step = gaps[len(gaps) // 4] if gaps else size  # normal line spacing
    prev_y = None
    for y, items in lines:
        if prev_y is not None and prev_y - y > step * 1.6:
            print()  # paragraph break
        out, end = "", None
        for x, text, w in sorted(items):
            if end is not None and x - end > w * 0.5:
                out += " "
            out += text
            end = x + w
        print(out)
        prev_y = y


def find_blocks(page):
    """Yield (font family, inner HTML) for each Sans AI block.
    Counts <div> nesting so a block can contain other divs."""
    for m in re.finditer(r'<(\w+)[^>]*class="[^"]*\b(SansAI\w+)[^"]*"[^>]*>', page):
        tag, family, start = m.group(1), m.group(2), m.end()
        depth, pos = 1, start
        for t in re.finditer(rf"<(/?){tag}\b[^>]*>", page[start:]):
            depth += -1 if t.group(1) else 1
            if depth == 0:
                yield family, page[start:start + t.start()]
                break


def build_table(font_bytes, refs):
    """Match every hidden glyph of one font to a reference letter."""
    font = ImageFont.truetype(io.BytesIO(font_bytes), REF_SIZE)
    codes = [chr(c) for c in TTFont(io.BytesIO(font_bytes)).getBestCmap() if 0xE000 <= c <= 0xF8FF]
    pairs = []
    for ch in codes:
        pic = fingerprint(picture(ch, font, REF_SIZE))
        for letter, rp in refs.items():
            pairs.append((sum(abs(a - b) for a, b in zip(pic, rp)), ch, letter))
    # Each letter appears once per font, so hand out the closest pairs
    # first and never use a letter twice (fixes b/h-type mix-ups)
    table, used = {}, set()
    for _, ch, letter in sorted(pairs):
        if ch not in table and letter not in used:
            table[ch] = letter
            used.add(letter)
    return table


# Letter smudges: 6 x 8 pixels, one hex digit (16 shades) per pixel,
# row by row. Order: a-z, A-Z, 0-9, punctuation.
REFERENCE = {
    "a": "000000000000000000016600025710036830001000000000",
    "b": "000000000000051000046600042420046610000000000000",
    "c": "000000000000000000016710031210016610000000000000",
    "d": "000000000000001610026910041510025820000000000000",
    "e": "000000000000000000016610045510016510000000000000",
    "f": "000000000000004540019310005000017300000000000000",
    "g": "000000000000001000026840035500047620035520000000",
    "h": "000000000000032000027610023320045540000000000000",
    "i": "000000000000005300016200003300017610000000000000",
    "j": "000000000000001600004500000500021500025300000000",
    "k": "000000000000042000023720028500045620000000000000",
    "l": "000000000000016200003300003300016610000000000000",
    "m": "000000000000000000057730044440044440000000000000",
    "n": "000000000000000000036610023320034440000000000000",
    "o": "000000000000000000026500041320026610001000000000",
    "p": "000000000000000000037610024230028610035000000000",
    "q": "000000000000000000016820041420026820000530000000",
    "r": "000000000000000000027640006120028200000000000000",
    "s": "000000000000000000016710015510027610000000000000",
    "t": "000000000000003000048400015100006500000000000000",
    "u": "000000000000000000041510041510026720000000000000",
    "v": "000000000000000000034520005500005400000000000000",
    "w": "000000000000000000052430037810016700000000000000",
    "x": "000000000000000000026720006500035620000000000000",
    "y": "000000000000000000034520005500015400045100000000",
    "z": "000000000000000000036700014300027620000000000000",
    "A": "000000000000005300005500017700043520000000000000",
    "B": "000000000000036510025620024330047520000000000000",
    "C": "000000000000015620041210041110026600000000000000",
    "D": "000000000000036510023230023230047500000000000000",
    "E": "000000000000036520025400025410047630000000000000",
    "F": "000000000000045520025420025300045000000000000000",
    "G": "000000000000015610041210041620026810001000000000",
    "H": "000000000000034520025610024610044620000000000000",
    "I": "000000000000016510003300003300016610000000000000",
    "J": "000000000000003720000500021500036500001000000000",
    "K": "000000000000034620027300026500044630000000000000",
    "L": "000000000000035000023000023120046620000000000000",
    "M": "000000000000044440046740045540052350000000000000",
    "N": "000000000000034430028420024720044620000000000000",
    "O": "000000000000025510040230040230025610000000000000",
    "P": "000000000000026510016430016200027100000000000000",
    "Q": "000000000000015510040230044330027920000420000000",
    "R": "000000000000036510025530025610045240000000000000",
    "S": "000000000000015620015210011420046620000000000000",
    "T": "000000000000036630043340003300006600000000000000",
    "U": "000000000000042520041410041510026600000000000000",
    "V": "000000000000043430014410005500005400000000000000",
    "W": "000000000000041240034430028820016610000000000000",
    "X": "000000000000034610006400006400044620000000000000",
    "Y": "000000000000043620016500005200017400000000000000",
    "Z": "000000000000025610012500005110027620000000000000",
    "0": "000000000000015400032320041320016600000000000000",
    "1": "000000000000015100004200003200027610000000000000",
    "2": "000000000000015500011410015300036510000000000000",
    "3": "000000000000014400000510003710000420015400000000",
    "4": "000000000000002000005400014500046910000300000000",
    "5": "000000000000014400033200024520000510014200000000",
    "6": "000000001310015200047400042420026610000000000000",
    "7": "000000000000025510021510002300005100003000000000",
    "8": "000000004300024510018700032320026610000000000000",
    "9": "000000000000015400042320025720001510015200000000",
    ".": "000000000000000000000000001100006400000000000000",
    ",": "000000000000000000000000001100006600003200000000",
    ";": "000000000000000000006400002200006600003100000000",
    ":": "000000000000000000006400002100006400000000000000",
    "!": "000000000000002200003300003200005500000000000000",
    "?": "000000000000015500002600004100007400000000000000",
    "'": "000000000000004300003200000000000000000000000000",
    "\"": "000000000000016600015500000000000000000000000000",
    "‘": "000000000000003200007400000000000000000000000000",
    "’": "000000000000006500004300000000000000000000000000",
    "“": "000000000000014410038a20000100000000000000000000",
    "”": "000000000000028820015510000000000000000000000000",
    "-": "000000000000000000000000004300000000000000000000",
    "—": "000000000000000000000000024420000000000000000000",
}

if __name__ == "__main__":
    main()
