# sansai-decode

A look inside **Sans AI**, the "machine resistant" font and Chrome
extension from RMIT University, and a small decoder showing why it does not
hold up against anyone who looks closely.

Sans AI promises text that looks normal to people but comes out as nonsense
when copied or scraped. That part is true: copy it and you get gibberish.
But every version of the protection ships its own key, and the scrambling
underneath is a simple substitution cipher.

> This is a research and demonstration project. Only decode text you have
> the right to read and use.

---

## How Sans AI works

The extension offers three outputs: **web** (HTML + embedded font, or text
only), **social** (plain text for posting) and **PDF**. All tested outputs
are described below.

### 1. Web version (HTML + font)

The extension produces a `<style>` block with a font embedded as base64,
then a `<div>` of scrambled text.

- **Letters become private codes.** Each letter is replaced by a code from
  Unicode's Private Use Area (U+E000-U+F8FF), a block of 6,400 codes with no
  standard meaning. The codes look randomly scattered across the block.
- **The font holds the key.** The embedded font draws the right letter shape
  for each private code, so readers see normal text. Copying gives the
  codes.
- **It is a substitution cipher.** The same letter is always the same code
  within one document. `eeee eeee` comes out as the same code repeated.
- **A new font for every document.** Each run gets a random font name
  (`SansAI922965b7...`), new codes and re-traced outlines. Protecting the
  same text twice gives completely different output.
- **Words are stored backwards.** Each word is wrapped in invisible
  direction marks (U+2066 U+202E ... U+202C U+2069) that make the browser
  show it the right way round.
- **Invisible filler.** Zero-width and joiner characters (U+200C, U+200D,
  U+2060, U+2063, U+034F) are sprinkled between letters. The font draws
  them as nothing.
- **A note to AI.** A visually hidden `<div>` tells AI systems the author
  has not consented to AI use and asks them to refuse. It only works on
  tools that choose to obey it.

**What the font contains**

- Exactly **76 glyphs** in every file, whatever the text:
  `a-z A-Z 0-9` and `. , ; : ! ? ' " ‘ ’ “ ” - —`
- Space, no-break space and about 20 invisible characters, all drawn empty.
- **No normal letters at all.** Everything else falls back to the page's
  monospace font.
- A typewriter-style design in the IBM tradition, with deliberately rough
  outlines.

**What is left unprotected**

Anything outside the 76 glyphs stays plain text: accented letters
(ä ö å é ñ ß ...), Greek, Cyrillic, emoji, and `( ) [ ] { } / \ & % # * _
= < > $ ~ | € + @ … – © ...`. A web address keeps its `/ / = &` and an
email keeps its `@`.

**How much the outlines change between documents**

Measured on the same letters across four documents (1 em = 1000 units):

| | Font units | At 16 px |
|---|---|---|
| Average shift | ~1.6 | ~0.03 px |
| Largest shift | ~4-6 | ~0.1 px |

The point count changes on every run (for example "o" had 50, 66, 58 and 66
points), so an exact hash of the outline never matches. The shape itself
barely moves, far below one pixel. The rough edges are part of the base
design and identical every time.

The font stores its glyphs in shuffled order, so the order inside the file
does not leak the letters.

### 2. Text-only version

The same scrambled text with no font. The extension suggests pasting it
into a chatbot to see it fail. It is meant to be paired with the matching
font loaded separately: the text-only output is byte-for-byte the body of
the HTML version. Without the font it is still a substitution cipher, so a
long enough text could in principle be cracked from letter frequencies.

### 3. Social version

Meant for places where you cannot load a font. Much weaker:

- Some Latin letters are swapped for **Cyrillic look-alikes**: а е о с р ѕ і
  ј у х and А В Е Н І Ј К М О Р С Т Ѕ Х Ѵ. Many letters (b d g h k l m n t
  ...) stay Latin.
- The same backwards-words trick and invisible filler.

Undoing look-alike letters is a standard text clean-up step.

### 4. PDF version

The most elaborate, but it falls the same way:

- **No character map in the font.** The embedded TrueType font has glyph
  shapes only. A separate ToUnicode table in the PDF maps each glyph to a
  private code, so copying again gives private codes.
- **Every glyph placed separately, in random order.** The test page had
  3,125 glyph placements and no words or lines in the file.
- **Invisible decoys.** About 1,400 of those placements use text render
  mode 3 ("draw nothing"). Readers never see them, but copy-paste picks
  them up, giving text like `Dide yopu kon3opwW`.
- **Width jitter.** Each glyph is horizontally squeezed by a random 67-78%.
- **Courier fallback** for characters outside the 76, drawn as plain text.

(Tip: importing your own PDF from the extension's toolbar popup can fail
because the popup closes when the file picker opens, at least on Linux.
Opening the popup page in a normal tab, as
`chrome-extension://<extension id>/<popup file>`, works fine.)

---

## How the decoder works

`sansai_match_decode.py` is one file. It detects the format automatically:

| Input | What happens |
|---|---|
| PDF | Rebuild the font's character map from ToUnicode, match shapes, drop invisible glyphs, sort the rest back into lines and words by position |
| HTML with font | Each block is decoded with its own font |
| Private codes, no font | Explains that the text-only version needs its font |
| Neither | Social mode: undo look-alikes, reversed words and filler |

**Shape matching.** Each hidden glyph is drawn at 32 px on a fixed
baseline, blurred slightly, and shrunk to a **6 x 8 pixel, 16-shade
smudge**. It is compared with a built-in table of smudges for the 76
letters. Since every font has each letter exactly once, letters are assigned
one-to-one, closest pairs first, which also fixes look-alike mix-ups such as
b/h.

**No font data inside.** The built-in table is just those smudges, 48 hex
digits per letter: far too little to rebuild a font from, but enough to
tell the letters apart. Shrinking further shows where the limit is:

| Smudge size | Wrong letters per document |
|---|---|
| 8 x 11, black/white | 39-50 |
| **6 x 8, 16 shades (used)** | **0** |
| 5 x 7, 16 shades | 0 |
| 4 x 6, 16 shades | 0-9 |

### Other approaches we tried

| Approach | Result |
|---|---|
| Exact hash of glyph outlines | Works within one file, fails across files (outlines are re-traced) |
| OCR (Tesseract) of each glyph | Works, ~35 s, needs blur tricks and case fixes; one `!` read as `?` |
| Matching against free fonts | Best (Courier 10 Pitch) got 4-8 letters wrong per document |
| **Smudge matching** | **0 errors, under a second** |

---

## Usage

```
pip install fonttools pillow      # add pypdf for PDFs

python3 sansai_match_decode.py page.html
python3 sansai_match_decode.py document.pdf
python3 sansai_match_decode.py social.txt
```

The script reads no files other than its input. If Sans AI ever changes its
letter shapes, learn a new table from a text you protected yourself:

```
python3 sansai_match_decode.py --learn protected.html original.txt new.json
python3 sansai_match_decode.py page.html --ref new.json
```

## Results

Across all test files (HTML, PDF and social, several runs of the same text,
a 36-line test with every covered character, look-alike pairs, other
languages and long paragraphs): **0 wrong characters**.

## Limitations

- Tested on output from one version of the extension. A change to the
  letter shapes would need `--learn`.
- The social mode's rule for leaving real Cyrillic alone is a rule of
  thumb and could slip on mixed words.
- Pages with several protected blocks are supported, but only tested on a
  constructed example.

## Takeaway

Sans AI raises the cost of scraping only for bots that take the raw text and
never look at the font. Anything a human can read has to carry its own
key, and here the key is easy to use. Meanwhile, copy-paste, search,
translation and likely screen readers break for ordinary readers.

## License

[CC0 1.0](LICENSE): public domain. Use it for anything, no attribution
needed. This covers only this project's own code and text; Sans AI and its
font belong to their makers.
