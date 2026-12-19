#!/usr/bin/env python3
"""Build-time helper to download BAAI/bge-small-en-v1.5 ONNX assets for strictly offline use."""
from __future__ import annotations

import argparse
from pathlib import Path

import requests

HF_BASE = "https://huggingface.co/BAAI/bge-small-en-v1.5/resolve/main"
FILES = {
    "tokenizer.json": f"{HF_BASE}/tokenizer.json",
    "model_quantized.onnx": f"{HF_BASE}/onnx/model_quantized.onnx",
}


def download_bge_onnx(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for filename, url in FILES.items():
        dest = out_dir / filename
        if dest.is_file() and dest.stat().st_size > 1000:
            print(f"Already present: {dest} ({dest.stat().st_size} bytes)")
            continue
        print(f"Downloading {url} -> {dest}")
        with requests.get(url, stream=True, timeout=120) as resp:
            if resp.status_code == 404 and filename == "model_quantized.onnx":
                fallback_url = f"{HF_BASE}/onnx/model.onnx"
                dest = out_dir / "model.onnx"
                print(f"Fallback downloading {fallback_url} -> {dest}")
                with requests.get(fallback_url, stream=True, timeout=120) as fresp:
                    fresp.raise_for_status()
                    with dest.open("wb") as fh:
                        for chunk in fresp.iter_content(chunk_size=65536):
                            fh.write(chunk)
                continue
            resp.raise_for_status()
            with dest.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    fh.write(chunk)
        print(f"Saved {dest} ({dest.stat().st_size / (1024 * 1024):.1f} MiB)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Download offline BGE-small ONNX embedding assets.")
    parser.add_argument("--out", type=Path, default=Path("models/bge-small-en-v1.5"))
    args = parser.parse_args()
    download_bge_onnx(args.out)


if __name__ == "__main__":
    main()
