"""Thin wrapper around the existing faster-whisper install (do not vendor a second copy).

This laptop already runs faster-whisper CUDA (large-v3-turbo) from the Substack
archiver venv. CR_workflow talks to it via subprocess:

  WHISPER_PYTHON  — interpreter that can `import faster_whisper`
  WHISPER_CLI     — optional full command with {input} and {output} placeholders
  WHISPER_MODEL   — default large-v3-turbo (already cached under Hugging Face hub)
  WHISPER_COMPUTE_TYPE — default int8_float16 (RTX 3050 4GB)

When this file is executed *by* WHISPER_PYTHON, it loads faster-whisper and writes
a .txt transcript. When imported from CR_workflow's venv, it only launches that
subprocess (faster_whisper is not installed here).

Does not download models on import or --check.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).resolve().parent
DEFAULT_SUBSTACK_PYTHON = (
    Path.home() / "Projects" / "substack-archiver" / ".venv" / "Scripts" / "python.exe"
)
WHISPER_TIMEOUT = max(60, int(os.getenv("WHISPER_TIMEOUT_SECONDS", "7200") or "7200"))


class WhisperLocalError(Exception):
    """Local Whisper subprocess / CLI failure."""


def _log(msg: str) -> None:
    try:
        print(f"[whisper-local] {msg}", flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        fallback = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(f"[whisper-local] {fallback}", flush=True)


def whisper_model_name() -> str:
    return (os.getenv("WHISPER_MODEL") or "large-v3-turbo").strip() or "large-v3-turbo"


def whisper_compute_type() -> str:
    return (os.getenv("WHISPER_COMPUTE_TYPE") or "int8_float16").strip() or "int8_float16"


def whisper_language() -> str | None:
    raw = (os.getenv("WHISPER_LANGUAGE") or "").strip()
    if not raw or raw.lower() in {"auto", "none", "detect"}:
        return None
    return raw


def whisper_cli_template() -> str:
    return (os.getenv("WHISPER_CLI") or "").strip()


def _candidate_pythons() -> list[Path]:
    found: list[Path] = []
    env_py = (os.getenv("WHISPER_PYTHON") or "").strip()
    if env_py:
        found.append(Path(env_py).expanduser())
    found.append(DEFAULT_SUBSTACK_PYTHON)
    # Sibling / older checkout names seen on this machine.
    found.append(Path(r"D:\Substack_pull\.venv\Scripts\python.exe"))
    found.append(Path(r"C:\Users\rizwa\Projects\substack-archiver\.venv\Scripts\python.exe"))
    seen: set[str] = set()
    ordered: list[Path] = []
    for path in found:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(path)
    return ordered


def detect_whisper_python() -> Path | None:
    """Return a python.exe that can import faster_whisper, without loading a model."""
    for path in _candidate_pythons():
        if path.is_file() and _python_has_faster_whisper(path):
            return path
    return None


def _python_has_faster_whisper(python_exe: Path) -> bool:
    try:
        proc = subprocess.run(
            [str(python_exe), "-c", "import faster_whisper"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def local_whisper_available() -> bool:
    """True if a CLI template or a faster-whisper Python is configured. No model load."""
    cli = whisper_cli_template()
    if cli:
        first = shlex.split(cli, posix=os.name != "nt")
        if first:
            token = first[0].strip().strip('"')
            if Path(token).is_file() or shutil.which(token):
                return True
        # Template present but binary missing — still "configured"; run will fail clearly.
        return "{input}" in cli and "{output}" in cli
    if shutil.which("faster-whisper"):
        return True
    return detect_whisper_python() is not None


def describe_whisper() -> str:
    cli = whisper_cli_template()
    if cli:
        return f"WHISPER_CLI is set (local faster-whisper via subprocess)"
    py = detect_whisper_python()
    if py:
        return f"local Whisper via {py} (model {whisper_model_name()}, no second copy)"
    which = shutil.which("faster-whisper")
    if which:
        return f"faster-whisper on PATH: {which}"
    return (
        "local Whisper not found; set WHISPER_PYTHON to the Substack venv python "
        "(…/substack-archiver/.venv/Scripts/python.exe) or WHISPER_CLI with {input} {output}"
    )


def preflight_whisper(*, required: bool = False) -> str:
    detail = describe_whisper()
    if local_whisper_available():
        return detail
    if required:
        raise WhisperLocalError(detail)
    return f"optional: {detail}"


def default_cli_argv(input_path: Path, output_path: Path) -> list[str]:
    """Build argv: WHISPER_CLI template, else WHISPER_PYTHON + this file, else PATH."""
    template = whisper_cli_template()
    if template:
        filled = template.replace("{input}", str(input_path)).replace("{output}", str(output_path))
        posix = os.name != "nt"
        argv = shlex.split(filled, posix=posix)
        if not argv:
            raise WhisperLocalError("WHISPER_CLI is empty after substitution.")
        return argv
    py = detect_whisper_python()
    if py:
        return [
            str(py),
            str(Path(__file__).resolve()),
            "--input",
            str(input_path),
            "--output",
            str(output_path),
            "--model",
            whisper_model_name(),
            "--compute-type",
            whisper_compute_type(),
        ]
    which = shutil.which("faster-whisper")
    if which:
        return [which, str(input_path), "--output", str(output_path), "--model", whisper_model_name()]
    raise WhisperLocalError(
        "No local Whisper CLI. Set WHISPER_PYTHON to the existing faster-whisper "
        "interpreter (Substack archiver venv) or WHISPER_CLI with {input} and {output}."
    )


def transcribe_file(audio_path: Path, *, output_path: Path | None = None) -> str:
    """Run local Whisper on one audio file; return transcript text. Subprocess exits after."""
    audio_path = Path(audio_path)
    if not audio_path.is_file():
        raise WhisperLocalError(f"Audio file not found: {audio_path}")
    dest = Path(output_path) if output_path else audio_path.with_suffix(".txt")
    dest.parent.mkdir(parents=True, exist_ok=True)
    argv = default_cli_argv(audio_path, dest)
    _log(f"Running: {argv[0]} … ({audio_path.name})")
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=WHISPER_TIMEOUT,
            cwd=str(ROOT),
        )
    except subprocess.TimeoutExpired as e:
        raise WhisperLocalError(
            f"Local Whisper timed out after {WHISPER_TIMEOUT}s on {audio_path.name}"
        ) from e
    except OSError as e:
        raise WhisperLocalError(f"Local Whisper failed to start: {e}") from e
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise WhisperLocalError(
            f"Local Whisper exited {proc.returncode} for {audio_path.name}: {err}"
        )
    if dest.is_file():
        text = dest.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            return text
    # Some CLIs print transcript to stdout instead of writing {output}.
    stdout = (proc.stdout or "").strip()
    if stdout:
        dest.write_text(stdout + "\n", encoding="utf-8")
        return stdout
    raise WhisperLocalError(f"Local Whisper produced no text for {audio_path.name}.")


def unload() -> None:
    """Whisper runs in a subprocess that already exited; VRAM should be free."""
    _log("Whisper subprocess finished; GPU VRAM should be free for Ollama.")


# -------------------- worker (run by WHISPER_PYTHON) -------------------- #


def _add_cuda_dll_dirs() -> None:
    """Make pip-installed CUDA 12 DLLs visible on Windows (same as Substack archiver)."""
    if sys.platform != "win32":
        return
    roots: list[Path] = [Path(sys.prefix)]
    site_packages = Path(sys.prefix) / "Lib" / "site-packages"
    if site_packages.is_dir():
        roots.append(site_packages)
    for root in roots:
        nvidia = root / "nvidia"
        if not nvidia.is_dir():
            continue
        for bin_dir in nvidia.glob("*/bin"):
            if not bin_dir.is_dir():
                continue
            path = str(bin_dir.resolve())
            try:
                os.add_dll_directory(path)
            except (FileNotFoundError, OSError):
                continue
            os.environ["PATH"] = path + os.pathsep + os.environ.get("PATH", "")


def _check_import() -> int:
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        _log(
            "faster_whisper is not importable in this interpreter. "
            "Point WHISPER_PYTHON at the Substack archiver venv python."
        )
        return 1
    _log(f"faster_whisper import ok ({sys.executable})")
    return 0


def _transcribe_with_faster_whisper(
    audio_path: Path,
    dest: Path,
    *,
    model_name: str,
    compute_type: str,
    language: str | None,
) -> None:
    _add_cuda_dll_dirs()
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise WhisperLocalError(
            "faster_whisper is not installed in this interpreter. "
            "Use the Substack archiver venv (WHISPER_PYTHON)."
        ) from e

    last_error: Exception | None = None
    model = None
    names = [model_name]
    if model_name == "large-v3-turbo":
        names.extend(
            ["deepdml/faster-whisper-large-v3-turbo-ct2", "large-v3"]
        )
    for name in names:
        try:
            _log(f"Loading {name} on cuda compute_type={compute_type}")
            model = WhisperModel(name, device="cuda", compute_type=compute_type)
            break
        except Exception as exc:  # model id or CUDA init
            last_error = exc
            _log(f"Could not load {name} on CUDA: {type(exc).__name__}")
    if model is None:
        _log("CUDA load failed; not falling back to CPU in CR_workflow (too slow).")
        raise WhisperLocalError(
            f"Failed to load faster-whisper on CUDA ({last_error!r})."
        ) from last_error

    kwargs: dict = {"vad_filter": True}
    if language:
        kwargs["language"] = language
    segments, info = model.transcribe(str(audio_path), **kwargs)
    detected = getattr(info, "language", None)
    if detected:
        _log(f"language={detected}")
    lines: list[str] = []
    for segment in segments:
        text = (getattr(segment, "text", None) or "").strip()
        if text:
            lines.append(text)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    _log(f"Wrote {dest}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Transcribe one audio file with the existing faster-whisper install."
    )
    p.add_argument("--input", type=Path, default=None, help="Audio file (mp3/wav/…)")
    p.add_argument("--output", type=Path, default=None, help="Transcript .txt path")
    p.add_argument("--model", default=whisper_model_name())
    p.add_argument("--compute-type", default=whisper_compute_type())
    p.add_argument(
        "--language",
        default="",
        help="Force language code; default (empty) is auto-detect — do not force en.",
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="Import faster_whisper and exit (does not load a model).",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.check:
        return _check_import()
    if args.input is None:
        print("ERROR: --input is required (or pass --check)", file=sys.stderr)
        return 2
    dest = args.output or args.input.with_suffix(".txt")
    lang = (args.language or "").strip() or whisper_language()
    try:
        _transcribe_with_faster_whisper(
            args.input,
            dest,
            model_name=args.model,
            compute_type=args.compute_type,
            language=lang,
        )
    except WhisperLocalError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
