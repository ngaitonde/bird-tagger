# bird-tagger

Upload a picture. Claude finds the birds it can recognise, outlines each one on the photo,
and suggests species tags for it (e.g. "Painted Stork"), each with a **high / medium / low**
confidence, ranked high to low. Birds too far away or too small to identify are left out.
Choose which outlined birds to tag or ignore, tick the tags you want and press **Save**:
nothing is applied automatically. Recent uploads can be deleted one by one or all at once.

## Where tags are saved

Tags go into the standard keyword fields that photo software reads (Lightroom, Bridge,
digiKam, darktable, Photo Mechanic, …):

- **XMP `dc:subject`**, embedded in the file, for every format that can hold XMP (JPEG, PNG,
  HEIC, AVIF, WebP, TIFF, GIF, JPEG XL, PSD, DNG and camera RAW files…)
- **IPTC `Keywords`** as well, for formats that carry IPTC (JPEG, TIFF, PSD, DNG)
- an **XMP sidecar** (`photo.xmp` next to `photo.bmp`) for formats that can't hold metadata
  (BMP, ICO, TGA, SVG…)

Keywords already in the file are kept.

Several birds of one species together are found as one group with a count you can change
(e.g. 10 Wood Sandpipers). The keyword stays plain (`Wood Sandpiper`); the count goes in
the caption (XMP `dc:description`, plus IPTC `Caption-Abstract`) as one line,
`Birds: 10 Wood Sandpiper`. Any other caption text is kept.

Each species tag gets a short **eBird ↗** link to its species page (e.g. Baya Weaver →
https://ebird.org/species/baywea1). Names are matched against eBird's public taxonomy,
which the server downloads once and caches on the data volume (`ebird_taxonomy.csv`,
refreshed monthly). Every name it resolves is added to `ebird_species.json` there, a small
name → species-code database that grows as you tag.

## Opening links and Nextcloud folders

Paste a link to open it:

- **Any web image**: tags are saved to a copy you can download.
- **Nextcloud, signed in**: a file or folder link from the Files app (`/apps/files/?dir=…`,
  `/apps/files/files/<id>`, `/f/<id>` or a WebDAV address). Folders open as a carousel
  (arrows, ← → keys, or swipe). Saving writes the tags into the file in Nextcloud (the
  previous version stays in Nextcloud's version history). If someone changed the file in the
  meantime, nothing is overwritten: the newer version is loaded so you can save again.
- **Nextcloud public share links** (`/s/<token>`), no sign-in needed. Read-only shares get
  a downloadable tagged copy instead.

**Opening links and Nextcloud sign-in are switched off for now** (sign-in isn't working yet
with Google). Set `NEXTCLOUD_LOGIN=1` in the environment to turn both back on. While they're
off, the app only takes uploaded pictures.

"Connect" uses Nextcloud's Login Flow v2: you sign in on your Nextcloud's own page (Google
sign-in works as usual) and approve access; the app receives an app password, which
"Disconnect" revokes. Your Nextcloud must be reachable from the internet.

If Nextcloud asks for a password at "Grant access": it does so when you signed in more than
30 minutes ago. Accounts that sign in with Google through the Social Login app have no password
they know, so sign out of Nextcloud, sign in with Google again and reconnect. (Nextcloud
servers using the OpenID Connect app, user_oidc, skip this check.)

Each browser has its own session (`__Host-session` cookie): pictures and Nextcloud access are
private to it. Pictures are analysed by Claude when you first view them; results are kept. Download the tagged file from the page.

## Running

Press **Run** in Loop (or `docker compose up --build`). The server needs an Anthropic API key
in `ANTHROPIC_API_KEY`. `CLAUDE_MODEL` overrides the model (default `claude-opus-5-5`).
Uploaded images are kept in the `images` volume.
