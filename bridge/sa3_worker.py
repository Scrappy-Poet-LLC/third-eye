"""Persistent Stable Audio 3 render worker (MLX), driven over stdin/stdout JSON lines.

Run with the sa3 venv's python, NOT the bridge's system python:

    <SA3_DIR>/.venv/bin/python bridge/sa3_worker.py --sa3-dir <SA3_DIR>

It loads T5Gemma, the DiT (medium) and the SAME-L decoder ONCE and keeps them resident, so each
clip pays only for encode + sample + decode instead of a fresh process and three model loads.
The generation steps reuse sa3's own functions (scripts/sa3_mlx.py and models/defs/*), imported
read-only; nothing in the sa3 tree is modified. Output matches `sa3 --dit medium --decoder same-l`:
16-bit PCM stereo 44.1 kHz WAV, trimmed to exactly `seconds`.

Protocol (one JSON object per line):
    start-up  -> {"ready": true, "load_s": float, "pid": int}   or {"ready": false, "error": str}
    request   <- {"id": any, "prompt": str, "seconds": float, "seed": int, "out": "/abs/path.wav",
                  "steps": int (optional, default 8)}
    reply     -> {"id": same, "ok": true, "seconds_wall": float, "stages": {...}}
               | {"id": same, "ok": false, "error": str}
EOF on stdin (the bridge exited or closed the pipe) ends the worker.

stdout is reserved for the protocol: anything the model code prints goes to stderr.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

DEFAULT_STEPS = 8          # sa3's default; rf_denoiser is distilled for 8
MAX_SECONDS = 120.0
MAX_PROMPT_CHARS = 4000
CACHE_LIMIT_B = int(1.5e9)  # MLX buffer-cache cap; see Engine.__init__


def _set_cache_limit(mx, limit: int) -> bool:
    """mx.set_cache_limit on current MLX, mx.metal.set_cache_limit on older; False if neither."""
    fn = getattr(mx, "set_cache_limit", None) or getattr(getattr(mx, "metal", None), "set_cache_limit", None)
    if fn is None:
        return False
    fn(limit)
    return True


def _open_protocol_channel():
    """Keep the real stdout for protocol replies and point sys.stdout at stderr for chatter."""
    proto = os.fdopen(os.dup(sys.stdout.fileno()), "w", buffering=1, encoding="utf-8")
    sys.stdout.flush()
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr
    return proto


class Engine:
    """Resident models plus one generate() that mirrors sa3_mlx.main()'s text-to-audio path."""

    def __init__(self, sa3_dir: Path, dit: str = "medium", decoder: str = "same-l"):
        sys.path.insert(0, str(sa3_dir / "scripts"))
        import sa3_mlx as S  # also puts the sa3 repo root on sys.path for models.defs.*
        import mlx.core as mx
        import numpy as np
        from models.defs.sa3_pipeline import (apply_prompt_padding, build_pingpong_schedule,
                                              load_conditioner_from_npz, patched_decode,
                                              sample_flow_pingpong)
        from models.defs.t5gemma_mlx import T5Gemma
        from weights import ensure_local, is_present

        self.S, self.mx, self.np = S, mx, np
        self._apply_prompt_padding = apply_prompt_padding
        self._build_schedule = build_pingpong_schedule
        self._sample = sample_flow_pingpong
        self._patched_decode = patched_decode

        needed = [S.T5GEMMA_NPZ_REL, S.DIT_CHOICES[dit]["ckpt"], S.DECODER_CHOICES[decoder][3]]
        missing = [p for p in needed if not is_present(p)]
        if missing:  # never download from inside the demo; run the sa3 CLI once to fetch them
            raise RuntimeError(f"sa3 weights missing: {', '.join(missing)}")

        self.dtype = mx.float16        # sa3 default --dit-dtype fp16
        self.dec_dtype = mx.float32    # sa3 always decodes in fp32
        self.dit_name, self.decoder_name = dit, decoder

        t = time.monotonic()
        self.t5 = T5Gemma.from_npz(str(ensure_local(S.T5GEMMA_NPZ_REL)))
        self.padding_emb, self.secs_embedder = load_conditioner_from_npz(
            str(ensure_local(S.DIT_CHOICES[dit]["ckpt"])), prefix="cond.")
        # T_lat only sizes an unused buffer: the DiT builds its zero local-cond at the input
        # length, so one resident model serves every clip length.
        self.dit, _ = S.load_dit(dit, T_lat=320, dtype=self.dtype)
        self.decoder, self.chunk_fn, (self.chunk, self.ovl) = S.load_decoder(decoder, self.dec_dtype)
        self.load_s = time.monotonic() - t
        # MLX keeps freed buffers in a cache that never shrinks on its own; every new clip length
        # (the page slider goes 2-60 s) would add more. Cap it: measured no render-time change.
        _set_cache_limit(mx, CACHE_LIMIT_B)

    def generate(self, prompt: str, seconds: float, seed: int, out: str, steps: int = DEFAULT_STEPS) -> dict:
        S, mx, np = self.S, self.mx, self.np
        stages: dict[str, float] = {}
        t_all = t = time.monotonic()

        T_lat = max(1, math.ceil(seconds * S.SAMPLE_RATE / S.SAMPLES_PER_LATENT))

        # 1. text encoder
        embeds, mask = self.t5.encode([prompt], max_len=256)
        mx.eval(embeds, mask)
        stages["t5_ms"] = (time.monotonic() - t) * 1000

        # 2. conditioning (cfg == 1.0: no uncond branch)
        t = time.monotonic()
        embeds = embeds.astype(self.dtype)
        embeds_padded = self._apply_prompt_padding(embeds, mask, self.padding_emb.astype(self.dtype))
        seconds_embed = self.secs_embedder(seconds).astype(self.dtype)
        cross_attn = mx.concatenate([embeds_padded, seconds_embed], axis=1)
        global_cond = seconds_embed[:, 0, :]
        mx.eval(cross_attn, global_cond)
        stages["cond_ms"] = (time.monotonic() - t) * 1000

        # 3. DiT pingpong sampling (sigma_max 1.0, text-to-audio)
        t = time.monotonic()
        sigmas = self._build_schedule(steps, sigma_max=1.0, use_logsnr_shift=True)
        noise = mx.random.normal((1, 256, T_lat), dtype=self.dtype, key=mx.random.key(seed))
        mx.eval(noise)
        dit = self.dit

        def model_fn(x, tt):
            return dit(x, tt, cross_attn, global_cond, local_add_cond=None)

        latents = self._sample(model_fn, noise, sigmas, seed=seed + 1)
        mx.eval(latents)
        stages["sample_ms"] = (time.monotonic() - t) * 1000

        # 4. decode (same dispatch as sa3_mlx.main)
        t = time.monotonic()
        lat = latents.astype(self.dec_dtype)
        kernel = self.chunk + 2 * self.ovl
        if T_lat > kernel:
            patches = self.chunk_fn(self.decoder, lat, self.chunk, self.ovl)
        elif T_lat % 2 == 0:
            patches = self.decoder(lat)
        elif T_lat > 6:
            patches = self.chunk_fn(self.decoder, lat, 2, 2)
        else:
            lat_even = mx.concatenate([lat, lat[..., -1:]], axis=-1)
            patches = self.decoder(lat_even)[..., : T_lat * 16]
        mx.eval(patches)
        stages["decode_ms"] = (time.monotonic() - t) * 1000

        # 5. unpatch, trim to exactly `seconds`, write WAV atomically
        t = time.monotonic()
        audio = self._patched_decode(patches, patch_size=256, channels=2)
        mx.eval(audio)
        audio_np = np.array(audio.astype(mx.float32))[0]
        n = int(round(seconds * S.SAMPLE_RATE))
        if audio_np.shape[-1] > n:
            audio_np = audio_np[..., :n]
        tmp = out + ".part"
        try:
            S.save_wav(tmp, audio_np)
            os.replace(tmp, out)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        stages["write_ms"] = (time.monotonic() - t) * 1000

        stages = {k: round(v, 1) for k, v in stages.items()}
        return {"seconds_wall": round(time.monotonic() - t_all, 3), "stages": stages}


def _validate(req: dict) -> tuple[str, float, int, str, int]:
    prompt = req.get("prompt")
    if not isinstance(prompt, str) or len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError("prompt must be a string")
    seconds = req.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not (0 < seconds <= MAX_SECONDS):
        raise ValueError(f"seconds must be in (0, {MAX_SECONDS:g}]")
    seed = req.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or not (0 <= seed < 2**31):
        raise ValueError("seed must be an int in [0, 2^31)")
    out = req.get("out")
    if not isinstance(out, str) or not os.path.isabs(out) or not out.endswith(".wav"):
        raise ValueError("out must be an absolute .wav path")
    if not os.path.isdir(os.path.dirname(out)):
        raise ValueError("out directory does not exist")
    steps = req.get("steps", DEFAULT_STEPS)
    if isinstance(steps, bool) or not isinstance(steps, int) or not (1 <= steps <= 32):
        raise ValueError("steps must be an int in [1, 32]")
    return prompt, float(seconds), seed, out, steps


def _mem(mx) -> dict:
    def get(name):
        fn = getattr(mx, name, None) or getattr(getattr(mx, "metal", None), name, None)
        return int(fn()) if fn else None
    return {"active_b": get("get_active_memory"), "cache_b": get("get_cache_memory"),
            "peak_b": get("get_peak_memory")}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--sa3-dir", required=True, help="folder containing sa3, scripts/ and models/")
    args = ap.parse_args()
    proto = _open_protocol_channel()

    def reply(obj: dict) -> None:
        proto.write(json.dumps(obj) + "\n")
        proto.flush()

    try:
        engine = Engine(Path(args.sa3_dir).resolve())
    except Exception as e:  # report and exit; the bridge falls back to the CLI
        reply({"ready": False, "error": f"{type(e).__name__}: {e}"[:400]})
        return 1
    reply({"ready": True, "load_s": round(engine.load_s, 3), "pid": os.getpid()})

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        rid = None
        try:
            req = json.loads(line)
            if not isinstance(req, dict):
                raise ValueError("request must be a JSON object")
            rid = req.get("id")
            if req.get("op") == "stats":
                reply({"id": rid, "ok": True, "mem": _mem(engine.mx)})
                continue
            res = engine.generate(*_validate(req))
            reply({"id": rid, "ok": True, **res})
        except Exception as e:
            reply({"id": rid, "ok": False, "error": f"{type(e).__name__}: {e}"[:400]})
    return 0


if __name__ == "__main__":
    sys.exit(main())
