"""Record one level or a full campaign on a private 640x480 Xvfb display."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
import json
import mmap
from pathlib import Path
import struct
import subprocess

from imageio_ffmpeg import get_ffmpeg_exe  # type: ignore[import-untyped]
import torch

from chromium_rl import GameClient
from .agents import load_model
from .campaign import play_campaign
from .env import Arena, Episode, TICKS_PER_SECOND
from .evaluate import TEST_SEED, Trace, play
from .replay import replay


@contextmanager
def encoder_stream(framebuffer: Path, destination: Path) -> Iterator[Callable[[], None]]:
    # Xvfb uses XWD. Validate the format before streaming any raw pixels.
    with framebuffer.open("rb") as raw, mmap.mmap(raw.fileno(), 0, access=mmap.ACCESS_READ) as fb:
        header = struct.unpack_from(">25I", fb)
        start = header[0] + 12 * header[19]
        if (header[4:6] != (640, 480) or header[11:13] != (32, 2560)
                or len(fb) - start != 640 * 480 * 4):
            raise ValueError("Expected a private 640x480x24 Xvfb screen")
        command = [get_ffmpeg_exe(), "-n", "-hide_banner", "-loglevel", "error",
                   "-f", "rawvideo", "-pixel_format", "bgr0", "-video_size", "640x480",
                   "-framerate", str(TICKS_PER_SECOND), "-i", "-", "-an", "-c:v", "libx264",
                   "-pix_fmt", "yuv420p", "-crf", "19", "-threads", "3", "-preset", "fast",
                   "-movflags", "+faststart", str(destination)]
        with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
            pipe = encoder.stdin
            assert pipe is not None

            def capture() -> None:
                pipe.write(fb[start:])

            yield capture
            pipe.close()
            if encoder.wait() != 0:
                raise RuntimeError("Video encoding failed")


def record(trace: Trace, framebuffer: Path, destination: Path) -> int:
    frames = 0
    with encoder_stream(framebuffer, destination) as capture:
        def save() -> None:
            nonlocal frames
            capture()
            frames += 1

        with GameClient(synchronous=True, render_each_step=False) as game:
            replay(game, trace.episode, trace.actions, True, 0, frame_stride=4, on_frame=save)
    return frames


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--model", type=Path)
    source.add_argument("--trace", type=Path, help="An existing replay.json from training.evaluate")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--framebuffer", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=TEST_SEED)
    parser.add_argument("--ticks", type=int, help="Record a native campaign up to this many ticks or Game Over")
    parser.add_argument("--basic-controls", action="store_true", help="Disable the risk mask and automatic fire conservation")
    args = parser.parse_args()
    if not 0 <= args.seed < 2**32 or args.ticks is not None and (not args.model or args.ticks < 1):
        parser.error("Use a uint32 seed. Recording multiple levels requires a model and positive ticks")
    args.output.mkdir(parents=True, exist_ok=True)
    if args.ticks is not None:
        destination = args.output / "campaign-10x.mp4"
        with encoder_stream(args.framebuffer, destination) as capture:
            report = play_campaign(args.model, args.output, args.seed, args.ticks,
                                   trials=1, fast=True, capture=capture, assist=not args.basic_controls)
        print(json.dumps({"file": str(destination), **report}))
        return
    if args.model:
        torch.set_num_threads(1)
        model = load_model(args.model)
        with Arena(1, assist=not args.basic_controls) as arena:
            trace = play(arena, model, args.seed, 1)[0]
        (args.output / "replay.json").write_text(json.dumps(asdict(trace), indent=2) + "\n")
    else:
        data = json.loads(args.trace.read_text())
        trace = Trace(Episode(**data["episode"]), data["actions"])
    destination = args.output / "first-level-4x.mp4"
    frames = record(trace, args.framebuffer, destination)
    print(json.dumps({"file": str(destination), "frames": frames, "episode": asdict(trace.episode)}))


if __name__ == "__main__":
    main()
