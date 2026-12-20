"""Tesseract 5 Telugu (tessdata_best LSTM) adapter."""

from __future__ import annotations

import csv
import functools
import io
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from src.common.io import sha256_file
from src.common.manifest import resolve_tesseract_command
from src.ocr.base import OCRProvider
from src.ocr.layout import order_ocr_blocks_geometrically


@functools.lru_cache(maxsize=16)
def _cached_traineddata_sha256(path_str: str, mtime_ns: int, size: int) -> str:
    """Cache traineddata SHA-256 by resolved path, mtime, and byte size."""
    _ = (mtime_ns, size)
    return sha256_file(Path(path_str))


@functools.lru_cache(maxsize=8)
def _cached_tesseract_version(tesseract_cmd: str) -> str:
    """Query `tesseract --version` once per binary path."""
    proc = subprocess.run([tesseract_cmd, "--version"], capture_output=True, check=True)
    lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
    return lines[0].strip() if lines else "unknown"


def parse_tesseract_tsv(tsv_text: str) -> list[dict[str, Any]]:
    """Parse Tesseract TSV output into ordered text-line blocks with bounding boxes."""
    lines_by_key: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    reader = csv.DictReader(io.StringIO(tsv_text), delimiter="\t", quoting=csv.QUOTE_NONE)

    for row in reader:
        if row.get("level") != "5":
            continue
        word_text = row.get("text") or ""
        if not word_text.strip():
            continue
        key = (
            str(row.get("page_num", "1")),
            str(row.get("block_num", "0")),
            str(row.get("par_num", "0")),
            str(row.get("line_num", "0")),
        )
        left = int(row.get("left", 0))
        top = int(row.get("top", 0))
        width = int(row.get("width", 0))
        height = int(row.get("height", 0))
        try:
            conf_val = float(row.get("conf", -1))
        except (TypeError, ValueError):
            conf_val = -1.0

        lines_by_key.setdefault(key, []).append(
            {
                "text": word_text,
                "left": left,
                "top": top,
                "right": left + width,
                "bottom": top + height,
                "conf": conf_val if conf_val >= 0 else None,
            }
        )

    blocks: list[dict[str, Any]] = []
    for block_idx, words in enumerate(lines_by_key.values()):
        x1 = min(w["left"] for w in words)
        y1 = min(w["top"] for w in words)
        x2 = max(w["right"] for w in words)
        y2 = max(w["bottom"] for w in words)
        confs = [w["conf"] for w in words if w["conf"] is not None]
        mean_conf = round(sum(confs) / len(confs), 4) if confs else None
        polygon = [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        blocks.append(
            {
                "block_index": block_idx,
                "block_type": "text_line",
                "text": " ".join(w["text"] for w in words),
                "confidence": mean_conf,
                "polygon": polygon,
                "bbox": [x1, y1, x2, y2],
                "reading_order": block_idx,
            }
        )
    return order_ocr_blocks_geometrically(blocks)


class TesseractOCRProvider(OCRProvider):
    """Tesseract 5 LSTM provider configured for Telugu tessdata_best."""

    engine_name = "tesseract"

    def __init__(
        self,
        tessdata_dir: Path | str = Path("models/tesseract/tessdata"),
        lang: str = "tel",
        oem: int = 1,
        psm: int = 6,
        tesseract_cmd: str | None = None,
        timeout_sec: float | None = 180.0,
        omp_thread_limit: int | None = None,
    ) -> None:
        if lang != "tel":
            raise ValueError(f"Phase 1 requires Tesseract Telugu lang='tel', got {lang!r}.")
        if oem != 1:
            raise ValueError(f"Phase 1 requires Tesseract LSTM engine --oem 1, got {oem}.")

        self.tessdata_dir = Path(tessdata_dir)
        self.traineddata_path = self.tessdata_dir / f"{lang}.traineddata"
        if not self.traineddata_path.is_file():
            raise FileNotFoundError(
                f"Missing Tesseract traineddata file: {self.traineddata_path}. "
                "Download official tessdata_best/tel.traineddata first."
            )

        self.lang = lang
        self.oem = oem
        self.psm = int(psm)
        self.tesseract_cmd = resolve_tesseract_command(tesseract_cmd)
        self.timeout_sec = float(timeout_sec) if timeout_sec is not None else None
        self.omp_thread_limit = max(1, int(omp_thread_limit)) if omp_thread_limit is not None else None
        st = self.traineddata_path.stat()
        self.traineddata_sha256 = _cached_traineddata_sha256(
            str(self.traineddata_path.resolve()),
            st.st_mtime_ns,
            st.st_size,
        )
        self._version_str = self._read_version()

    def _read_version(self) -> str:
        return _cached_tesseract_version(self.tesseract_cmd)

    def provider_metadata(self) -> dict[str, Any]:
        return {
            "engine": self.engine_name,
            "engine_version": self._version_str,
            "model_id": f"tesseract:{self.lang}:tessdata_best:oem{self.oem}:psm{self.psm}",
            "traineddata_path": str(self.traineddata_path),
            "traineddata_sha256": self.traineddata_sha256,
            "cold_start_ms": None,
            "config": {
                "lang": self.lang,
                "oem": self.oem,
                "psm": self.psm,
                "tessdata_dir": str(self.tessdata_dir),
                "traineddata_sha256": self.traineddata_sha256,
            },
        }

    def recognize(self, image_path: str | Path) -> dict[str, Any]:
        """Run Tesseract CLI on one PNG image, capturing verbatim TXT and TSV."""
        img = Path(image_path)
        if not img.is_file():
            raise FileNotFoundError(f"OCR input image not found: {img}")

        with tempfile.TemporaryDirectory() as tmp_dir:
            out_base = Path(tmp_dir) / "tesseract_out"
            cmd = [
                self.tesseract_cmd,
                str(img),
                str(out_base),
                "-l",
                self.lang,
                "--oem",
                str(self.oem),
                "--psm",
                str(self.psm),
                "--tessdata-dir",
                str(self.tessdata_dir),
                "-c",
                "tessedit_create_tsv=1",
                "-c",
                "tessedit_create_txt=1",
            ]
            t0 = time.perf_counter()
            run_env: dict[str, str] | None = None
            if self.omp_thread_limit is not None:
                run_env = dict(os.environ)
                run_env["OMP_THREAD_LIMIT"] = str(self.omp_thread_limit)
                run_env["OMP_NUM_THREADS"] = str(self.omp_thread_limit)
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=self.timeout_sec, env=run_env)
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError(
                    f"Tesseract timed out after {self.timeout_sec}s on {img.name}"
                ) from exc
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            if proc.returncode != 0:
                stderr_msg = proc.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"Tesseract failed (rc={proc.returncode}): {stderr_msg}")

            raw_txt = (out_base.with_suffix(".txt")).read_text(encoding="utf-8", errors="replace")
            raw_tsv = (out_base.with_suffix(".tsv")).read_text(encoding="utf-8", errors="replace")

        blocks = parse_tesseract_tsv(raw_tsv)
        # Preserve raw Tesseract output verbatim (strip only trailing form-feed / final newline).
        page_text = raw_txt.rstrip("\f").rstrip("\r\n")
        meta = self.provider_metadata()

        return {
            "engine": self.engine_name,
            "engine_version": meta["engine_version"],
            "model_id": meta["model_id"],
            "config": meta["config"],
            "elapsed_ms": elapsed_ms,
            "cold_start_ms": None,
            "text": page_text,
            "blocks": blocks,
            "raw_payload": {
                "format": "tesseract_txt_tsv",
                "traineddata_sha256": self.traineddata_sha256,
                "txt": raw_txt,
                "tsv": raw_tsv,
            },
        }
