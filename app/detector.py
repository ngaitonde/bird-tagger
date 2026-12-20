"""Ask Claude whether a picture contains birds and which tags would describe them."""

from __future__ import annotations

import base64
import json
import os

import anthropic

MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
CONFIDENCE_RANK = {"high": 0, "medium": 1, "low": 2}

_client: anthropic.Anthropic | None = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY
    return _client


SYSTEM = """You are an expert birder helping someone tag their photos.

Find the birds in the photo that you can recognise: real birds (not drawings,
toys or decoys unless that is clearly what the photo is about) that are large and
clear enough for you to suggest at least one candidate species. Leave out birds
that are too far away, too small, too blurred or too hidden to identify: do not
list them, count them or mention them in the summary.

For each recognised bird, give a tight bounding box around the whole bird (wings
and tail included) in pixel coordinates of the image, with the origin at the top
left. A bird and its reflection are one bird: box the bird itself, not the
reflection. Give each entry a count of the birds it covers: 1 for a single bird.

Several birds of the same species together (a flock, a group feeding on a
mudflat, a row on a wire) are one entry: set count to how many birds of it you
can see and give one box enclosing the whole group. Use a separate entry for a
bird of that species well apart from the group, and for any bird you identify
differently.

For each bird, suggest tags naming its type only: the species by its common
English name in Title Case (e.g. "American Robin", "Painted Stork"). Add
alternative species for uncertain IDs as separate lower-confidence tags rather
than leaving them out. Do not suggest any other kind of tag: no generic or group
words ("bird", "stork", "wading bird", "songbird", "raptor"), no age, sex or
plumage ("adult", "male", "juvenile"), no behaviour or pose ("in flight", "wings
spread", "taking off"), and nothing about the scene ("reflection", "water").
Only when a bird you can see clearly still can't be narrowed down to any
candidate species, suggest the most specific type you can tell, such as "Gull"
or "Heron", at low confidence.

Give each tag a confidence:
- high: the identifying features are clearly visible and you are sure
- medium: likely, but a look-alike or the image quality leaves real doubt
- low: a plausible candidate worth showing the user, but they should check it
Keep each reason to one short sentence naming the features that support it.

The summary is a short phrase of at most 8 words naming the recognised birds,
e.g. "Two Grey-headed Swamphens in shallow water". Nothing about the photo itself
(orientation, quality, lighting). If there are no recognisable birds, return an
empty birds list."""

TAG = {
    "type": "object",
    "properties": {
        "tag": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reason": {"type": "string"},
    },
    "required": ["tag", "confidence", "reason"],
    "additionalProperties": False,
}

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "birds": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "label": {
                        "type": "string",
                        "description": "A few words locating the bird, e.g. 'foreground, left'.",
                    },
                    "count": {
                        "type": "integer",
                        "description": "How many birds this entry covers: 1, or the size of a same-species group.",
                    },
                    "x_min": {"type": "integer"},
                    "y_min": {"type": "integer"},
                    "x_max": {"type": "integer"},
                    "y_max": {"type": "integer"},
                    "tags": {"type": "array", "items": TAG},
                },
                "required": ["label", "count", "x_min", "y_min", "x_max", "y_max", "tags"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "birds"],
    "additionalProperties": False,
}


class DetectionError(Exception):
    pass


def detect_birds(jpeg: bytes, width: int, height: int) -> dict:
    """`width` x `height` is the JPEG's size, sized so that Claude doesn't resize it."""
    if not os.environ.get("ANTHROPIC_API_KEY") and not os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        raise DetectionError(
            "No Anthropic API key is configured on the server (set ANTHROPIC_API_KEY)."
        )
    try:
        response = client().beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # retry on a fallback model if a safety classifier declines
            thinking={"type": "adaptive"},
            output_config={
                "effort": "high",  # species ID is detail work
                "format": {"type": "json_schema", "schema": SCHEMA},
            },
            system=SYSTEM,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/jpeg",
                                "data": base64.standard_b64encode(jpeg).decode(),
                            },
                        },
                        {
                            "type": "text",
                            "text": f"This image is {width}x{height} pixels. Which birds can you "
                            "recognise? Give each bird, or group of same-species birds, a bounding box in "
                            "pixels, a count and species tags.",
                        },
                    ],
                }
            ],
        )
    except anthropic.AuthenticationError as e:
        raise DetectionError(
            "The server's Anthropic API key is missing or invalid (set ANTHROPIC_API_KEY)."
        ) from e
    except anthropic.RateLimitError as e:
        raise DetectionError("Rate limited by the Claude API. Try again in a minute.") from e
    except anthropic.APIStatusError as e:
        raise DetectionError(f"Claude API error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise DetectionError("Could not reach the Claude API.") from e

    if response.stop_reason == "refusal":
        raise DetectionError("Claude declined to analyse this image.")
    if response.stop_reason == "max_tokens":
        raise DetectionError("Claude's answer was cut off. Try again.")

    text = next((b.text for b in response.content if b.type == "text"), None)
    if not text:
        raise DetectionError("Claude returned no answer.")
    return clean_result(json.loads(text), width, height)


def _rank_tags(raw: list[dict]) -> list[dict]:
    """De-duplicate (case-insensitive, keep the most confident) and rank high -> low,
    keeping Claude's own order within each confidence level."""
    best: dict[str, tuple[int, dict]] = {}
    for i, t in enumerate(raw):
        tag = " ".join(str(t.get("tag", "")).split())
        conf = t.get("confidence")
        if not tag or conf not in CONFIDENCE_RANK:
            continue
        item = {"tag": tag, "confidence": conf, "reason": str(t.get("reason", "")).strip()}
        key = tag.lower()
        if key not in best or CONFIDENCE_RANK[conf] < CONFIDENCE_RANK[best[key][1]["confidence"]]:
            best[key] = (best[key][0] if key in best else i, item)
    ranked = sorted(best.values(), key=lambda p: (CONFIDENCE_RANK[p[1]["confidence"]], p[0]))
    return [item for _, item in ranked]


def clean_result(result: dict, width: int, height: int) -> dict:
    """Validate Claude's boxes, store them as fractions of the image (so the page can
    draw them at any display size) and rank each bird's tags."""
    birds = []
    for b in result.get("birds", []):
        x0, x1 = sorted((min(max(b["x_min"], 0), width), min(max(b["x_max"], 0), width)))
        y0, y1 = sorted((min(max(b["y_min"], 0), height), min(max(b["y_max"], 0), height)))
        tags = _rank_tags(b.get("tags", []))
        if x1 - x0 < 2 or y1 - y0 < 2 or not tags:
            continue
        try:
            count = min(max(int(b.get("count", 1)), 1), 9999)
        except (TypeError, ValueError):
            count = 1
        birds.append({
            "label": b.get("label", "").strip(),
            "count": count,
            "box": {"x": x0 / width, "y": y0 / height, "w": (x1 - x0) / width, "h": (y1 - y0) / height},
            "tags": tags,
        })
    # Most confident identification first.
    birds.sort(key=lambda b: CONFIDENCE_RANK[b["tags"][0]["confidence"]])
    for i, b in enumerate(birds, 1):
        b["id"] = i
    return {"summary": result.get("summary", "").strip(), "birds": birds}
