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

Look at the photo and decide whether any birds are visible (real birds, including
distant, partly hidden, blurry or silhouetted ones; not drawings, toys or decoys
unless that is clearly what the photo is about).

If there are birds, suggest keyword tags for the birds, the kind of tags a
photographer would put in Lightroom's keyword field:
- the species by common name (e.g. "American Robin"), when you can tell
- broader groups it belongs to (e.g. "thrush", "songbird", "raptor", "waterfowl")
- notable features of the bird(s) in this photo: sex or age when visible
  ("male", "juvenile"), plumage ("breeding plumage"), behaviour ("in flight",
  "feeding", "perched"), and "flock" when there are many
Always include the plain tag "bird". If several species are present, give tags
for each. Do not tag things that are not about the birds (sky, trees, people).

Give each tag a confidence:
- high: clearly visible and you are sure
- medium: likely, but a look-alike or the image quality leaves real doubt
- low: a plausible guess worth showing the user, but they should check it
Offer alternative species for uncertain IDs as separate lower-confidence tags
rather than leaving them out. Use short tags in Title Case for species names
and lower case for everything else. Keep each reason to one short sentence.

If there are no birds, return birds_detected false and no tags."""

SCHEMA = {
    "type": "object",
    "properties": {
        "birds_detected": {"type": "boolean"},
        "bird_count": {
            "type": "integer",
            "description": "Best estimate of the number of birds visible; 0 if none.",
        },
        "summary": {
            "type": "string",
            "description": "One sentence describing the birds seen, or why none were found.",
        },
        "tags": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "tag": {"type": "string"},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "reason": {"type": "string"},
                },
                "required": ["tag", "confidence", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["birds_detected", "bird_count", "summary", "tags"],
    "additionalProperties": False,
}


class DetectionError(Exception):
    pass


def detect_birds(jpeg: bytes) -> dict:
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
                        {"type": "text", "text": "Are there birds in this photo? Suggest tags."},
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
    result = json.loads(text)

    # De-duplicate (case-insensitive, keep the most confident) and rank high -> low,
    # keeping Claude's own order within each confidence level.
    best: dict[str, dict] = {}
    for i, t in enumerate(result["tags"]):
        t["tag"] = t["tag"].strip()
        if not t["tag"]:
            continue
        key = t["tag"].lower()
        t["_order"] = i
        if key not in best or CONFIDENCE_RANK[t["confidence"]] < CONFIDENCE_RANK[best[key]["confidence"]]:
            best[key] = t
    tags = sorted(best.values(), key=lambda t: (CONFIDENCE_RANK[t["confidence"]], t["_order"]))
    for t in tags:
        del t["_order"]
    result["tags"] = tags
    return result
