#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = ["veloxq-sdk>=1.1.1"]
# ///
"""Upload a model to VeloxQ, read a job's verified result, upload its report summary.

    large_model.py upload MODEL [--initial-states STATES]
    large_model.py result JOB_ID --model MODEL [--top 5] [--out result.json]
    large_model.py report [--summary summary.json] [--view view.json]

MODEL is a JSON spec in the format `submit_job` takes inline, a `.npz` file
with the same content as arrays (`type`, `i`, `j`, `value`, `linear`), or an
HDF5 file in the platform's layout (group `Ising`). STATES is a JSON list of
states, a `.npy` matrix of states, or a result document written by `result`,
whose `top` samples become the states.

`upload` prints the file id for `submit_job`. `result` downloads the job's
result file and reads it a block of samples at a time. It writes the
document `get_result` returns, with every energy recomputed from MODEL, and
`summary.json`, the numbers the `report` tool draws. A result whose platform
energies disagree with the recomputed ones by more than a constant offset is
an error. `report` uploads the summary, with the view when one is given, and
prints the `summary_file_id` for the `report` tool.

The model is held in memory, about 100 bytes per coupling while it is
loaded. A result is never held whole.

The token and API URL that the `session_token` tool returns are read from
VELOXQ_TOKEN and VELOXQ_API_URL.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

# The spec parsing, the result document and the report summary below follow
# veloxq_mcp/models.py, results.py and report.py of the VeloxQ MCP server, so
# that a model uploaded here is read, checked and drawn exactly as an inline
# one. The model file follows the SDK's File._write_ising_hdf5. Keep them in
# sync.

MAX_VARIABLES = 100_000_000
"""Largest variable count of a model, the platform's own scale. The biases are
held densely, so a stray huge index would otherwise allocate them all."""

TIE_RTOL = 1e-9
"""Two objective values closer than this, relative to their size, are a tie."""

ENERGY_RTOL = 1e-4
"""Allowed spread of (platform energy - recomputed energy) across samples,
relative to the largest recomputed magnitude."""

CHUNK_BYTES = 64 * 1024 * 1024
"""Working memory one block of samples may take, in each of a few arrays."""

SAMPLES_IN_JSON = 1_000_000
"""Most sample values `result` writes into its JSON document. Longer samples
go to a `.npz` file beside it."""

SUMMARY_FORMAT = "veloxq-report-summary/1"
MAX_SUMMARY_BYTES = 5_000_000
REPORT_TOP = 10              # best samples the report lists
COMPACT_VARIABLES = 64       # the report prints the states of a model this small
MAX_STRIP = 4096             # cells of the report's best-sample strip
FINE_VARIABLES = 300         # the report draws a model within both limits whole
FINE_COUPLINGS = 3000
COARSE_BLOCKS = (40, 20, 12)     # nodes of the report's block graph, fewer when dense


class ModelError(ValueError):
    """The spec or file does not describe a model unambiguously."""


class ResultError(ValueError):
    """The platform result cannot be trusted or decoded."""


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


@dataclass
class Model:
    """A quadratic model over variables ``0..n-1``, held as arrays.

    ``kind`` is ``"qubo"`` or ``"ising"``. ``biases`` has one entry per
    variable. ``rows``, ``cols`` and ``values`` hold each coupling once, with
    ``rows < cols``. ``labels`` name the variables when they are not
    ``0..n-1``.
    """

    kind: str
    biases: np.ndarray
    rows: np.ndarray
    cols: np.ndarray
    values: np.ndarray
    offset: float = 0.0
    labels: list[str] | None = None

    def __post_init__(self) -> None:
        self.biases = np.asarray(self.biases, dtype=float)
        self.rows = np.asarray(self.rows, dtype=np.int64)
        self.cols = np.asarray(self.cols, dtype=np.int64)
        self.values = np.asarray(self.values, dtype=float)
        if self.biases.ndim != 1 or self.biases.size == 0:
            raise ModelError("the model has no variables")
        if self.n > MAX_VARIABLES:
            raise ModelError(f"the model has {self.n} variables, above the limit of "
                             f"{MAX_VARIABLES}")
        if not self.rows.shape == self.cols.shape == self.values.shape or self.rows.ndim != 1:
            raise ModelError("rows, cols and values must be vectors of one length")
        if self.rows.size and (self.rows.min() < 0 or self.cols.max() >= self.n):
            raise ModelError(f"coupling indices must lie in 0..{self.n - 1}")
        if not (self.rows < self.cols).all():
            raise ModelError("couplings must have rows < cols")
        if not (np.isfinite(self.biases).all() and np.isfinite(self.values).all()):
            raise ModelError("coefficients must be finite numbers")
        if self.labels is not None and len(self.labels) != self.n:
            raise ModelError(f"{len(self.labels)} labels for {self.n} variables")

    @property
    def n(self) -> int:
        return len(self.biases)

    @property
    def vartype(self) -> str:
        return "BINARY" if self.kind == "qubo" else "SPIN"

    @property
    def domain(self) -> tuple[int, int]:
        return (0, 1) if self.kind == "qubo" else (-1, 1)

    def describe(self) -> dict[str, Any]:
        return {"type": self.kind, "vartype": self.vartype, "num_variables": self.n,
                "num_interactions": len(self.values)}


def energies(model: Model, states: np.ndarray, budget: int = CHUNK_BYTES) -> np.ndarray:
    """The objective of each row of ``states``, an int8 matrix in the domain
    of ``model``. No array made on the way is larger than ``budget`` bytes."""
    count = len(states)
    out = np.full(count, model.offset)
    if model.biases.any():
        width = max(1, budget // (8 * count))
        for a in range(0, model.n, width):
            out += states[:, a:a + width] @ model.biases[a:a + width]
    width = max(1, budget // (8 * count))
    for a in range(0, len(model.values), width):
        b = a + width
        out += (states[:, model.rows[a:b]] * states[:, model.cols[a:b]]) @ model.values[a:b]
    return out


def _couplings(i, j, v, *, combine: str):
    """Canonical coupling arrays from off-diagonal triples: each pair once,
    ``rows < cols``, ordered by row and then column. A pair given more than
    once, in either order, is summed (``combine="sum"``) or must carry one
    value (``combine="same"``)."""
    i, j, v = (np.asarray(i, dtype=np.int64), np.asarray(j, dtype=np.int64),
               np.asarray(v, dtype=float))
    if not np.isfinite(v).all():
        raise ModelError("coefficients must be finite numbers")
    if not i.size:
        return i, j, v
    lo, hi = np.minimum(i, j), np.maximum(i, j)
    span = int(hi.max()) + 1
    # One int64 per pair: lo, hi < span <= MAX_VARIABLES keeps the key below 2**62.
    key = lo * span + hi
    uniq, first, inverse = np.unique(key, return_index=True, return_inverse=True)
    if combine == "sum":
        values = np.bincount(inverse, weights=v, minlength=len(uniq))
    else:
        values = v[first]
        off = np.flatnonzero(~np.isclose(v, values[inverse]))
        if off.size:
            k = int(off[0])
            raise ModelError(f"coupling ({lo[k]},{hi[k]}) is given with two values, "
                             f"{values[inverse[k]]} and {v[k]}")
    return *np.divmod(uniq, span), values


def _index(value: Any) -> int:
    """A variable index from JSON: an integer, an integral float or a numeral string."""
    if isinstance(value, bool):
        raise TypeError(f"index {value!r} is a boolean")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"index {value!r} is not a whole number")
        return int(value)
    return int(value)


def _triples(entries: list) -> tuple:
    """The ``[i, j, value]`` entries of a spec as three arrays. A list of
    plain numbers converts in one step; anything else is checked entry by
    entry so the error names the offending one."""
    if not entries:
        return (np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64), np.zeros(0))
    # A boolean index would convert to 0 or 1 unnoticed.
    plain = all(isinstance(e, list) and len(e) == 3 and not isinstance(e[0], bool)
                and not isinstance(e[1], bool) for e in entries)
    raw = None
    if plain:
        try:
            raw = np.asarray(entries)
        except ValueError:      # ragged nesting inside an entry
            pass
    if raw is not None and raw.ndim == 2 and raw.dtype.kind in "iuf":
        i, j, v = raw[:, 0], raw[:, 1], raw[:, 2].astype(float)
        whole = (np.abs(i) < 2**63) & (np.abs(j) < 2**63)
        if raw.dtype.kind == "f":
            whole &= np.isfinite(i) & np.isfinite(j) & (i == np.floor(i)) & (j == np.floor(j))
        if not whole.all():
            k = int(np.flatnonzero(~whole)[0])
            raise ModelError(f"quadratic entry {entries[k]!r} is not [i, j, value]")
        return i.astype(np.int64), j.astype(np.int64), v
    ii, jj, vv = [], [], []
    for entry in entries:
        try:
            i, j, v = entry
            ii.append(_index(i))
            jj.append(_index(j))
            vv.append(float(v))
        except (TypeError, ValueError) as err:
            raise ModelError(f"quadratic entry {entry!r} is not [i, j, value]") from err
    try:
        return (np.array(ii, dtype=np.int64), np.array(jj, dtype=np.int64),
                np.array(vv, dtype=float))
    except OverflowError:
        raise ModelError(f"variable index {max(ii + jj)} is above the limit of "
                         f"{MAX_VARIABLES - 1}") from None


def model_from_terms(kind: str, i, j, v, lin_idx, lin_val) -> Model:
    """The model of the couplings ``(i, j, v)`` and the linear terms
    ``lin_val`` at the variables ``lin_idx``. A pair given more than once is
    summed. A diagonal entry of a QUBO is a linear term."""
    if (i.size and i.min() < 0) or (j.size and j.min() < 0) or (lin_idx.size and lin_idx.min() < 0):
        raise ModelError("variable indices must be >= 0")
    n = 1 + max([-1] + [int(x.max()) for x in (i, j, lin_idx) if x.size])
    if n > MAX_VARIABLES:
        raise ModelError(f"variable index {n - 1} is above the limit of {MAX_VARIABLES - 1}")
    biases = np.zeros(n)
    np.add.at(biases, lin_idx, lin_val)
    diag = i == j
    if diag.any():
        if kind == "ising":
            k = int(i[diag][0])
            raise ModelError(f"ising model has a diagonal entry at ({k},{k}); "
                             "self-couplings are linear terms, put them in 'linear'")
        np.add.at(biases, i[diag], v[diag])
    rows, cols, values = _couplings(i[~diag], j[~diag], v[~diag], combine="sum")
    return Model(kind=kind, biases=biases, rows=rows, cols=cols, values=values)


def model_from_spec(spec: Any) -> Model:
    """Parse the JSON spec that `submit_job` takes inline."""
    if not isinstance(spec, dict):
        raise ModelError("the spec must be a JSON object")
    kind = spec.get("type")
    if kind not in ("qubo", "ising"):
        raise ModelError(f'spec "type" must be "qubo" or "ising", got {kind!r}')
    unknown = set(spec) - {"type", "quadratic", "matrix", "linear"}
    if unknown:
        raise ModelError(f"unknown spec keys {sorted(unknown)}; "
                         "allowed: type, quadratic, matrix, linear")
    if "quadratic" in spec and "matrix" in spec:
        raise ModelError('give either "quadratic" (triples) or "matrix" (dense), not both')

    entries = spec.get("quadratic", [])
    matrix = spec.get("matrix", [])
    lin = spec.get("linear", {})
    if not isinstance(entries, list) or not isinstance(matrix, list):
        raise ModelError('"quadratic" and "matrix" must be lists')
    if not isinstance(lin, (list, dict)):
        raise ModelError('"linear" must be a list of numbers or an {"i": value} map')
    i, j, v = _triples(entries)
    if matrix:
        try:
            dense = np.asarray(matrix, dtype=float)
            if dense.ndim != 2 or dense.shape[0] != dense.shape[1]:
                raise ValueError
        except (TypeError, ValueError) as err:
            raise ModelError('"matrix" must be a square matrix of numbers') from err
        mi, mj = np.nonzero(dense)
        i, j, v = np.r_[i, mi], np.r_[j, mj], np.r_[v, dense[mi, mj]]

    try:
        if isinstance(lin, dict):
            lin_idx = np.array([_index(k) for k in lin], dtype=np.int64)
            lin_val = np.array([float(x) for x in lin.values()], dtype=float)
        else:
            lin_val = np.asarray(lin, dtype=float)
            if lin_val.ndim != 1:
                raise ValueError
            # A zero in the list is not a term; only terms define variables.
            lin_idx = np.flatnonzero(lin_val)
            lin_val = lin_val[lin_idx]
    except (TypeError, ValueError, OverflowError) as err:
        raise ModelError('"linear" must be a list of numbers or an {"i": value} map') from err
    if len(set(lin_idx.tolist())) != len(lin_idx):
        raise ModelError('"linear" names a variable twice')
    return model_from_terms(kind, i, j, v, lin_idx, lin_val)


def model_from_npz(path: Path) -> Model:
    """Read a model stored as arrays, the spec's content without the JSON.

    ``type`` is ``"qubo"`` or ``"ising"``. ``i``, ``j`` and ``value`` are
    vectors of one length that hold the quadratic entries, and ``linear`` is
    the vector of linear terms. Each is optional and means what its spec key
    means: a pair given twice is summed, a diagonal entry of a QUBO is a
    linear term, and a zero in ``linear`` is not a term.
    """
    with np.load(path, allow_pickle=False) as data:
        unknown = set(data.files) - {"type", "i", "j", "value", "linear"}
        if unknown or "type" not in data.files:
            raise ModelError(f"{path} must hold the arrays type, i, j, value and linear; "
                             f"it holds {sorted(data.files)}")
        kind = str(data["type"])
        if kind not in ("qubo", "ising"):
            raise ModelError(f'{path}: "type" must be "qubo" or "ising", got {kind!r}')
        present = [k for k in ("i", "j", "value") if k in data.files]
        if present and len(present) != 3:
            raise ModelError(f"{path} holds {present} but not all of i, j and value")
        i, j, v = (data[k] if present else np.zeros(0, dtype=t)
                   for k, t in (("i", np.int64), ("j", np.int64), ("value", float)))
        lin = data["linear"] if "linear" in data.files else np.zeros(0)
    if not (i.ndim == j.ndim == v.ndim == 1 and len(i) == len(j) == len(v)):
        raise ModelError(f"{path}: i, j and value must be vectors of one length")
    if i.dtype.kind not in "iu" or j.dtype.kind not in "iu":
        raise ModelError(f"{path}: i and j must be integer arrays, got {i.dtype} and {j.dtype}")
    if v.dtype.kind not in "iuf" or lin.dtype.kind not in "iuf" or lin.ndim != 1:
        raise ModelError(f"{path}: value and linear must be vectors of numbers")
    if i.size and max(int(i.max()), int(j.max())) >= MAX_VARIABLES:
        raise ModelError(f"variable index {max(int(i.max()), int(j.max()))} is above the limit "
                         f"of {MAX_VARIABLES - 1}")
    lin = lin.astype(float)
    lin_idx = np.flatnonzero(lin)
    return model_from_terms(kind, i.astype(np.int64), j.astype(np.int64), v.astype(float),
                            lin_idx, lin[lin_idx])


def model_from_hdf5(path: Path) -> Model:
    """Read a model file in the platform's layout, as the SDK writes it.

    Group ``Ising`` holds ``biases``, a ``var_type`` attribute (SPIN when
    absent), an optional scalar ``offset``, optional ``labels``, and
    ``couplings``: a dense matrix or a CSC group of 1-based ``I``, ``J``,
    ``V``. The energy counts each pair once, ``J_ij s_i s_j`` with ``i < j``,
    and the platform stores the couplings symmetric. A file with diagonal
    couplings or with one triangle only is refused, because its energy
    convention is not the platform's.
    """
    import h5py

    with h5py.File(path, "r") as f:
        if "Ising" not in f:
            raise ModelError(f"{path} has no group 'Ising'; read it in a script and "
                             "write a JSON spec instead")
        group = f["Ising"]
        var_type = group.attrs.get("var_type", "SPIN")
        if isinstance(var_type, bytes):
            var_type = var_type.decode()
        kinds = {"SPIN": "ising", "BINARY": "qubo"}
        if var_type not in kinds:
            raise ModelError(f"{path}: var_type {var_type!r} is neither SPIN nor BINARY")
        biases = np.asarray(group["biases"][()], dtype=float)
        if biases.ndim != 1:
            raise ModelError(f"{path}: biases must be one-dimensional, got shape {biases.shape}")
        offset = float(group["offset"][()]) if "offset" in group else 0.0
        labels = list(group["labels"].asstr()[()]) if "labels" in group else None
        couplings = group["couplings"]
        if isinstance(couplings, h5py.Group):
            i = np.asarray(couplings["I"][()], dtype=np.int64) - 1
            j = np.asarray(couplings["J"][()], dtype=np.int64) - 1
            v = np.asarray(couplings["V"][()], dtype=float)
        else:
            dense = np.asarray(couplings[()], dtype=float)
            if dense.shape != (len(biases), len(biases)):
                raise ModelError(f"{path}: couplings of shape {dense.shape} for "
                                 f"{len(biases)} biases")
            i, j = np.nonzero(dense)
            v = dense[i, j]

    if (i == j).any():
        k = int(i[i == j][0])
        raise ModelError(f"{path}: diagonal coupling at ({k},{k}); the platform stores "
                         "none, so the file's energy convention is unknown")
    upper = int((i < j).sum())
    rows, cols, values = _couplings(i, j, v, combine="same")
    if upper != len(values) or len(i) != 2 * upper:
        raise ModelError(f"{path}: couplings are not stored symmetric; the platform "
                         "expects every pair in both triangles")
    if labels is not None and labels == [str(k) for k in range(len(biases))]:
        labels = None
    return Model(kind=kinds[var_type], biases=biases, rows=rows, cols=cols,
                 values=values, offset=offset, labels=labels)


def is_hdf5(path: Path) -> bool:
    return path.suffix.lower() in (".h5", ".hdf5")


def load_model(path: Path) -> Model:
    if is_hdf5(path):
        return model_from_hdf5(path)
    if path.suffix.lower() == ".npz":
        return model_from_npz(path)
    return model_from_spec(json.loads(path.read_text()))


# ---------------------------------------------------------------- model file

def _chunks(length: int, chunk: int):
    """The chunk shape the SDK gives a vector: none up to 1000 entries."""
    return (min(length, chunk),) if length > 1000 else None


def write_hdf5(model: Model, path: Path, states: np.ndarray | None = None) -> None:
    """Write ``model`` as the model file the SDK uploads for it, with
    ``states`` as its initial states. The variables are named ``0..n-1``.

    The couplings are stored in both triangles, 1-based and ordered by column
    and then row, as a CSC group or as a dense matrix when fewer than 15% of
    its entries are zero. Coefficients are float32 unless one is too large
    for it. The file is written a block at a time.
    """
    import h5py
    from veloxq_sdk.api.problems import SPARSE_THRESHOLD

    n, m = model.n, len(model.values)
    index = np.min_scalar_type(max(n, 2 * m + 1))
    largest = max([float(np.abs(a).max()) for a in (model.values, model.biases) if a.size])
    real = np.float64 if largest > float(np.finfo(np.float32).max) else np.float32
    block = max(1, CHUNK_BYTES // 64)

    with h5py.File(path, "w", libver="latest") as f:
        group = f.create_group("Ising")
        group.attrs["type"] = "BinaryQuadraticModel"
        group.attrs["var_type"] = model.vartype
        if model.offset != 0.0:
            group.create_dataset("offset", data=float(model.offset))
        group.create_dataset("biases", data=model.biases.astype(real), chunks=_chunks(n, 10000))
        group.create_dataset("L", data=n, dtype=index)
        labels = group.create_dataset("labels", shape=(n,), dtype=h5py.string_dtype("utf-8"),
                                      chunks=_chunks(n, 10000))
        for a in range(0, n, block):
            labels[a:a + block] = np.arange(a, min(n, a + block)).astype(str).astype(object)

        if (max(1, n * n) - 2 * m) / max(1, n * n) >= SPARSE_THRESHOLD:
            group.attrs["sparsity"] = "sparse"
            couplings = group.create_group("couplings")
            couplings.attrs["type"] = "SparseMatrixCSC"
            couplings.create_dataset("dims", data=np.array([n, n], dtype=index), dtype=index)
            row = np.concatenate([model.rows, model.cols])
            col = np.concatenate([model.cols, model.rows])
            order = np.argsort(col * n + row, kind="stable")
            couplings.create_dataset("I", data=(row[order] + 1).astype(index),
                                     chunks=_chunks(2 * m, 10000))
            couplings.create_dataset("J", data=(col[order] + 1).astype(index),
                                     chunks=_chunks(2 * m, 10000))
            del row, col
            couplings.create_dataset("V", data=np.concatenate([model.values, model.values])
                                     [order].astype(real), chunks=_chunks(2 * m, 10000))
        else:
            group.attrs["sparsity"] = "dense"
            dense = group.create_dataset("couplings", shape=(n, n), dtype=real,
                                         chunks=(1000, 1000) if n > 1000 else None)
            by_row = np.argsort(model.rows, kind="stable")
            by_col = np.argsort(model.cols, kind="stable")
            step = max(1, CHUNK_BYTES // (8 * n))
            for a in range(0, n, step):
                b = min(n, a + step)
                part = np.zeros((b - a, n), dtype=real)
                k = by_row[slice(*np.searchsorted(model.rows[by_row], [a, b]))]
                part[model.rows[k] - a, model.cols[k]] = model.values[k]
                k = by_col[slice(*np.searchsorted(model.cols[by_col], [a, b]))]
                part[model.cols[k] - a, model.rows[k]] = model.values[k]
                dense[a:b] = part

        if states is not None:
            count = len(states)
            objective = np.empty(count)
            step = max(1, CHUNK_BYTES // n)
            for a in range(0, count, step):
                objective[a:a + step] = energies(model, states[a:a + step])
            spectrum = f.create_group("Spectrum")
            spectrum.attrs["type"] = "Spectrum"
            spectrum.attrs["var_type"] = model.vartype
            spectrum.create_dataset("L", data=n, dtype=index)
            spectrum.create_dataset("num_rep", data=np.array(count), dtype=np.int64)
            spectrum.create_dataset(
                "energies", data=objective,
                dtype=np.float32 if np.abs(objective).max() < 1e7 else np.float64,
                chunks=(min(count, 1000),) if count > 1000 else None)
            spectrum.create_dataset(
                "states", data=states, dtype=np.int8,
                chunks=(min(count, 1000), min(n, 1000)) if count > 1000 or n > 1000 else None)


def initial_states(model: Model, states: Any) -> np.ndarray:
    """The initial states as an int8 matrix with one state per row.

    ``states`` is a list of states or a matrix. Each state has ``n`` values
    in the model's domain: 0 and 1 for a QUBO, -1 and +1 for an Ising model.
    """
    names = "0 and 1" if model.kind == "qubo" else "-1 and +1"
    if isinstance(states, np.ndarray):
        if states.ndim != 2 or states.dtype.kind not in "iu":
            raise ModelError(f"initial states must be an integer matrix with one state of "
                             f"{model.n} values per row, got {states.dtype} of shape {states.shape}")
        rows = states
    else:
        if not isinstance(states, list) or not all(isinstance(x, list) for x in states):
            raise ModelError(f"initial states must be a list of states, each a list of {model.n} "
                             "values; wrap a single state as [[...]]")
        for k, state in enumerate(states):
            if len(state) != model.n:
                raise ModelError(f"initial state {k} has {len(state)} values; the model has "
                                 f"{model.n} variables")
            # A boolean would convert to 0 or 1 unnoticed.
            if not all(isinstance(x, int) and not isinstance(x, bool) and x in model.domain
                       for x in state):
                raise ModelError(f"initial state {k} has values other than {names} ({model.kind})")
        rows = np.asarray(states, dtype=np.int8).reshape(len(states), model.n)
    if len(rows) == 0:
        raise ModelError("initial states must hold at least one state")
    if rows.shape[1] != model.n:
        raise ModelError(f"the initial states have {rows.shape[1]} values each; the model has "
                         f"{model.n} variables")
    bad = np.flatnonzero(~np.isin(rows, model.domain).all(axis=1))
    if bad.size:
        raise ModelError(f"initial state {int(bad[0])} has values other than {names} ({model.kind})")
    return rows.astype(np.int8)


def load_states(path: Path) -> Any:
    """A list or matrix of states: a JSON list, a ``.npy`` matrix, or the
    ``top`` samples of a result document."""
    if path.suffix.lower() == ".npy":
        return np.load(path, allow_pickle=False)
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        return data
    if "samples_file" in data:
        with np.load(path.parent / data["samples_file"], allow_pickle=False) as samples:
            return samples["samples"]
    if "top" not in data:
        raise ModelError(f"{path} is neither a list of states nor a result document "
                         "with 'top'")
    return [row["sample"] for row in data["top"]]


# -------------------------------------------------------------------- result

def objective_distribution(objective, max_distinct: int = 40, bins: int = 30) -> dict:
    """Sample counts per objective value, lowest value first.

    Values within TIE_RTOL of each other count as one. Up to ``max_distinct``
    distinct values are listed exactly as ``values``; beyond that the samples
    are histogrammed into ``bin_edges``. A long upper tail, typical of samples
    that violate a penalty, is cut at the 95th percentile so the bins resolve
    the low end; ``above`` counts the samples past the last edge.
    """
    obj = np.sort(np.asarray(objective, dtype=float))
    tol = TIE_RTOL * np.maximum(1.0, np.abs(obj[1:]))
    starts = np.flatnonzero(np.r_[True, np.diff(obj) > tol])
    if len(starts) <= max_distinct:
        counts = np.diff(np.r_[starts, len(obj)])
        return {"values": obj[starts].tolist(), "counts": counts.tolist()}
    upper = obj[-1]
    p95 = float(np.quantile(obj, 0.95))
    if p95 > obj[0] and obj[-1] - obj[0] > 3 * (p95 - obj[0]):
        upper = p95
    kept = obj[obj <= upper]
    counts, edges = np.histogram(kept, bins=bins)
    return {"bin_edges": edges.tolist(), "counts": counts.tolist(),
            "above": int(len(obj) - len(kept))}


def _column_order(spectrum, model: Model) -> np.ndarray | None:
    """For each variable of ``model`` the column of the result that holds it,
    or None when the columns already are ``0..n-1`` in order."""
    n = model.n
    columns = spectrum["states"].shape[1]
    if "labels" not in spectrum:
        order = np.arange(columns)
    else:
        labels = spectrum["labels"].asstr(encoding="utf-8")
        position = (None if model.labels is None
                    else {label: i for i, label in enumerate(model.labels)})
        parts = []
        try:
            for a in range(0, columns, 1_000_000):
                part = labels[a:a + 1_000_000]
                # The platform labels the columns "0", "1", ...
                parts.append(np.asarray(part).astype(np.int64) if position is None else
                             np.fromiter((position[v] for v in part), dtype=np.int64,
                                         count=len(part)))
        except (KeyError, ValueError) as err:
            raise ResultError("the platform returned unexpected variables "
                              f"{list(labels[:10])}") from err
        order = np.concatenate(parts)
    if np.array_equal(order, np.arange(n)):
        return None
    if not np.array_equal(np.sort(order), np.arange(n)):
        raise ResultError(f"the platform returned variables {order[:10].tolist()}..., "
                          f"expected 0..{n - 1}")
    return np.argsort(order)


def _in_domain(model: Model, block: np.ndarray) -> np.ndarray:
    """A block of states, stored as spins or as binaries, in the domain of ``model``."""
    binary = bool((block == 0).any())
    if model.kind == "qubo":
        return block if binary else (block + 1) // 2
    return 2 * block - 1 if binary else block


def read_result(path: Path, model: Model, top: int,
                chunk_bytes: int = CHUNK_BYTES) -> tuple[dict[str, Any], np.ndarray, np.ndarray]:
    """Decode the result file at ``path`` into the document `get_result` returns.

    Returns the document without its samples, the ``top`` best distinct
    samples as an int8 matrix over the variables ``0..n-1`` in the domain of
    ``model``, and the objective of every distinct sample in ascending
    order.

    A state the file holds more than once counts as one sample, at its first
    row. Every objective is recomputed from ``model`` and checked against the
    platform's energies. The states are read ``chunk_bytes`` at a time.
    """
    import h5py

    with h5py.File(path, "r") as f:
        if "Spectrum" not in f:
            raise ResultError(f"{path} has no group 'Spectrum'")
        spectrum = f["Spectrum"]
        states = spectrum["states"]
        if states.ndim != 2 or states.shape[0] == 0:
            raise ResultError("the result holds no samples")
        count, n = states.shape
        platform = np.asarray(spectrum["energies"][()], dtype=float)
        if platform.shape != (count,):
            raise ResultError(f"the result holds {count} samples and {platform.size} energies")
        info = json.loads(spectrum["metadata"][()]) if "metadata" in spectrum else {}
        for key in sorted(set(spectrum) - {"states", "energies", "metadata", "labels"}):
            info[key] = spectrum[key][()]
        columns = _column_order(spectrum, model)

        objective = np.empty(count)
        # A 16-byte digest of each row, as a type numpy can sort.
        digest = [("a", "<u8"), ("b", "<u8")]
        digests = np.empty(count, dtype=digest)
        negative = zero = False
        stored = states.chunks[0] if states.chunks else 1
        # Whole stored chunks, so that no chunk is read twice.
        step = max(1, chunk_bytes // n // stored) * stored
        started = shown = time.monotonic()
        for start in range(0, count, step):
            block = np.asarray(states[start:start + step], dtype=np.int8)
            if block.min() < -1 or block.max() > 1:
                raise ResultError(f"unexpected sample values {np.unique(block)}")
            negative = negative or bool((block == -1).any())
            zero = zero or bool((block == 0).any())
            if negative and zero:
                raise ResultError("unexpected sample values [-1  0  1]")
            digests[start:start + len(block)] = np.frombuffer(b"".join(
                hashlib.blake2b(row.tobytes(), digest_size=16).digest() for row in block),
                dtype=digest)
            if columns is not None:
                block = block[:, columns]
            objective[start:start + len(block)] = energies(model, _in_domain(model, block),
                                                           chunk_bytes)
            if time.monotonic() - shown > 10:
                shown = time.monotonic()
                log(f"checked {start + len(block)} of {count} samples "
                    f"in {shown - started:.0f} s")

        # The first row of every distinct state, in the order of the file.
        kept = np.sort(np.unique(digests, return_index=True)[1])
        del digests
        objective = objective[kept]
        diff = platform[kept] - objective
        spread = float(diff.max() - diff.min())
        scale = max(1.0, float(np.abs(objective).max()))
        if spread > ENERGY_RTOL * scale:
            raise ResultError(
                "platform energies disagree with locally recomputed energies by a "
                f"non-constant amount (spread {spread:.6g}); not trusting this result")

        idx = np.argsort(objective, kind="stable")
        best_value = float(objective[idx[0]])
        num_best = int(np.sum(objective - best_value <= TIE_RTOL * max(1.0, abs(best_value))))
        warnings = []
        if num_best >= 3 and num_best * 2 >= len(objective):
            warnings.append(
                f"{num_best} distinct states tie at the best energy "
                f"({num_best}/{len(objective)} samples). Legitimate for feasibility "
                "problems with many optima; otherwise this usually means a "
                "formulation error (dropped linear terms or halved cross terms). "
                "Verify the decoded solutions against the original objective.")

        samples = np.empty((min(top, len(idx)), n), dtype=np.int8)
        for k, row in enumerate(kept[idx[:top]]):
            block = np.asarray(states[int(row):int(row) + 1], dtype=np.int8)
            samples[k] = _in_domain(model, block if columns is None else block[:, columns])[0]

    doc = {
        "type": model.kind,
        "vartype": model.vartype,
        "num_variables": int(n),
        "num_samples": int(len(kept)),
        "best_objective": best_value,
        "num_samples_at_best": num_best,
        "objective_distribution": objective_distribution(objective),
        "energy_check": {"checked": True, "spread": spread, "offset": float(diff[0])},
        "warnings": warnings,
        "result_info": {k: str(v) for k, v in info.items()},
    }
    if model.labels is not None:
        doc["labels"] = model.labels
    return doc, samples, objective[idx]


# ------------------------------------------------------------ report summary

def _blocks(n: int, at_most: int) -> tuple[int, int]:
    """Split 0..n-1 into at most ``at_most`` consecutive blocks of one size,
    the last one shorter. Returns (block size, block count)."""
    size = -(-n // min(n, at_most))
    return size, -(-n // size)


def _ends(model: Model, size: int, count: int) -> dict[str, Any]:
    """The first and the last label of each block, for a model with labels."""
    if model.labels is None:
        return {}
    return {"ends": [[model.labels[k * size], model.labels[min(model.n, (k + 1) * size) - 1]]
                     for k in range(count)]}


def _raising(model: Model, sample: np.ndarray) -> np.ndarray:
    """Which couplings raise the objective in ``sample``. A coupling raises
    it when the coupling and the product of its two values have the same sign."""
    if model.kind == "ising":
        return model.values * sample[model.rows] * sample[model.cols] > 0
    return (model.values > 0) & (sample[model.rows] > 0) & (sample[model.cols] > 0)


def summarize(job_id: str, doc: dict[str, Any], model: Model, samples: np.ndarray,
              objective: np.ndarray) -> dict[str, Any]:
    """The summary of a result that the `report` tool draws: the sample
    statistics, the best sample and the coupling graph in its state.

    ``doc``, ``samples`` and ``objective`` are what `read_result` returns,
    with at least ``REPORT_TOP`` samples when the model is within
    ``COMPACT_VARIABLES``. A model above ``MAX_STRIP`` variables gives the
    best sample as counts per block of variables, and a model above
    ``FINE_VARIABLES`` or ``FINE_COUPLINGS`` gives its couplings as counts
    per block. Every count is exact.
    """
    n, m = model.n, len(model.values)
    best = samples[0]
    top = [{"objective": float(x)} for x in objective[:REPORT_TOP]]
    if n <= COMPACT_VARIABLES:
        for row, sample in zip(top, samples):
            row["sample"] = sample.tolist()
    summary: dict[str, Any] = {
        "format": SUMMARY_FORMAT,
        "job_id": job_id,
        "result": {key: doc[key] for key in (
            "type", "num_variables", "num_samples", "best_objective", "num_samples_at_best",
            "objective_distribution", "result_info")} | {"top": top},
    }

    def counts(x) -> list[int]:
        return np.asarray(x).astype(np.int64).tolist()

    if n <= MAX_STRIP:
        summary["best_sample"] = {"values": best.tolist()}
        if model.labels is not None:
            summary["labels"] = model.labels
    else:
        size, count = _blocks(n, MAX_STRIP)
        summary["best_sample"] = {
            "block_size": size,
            "ones": counts(np.bincount(np.arange(n) // size, weights=best > 0, minlength=count)),
            **_ends(model, size, count)}

    magnitudes = np.abs(np.r_[model.biases[model.biases != 0], model.values[model.values != 0]])
    summary["model"] = described = {
        "num_interactions": m,
        "num_linear": int(np.count_nonzero(model.biases)),
        "coefficient_range": ([float(magnitudes.min()), float(magnitudes.max())]
                              if magnitudes.size else None),
    }
    if n <= FINE_VARIABLES and m <= FINE_COUPLINGS:
        described["couplings"] = [[int(i), int(j), float(v)]
                                  for i, j, v in zip(model.rows, model.cols, model.values)]
        return summary
    raising = _raising(model, best)
    for at_most in COARSE_BLOCKS:
        size, count = _blocks(n, at_most)
        bi, bj = model.rows // size, model.cols // size
        inner = bi == bj
        pairs = np.unique(bi[~inner] * count + bj[~inner])
        if len(pairs) <= 6 * count:
            break
    inverse = np.searchsorted(pairs, bi[~inner] * count + bj[~inner])
    described["blocks"] = {
        "block_size": size,
        "ones": counts(np.bincount(np.arange(n) // size, weights=best > 0, minlength=count)),
        "inside": counts(np.bincount(bi[inner], minlength=count)),
        "inside_raising": counts(np.bincount(bi[inner], weights=raising[inner], minlength=count)),
        "between": [[*divmod(key, count), c, h] for key, c, h in zip(
            pairs.tolist(), counts(np.bincount(inverse, minlength=len(pairs))),
            counts(np.bincount(inverse, weights=raising[~inner], minlength=len(pairs))))],
        **(_ends(model, size, count) if n > MAX_STRIP else {}),
    }
    return summary


# ------------------------------------------------------------------ commands

def _token() -> str:
    token = os.environ.get("VELOXQ_TOKEN")
    if not token:
        raise SystemExit("VELOXQ_TOKEN is not set: pass the access_token that the "
                         "session_token tool returns, and its api_url as VELOXQ_API_URL")
    if not os.environ.get("VELOXQ_API_URL"):
        raise SystemExit("VELOXQ_API_URL is not set: pass the api_url that the "
                         "session_token tool returns")
    return token


def _content_name(path: Path, stem: str) -> str:
    """A file name that changes with the content. The SDK reuses a finished
    file of the same name without uploading, so a name taken from the path
    alone would keep serving an earlier version of an edited file."""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return f"{stem}-{digest.hexdigest()[:16]}{path.suffix}"


def _send(path: Path, stem: str) -> str:
    """Upload the file at ``path`` under a name that follows its content, and
    return its file id."""
    from veloxq_sdk import File
    from veloxq_sdk.api.core.http import use_access_token

    with use_access_token(_token()):
        return File.from_path(path, name=_content_name(path, stem)).id


def upload(args: argparse.Namespace) -> dict[str, Any]:
    _token()
    if is_hdf5(args.model) and args.initial_states is not None:
        raise ModelError("an HDF5 file is uploaded as it is, so it cannot take "
                         "--initial-states; write the model as a JSON spec instead")
    model = load_model(args.model)
    states = None
    if args.initial_states is not None:
        states = initial_states(model, load_states(args.initial_states))
    if is_hdf5(args.model):
        file_id = _send(args.model, args.model.stem)
    else:
        with tempfile.TemporaryDirectory(dir=args.model.resolve().parent) as work:
            path = Path(work) / "model.h5"
            write_hdf5(model, path, states)
            file_id = _send(path, args.model.stem)
    return {"file_id": file_id, **model.describe(),
            "num_initial_states": 0 if states is None else len(states)}


class _Counted:
    """A binary file that reports on stderr how much was written to it."""

    def __init__(self, file, every: int = 256 * 1024 * 1024) -> None:
        self.file, self.every, self.total, self.shown = file, every, 0, 0

    def write(self, data: bytes) -> int:
        self.total += len(data)
        if self.total - self.shown >= self.every:
            self.shown = self.total
            log(f"downloaded {self.total / 1e6:.0f} MB of the result")
        return self.file.write(data)


def _download(job_id: str, path: Path) -> None:
    from veloxq_sdk import Job
    from veloxq_sdk.api.core.http import use_access_token

    part = path.with_name(path.name + ".part")
    try:
        with use_access_token(_token()), part.open("wb") as f:
            Job.from_id(job_id).download_result(_Counted(f))
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)


def result(args: argparse.Namespace) -> dict[str, Any]:
    if args.top < 1:
        raise SystemExit("--top must be at least 1")
    model = load_model(args.model)
    compact = model.n <= COMPACT_VARIABLES
    with tempfile.TemporaryDirectory(dir=args.out.resolve().parent) as work:
        path = args.result_file
        if path is None:
            path = Path(work) / "result.h5"
        if not path.exists():
            _download(args.job_id, path)
        doc, samples, objective = read_result(path, model, max(args.top, REPORT_TOP if compact else 1))
    summary = summarize(args.job_id, doc, model, samples, objective)
    samples, objective = samples[:args.top], objective[:args.top]

    doc["top"] = [{"objective": float(x)} for x in objective]
    written = {"written": str(args.out.resolve())}
    if samples.size > SAMPLES_IN_JSON:
        beside = args.out.with_suffix(".npz")
        np.savez(beside, samples=samples, objective=objective)
        doc["samples_file"] = beside.name
        written["samples_file"] = str(beside.resolve())
    else:
        doc["best_sample"] = samples[0].tolist()
        for row, sample in zip(doc["top"], samples):
            row["sample"] = sample.tolist()
    args.out.write_text(json.dumps(doc))
    summary_path = args.out.with_name("summary.json") if args.summary is None else args.summary
    summary_path.write_text(json.dumps(summary))
    brief = {k: v for k, v in doc.items()
             if k not in ("best_sample", "top", "labels", "objective_distribution", "samples_file")}
    return {**written, "summary": str(summary_path.resolve()), **brief}


def report(args: argparse.Namespace) -> dict[str, Any]:
    _token()
    summary = json.loads(args.summary.read_text())
    if not isinstance(summary, dict) or summary.get("format") != SUMMARY_FORMAT:
        raise SystemExit(f"{args.summary} is not a summary written by `large_model.py result`")
    if args.view is not None:
        view = json.loads(args.view.read_text())
        if not isinstance(view, dict):
            raise SystemExit(f"{args.view} must hold the view, a JSON object")
        summary["view"] = view
    data = json.dumps(summary).encode()
    if len(data) > MAX_SUMMARY_BYTES:
        raise SystemExit(f"the summary with its view is {len(data)} bytes, above the "
                         f"{MAX_SUMMARY_BYTES} the report tool takes; draw fewer nodes, edges, "
                         "cells or rows in the view")
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "summary.json"
        path.write_bytes(data)
        file_id = _send(path, "report-summary")
    return {"summary_file_id": file_id, "job_id": summary["job_id"], "bytes": len(data),
            "view": args.view is not None}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    up = commands.add_parser("upload", help="upload a model and print its file id")
    up.add_argument("model", type=Path,
                    help="JSON spec, .npz arrays, or HDF5 file in the platform layout")
    up.add_argument("--initial-states", type=Path,
                    help="JSON list of states, .npy matrix of states, or a result document "
                         "whose 'top' samples are used")
    up.set_defaults(run=upload)

    res = commands.add_parser("result", help="write the verified result of a job and its "
                                             "report summary")
    res.add_argument("job_id")
    res.add_argument("--model", type=Path, required=True,
                     help="the model the job solved, as given to upload")
    res.add_argument("--top", type=int, default=5, help="distinct best samples to keep")
    res.add_argument("--out", type=Path, default=Path("result.json"))
    res.add_argument("--summary", type=Path,
                     help="where to write the report summary (summary.json beside --out)")
    res.add_argument("--result-file", type=Path,
                     help="keep the downloaded result file here, and read it from here "
                          "when it exists")
    res.set_defaults(run=result)

    rep = commands.add_parser("report", help="upload the report summary and print its file id")
    rep.add_argument("--summary", type=Path, default=Path("summary.json"),
                     help="the summary that result wrote")
    rep.add_argument("--view", type=Path, help="the view of the decoded solution, as JSON")
    rep.set_defaults(run=report)

    args = parser.parse_args(argv)
    print(json.dumps(args.run(args)))


if __name__ == "__main__":
    main(sys.argv[1:])
