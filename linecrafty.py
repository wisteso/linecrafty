#!/usr/bin/env python3
r"""linecrafty - turn color pictures into coloring-book pages, locally.

Pipeline:
  1. FLUX.1 Kontext dev (via a headless ComfyUI) redraws the picture as line art.
                                          (with --raw, also kept -> <name>_raw.png)
  2. 4x-AnimeSharp upscales it 4x.
  3. Cleanup: grey -> pure black/white, specks removed  -> <name>_lineart.png
  4. With --svg, vtracer traces it to vectors            -> <name>_lineart.svg

Usage:
  linecrafty                                convert everything in input/ (then moved to input/done)
  linecrafty photo.jpg [more.jpg ...]       convert files
  linecrafty some/folder                    convert every image in a folder
  linecrafty photo.jpg --variants 3         3 different takes (different seeds)
  linecrafty photo.jpg --style all          full + simple + no-background versions
  linecrafty photo.jpg --svg                also write a vector SVG
  linecrafty --stop                         stop a server left running with --keep-server

Runs with ComfyUI's own Python (any Python can start it; it re-launches itself under the right one).
`python setup.py` writes config.json (where ComfyUI is) and installs vtracer into lib/ - nothing is
installed into ComfyUI itself.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "lib"))  # vtracer lives here (pip --target), keeps ComfyUI's env untouched

try:  # these come from ComfyUI's Python; main() re-launches under it if we were started with another one
    import numpy as np  # noqa: E402
    from PIL import Image, ImageOps  # noqa: E402
    from scipy import ndimage  # noqa: E402
except ImportError:
    np = Image = ImageOps = ndimage = None

WORK = ROOT / "comfy"
CONFIG = ROOT / "config.json"
HOST, PORT = "127.0.0.1", 8288
URL = f"http://{HOST}:{PORT}"
IS_WINDOWS = os.name == "nt"
SETUP_NAME = (r"launcher-windows\setup.cmd" if IS_WINDOWS else
              "python3 setup.py" if sys.platform == "darwin" else "launcher-linux/setup.sh")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
MODEL_FOLDERS = ("diffusion_models", "text_encoders", "upscale_models", "vae", "loras")

BASE_PROMPT = (
    "Convert this image into a black and white coloring book page for kids. "
    "Clean, smooth, confident black ink outlines on pure white paper. "
    "No color, no grey, no shading, no gradients, no solid black fills, no hatching. "
    "Keep the same characters, faces, expressions, pose, clothing and composition, "
    "drawn as closed shapes that are easy to color in. "
)
STYLES = {
    # full line art (default) - the model tends to drop backgrounds unless told explicitly
    "full": "Redraw the entire background scenery as line art too: every building, tree, plant, rock, "
            "animal, moon and bird, all the way to the edges of the picture.",
    "simple": "Make it a very simple coloring page for toddlers: only a few thick, bold marker outlines, "
              "big open areas to color, no hair strands, no fabric patterns, no fur, no texture lines, "
              "no tiny details. Keep a few simple background shapes.",
    "nobg": "Remove the background completely: draw only the main characters, "
            "isolated on plain white paper with nothing behind them.",
}
# Prompting alone barely simplifies, so "simple" is also generated at low resolution:
# with few pixels the model can only draw a handful of bold strokes; the 4x upscaler sharpens them.
STYLE_MEGAPIXELS = {"simple": 0.3}
# The ~1 MP image shapes FLUX Kontext was trained on (ComfyUI's PREFERRED_KONTEXT_RESOLUTIONS).
KONTEXT_RESOLUTIONS = [
    (672, 1568), (688, 1504), (720, 1456), (752, 1392), (800, 1328), (832, 1248), (880, 1184),
    (944, 1104), (1024, 1024), (1104, 944), (1184, 880), (1248, 832), (1328, 800), (1392, 752),
    (1456, 720), (1504, 688), (1568, 672),
]
# --hires draws at 1.5x those pixels: faces and small figures keep their noses, lips and teeth, but it's
# about twice as slow and backgrounds come out a bit sparser, so it's opt-in.
HIRES_AREA = 1.5


def load_config() -> dict:
    if not CONFIG.exists():
        sys.exit(f"Not set up yet: run {SETUP_NAME} first.")
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    for key in ("comfy_dir", "python"):
        if not Path(cfg.get(key, "")).exists():
            sys.exit(f"config.json: {key} = {cfg.get(key)!r} not found. Re-run {SETUP_NAME}.")
    return cfg


# --------------------------------------------------------------------------- server

def _get(path: str, timeout: float = 5):
    with urllib.request.urlopen(URL + path, timeout=timeout) as r:
        return json.loads(r.read())


def server_up() -> bool:
    try:
        _get("/system_stats", timeout=2)
        return True
    except Exception:
        return False


def write_model_paths(cfg: dict) -> Path:
    """ComfyUI already searches its own models folder; add ours plus any extra (e.g. Comfy Desktop shared)."""
    bases = [ROOT / "models"] + [Path(p) for p in cfg.get("extra_model_dirs", [])]
    lines = []
    for i, base in enumerate(bases):
        lines.append(f"linecrafty_{i}:")
        lines.append(f"  base_path: '{base.as_posix()}'")
        lines += [f"  {f}: {f}/" for f in MODEL_FOLDERS]
    path = WORK / "extra_model_paths.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def start_server(cfg: dict) -> subprocess.Popen | None:
    if server_up():
        return None
    for d in ("input", "output", "temp", "user"):
        (WORK / d).mkdir(parents=True, exist_ok=True)
    log = open(WORK / "server.log", "w", encoding="utf-8")
    cmd = [
        cfg["python"], "-s", "main.py",
        "--listen", HOST, "--port", str(PORT),
        "--extra-model-paths-config", str(write_model_paths(cfg)),
        "--input-directory", str(WORK / "input"),
        "--output-directory", str(WORK / "output"),
        "--temp-directory", str(WORK / "temp"),
        "--user-directory", str(WORK / "user"),
        "--disable-all-custom-nodes", "--disable-auto-launch",
    ]
    print(f"Starting the drawing engine (first start takes ~30 s; log: {WORK / 'server.log'})...", flush=True)
    # Own process group/session so we can stop ComfyUI and anything it spawned together.
    group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS
             else {"start_new_session": True})
    proc = subprocess.Popen(cmd, cwd=cfg["comfy_dir"], stdout=log, stderr=subprocess.STDOUT, **group)
    (WORK / "server.pid").write_text(str(proc.pid))
    for _ in range(300):
        if proc.poll() is not None:
            sys.exit(f"ComfyUI exited during startup; see {WORK / 'server.log'}")
        if server_up():
            return proc
        time.sleep(1)
    sys.exit(f"ComfyUI did not come up within 5 minutes; see {WORK / 'server.log'}")


def _kill_group(pid: int, proc: subprocess.Popen | None = None) -> None:
    """Politely stop the server's process group, then force it if it lingers."""
    def gone() -> bool:
        if proc is not None:
            proc.poll()  # reap our own child, otherwise the dead group leader lingers as a zombie
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):  # macOS reports a zombie-only group as EPERM
            return True
        return False

    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 2)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return
        for _ in range(wait * 10):
            if gone():
                return
            time.sleep(0.1)


def open_folder(path: Path) -> None:
    if IS_WINDOWS:
        os.startfile(path)
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    if shutil.which(opener):
        subprocess.Popen([opener, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _is_our_server(pid: int) -> bool:
    """True if `pid` (from server.pid) is still the ComfyUI we started. After a crash or reboot the file
    can be stale and the number reused by an unrelated program, which must not be killed."""
    try:
        if IS_WINDOWS:
            cmd = ["powershell", "-NoProfile", "-Command",
                   f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"]
        else:
            if os.getpgid(pid) != pid:  # we start the server as its own process-group leader
                return False
            cmd = ["ps", "-o", "command=", "-p", str(pid)]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout
    except ProcessLookupError:
        return False
    except (OSError, subprocess.SubprocessError):
        return server_up()  # can't inspect it; only stop it if our server is actually answering
    return "main.py" in out and str(WORK) in out  # its command line names our comfy/ folder


def stop_server(proc: subprocess.Popen | None = None) -> None:
    pid_file = WORK / "server.pid"
    pid = proc.pid if proc else (int(pid_file.read_text()) if pid_file.exists() else None)
    if pid and (proc or _is_our_server(pid)):
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        else:
            _kill_group(pid, proc)
    pid_file.unlink(missing_ok=True)


# --------------------------------------------------------------------------- workflow

def build_workflow(image_name: str, prompt: str, seed: int, steps: int, guidance: float,
                   prefix: str, megapixels: float | None = None) -> dict:
    wf = {
        # Without megapixels, prepare_input already made the picture one of Kontext's sizes.
        "scale": {"class_type": "ImageScaleToTotalPixels",
                  "inputs": {"image": ["load", 0], "upscale_method": "area",
                             "megapixels": megapixels, "resolution_steps": 16}},
    } if megapixels else {}
    pixels = ["scale", 0] if megapixels else ["load", 0]
    return wf | {
        "unet": {"class_type": "UNETLoader",
                 "inputs": {"unet_name": "flux1-dev-kontext_fp8_scaled.safetensors", "weight_dtype": "default"}},
        "clip": {"class_type": "DualCLIPLoader",
                 "inputs": {"clip_name1": "clip_l.safetensors",
                            "clip_name2": "t5xxl_fp8_e4m3fn_scaled.safetensors", "type": "flux"}},
        "vae": {"class_type": "VAELoader", "inputs": {"vae_name": "ae.safetensors"}},
        "load": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "enc": {"class_type": "VAEEncode", "inputs": {"pixels": pixels, "vae": ["vae", 0]}},
        "text": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["clip", 0]}},
        "ref": {"class_type": "ReferenceLatent", "inputs": {"conditioning": ["text", 0], "latent": ["enc", 0]}},
        "guid": {"class_type": "FluxGuidance", "inputs": {"conditioning": ["ref", 0], "guidance": guidance}},
        "neg": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["text", 0]}},
        "sample": {"class_type": "KSampler",
                   "inputs": {"model": ["unet", 0], "positive": ["guid", 0], "negative": ["neg", 0],
                              "latent_image": ["enc", 0], "seed": seed, "steps": steps, "cfg": 1.0,
                              "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "dec": {"class_type": "VAEDecode", "inputs": {"samples": ["sample", 0], "vae": ["vae", 0]}},
        "save_raw": {"class_type": "SaveImage", "inputs": {"images": ["dec", 0], "filename_prefix": prefix + "_raw"}},
        "upm": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": "4x-AnimeSharp.pth"}},
        "up": {"class_type": "ImageUpscaleWithModel", "inputs": {"upscale_model": ["upm", 0], "image": ["dec", 0]}},
        "save_up": {"class_type": "SaveImage", "inputs": {"images": ["up", 0], "filename_prefix": prefix + "_up"}},
    }


def run_workflow(wf: dict) -> dict[str, Path]:
    body = json.dumps({"prompt": wf, "client_id": uuid.uuid4().hex}).encode()
    req = urllib.request.Request(URL + "/prompt", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            pid = json.loads(r.read())["prompt_id"]
    except urllib.error.HTTPError as e:
        sys.exit(f"ComfyUI rejected the workflow:\n{e.read().decode(errors='replace')}")
    while True:
        time.sleep(1.5)
        hist = _get(f"/history/{pid}")
        if pid not in hist:
            continue
        entry = hist[pid]
        status = entry.get("status", {})
        if status.get("status_str") == "error":
            msgs = [m for m in status.get("messages", []) if m[0] == "execution_error"]
            sys.exit(f"Generation failed: {json.dumps(msgs, indent=1)[:2000]}")
        if not status.get("completed"):
            continue
        out = {}
        for node_id, o in entry["outputs"].items():
            for img in o.get("images", []):
                out[node_id] = WORK / "output" / img.get("subfolder", "") / img["filename"]
        return out


# --------------------------------------------------------------------------- cleanup

def prepare_input(src: Path, dest: Path, megapixels: float | None, area: float = 1.0) -> tuple | None:
    """Save the picture as a PNG for ComfyUI, upright and with transparency turned white.

    For the full-size styles it's also padded with white to the nearest shape Kontext was trained on
    and resized to exactly that size. ComfyUI's FluxKontextImageScale would get there by cropping the
    middle instead, cutting 5-10% off the edges of most pictures. Returns where the real picture sits
    inside the padded one, as fractions (left, top, right, bottom), so it can be cut back out of the
    result; None when nothing was padded.
    """
    im = ImageOps.exif_transpose(Image.open(src))
    if im.mode in ("RGBA", "LA", "P", "PA"):
        im = im.convert("RGBA")
        im = Image.alpha_composite(Image.new("RGBA", im.size, "white"), im)
    im = im.convert("RGB")
    if megapixels:  # ImageScaleToTotalPixels keeps the shape, so nothing to pad
        im.save(dest)
        return None
    w, h = im.size
    tw, th = min(KONTEXT_RESOLUTIONS, key=lambda r: abs(w / h - r[0] / r[1]))
    nw, nh = (round(h * tw / th), h) if w / h < tw / th else (w, round(w * th / tw))
    if area != 1.0:  # --hires: same shape, `area` times the pixels (kept a multiple of 16)
        k = area ** 0.5
        tw, th = round(tw * k / 16) * 16, round(th * k / 16) * 16
    left, top = (nw - w) // 2, (nh - h) // 2
    canvas = Image.new("RGB", (nw, nh), "white")
    canvas.paste(im, (left, top))
    canvas.resize((tw, th), Image.LANCZOS).save(dest)
    return (left / nw, top / nh, (left + w) / nw, (top + h) / nh)


def unpad(im: Image.Image, box: tuple | None) -> Image.Image:
    """Cut the real picture back out of a result made from a padded input (see prepare_input)."""
    if not box:
        return im
    w, h = im.size
    return im.crop((round(box[0] * w), round(box[1] * h), round(box[2] * w), round(box[3] * h)))


def clean_lineart(img_path: Path, black: int, white: int, speck: int, box: tuple | None = None) -> np.ndarray:
    g = np.asarray(unpad(Image.open(img_path), box).convert("L"), dtype=np.float32)
    # Levels: darker than `black` -> ink, lighter than `white` -> paper, smooth ramp between
    # (keeps anti-aliased edges instead of jaggies).
    out = (np.clip((g - black) / max(1, white - black), 0, 1) * 255).astype(np.uint8)
    # Remove tiny isolated specks of ink.
    labels, _ = ndimage.label(out < 128, structure=np.ones((3, 3)))
    small = np.bincount(labels.ravel()) < speck
    small[0] = False
    out[small[labels]] = 255
    return out


def to_svg(png_path: Path, svg_path: Path) -> bool:
    try:
        import vtracer
    except ImportError:
        return False
    vtracer.convert_image_to_svg_py(
        str(png_path), str(svg_path), colormode="binary", mode="spline",
        filter_speckle=8, corner_threshold=60, length_threshold=4.0,
        splice_threshold=45, path_precision=2,
    )
    return True


# --------------------------------------------------------------------------- main

def collect(inputs: list[str]) -> list[Path]:
    files = []
    for s in inputs:
        p = Path(s)
        if p.is_dir():
            files += sorted(f for f in p.iterdir() if f.suffix.lower() in IMAGE_EXTS)
        elif p.is_file():
            files.append(p)
        else:
            print(f"skip: {s} not found")
    return files


def run_under_comfy_python(argv: list[str]) -> None:
    """Re-run this script with ComfyUI's Python (which has numpy/Pillow/scipy), then exit with its result.

    That's how any Python can start linecrafty: `python linecrafty.py photo.jpg` just works after setup.
    """
    if os.environ.get("LINECRAFTY_CHILD") or not CONFIG.exists():
        return
    try:
        py = json.loads(CONFIG.read_text(encoding="utf-8")).get("python", "")
    except (OSError, ValueError):
        return
    if not py or os.path.abspath(py) == os.path.abspath(sys.executable) or not Path(py).exists():
        return
    env = dict(os.environ, LINECRAFTY_CHILD="1")
    try:
        sys.exit(subprocess.call([py, "-s", str(Path(__file__).resolve()), *argv], env=env))
    except KeyboardInterrupt:
        sys.exit(130)


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else list(argv)
    run_under_comfy_python(argv)
    ap = argparse.ArgumentParser(
        prog="linecrafty",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Turn color pictures into coloring-book pages using local AI (runs on this PC).\n"
                    "For each picture it writes <name>_lineart.png (the page to print) to the output folder.",
        epilog="examples:\n"
               "  linecrafty                                 convert everything in the input folder\n"
               "  linecrafty photo.jpg                       one picture, full style\n"
               "  linecrafty photo.jpg --style all --svg     all three styles, plus SVG files\n"
               "  linecrafty photo.jpg --variants 3          three different takes to choose from\n"
               '  linecrafty photo.jpg --extra "Leave out the dog."\n'
               "  linecrafty pics -o pages                   a whole folder into another folder\n"
               "  linecrafty --stop                          unload a server kept with --keep-server",
    )
    ap.add_argument("inputs", nargs="*", metavar="PICTURE",
                    help="picture files (png, jpg, webp, bmp) and/or folders of them. "
                         "If none are given, converts everything in the input folder and then moves "
                         "those pictures to input/done.")

    g = ap.add_argument_group("output")
    g.add_argument("-o", "--out", metavar="FOLDER", default=str(ROOT / "output"),
                   help="folder to write pages into (created if missing). Default: the output folder "
                        "next to this script.")
    g.add_argument("-s", "--style", metavar="STYLE", default="full",
                   help="full = characters plus the whole background (default); "
                        "simple = fewer, bolder lines for little kids (~1 min/page); "
                        "nobg = just the characters on white. "
                        "Combine with commas (full,nobg) or use 'all' for one page of each.")
    g.add_argument("--variants", metavar="N", type=int, default=1,
                   help="how many different takes to draw per picture and style, each with its own seed; "
                        "files get _v1, _v2... added. Example: --variants 3. Default: 1.")
    g.add_argument("--svg", action="store_true",
                   help="also write <name>_lineart.svg, a vector version that stays sharp at any size "
                        "(posters, editing in Inkscape/Illustrator). Adds a few seconds per page. "
                        "Off by default.")
    g.add_argument("--raw", action="store_true",
                   help="also write <name>_raw.png, the local AI's drawing before upscaling and cleanup "
                        "(smaller, with grey tones). Handy for telling whether a problem comes from the "
                        "model or from the cleanup settings. Off by default.")
    g.add_argument("--open", action="store_true",
                   help="open the output folder when finished.")

    g = ap.add_argument_group("drawing (what the local AI draws)")
    g.add_argument("--hires", action="store_true",
                   help="draw at 1.5x the usual resolution (full and nobg styles). Faces keep more detail, "
                        "like the nose and the teeth in an open mouth, which the model sometimes leaves out "
                        "when it's also drawing a busy background. Takes about twice as long per page, and "
                        "backgrounds can come out a little sparser. Off by default.")
    g.add_argument("--extra", metavar='"TEXT"', default="",
                   help="an extra instruction in plain English, added to the end of the built-in prompt. "
                        'Put it in quotes. Example: --extra "Leave out the dog." or '
                        '--extra "Give her a crown."')
    g.add_argument("--prompt", metavar='"TEXT"', default=None,
                   help="replace the whole built-in instruction with your own (advanced; --style is "
                        "then ignored). Example: --prompt \"Turn this into a coloring page of a "
                        "stained-glass window.\"")
    g.add_argument("--seed", metavar="N", type=int, default=None,
                   help="any whole number (0 to 4294967295). The same picture + seed + settings gives "
                        "the same page again, so you can reproduce one you liked (each page's seed is "
                        "printed while it runs). Default: random every run.")
    g.add_argument("--steps", metavar="N", type=int, default=24,
                   help="how many refinement passes the model makes. More = slightly cleaner lines but "
                        "proportionally slower; fewer = faster but rougher. Useful range 16-32. "
                        "Example: --steps 16 for quick drafts. Default: 24.")
    g.add_argument("--guidance", metavar="N", type=float, default=2.5,
                   help="how strictly the model follows the instruction (a decimal number). Higher = "
                        "follows the coloring-page instruction more literally; lower = looser and "
                        "closer to the original picture. Useful range 1.5-4.0. Example: --guidance 3.5 "
                        "if some color or shading sneaks through. Default: 2.5.")

    g = ap.add_argument_group("cleanup (applied to the drawing afterwards)")
    g.add_argument("--black", metavar="0-255", type=int, default=90,
                   help="brightness level, from 0 (black) to 255 (white). Anything at least this dark "
                        "becomes solid black ink. Raise it (e.g. 120) to make faint lines darker and bolder. "
                        "Default: 90.")
    g.add_argument("--white", metavar="0-255", type=int, default=200,
                   help="brightness level, from 0 (black) to 255 (white). Anything at least this light "
                        "becomes pure white paper. Lower it (e.g. 170) to wipe out light grey smudges and "
                        "faint background lines. Must be above --black. Default: 200.")
    g.add_argument("--speck", metavar="PIXELS", type=int, default=25,
                   help="remove isolated ink dots smaller than this many pixels (on the upscaled ~3300x5000 "
                        "page; 25 px is about a 0.3 mm dot when printed on letter paper). Raise it "
                        "(e.g. 60) to clear more dust, at the risk of losing tiny details like nostrils; "
                        "0 keeps everything. Default: 25.")

    g = ap.add_argument_group("engine (the hidden ComfyUI that runs the local AI)")
    g.add_argument("--keep-server", action="store_true",
                   help="leave the engine running with the models loaded after this run, so the next run "
                        "skips the ~30 s startup. Uses a lot of memory until you run --stop.")
    g.add_argument("--stop", action="store_true",
                   help="stop an engine left running by --keep-server, free its memory, and exit.")
    a = ap.parse_args(argv)
    if not 0 <= a.black < a.white <= 255:
        ap.error("--black and --white must be between 0 and 255, with --black below --white")

    if a.stop:
        stop_server()
        print("stopped")
        return
    cfg = load_config()
    if np is None:
        sys.exit(f"numpy/Pillow/scipy not available in this Python. Run {SETUP_NAME} to (re)configure.")

    inbox = ROOT / "input"
    from_inbox = not a.inputs
    files = collect(a.inputs or [str(inbox)])
    if not files:
        print(f"No pictures to convert. Put some in {inbox} or pass file names.")
        return

    styles = list(STYLES) if a.style == "all" else [s.strip() for s in a.style.split(",") if s.strip()]
    bad = [s for s in styles if s not in STYLES]
    if bad:
        sys.exit(f"unknown style {bad}; choose from {list(STYLES)} or 'all'")
    if a.prompt:
        styles = ["custom"]

    jobs = []  # (file, stem, prompt, seed, megapixels)
    for f in files:
        for style in styles:
            prompt = a.prompt if style == "custom" else BASE_PROMPT + STYLES[style]
            if a.extra:
                prompt += " " + a.extra
            for v in range(a.variants):
                seed = a.seed + v if a.seed is not None else random.randrange(2**32)
                stem = f.stem + ("" if style in ("full", "custom") else f"_{style}")
                stem += "" if a.variants == 1 else f"_v{v + 1}"
                jobs.append((f, stem, prompt, seed, STYLE_MEGAPIXELS.get(style)))

    out_dir = Path(a.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = start_server(cfg)
    svg_warned = False
    try:
        for n, (f, stem, prompt, seed, mp) in enumerate(jobs, 1):
            in_name = f"{uuid.uuid4().hex[:8]}.png"
            box = prepare_input(f, WORK / "input" / in_name, mp, HIRES_AREA if a.hires else 1.0)
            t0 = time.time()
            print(f"[{n}/{len(jobs)}] {f.name} -> {stem}  (seed {seed}) ...", end="", flush=True)
            res = run_workflow(build_workflow(in_name, prompt, seed, a.steps, a.guidance, stem, mp))
            if a.raw:
                unpad(Image.open(res["save_raw"]), box).save(out_dir / f"{stem}_raw.png")
            clean = clean_lineart(res["save_up"], a.black, a.white, a.speck, box)
            png = out_dir / f"{stem}_lineart.png"
            Image.fromarray(clean).save(png, dpi=(600, 600))
            if a.svg and not to_svg(png, out_dir / f"{stem}_lineart.svg") and not svg_warned:
                print(f" (SVG skipped: vtracer not installed; re-run {SETUP_NAME})", end="")
                svg_warned = True
            for p in res.values():
                p.unlink(missing_ok=True)
            (WORK / "input" / in_name).unlink(missing_ok=True)
            print(f" done in {time.time() - t0:.0f}s")
        if from_inbox:  # don't redo them next time
            done = inbox / "done"
            done.mkdir(exist_ok=True)
            for f in files:
                shutil.move(str(f), str(done / f.name))
    finally:
        if proc and not a.keep_server:
            stop_server(proc)
    print(f"Finished. Pages are in: {out_dir}")
    if a.open:
        open_folder(out_dir)


if __name__ == "__main__":
    main()
