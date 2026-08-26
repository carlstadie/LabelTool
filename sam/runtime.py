"""SAM runtime backends.

Two implementations behind one interface:

  OnnxBackend   - onnxruntime, ~50 MB install, fastest CPU path. Needs an
                  exported encoder.onnx + decoder.onnx (see INTEGRATION.md).
  TorchBackend  - torch + mobile_sam/segment_anything, heavier install but
                  takes the official .pth checkpoints directly and runs fp16
                  on CUDA.

Both expose:
    encode(rgb_hwc_uint8) -> np.ndarray  (1, 256, 64, 64) float32
    decode(embedding, points, labels, box, mask_input, orig_hw) -> (mask, iou, low_res)

The split matters: encode is the expensive half and gets cached; decode is
10-50 ms on any device and runs per click.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from pathlib import Path

import numpy as np

from .config import SAMConfig

log = logging.getLogger(__name__)

PIXEL_MEAN = np.array([123.675, 116.28, 103.53], dtype=np.float32)
PIXEL_STD = np.array([58.395, 57.12, 57.375], dtype=np.float32)

# encoder id -> (torch model builder name, expected checkpoint filename stem)
ENCODER_SPECS = {
    "mobile_sam": ("vit_t", "mobile_sam"),
    "vit_b": ("vit_b", "sam_vit_b_01ec64"),
    "vit_l": ("vit_l", "sam_vit_l_0b3195"),
    "vit_h": ("vit_h", "sam_vit_h_4b8939"),
}


class DeviceReport:
    """What the admin panel and startup banner read."""

    def __init__(self, requested: str, resolved: str, backend: str,
                 encoder: str, on_cuda: bool, note: str = "", gpu_vendor: str = ""):
        self.requested = requested
        self.resolved = resolved
        self.backend = backend
        self.encoder = encoder
        self.on_cuda = on_cuda          # kept for backward compat: True for any GPU (NVIDIA or AMD)
        self.gpu_vendor = gpu_vendor    # "nvidia" | "amd" | ""
        self.note = note

    def as_dict(self) -> dict:
        return {
            "requested_device": self.requested,
            "resolved_device": self.resolved,
            "backend": self.backend,
            "encoder": self.encoder,
            "on_cuda": self.on_cuda,
            "on_gpu": self.on_cuda,
            "gpu_vendor": self.gpu_vendor,
            "note": self.note,
        }


def _torch_gpu_vendor() -> str:
    """'nvidia' | 'amd' | '' — which build of torch is installed, if any.
    A ROCm build of torch answers torch.cuda.is_available()/'cuda:0' exactly
    like a CUDA build does (HIP is mapped onto the same namespace), so no
    other code path needs to change — this is purely for status reporting.
    """
    try:
        import torch
        if getattr(torch.version, "hip", None):
            return "amd"
        if getattr(torch.version, "cuda", None):
            return "nvidia"
    except Exception:
        pass
    return ""


def _cuda_available_torch() -> bool:
    try:
        import torch
        return bool(torch.cuda.is_available())
    except Exception:
        return False


_ONNX_GPU_PROVIDERS = ("CUDAExecutionProvider", "ROCMExecutionProvider", "MIGraphXExecutionProvider")


def _cuda_available_onnx() -> bool:
    try:
        import onnxruntime as ort
        return any(p in ort.get_available_providers() for p in _ONNX_GPU_PROVIDERS)
    except Exception:
        return False


def _onnx_gpu_vendor(available_providers) -> str:
    if "CUDAExecutionProvider" in available_providers:
        return "nvidia"
    if any(p in available_providers for p in ("ROCMExecutionProvider", "MIGraphXExecutionProvider")):
        return "amd"
    return ""


def resolve_plan(cfg: SAMConfig) -> tuple[str, str, str]:
    """Decide (backend, encoder, device) from the config's 'auto' values.

    Policy: CUDA machines get torch + vit_h (best quality, fp16, no export
    step). CPU machines get onnx + mobile_sam (only combination that keeps
    an encode under a second).
    """
    want_cuda = cfg.device != "cpu"
    torch_cuda = want_cuda and _cuda_available_torch()
    onnx_cuda = want_cuda and _cuda_available_onnx()
    on_cuda = torch_cuda or onnx_cuda

    backend = cfg.backend
    if backend == "auto":
        backend = "torch" if torch_cuda else "onnx"

    encoder = cfg.encoder
    if encoder == "auto":
        encoder = "vit_h" if on_cuda else "mobile_sam"

    device = cfg.device
    if device == "auto":
        device = "cuda:0" if on_cuda else "cpu"

    return backend, encoder, device


def preprocess(rgb: np.ndarray, tile_px: int) -> np.ndarray:
    """HWC uint8 -> NCHW float32, SAM-normalised, padded to tile_px square.

    Our supertiles are already exactly tile_px square so the pad is a no-op,
    but keep it general: the selftest and any future non-square input rely
    on it.
    """
    if rgb.dtype != np.uint8:
        raise TypeError(f"expected uint8 RGB, got {rgb.dtype}")
    if rgb.ndim != 3 or rgb.shape[2] != 3:
        raise ValueError(f"expected HxWx3, got {rgb.shape}")

    x = (rgb.astype(np.float32) - PIXEL_MEAN) / PIXEL_STD
    h, w = x.shape[:2]
    if (h, w) != (tile_px, tile_px):
        pad = np.zeros((tile_px, tile_px, 3), dtype=np.float32)
        pad[:h, :w] = x[:tile_px, :tile_px]
        x = pad
    return np.transpose(x, (2, 0, 1))[None]  # 1,3,H,W


class SAMBackend(ABC):
    def __init__(self, cfg: SAMConfig, encoder: str, device: str):
        self.cfg = cfg
        self.encoder = encoder
        self.device = device

    @abstractmethod
    def encode(self, rgb: np.ndarray) -> np.ndarray: ...

    @abstractmethod
    def decode(self, embedding, points, labels, box, mask_input, orig_hw): ...

    @abstractmethod
    def report(self) -> DeviceReport: ...


# --------------------------------------------------------------------------
# ONNX
# --------------------------------------------------------------------------

class OnnxBackend(SAMBackend):
    def __init__(self, cfg: SAMConfig, encoder: str, device: str):
        super().__init__(cfg, encoder, device)
        import onnxruntime as ort

        self.ort = ort
        enc_path = Path(cfg.model_dir) / f"{encoder}_encoder.onnx"
        dec_path = Path(cfg.model_dir) / f"{encoder}_decoder.onnx"
        for p in (enc_path, dec_path):
            if not p.exists():
                raise FileNotFoundError(
                    f"missing {p}. See INTEGRATION.md for the export step."
                )

        so = ort.SessionOptions()
        if cfg.intra_op_threads > 0:
            so.intra_op_num_threads = cfg.intra_op_threads
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        providers = self._providers(device)
        self.enc = ort.InferenceSession(str(enc_path), so, providers=providers)
        self.dec = ort.InferenceSession(str(dec_path), so, providers=providers)

        active = self.enc.get_providers()[0]
        self._on_cuda = active in _ONNX_GPU_PROVIDERS
        self._gpu_vendor = _onnx_gpu_vendor([active]) if self._on_cuda else ""
        self._note = ""
        if device.startswith("cuda") and not self._on_cuda:
            self._note = (
                f"requested {device} but no GPU execution provider is active "
                f"(available: {ort.get_available_providers()}). Running on CPU. "
                "For NVIDIA, check the onnxruntime-gpu / CUDA version matrix; "
                "for AMD, install onnxruntime-rocm instead of plain onnxruntime."
            )
            if cfg.strict_device:
                raise RuntimeError(self._note)
            log.info("SAM: %s", self._note)

        self._enc_input = self.enc.get_inputs()[0]
        log.info(
            "SAM onnx: ort=%s providers=%s encoder=%s input=%s%s",
            ort.__version__, self.enc.get_providers(), encoder,
            self._enc_input.name, self._enc_input.shape,
        )

    def _providers(self, device: str):
        avail = self.ort.get_available_providers()
        gpu_providers = [p for p in _ONNX_GPU_PROVIDERS if p in avail]
        if device == "cpu" or not gpu_providers:
            return ["CPUExecutionProvider"]
        opts = {}
        if device.startswith("cuda:"):
            opts["device_id"] = int(device.split(":", 1)[1])
        # Try whichever GPU provider is actually installed (CUDA for NVIDIA,
        # ROCm/MIGraphX for AMD) in preference order, then fall back to CPU.
        # CPU stays last even in strict mode so the session builds and we can
        # report *why* it fell back, rather than dying with an opaque ORT error.
        return [(gpu_providers[0], opts), "CPUExecutionProvider"]

    def encode(self, rgb: np.ndarray) -> np.ndarray:
        # samexporter emits a float NCHW input; some exports take raw uint8
        # HWC and normalise internally. Dispatch on the declared type.
        if "uint8" in str(self._enc_input.type):
            feed = {self._enc_input.name: rgb.astype(np.uint8)}
        else:
            feed = {self._enc_input.name: preprocess(rgb, self.cfg.tile_px)}
        return self.enc.run(None, feed)[0].astype(np.float32)

    def decode(self, embedding, points, labels, box, mask_input, orig_hw):
        coords, lbls = _assemble_prompts(points, labels, box)
        if mask_input is None:
            mask_input = np.zeros((1, 1, 256, 256), dtype=np.float32)
            has_mask = np.zeros(1, dtype=np.float32)
        else:
            has_mask = np.ones(1, dtype=np.float32)

        out = self.dec.run(None, {
            "image_embeddings": embedding.astype(np.float32),
            "point_coords": coords[None].astype(np.float32),
            "point_labels": lbls[None].astype(np.float32),
            "mask_input": mask_input.astype(np.float32),
            "has_mask_input": has_mask,
            "orig_im_size": np.array(orig_hw, dtype=np.float32),
        })
        masks, iou, low_res = out[0], out[1], out[2]
        return masks, iou, low_res

    def report(self) -> DeviceReport:
        return DeviceReport(
            self.cfg.device,
            "cuda" if self._on_cuda else "cpu",
            "onnx", self.encoder, self._on_cuda, self._note,
            gpu_vendor=self._gpu_vendor,
        )


# --------------------------------------------------------------------------
# Torch
# --------------------------------------------------------------------------

class TorchBackend(SAMBackend):
    def __init__(self, cfg: SAMConfig, encoder: str, device: str):
        super().__init__(cfg, encoder, device)
        import torch

        self.torch = torch
        model_type, stem = ENCODER_SPECS[encoder]
        ckpt = Path(cfg.model_dir) / f"{stem}.pt"
        if not ckpt.exists():
            ckpt = Path(cfg.model_dir) / f"{stem}.pth"
        if not ckpt.exists():
            raise FileNotFoundError(
                f"missing checkpoint for {encoder} in {cfg.model_dir}. "
                "See INTEGRATION.md."
            )

        if encoder == "mobile_sam":
            from mobile_sam import sam_model_registry
        else:
            from segment_anything import sam_model_registry

        requested = device
        if device.startswith("cuda") and not torch.cuda.is_available():
            self._note = (
                f"requested {device} but torch.cuda.is_available() is False. "
                "Running on CPU."
            )
            if cfg.strict_device:
                raise RuntimeError(self._note)
            log.info("SAM: %s", self._note)
            device = "cpu"
        else:
            self._note = ""

        self.model = sam_model_registry[model_type](checkpoint=str(ckpt))
        self.model.to(device).eval()
        self._on_cuda = device.startswith("cuda")
        self._gpu_vendor = _torch_gpu_vendor() if self._on_cuda else ""
        self._dev = device
        self._requested = requested
        # fp16 on CUDA roughly halves encode time on Ampere and later; the
        # embedding is cached as fp16 anyway. ROCm builds of torch answer to
        # the same "cuda" device string/autocast context (HIP is mapped onto
        # the CUDA namespace), so this applies unchanged on AMD GPUs too.
        self._autocast = self._on_cuda

        log.info("SAM torch: encoder=%s device=%s vendor=%s fp16=%s",
                 encoder, device, self._gpu_vendor or "cpu", self._autocast)

    def encode(self, rgb: np.ndarray) -> np.ndarray:
        torch = self.torch
        x = torch.from_numpy(preprocess(rgb, self.cfg.tile_px)).to(self._dev)
        with torch.no_grad():
            if self._autocast:
                with torch.autocast("cuda", dtype=torch.float16):
                    emb = self.model.image_encoder(x)
            else:
                emb = self.model.image_encoder(x)
        return emb.float().cpu().numpy()

    def decode(self, embedding, points, labels, box, mask_input, orig_hw):
        torch = self.torch
        coords, lbls = _assemble_prompts(points, labels, box)
        emb = torch.from_numpy(embedding).to(self._dev)

        pt = (torch.from_numpy(coords[None]).float().to(self._dev),
              torch.from_numpy(lbls[None]).float().to(self._dev))
        dense_in = None
        if mask_input is not None:
            dense_in = torch.from_numpy(mask_input).float().to(self._dev)

        with torch.no_grad():
            sparse, dense = self.model.prompt_encoder(
                points=pt, boxes=None, masks=dense_in
            )
            low_res, iou = self.model.mask_decoder(
                image_embeddings=emb,
                image_pe=self.model.prompt_encoder.get_dense_pe(),
                sparse_prompt_embeddings=sparse,
                dense_prompt_embeddings=dense,
                multimask_output=True,
            )
            masks = self.model.postprocess_masks(
                low_res,
                input_size=(self.cfg.tile_px, self.cfg.tile_px),
                original_size=tuple(orig_hw),
            )
            masks = (masks > self.model.mask_threshold)

        return (masks.cpu().numpy(), iou.cpu().numpy(),
                low_res.cpu().numpy())

    def report(self) -> DeviceReport:
        return DeviceReport(
            self._requested, self._dev, "torch",
            self.encoder, self._on_cuda, self._note,
            gpu_vendor=self._gpu_vendor,
        )


def _assemble_prompts(points, labels, box):
    """Build the (N,2) coord / (N,) label arrays SAM expects.

    Label convention: 1 = include, 0 = exclude, 2/3 = box corners,
    -1 = padding. The padding point is required when there is no box.
    """
    coords, lbls = [], []
    if box is not None:
        x0, y0, x1, y1 = box
        coords += [[x0, y0], [x1, y1]]
        lbls += [2, 3]
    if points is not None and len(points):
        coords += [list(p) for p in points]
        lbls += list(labels)
    if box is None:
        coords.append([0.0, 0.0])
        lbls.append(-1)
    if not coords:
        raise ValueError("no prompts given")
    return np.array(coords, dtype=np.float32), np.array(lbls, dtype=np.float32)


def build_backend(cfg: SAMConfig) -> SAMBackend:
    backend, encoder, device = resolve_plan(cfg)
    if backend == "onnx":
        return OnnxBackend(cfg, encoder, device)
    if backend == "torch":
        return TorchBackend(cfg, encoder, device)
    raise ValueError(f"unknown backend {backend!r}")