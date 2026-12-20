# bird-tagger

Upload a picture. Claude checks it for birds and suggests tags (species, group, behaviour),
each with a **high / medium / low** confidence, ranked high to low. Nothing is applied
automatically: tick the tags you want and press **Save**.

## Where tags are saved

Tags go into the standard keyword fields that photo software reads (Lightroom, Bridge,
digiKam, darktable, Photo Mechanic, …):

- **XMP `dc:subject`**, embedded in the file, for every format that can hold XMP (JPEG, PNG,
  HEIC, AVIF, WebP, TIFF, GIF, JPEG XL, PSD, DNG and camera RAW files…)
- **IPTC `Keywords`** as well, for formats that carry IPTC (JPEG, TIFF, PSD, DNG)
- an **XMP sidecar** (`photo.xmp` next to `photo.bmp`) for formats that can't hold metadata
  (BMP, ICO, TGA, SVG…)

Keywords already in the file are kept. Download the tagged file from the page.

## Running

Press **Run** in Loop (or `docker compose up --build`). The server needs an Anthropic API key
in `ANTHROPIC_API_KEY`. `CLAUDE_MODEL` overrides the model (default `claude-opus-5-5`).
Uploaded images are kept in the `images` volume.
