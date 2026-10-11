"""Local Stable Diffusion Forge (WebUI) client for one image per brief item.

Forge lives outside this repo at FORGE_BAT (default
D:\\stable-diffusion-webui-forge\\webui-user.bat). This module only calls the
local API. A down server or a failed image never raises — callers get None /
a warning string and still write the docx.
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

FORGE_URL = (os.getenv("FORGE_URL") or "http://127.0.0.1:7860").strip().rstrip("/")
DEFAULT_FORGE_BAT = r"D:\stable-diffusion-webui-forge\webui-user.bat"
FORGE_BAT = (os.getenv("FORGE_BAT") or DEFAULT_FORGE_BAT).strip()
FORGE_WAIT_SECONDS = int(os.getenv("FORGE_WAIT_SECONDS") or "180")
FORGE_IMAGE_TIMEOUT = int(os.getenv("FORGE_IMAGE_TIMEOUT") or "180")
# Substring matched against the Forge model list. The file must already be in
# models\Stable-diffusion. A 1.5 DreamShaper is preferred over an XL build
# because the brief images are 512×512 on a 4GB card.
FORGE_CHECKPOINT = (os.getenv("FORGE_CHECKPOINT") or "dreamshaper").strip()

# One look per source section. Suffixes go straight onto the stock-photo prompt.
# model is a substring of the Forge checkpoint list (1.5, not XL).
STYLES: dict[str, dict[str, str]] = {
    "editorial": {
        "suffix": (
            "editorial news photograph, muted color grading, overcast light, "
            "shallow depth of field, 35mm, documentary style, no text, no faces"
        ),
        "model": "realistic",
    },
    "dusk": {
        "suffix": (
            "cinematic wide shot, dusk, dramatic sky, teal and orange grade, "
            "atmospheric haze, high contrast, film still, no text, no people"
        ),
        "model": "realistic",
    },
    "war_room": {
        "suffix": (
            "top-down still life on a dark desk, unmarked map, brass compass, "
            "chess pieces, dramatic side light, moody, shallow focus, no text"
        ),
        "model": "dreamshaper",
    },
    "vector": {
        "suffix": (
            "flat vector illustration, minimal, limited palette navy and amber, "
            "geometric shapes, isometric, clean background, no text"
        ),
        "model": "dreamshaper",
        "negative_extra": "photo, realistic",
    },
    "duotone": {
        "suffix": (
            "duotone print, deep blue and red, halftone texture, bold silhouette, "
            "poster art, high contrast, no text"
        ),
        "model": "dreamshaper",
    },
    "architectural": {
        "suffix": (
            "architectural photograph, government building facade, symmetrical, "
            "golden hour, low angle, clean sky, no people, no text"
        ),
        "model": "realistic",
    },
    "archival": {
        "suffix": (
            "vintage archival photograph, sepia toned, film grain, faded, "
            "1970s press photo look, no text, no faces"
        ),
        "model": "realistic",
    },
    "data": {
        "suffix": (
            "abstract financial visualization, glowing lines and particles, "
            "dark background, blue and gold, depth of field, no text, no numbers"
        ),
        "model": "dreamshaper",
    },
}
STYLE_SUFFIX = STYLES["editorial"]["suffix"]
_PROTEST_RE = re.compile(
    r"\b(?:protest|protests|protesting|standoff|demonstration|rally|vote chori)\b",
    re.I,
)
# Faces are blocked first, at high weight. The Realistic Vision list follows.
# Outer brackets from that list are not sent: Forge treats [ ... ] as a down-weight.
_NO_FACES = (
    "(person:1.5), (people:1.5), (human:1.5), (humans:1.5), (face:1.6), "
    "(faces:1.6), (portrait:1.5), (headshot:1.5), (man:1.4), (woman:1.4), "
    "(child:1.4), (crowd:1.4), (celebrity:1.4), (body:1.4), (skin:1.3), "
    "(eyes:1.3), (hands:1.3), "
)
# Lettering is blocked at high weight. Forge draws garbled captions, signs,
# and scripts when "text" is only a plain negative token.
_NO_LETTERING = (
    "(text:1.7), (letters:1.7), (lettering:1.7), (letter:1.6), (word:1.6), "
    "(words:1.6), (writing:1.7), (script:1.7), (scripts:1.7), (typography:1.6), "
    "(caption:1.6), (captions:1.6), (subtitle:1.6), (subtitles:1.6), "
    "(signage:1.6), (sign:1.5), (logo:1.5), (logos:1.5), (watermark:1.5), "
    "(label:1.5), (labels:1.5), (numbers:1.4), (digits:1.4), (handwriting:1.6), "
    "(calligraphy:1.6), (alphabet:1.6), (glyph:1.5), (glyphs:1.5), (font:1.5), "
    "(inscription:1.5), (graffiti:1.4), (characters:1.5), (latin letters:1.5), "
    "(arabic:1.4), (chinese:1.4), (devanagari:1.4), (cyrillic:1.4), "
)
# Appended to every positive prompt so the subject is not asked to letter a surface.
NO_LETTERING_TAIL = (
    "unmarked surfaces, no letters, no writing, no script, no signage, no logos, no captions"
)
NEGATIVE_PROMPT = _NO_FACES + _NO_LETTERING + (
    "(deformed iris, deformed pupils, semi-realistic, cgi, 3d, render, sketch, "
    "cartoon, drawing, anime:1.4), text, close up, cropped, out of frame, "
    "worst quality, low quality, jpeg artifacts, ugly, duplicate, morbid, "
    "mutilated, extra fingers, mutated hands, poorly drawn hands, poorly drawn face, "
    "mutation, deformed, blurry, dehydrated, bad anatomy, bad proportions, "
    "extra limbs, cloned face, disfigured, gross proportions, malformed limbs, "
    "missing arms, missing legs, extra arms, extra legs, fused fingers, "
    "too many fingers, long neck, "
    "flag, uniform insignia, gore, explosion close-up, deformed, cartoonish, oversaturated"
)
# Capitalized words kept in the image prompt. Anything else in Title Case is
# treated as a person and removed so DreamShaper is not asked to draw them.
_SCENE_KEEP = frozenset(
    {
        "africa", "african", "america", "american", "arabia", "asia", "asian",
        "beijing", "china", "congress", "darjeeling", "delhi", "europe", "european",
        "gaza", "gorkhaland", "hormuz", "houthi", "houthis", "india", "iran",
        "israel", "london", "madras", "manipur", "marxism", "marxist", "medicare",
        "moscow", "nato", "pakistan", "parliament", "red", "russia", "saudi",
        "sea", "strait", "street", "taiwan", "ukraine", "wall", "washington",
    }
)
_SCENE_STOP = frozenset({"a", "an", "the", "this", "that", "these", "those"})
_MULTI_NAME = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b")
_CAP_WORD = re.compile(r"\b[A-Z][a-z]+(?:['’]s)?\b")
_LETTER_WORD = re.compile(
    r"\b(?:text|texts|letter|letters|lettering|writing|script|scripts|"
    r"caption|captions|subtitle|subtitles|signage|logo|logos|"
    r"watermark|watermarks|headline|headlines|newspaper|newspapers|"
    r"typography|handwriting|calligraphy|graffiti|inscription|inscriptions)\b",
    re.I,
)
_HUMAN_WORD = re.compile(
    r"\b(?:people|person|persons|human|humans|man|men|woman|women|child|children|"
    r"senior|seniors|soldier|soldiers|troop|troops|protester|protesters|crowd|crowds|"
    r"worker|workers|president|presidents|minister|ministers|prince|princes|"
    r"analyst|analysts|diplomat|diplomats|police|officer|officers|personnel|"
    r"refugee|refugees|citizen|citizens|voter|voters|celebrity|celebrities|"
    r"portrait|portraits|face|faces|headshot|headshots|body|bodies)\b",
    re.I,
)


def forge_probe(*, timeout: float = 5.0) -> str:
    """'ok' when /sdapi answers, 'api-disabled' on HTTP 404, otherwise 'down'.

    Forge serves the Gradio UI without --api. That process is up, but
    /sdapi/v1/sd-models is 404, which is not the same as a closed port.
    """
    try:
        r = requests.get(f"{FORGE_URL}/sdapi/v1/sd-models", timeout=timeout)
    except requests.RequestException:
        return "down"
    if r.ok:
        return "ok"
    if r.status_code == 404:
        return "api-disabled"
    return "down"


def forge_reachable(*, timeout: float = 5.0) -> bool:
    return forge_probe(timeout=timeout) == "ok"


_API_OFF = (
    "Forge unavailable (REST API is off). Add --api to COMMANDLINE_ARGS in "
    "webui-user.bat (for example --xformers --always-low-vram --api) and restart Forge. "
    "The brief will ship without images"
)


_checkpoint_ready: str | None = None
_checkpoint_announced = False
_checkpoint_message = ""
_loaded_needle = ""


def list_sd_models(*, timeout: float = 15.0) -> list[dict]:
    try:
        r = requests.get(f"{FORGE_URL}/sdapi/v1/sd-models", timeout=timeout)
    except requests.RequestException:
        return []
    if not r.ok:
        return []
    try:
        data = r.json()
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [model for model in data if isinstance(model, dict)]


def choose_checkpoint(models: list[dict], needle: str | None = None) -> str | None:
    """Pick the Forge `title` for sd_model_checkpoint. None if nothing matches."""
    want = (FORGE_CHECKPOINT if needle is None else needle).strip().lower()
    if not want:
        return None
    hits: list[dict] = []
    for model in models:
        blob = " ".join(
            str(model.get(key) or "") for key in ("title", "model_name", "filename")
        ).lower()
        if want in blob:
            hits.append(model)
    if not hits:
        return None

    def sort_key(model: dict) -> tuple:
        blob = " ".join(
            str(model.get(key) or "") for key in ("title", "model_name", "filename")
        ).lower()
        xl = 1 if "xl" in blob else 0
        nums = [int(n) for n in re.findall(r"\d+", blob)]
        version = nums[0] if nums else 0
        return (xl, -version, blob)

    chosen = sorted(hits, key=sort_key)[0]
    title = str(chosen.get("title") or chosen.get("model_name") or "").strip()
    return title or None


def style_for(source: str, text: str = "") -> dict[str, str]:
    """Pick the section look. ThePrint protests use duotone; other items stay architectural."""
    name = (source or "").strip().lower()
    blob = f"{source or ''} {text or ''}"
    if "theprint" in name or name == "the print":
        style = STYLES["duotone"] if _PROTEST_RE.search(blob) else STYLES["architectural"]
    elif "black swan" in name or "duran" in name:
        style = STYLES["war_room"]
    elif "nawfal" in name:
        style = STYLES["dusk"]
    elif "clearvalue" in name or "clear value" in name:
        style = STYLES["data"]
    elif "burning archive" in name:
        style = STYLES["archival"]
    else:
        style = STYLES["editorial"]
    return style


def ensure_checkpoint(needle: str | None = None) -> str:
    """Load one Forge checkpoint for this needle. Never raises.

    A missing file does not stop txt2img. A later section with a different
    needle switches once; repeat items in the same section do not reload.
    """
    global _checkpoint_ready, _checkpoint_announced, _checkpoint_message, _loaded_needle
    want = (FORGE_CHECKPOINT if needle is None else needle).strip() or FORGE_CHECKPOINT
    key = want.lower()
    if _checkpoint_announced and _loaded_needle == key:
        return _checkpoint_message
    models = list_sd_models()
    title = choose_checkpoint(models, want)
    if not title:
        names = [str(m.get("model_name") or m.get("title") or "").strip() for m in models]
        shown = ", ".join(name for name in names if name) or "none listed"
        message = (
            f"Forge has no checkpoint matching {want!r} "
            f"(installed: {shown}). Copy that file into "
            r"models\Stable-diffusion. Images will use the checkpoint already loaded."
        )
    else:
        try:
            r = requests.post(
                f"{FORGE_URL}/sdapi/v1/options",
                json={"sd_model_checkpoint": title},
                timeout=max(30, FORGE_IMAGE_TIMEOUT),
            )
        except requests.RequestException as e:
            message = f"Forge could not load {title} ({type(e).__name__})"
        else:
            if r.ok:
                _checkpoint_ready = title
                message = f"Forge checkpoint {title}"
            else:
                message = f"Forge could not load {title} (HTTP {r.status_code})"
    _loaded_needle = key
    _checkpoint_message = message
    print(f"[forge] {message}")
    _checkpoint_announced = True
    return message


def ensure_dreamshaper() -> str:
    """Load the DreamShaper checkpoint once. Never raises."""
    return ensure_checkpoint(FORGE_CHECKPOINT)


def unload_checkpoint() -> bool:
    try:
        r = requests.post(f"{FORGE_URL}/sdapi/v1/unload-checkpoint", timeout=30)
    except requests.RequestException:
        return False
    return bool(r.ok)


def _resolve_forge_bat() -> tuple[Path | None, str | None]:
    """Return the bat to launch, plus a note when the .env path was unusable.

    A placeholder such as D:\\path\\to\\... must not hide the real install.
    """
    configured = Path(FORGE_BAT).expanduser()
    if configured.is_file():
        return configured, None
    fallback = Path(DEFAULT_FORGE_BAT).expanduser()
    if fallback.is_file() and fallback != configured:
        return fallback, f"FORGE_BAT not found: {configured}; using {fallback}"
    return None, f"FORGE_BAT not found: {configured}"


def _start_forge_process() -> str | None:
    """Start FORGE_BAT. Returns an error string, or None on launch."""
    bat, note = _resolve_forge_bat()
    if bat is None:
        return note
    if note:
        print(f"[forge] {note}")
    if sys.platform != "win32":
        return f"Forge start is Windows-only (platform={sys.platform})"
    try:
        subprocess.Popen(
            # Full path: cmd skips the cwd when NoDefaultCurrentDirectoryInExePath is set.
            ["cmd", "/c", str(bat.resolve())],
            cwd=str(bat.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
    except OSError as e:
        return f"could not start Forge: {type(e).__name__}"
    return None


def ensure_forge_running(*, unload: bool = True) -> str:
    """Probe port 7860, start FORGE_BAT if it is down, wait until the API answers.

    unload=True drops the checkpoint so Whisper/Ollama can use the GPU.
    The image step calls this with unload=False so the next txt2img can load it.
    Never raises. Missing bat / port never opens → warning string; job continues.
    """
    state = forge_probe()
    if state == "ok":
        if not unload:
            return f"Forge up at {FORGE_URL}"
        if unload_checkpoint():
            return f"Forge up at {FORGE_URL}; checkpoint unloaded"
        return f"Forge up at {FORGE_URL}; unload-checkpoint failed (continuing)"

    # Forge serves the Gradio UI before it mounts /sdapi (webui.py launches the
    # demo, then calls create_api), so a 404 during startup is not "API off".
    # A UI that is already up means a Forge is starting: wait, do not start another.
    if state != "api-disabled":
        err = _start_forge_process()
        if err:
            return f"Forge unavailable ({err}); the brief will ship without images"

    deadline = time.monotonic() + max(15, FORGE_WAIT_SECONDS)
    while time.monotonic() < deadline:
        state = forge_probe()
        if state == "ok":
            if not unload:
                return f"Forge started at {FORGE_URL}"
            if unload_checkpoint():
                return f"Forge started at {FORGE_URL}; checkpoint unloaded"
            return f"Forge started at {FORGE_URL}; unload-checkpoint failed (continuing)"
        time.sleep(3)
    if state == "api-disabled":
        return _API_OFF
    return (
        f"Forge did not answer at {FORGE_URL} within {FORGE_WAIT_SECONDS}s; "
        "the brief will ship without images"
    )


def scene_subject(text: str) -> str:
    """Topic words for a stock photo, with people and their names removed."""
    raw = " ".join((text or "").split())

    def multi_repl(match: re.Match[str]) -> str:
        kept = [
            word
            for word in match.group(0).split()
            if word.lower() in _SCENE_KEEP or word.lower() in _SCENE_STOP
        ]
        return " ".join(kept) if kept else " "

    def cap_repl(match: re.Match[str]) -> str:
        stem = re.sub(r"['’]s$", "", match.group(0)).lower()
        if stem in _SCENE_KEEP or stem in _SCENE_STOP:
            return match.group(0)
        return " "

    raw = _MULTI_NAME.sub(multi_repl, raw)
    raw = _CAP_WORD.sub(cap_repl, raw)
    raw = _HUMAN_WORD.sub(" ", raw)
    raw = _LETTER_WORD.sub(" ", raw)
    return re.sub(r"\s+", " ", raw).strip(" .,;:—-?!'\"“”")


last_image_error = ""


def forge_image(prompt: str, *, source: str = "") -> bytes | None:
    """One 512×512 stock photo of the topic, with no people. Never raises."""
    global last_image_error
    title = " ".join((prompt or "").split())
    if not title:
        return None
    state = forge_probe(timeout=3.0)
    if state == "api-disabled":
        last_image_error = (
            f"REST API is off at {FORGE_URL}. Add --api to COMMANDLINE_ARGS in webui-user.bat and restart Forge."
        )
        print(f"[forge] {last_image_error} No image for: {title[:80]}")
        return None
    if state != "ok":
        last_image_error = f"Forge is not reachable at {FORGE_URL}."
        print(f"[forge] {last_image_error} No image for: {title[:80]}")
        return None
    style = style_for(source, title)
    ensure_checkpoint(style["model"])
    scene = scene_subject(title) or "an empty desk, a lamp, and unmarked terrain"
    negative = NEGATIVE_PROMPT
    extra = style.get("negative_extra") or ""
    if extra:
        negative = f"{negative}, {extra}"
    payload = {
        "prompt": f"stock photo of {scene}, {style['suffix']}, {NO_LETTERING_TAIL}",
        "negative_prompt": negative,
        "steps": 20,
        "width": 512,
        "height": 512,
        "batch_size": 1,
        "n_iter": 1,
        "cfg_scale": 7,
        "send_images": True,
    }
    try:
        r = requests.post(
            f"{FORGE_URL}/sdapi/v1/txt2img",
            json=payload,
            timeout=max(30, FORGE_IMAGE_TIMEOUT),
        )
    except requests.RequestException as e:
        last_image_error = f"txt2img failed ({type(e).__name__}) at {FORGE_URL}."
        print(f"[forge] {last_image_error} No image for: {title[:80]}")
        return None
    if not r.ok:
        last_image_error = f"txt2img HTTP {r.status_code} at {FORGE_URL}."
        print(f"[forge] {last_image_error} No image for: {title[:80]}")
        return None
    try:
        data = r.json()
    except ValueError:
        print(f"[forge] txt2img returned non-JSON for: {title[:80]}")
        return None
    images = data.get("images") if isinstance(data, dict) else None
    if not isinstance(images, list) or not images:
        one = data.get("image") if isinstance(data, dict) else None
        images = [one] if isinstance(one, str) and one.strip() else None
    if not isinstance(images, list) or not images:
        last_image_error = "txt2img returned no image bytes."
        print(f"[forge] {last_image_error} No image for: {title[:80]}")
        return None
    raw = images[0]
    if not isinstance(raw, str) or not raw.strip():
        last_image_error = "txt2img returned an empty image."
        return None
    # Some servers prefix with data:image/png;base64,
    if raw.startswith("data:") and "," in raw[:80]:
        raw = raw.split(",", 1)[1]
    try:
        return base64.b64decode(raw)
    except (ValueError, TypeError):
        return None
