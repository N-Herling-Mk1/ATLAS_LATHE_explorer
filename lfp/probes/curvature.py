"""Hessian spectrum ends (Lanczos by default; shifted power iteration kept for comparison) and trace
(Hutchinson), via Hessian-vector products."""
from __future__ import annotations

import math

import torch

from ..adapter import RunHandle
from ._util import _EPS, _eval_mode, _f, _flat, _grads, _named_params


class _HVP:
    """Hessian-vector products of the total loss, graph built once."""

    def __init__(self, h: RunHandle):
        self.model = h.model
        self.params = [p for _, p in _named_params(self.model)]
        terms = h.loss_terms(self.model, h.probe_batch)
        self.total = h.total(terms)
        self.g = _grads(self.total, self.params, retain=True, create=True)

    def __call__(self, vec):
        hv = torch.autograd.grad(self.g, self.params, grad_outputs=vec, retain_graph=True, allow_unused=True)
        return [torch.zeros_like(p) if x is None else x.detach() for x, p in zip(hv, self.params)]


_NONFINITE = ("non-finite Hessian-vector product: the loss is not twice differentiable as implemented "
              "(typical cause: sqrt or cdist at zero distance inside DisCo)")


def _power(hvp, shift, iters, tol, gen):
    """Dominant eigenvalue of (H - shift*I). Returns (value, history, converged, error)."""
    v = [torch.randn(p.shape, generator=gen).to(p.device, p.dtype) for p in hvp.params]
    nv = _flat(v).norm()
    v = [x / nv for x in v]
    lam, hist = None, []
    for _ in range(iters):
        hv = hvp(v)
        if shift:
            hv = [a - shift * b for a, b in zip(hv, v)]
        if not torch.isfinite(_flat(hv)).all():
            return None, hist, False, _NONFINITE
        new = _f(torch.dot(_flat(v), _flat(hv)))
        hist.append(new)
        n = _flat(hv).norm()
        if n <= 0:
            return new, hist, True, None
        v = [x / n for x in hv]
        if lam is not None and abs(new - lam) <= tol * (abs(new) + _EPS):
            return new, hist, True, None
        lam = new
    return lam, hist, False, None


class _NonFinite(Exception):
    pass


def _ends_dense(hvp, n):
    """Exact spectrum ends for small parameter counts: build H column by column (n HVPs)."""
    import numpy as np
    shapes = [p.shape for p in hvp.params]
    cols = []
    for j in range(n):
        e = torch.zeros(n, dtype=hvp.params[0].dtype, device=hvp.params[0].device)
        e[j] = 1.0
        parts, k = [], 0
        for sh in shapes:
            z = int(math.prod(sh)) if len(sh) else 1
            parts.append(e[k:k + z].reshape(sh))
            k += z
        col = _flat(hvp(parts))
        if not torch.isfinite(col).all():
            raise _NonFinite
        cols.append(col.double().cpu().numpy())
    H = np.stack(cols, axis=1)
    w = np.linalg.eigvalsh(0.5 * (H + H.T))
    return float(w[-1]), float(w[0]), n


def _ends_lanczos(hvp, n, tol, seed):
    """Both spectrum ends by implicitly restarted Lanczos (ARPACK eigsh) on Hessian-vector products."""
    import numpy as np
    from scipy.sparse.linalg import ArpackNoConvergence, LinearOperator, eigsh
    shapes = [p.shape for p in hvp.params]
    sizes = [int(math.prod(sh)) if len(sh) else 1 for sh in shapes]
    dev, dt = hvp.params[0].device, hvp.params[0].dtype
    count = {"mv": 0}

    def mv(x):
        count["mv"] += 1
        x = torch.as_tensor(np.asarray(x, dtype=np.float64).ravel(), dtype=dt, device=dev)
        parts, k = [], 0
        for sh, z in zip(shapes, sizes):
            parts.append(x[k:k + z].reshape(sh))
            k += z
        out = _flat(hvp(parts))
        if not torch.isfinite(out).all():
            raise _NonFinite
        return out.double().cpu().numpy()

    op = LinearOperator((n, n), matvec=mv, dtype=np.float64)
    v0 = np.random.default_rng(seed).standard_normal(n)
    ends, conv = {}, True
    for which in ("LA", "SA"):
        try:
            ends[which] = float(eigsh(op, k=1, which=which, tol=tol, v0=v0, return_eigenvectors=False)[0])
        except ArpackNoConvergence as e:      # keep the partial estimate, flag it
            conv = False
            ends[which] = float(e.eigenvalues[0]) if len(e.eigenvalues) else None
    return ends["LA"], ends["SA"], count["mv"], conv


def hessian_top_eig(h: RunHandle, iters: int = 50, tol: float = 1e-3, seed: int = 0,
                    method: str = "lanczos", lanczos_tol: float = 1e-6, dense_max: int = 400) -> dict:
    """Both ends of the Hessian spectrum.

    top_eig   dominant eigenvalue (largest MAGNITUDE; may be negative)
    lam_max   largest algebraic eigenvalue  (sharpest upward curvature)
    lam_min   smallest algebraic eigenvalue (most negative curvature)

    method "lanczos" (default): ARPACK eigsh on Hessian-vector products for each end; exact dense eigvalsh
    when the model has <= dense_max parameters. Requires scipy.
    method "power": the original shifted power iteration (iters, tol). Kept for comparison only: on network
    Hessians its stopping rule fires early -- the second pass lands in the near-zero bulk, so its lam_min
    reads ~0 when the true minimum is clearly negative, and a dominant negative eigenvalue can corrupt
    lam_max (checked against Lanczos on TRUSS Stage 1, 2026-11-20).
    Negative curvature on the probe batch is normal: it is held-out data, not the batch the optimizer
    converged on.
    """
    with _eval_mode(h.model):
        hvp = _HVP(h)
        if method == "lanczos":
            n = sum(p.numel() for p in hvp.params)
            try:
                if n <= dense_max:
                    lam_max, lam_min, mvs = _ends_dense(hvp, n)
                    conv = True
                else:
                    lam_max, lam_min, mvs, conv = _ends_lanczos(hvp, n, lanczos_tol, seed)
            except _NonFinite:
                return {"top_eig": None, "lam_max": None, "lam_min": None, "iters": 0, "converged": False,
                        "method": method, "error": _NONFINITE}
            cand = [v for v in (lam_max, lam_min) if v is not None]
            top = max(cand, key=abs) if cand else None
            return {"top_eig": top, "lam_max": lam_max, "lam_min": lam_min, "iters": mvs, "converged": conv,
                    "method": "dense" if n <= dense_max else "lanczos", "n_params": n}
        gen = torch.Generator().manual_seed(seed)
        dom, hist1, conv1, err = _power(hvp, 0.0, iters, tol, gen)
        if err:
            return {"top_eig": None, "lam_max": None, "lam_min": None, "iters": len(hist1),
                    "converged": False, "history": hist1, "error": err, "method": "power"}
        mu, hist2, conv2, err = _power(hvp, dom, iters, tol, gen)
    other = None if (mu is None or err) else mu + dom
    if other is None:
        lam_max, lam_min = (dom, None) if dom >= 0 else (None, dom)
    else:
        lam_max, lam_min = max(dom, other), min(dom, other)
    return {"top_eig": dom, "lam_max": lam_max, "lam_min": lam_min, "iters": len(hist1) + len(hist2),
            "converged": bool(conv1 and conv2), "history": hist1, "history_shifted": hist2, "method": "power"}


def hessian_trace(h: RunHandle, samples: int = 32, seed: int = 0) -> dict:
    """Hutchinson estimate of tr(H) with Rademacher probes; returns mean and standard error."""
    with _eval_mode(h.model):
        hvp = _HVP(h)
        gen = torch.Generator().manual_seed(seed + 1)
        vals = []
        for _ in range(samples):
            v = [(torch.randint(0, 2, p.shape, generator=gen) * 2 - 1).to(p.device, p.dtype) for p in hvp.params]
            vals.append(_f(torch.dot(_flat(v), _flat(hvp(v)))))
    if not all(math.isfinite(x) for x in vals):
        return {"trace": None, "trace_se": None, "samples": samples,
                "error": "non-finite Hessian-vector product (see hessian_top_eig)"}
    m = sum(vals) / len(vals)
    se = math.sqrt(sum((x - m) ** 2 for x in vals) / max(1, len(vals) - 1) / len(vals))
    return {"trace": m, "trace_se": se, "samples": samples}
