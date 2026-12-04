"""Tests for skills/veloxq-solve/scripts/large_model.py.

Run from the plugin directory:

    uv run --with veloxq-sdk python -m unittest discover -s tests
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import dimod
import h5py
import numpy as np
from veloxq_sdk import File

SCRIPT = Path(__file__).resolve().parents[1] / "skills/veloxq-solve/scripts/large_model.py"
spec = importlib.util.spec_from_file_location("large_model", SCRIPT)
lm = importlib.util.module_from_spec(spec)
sys.modules["large_model"] = lm
spec.loader.exec_module(lm)

ENV = {"VELOXQ_TOKEN": "test-token", "VELOXQ_API_URL": "https://api.example.invalid"}


def random_bqm(n: int, density: float, vartype: str, offset: float, seed: int):
    """Quarter-integer coefficients, exact in the float32 the SDK stores."""
    rng = np.random.default_rng(seed)
    linear = {i: rng.integers(-8, 9) / 4 for i in range(n)}
    quadratic = {(i, j): rng.integers(-8, 9) / 4 or 0.25
                 for i in range(n) for j in range(i + 1, n) if rng.random() < density}
    return dimod.BinaryQuadraticModel(linear, quadratic, offset, vartype)


def random_model(n: int, couplings: int, kind: str, seed: int) -> lm.Model:
    """A model with about ``couplings`` couplings and quarter-integer coefficients."""
    rng = np.random.default_rng(seed)
    i, j = rng.integers(0, n, couplings), rng.integers(0, n, couplings)
    keep = i != j
    lin = rng.integers(-8, 9, n) / 4
    return lm.model_from_terms(kind, i[keep], j[keep], rng.integers(1, 9, keep.sum()) / 4,
                               np.flatnonzero(lin), lin[lin != 0])


def bqm_of(model: lm.Model):
    return dimod.BinaryQuadraticModel.from_numpy_vectors(
        model.biases, (model.rows, model.cols, model.values), model.offset, model.vartype)


def sdk_hdf5(path: Path, bqm, init_state=None) -> None:
    """Write ``bqm`` exactly as the SDK uploads it."""
    with path.open("w+b") as f:
        File._write_ising_hdf5(f, bqm.linear, bqm.quadratic, vartype=bqm.vartype,
                               init_state=init_state, offset=bqm.offset)


def random_states(model, k: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    values = [-1, 1] if model.vartype in ("SPIN", dimod.SPIN) else [0, 1]
    n = model.n if isinstance(model, lm.Model) else model.num_variables
    return rng.choice(values, size=(k, n)).astype(np.int8)


def write_result(path: Path, states, energies, labels=None, var_type="SPIN", chunks=None,
                 metadata=None) -> None:
    """A result file as the platform writes it."""
    with h5py.File(path, "w") as f:
        g = f.create_group("Spectrum")
        g.attrs["var_type"] = var_type
        g.create_dataset("states", data=np.asarray(states, dtype=np.int8), chunks=chunks)
        g["energies"] = np.asarray(energies, dtype=float)
        g["metadata"] = json.dumps(metadata or {"solver": "test"})
        if labels is not None:
            g.create_dataset("labels", data=[str(x) for x in labels],
                             dtype=h5py.string_dtype("utf-8"))


def tree(path: Path) -> dict:
    """Every attribute and dataset of an HDF5 file, with dtype, chunks and values."""
    out = {}

    def visit(name, obj):
        out[name + "@"] = {k: (v.decode() if isinstance(v, bytes) else v)
                           for k, v in obj.attrs.items()}
        if isinstance(obj, h5py.Dataset):
            values = obj.asstr()[()] if h5py.check_string_dtype(obj.dtype) else obj[()]
            out[name] = (str(obj.dtype), obj.shape, obj.chunks, np.asarray(values).tolist())

    with h5py.File(path, "r") as f:
        f.visititems(visit)
    return out


class ModelFromHdf5(unittest.TestCase):
    """The reader recovers the energy function of files the SDK writes."""

    def check_round_trip(self, density: float, vartype: str, layout: str) -> None:
        bqm = random_bqm(12, density, vartype, offset=1.5, seed=7)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "m.h5"
            sdk_hdf5(path, bqm)
            with h5py.File(path) as f:
                self.assertEqual(f["Ising"].attrs["sparsity"], layout)
            model = lm.model_from_hdf5(path)
        self.assertEqual(model.kind, "ising" if vartype == "SPIN" else "qubo")
        # Position k of the model is the variable named labels[k].
        labels = model.labels or [str(k) for k in range(12)]
        position_var = [int(label) for label in labels]
        states = random_states(bqm, 50, seed=3)
        np.testing.assert_allclose(lm.energies(model, states[:, position_var]),
                                   bqm.energies((states, range(12))))

    # The SDK writes a dense matrix only when fewer than 15% of its entries are zero.
    def test_sparse_spin(self):
        self.check_round_trip(0.2, "SPIN", "sparse")

    def test_dense_spin(self):
        self.check_round_trip(1.0, "SPIN", "dense")

    def test_sparse_binary(self):
        self.check_round_trip(0.2, "BINARY", "sparse")

    def test_dense_binary(self):
        self.check_round_trip(1.0, "BINARY", "dense")

    def test_integer_labels_in_order_are_dropped(self):
        bqm = dimod.BinaryQuadraticModel({0: 1.0, 1: 0.0, 2: -1.0}, {(0, 1): 1.0}, 0.0, "SPIN")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "m.h5"
            sdk_hdf5(path, bqm)
            self.assertIsNone(lm.model_from_hdf5(path).labels)

    def test_one_triangle_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "m.h5"
            sdk_hdf5(path, random_bqm(6, 0.5, "SPIN", 0.0, seed=1))
            with h5py.File(path, "r+") as f:
                g = f["Ising/couplings"]
                i, j, v = g["I"][()], g["J"][()], g["V"][()]
                keep = i < j
                for name, data in (("I", i), ("J", j), ("V", v)):
                    del g[name]
                    g[name] = data[keep]
            with self.assertRaisesRegex(lm.ModelError, "not stored symmetric"):
                lm.model_from_hdf5(path)

    def test_diagonal_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "m.h5"
            with h5py.File(path, "w") as f:
                g = f.create_group("Ising")
                g["biases"] = np.zeros(2)
                g["couplings"] = np.array([[1.0, 2.0], [2.0, 0.0]])
            with self.assertRaisesRegex(lm.ModelError, "diagonal coupling"):
                lm.model_from_hdf5(path)

    def test_missing_group_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "m.h5"
            with h5py.File(path, "w") as f:
                f.create_dataset("J", data=np.zeros((2, 2)))
            with self.assertRaisesRegex(lm.ModelError, "no group 'Ising'"):
                lm.model_from_hdf5(path)


class ModelFromNpz(unittest.TestCase):
    """Arrays mean what the same content means in a JSON spec."""

    def load(self, **arrays) -> lm.Model:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "problem.npz"
            np.savez(path, **arrays)
            return lm.load_model(path)

    def test_same_model_as_the_spec(self):
        spec = {"type": "qubo", "quadratic": [[0, 1, -2.0], [2, 1, 1.5], [1, 0, 0.5], [3, 3, 4.0]],
                "linear": [1.0, 0.0, -1.0, 0.25, 0.0]}
        triples = np.array(spec["quadratic"])
        model = self.load(type="qubo", i=triples[:, 0].astype(np.int32),
                          j=triples[:, 1].astype(np.int32), value=triples[:, 2],
                          linear=np.array(spec["linear"]))
        expected = lm.model_from_spec(spec)
        self.assertEqual(model.kind, "qubo")
        for name in ("biases", "rows", "cols", "values"):
            np.testing.assert_array_equal(getattr(model, name), getattr(expected, name))

    def test_linear_alone(self):
        model = self.load(type="ising", linear=np.array([0.5, 0.0, -1.0]))
        self.assertEqual((model.n, len(model.values)), (3, 0))

    def test_malformed_arrays_are_refused(self):
        with self.assertRaisesRegex(lm.ModelError, "must hold the arrays type"):
            self.load(i=np.array([0]), j=np.array([1]), value=np.array([1.0]))
        with self.assertRaisesRegex(lm.ModelError, "must hold the arrays type"):
            self.load(type="ising", J=np.zeros((2, 2)))
        with self.assertRaisesRegex(lm.ModelError, '"type" must be'):
            self.load(type="spin", linear=np.array([1.0]))
        with self.assertRaisesRegex(lm.ModelError, "not all of i, j and value"):
            self.load(type="ising", i=np.array([0]), j=np.array([1]))
        with self.assertRaisesRegex(lm.ModelError, "vectors of one length"):
            self.load(type="ising", i=np.array([0, 1]), j=np.array([1]), value=np.array([1.0]))
        with self.assertRaisesRegex(lm.ModelError, "must be integer arrays"):
            self.load(type="ising", i=np.array([0.0]), j=np.array([1.0]), value=np.array([1.0]))
        with self.assertRaisesRegex(lm.ModelError, "diagonal entry"):
            self.load(type="ising", i=np.array([1]), j=np.array([1]), value=np.array([1.0]))


class Energies(unittest.TestCase):
    def test_same_as_dimod_whatever_the_budget(self):
        for kind in ("ising", "qubo"):
            model = random_model(30, 120, kind, seed=5)
            model.offset = 2.5
            states = random_states(model, 17, seed=6)
            expected = bqm_of(model).energies((states, range(30)))
            for budget in (1, 8 * 17 * 7, lm.CHUNK_BYTES):
                np.testing.assert_allclose(lm.energies(model, states, budget), expected)

    def test_model_without_couplings(self):
        model = lm.model_from_spec({"type": "qubo", "linear": [1.0, -2.0]})
        np.testing.assert_array_equal(lm.energies(model, np.array([[1, 1], [0, 1]], dtype=np.int8)),
                                      [-1.0, -2.0])


class WriteHdf5(unittest.TestCase):
    """The model file is the one the SDK writes for the same model."""

    def check_same_as_sdk(self, model: lm.Model, layout: str, states=None) -> None:
        bqm = bqm_of(model)
        init = None if states is None else dimod.SampleSet.from_samples_bqm(states, bqm)
        with tempfile.TemporaryDirectory() as d:
            ours, theirs = Path(d) / "ours.h5", Path(d) / "sdk.h5"
            lm.write_hdf5(model, ours, states)
            sdk_hdf5(theirs, bqm, init)
            got, expected = tree(ours), tree(theirs)
            again = lm.model_from_hdf5(ours)
        self.assertEqual(got["Ising@"]["sparsity"], layout)
        self.assertEqual(sorted(got), sorted(expected))
        for name in expected:
            if name == "Spectrum/energies":
                self.assertEqual(got[name][:3], expected[name][:3])
                np.testing.assert_allclose(got[name][3], expected[name][3], rtol=1e-6)
            else:
                self.assertEqual(got[name], expected[name], name)
        for name in ("biases", "rows", "cols", "values"):
            np.testing.assert_array_equal(getattr(again, name), getattr(model, name))

    def test_sparse(self):
        for kind in ("ising", "qubo"):
            self.check_same_as_sdk(random_model(40, 60, kind, seed=1), "sparse")

    def test_dense(self):
        for kind in ("ising", "qubo"):
            self.check_same_as_sdk(random_model(9, 400, kind, seed=2), "dense")

    def test_dense_written_in_several_blocks(self):
        with mock.patch.object(lm, "CHUNK_BYTES", 8 * 9 * 2):
            self.check_same_as_sdk(random_model(9, 400, "ising", seed=3), "dense")

    def test_initial_states(self):
        for kind, couplings, layout in (("ising", 60, "sparse"), ("qubo", 400, "dense")):
            model = random_model(9, couplings, kind, seed=4)
            self.check_same_as_sdk(model, layout, random_states(model, 6, seed=5))

    def test_offset(self):
        model = random_model(12, 30, "ising", seed=6)
        model.offset = -3.5
        self.check_same_as_sdk(model, "sparse")

    def test_chunked_vectors(self):
        model = random_model(1500, 3000, "ising", seed=7)
        self.check_same_as_sdk(model, "sparse", random_states(model, 3, seed=8))

    def test_model_without_couplings(self):
        self.check_same_as_sdk(lm.model_from_spec({"type": "qubo", "linear": [1.0, -2.0]}), "sparse")

    def test_coefficient_too_large_for_float32(self):
        model = lm.model_from_spec({"type": "ising", "quadratic": [[0, 1, 1e39]], "linear": [1.0]})
        self.check_same_as_sdk(model, "sparse")
        with tempfile.TemporaryDirectory() as d:
            lm.write_hdf5(model, Path(d) / "m.h5")
            self.assertEqual(tree(Path(d) / "m.h5")["Ising/couplings/V"][0], "float64")


class ReadResult(unittest.TestCase):
    def setUp(self):
        self.spec = {"type": "qubo", "quadratic": [[0, 1, -2.0], [1, 2, 1.5], [0, 2, 0.5]],
                     "linear": [1.0, -1.0, 0.25]}
        self.model = lm.model_from_spec(self.spec)
        self.bqm = bqm_of(self.model)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "result.h5"

    def platform_result(self, states, energies, order, **kw):
        """A result as the platform returns it: spins, string labels, columns in ``order``."""
        write_result(self.path, 2 * np.asarray(states)[:, order] - 1, energies,
                     labels=order, **kw)

    def test_objectives_recomputed_and_columns_reordered(self):
        states = np.array([[1, 1, 0], [0, 0, 0], [1, 0, 1]])
        objectives = self.bqm.energies((states, range(3)))
        self.platform_result(states, objectives + 4.0, order=[2, 0, 1])
        doc, samples, objective = lm.read_result(self.path, self.model, top=5)
        best = int(np.argmin(objectives))
        self.assertEqual(samples[0].tolist(), states[best].tolist())
        self.assertAlmostEqual(doc["best_objective"], float(objectives[best]))
        self.assertTrue(doc["energy_check"]["checked"])
        self.assertAlmostEqual(doc["energy_check"]["offset"], 4.0)
        self.assertEqual(doc["num_samples"], 3)
        np.testing.assert_allclose(objective, np.sort(objectives))
        self.assertEqual(doc["result_info"], {"solver": "test"})

    def test_energy_mismatch_is_an_error(self):
        states = np.array([[1, 1, 0], [0, 0, 0], [1, 0, 1]])
        energies = self.bqm.energies((states, range(3))) + [0.0, 0.0, 3.0]
        self.platform_result(states, energies, order=[0, 1, 2])
        with self.assertRaisesRegex(lm.ResultError, "non-constant"):
            lm.read_result(self.path, self.model, top=5)

    def test_states_stored_as_binaries(self):
        states = np.array([[1, 1, 0], [0, 0, 0], [1, 0, 1]])
        write_result(self.path, states, self.bqm.energies((states, range(3))), var_type="BINARY")
        doc, samples, _ = lm.read_result(self.path, self.model, top=1)
        self.assertEqual(doc["energy_check"]["spread"], 0.0)
        self.assertIn(samples[0].tolist(), states.tolist())

    def test_a_repeated_state_counts_once_at_its_first_row(self):
        ising = lm.model_from_spec({"type": "ising", "quadratic": [[0, 1, 1.0]]})
        states = [[1, 1], [1, -1], [1, 1], [1, 1], [-1, 1]]
        write_result(self.path, states, [1.0, -1.0, 1.0, 1.0, -1.0])
        doc, samples, objective = lm.read_result(self.path, ising, top=5)
        self.assertEqual(doc["num_samples"], 3)
        self.assertEqual(doc["num_samples_at_best"], 2)
        self.assertEqual(samples.tolist(), [[1, -1], [-1, 1], [1, 1]])
        self.assertEqual(objective.tolist(), [-1.0, -1.0, 1.0])
        self.assertEqual(doc["objective_distribution"], {"values": [-1.0, 1.0], "counts": [2, 1]})

    def test_small_blocks_give_the_same_result(self):
        model = random_model(11, 40, "ising", seed=9)
        states = random_states(model, 60, seed=10)
        order = np.random.default_rng(11).permutation(11)
        write_result(self.path, states[:, order], lm.energies(model, states), labels=order,
                     chunks=(4, 11))
        expected = lm.read_result(self.path, model, top=7)
        for chunk_bytes in (1, 11 * 8, 11 * 40):
            got = lm.read_result(self.path, model, top=7, chunk_bytes=chunk_bytes)
            self.assertEqual(got[0], expected[0])
            np.testing.assert_array_equal(got[1], expected[1])
            np.testing.assert_array_equal(got[2], expected[2])

    def test_no_block_is_larger_than_asked(self):
        model = random_model(11, 40, "ising", seed=9)
        states = random_states(model, 60, seed=10)
        write_result(self.path, states, lm.energies(model, states), chunks=(4, 11))
        sizes = []
        energies = lm.energies
        with mock.patch.object(lm, "energies", lambda m, s, b: sizes.append(len(s)) or energies(m, s, b)):
            lm.read_result(self.path, model, top=1, chunk_bytes=11 * 8)
        self.assertEqual(set(sizes), {8, 4})
        self.assertEqual(sum(sizes), 60)

    def test_labels_of_the_model_name_the_columns(self):
        model = lm.Model("ising", [0.0, 0.0, 0.0], [0, 1], [1, 2], [-1.0, 0.5], labels=["b", "a", "c"])
        write_result(self.path, [[1, 1, -1]], [-1.5], labels=["a", "b", "c"])
        doc, samples, _ = lm.read_result(self.path, model, top=1)
        self.assertEqual(samples.tolist(), [[1, 1, -1]])
        self.assertEqual(doc["labels"], ["b", "a", "c"])

    def test_unexpected_content_is_an_error(self):
        write_result(self.path, [[1, 1, 1]], [0.0], labels=["x", 0, 1])
        with self.assertRaisesRegex(lm.ResultError, "unexpected variables"):
            lm.read_result(self.path, self.model, top=1)
        write_result(self.path, [[1, 1]], [0.0])
        with self.assertRaisesRegex(lm.ResultError, r"expected 0\.\.2"):
            lm.read_result(self.path, self.model, top=1)
        write_result(self.path, [[1, 0, 1], [-1, 1, 1]], [0.0, 0.0])
        with self.assertRaisesRegex(lm.ResultError, "unexpected sample values"):
            lm.read_result(self.path, self.model, top=1)
        write_result(self.path, np.zeros((0, 3)), [])
        with self.assertRaisesRegex(lm.ResultError, "holds no samples"):
            lm.read_result(self.path, self.model, top=1)


class Summary(unittest.TestCase):
    """The summary the report tool draws, with every count exact."""

    def summary_of(self, model: lm.Model, count: int = 30, seed: int = 1):
        states = random_states(model, count, seed)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "result.h5"
            write_result(path, states, lm.energies(model, states))
            doc, samples, objective = lm.read_result(path, model, top=lm.REPORT_TOP)
        return lm.summarize("job-1", doc, model, samples, objective), samples[0], doc

    def test_small_model_is_given_whole(self):
        model = random_model(20, 50, "ising", seed=2)
        summary, best, doc = self.summary_of(model)
        self.assertEqual(summary["format"], "veloxq-report-summary/1")
        self.assertEqual(summary["job_id"], "job-1")
        self.assertEqual(summary["best_sample"], {"values": best.tolist()})
        self.assertEqual(summary["model"]["couplings"],
                         [[int(i), int(j), float(v)]
                          for i, j, v in zip(model.rows, model.cols, model.values)])
        self.assertEqual(len(summary["result"]["top"]), 10)
        self.assertEqual(summary["result"]["top"][0]["objective"], doc["best_objective"])
        self.assertEqual(len(summary["result"]["top"][0]["sample"]), 20)
        self.assertNotIn("blocks", summary["model"])
        json.dumps(summary)

    def test_large_model_is_given_as_exact_block_counts(self):
        n = 9000
        model = random_model(n, 20000, "qubo", seed=3)
        summary, best, _ = self.summary_of(model, count=4)
        self.assertNotIn("sample", summary["result"]["top"][0])

        strip = summary["best_sample"]
        size = strip["block_size"]
        self.assertEqual(size, 3)                      # 9000 variables in at most 4096 cells
        self.assertEqual(strip["ones"], [int(best[a:a + size].sum()) for a in range(0, n, size)])

        graph = summary["model"]["blocks"]
        size = graph["block_size"]
        count = -(-n // size)
        self.assertIn(count, lm.COARSE_BLOCKS)
        raising = (model.values > 0) & (best[model.rows] > 0) & (best[model.cols] > 0)
        inside, inside_raising, between = [0] * count, [0] * count, {}
        for i, j, hot in zip((model.rows // size).tolist(), (model.cols // size).tolist(),
                             raising.tolist()):
            if i == j:
                inside[i] += 1
                inside_raising[i] += hot
            else:
                pair = between.setdefault((i, j), [0, 0])
                pair[0] += 1
                pair[1] += hot
        self.assertEqual(graph["inside"], inside)
        self.assertEqual(graph["inside_raising"], inside_raising)
        self.assertEqual(graph["between"], [[i, j, c, h] for (i, j), (c, h) in sorted(between.items())])
        self.assertEqual(graph["ones"], [int(best[a:a + size].sum()) for a in range(0, n, size)])
        self.assertEqual(sum(inside) + sum(c for c, _ in between.values()),
                         summary["model"]["num_interactions"])
        self.assertLess(len(json.dumps(summary)), 60_000)

    def test_labels_name_the_variables_and_the_blocks(self):
        model = random_model(20, 50, "ising", seed=2)
        model.labels = [f"v{k}" for k in range(20)]
        self.assertEqual(self.summary_of(model)[0]["labels"], model.labels)

        model = random_model(5000, 9000, "ising", seed=4)
        model.labels = [f"v{k}" for k in range(5000)]
        summary = self.summary_of(model, count=3)[0]
        self.assertNotIn("labels", summary)
        self.assertEqual(summary["best_sample"]["ends"][:2], [["v0", "v1"], ["v2", "v3"]])
        self.assertEqual(summary["best_sample"]["ends"][-1], ["v4998", "v4999"])
        size = summary["model"]["blocks"]["block_size"]
        self.assertEqual(summary["model"]["blocks"]["ends"][0], ["v0", f"v{size - 1}"])


class Commands(unittest.TestCase):
    """The commands, with the SDK's network calls replaced."""

    def run_main(self, argv, env=ENV):
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), \
                redirect_stderr(io.StringIO()):
            lm.main(argv)
        return json.loads(out.getvalue())

    def uploads(self, file_id="file-123"):
        """Replace the SDK's upload. Each uploaded file is kept as (name, bytes)."""
        sent = []

        def from_path(path, name=None):
            sent.append((name, Path(path).read_bytes()))
            return mock.Mock(id=file_id)

        patcher = mock.patch.object(File, "from_path", side_effect=from_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        return sent

    def test_upload_spec_with_initial_states(self):
        spec = {"type": "ising", "quadratic": [[0, 1, 1.0], [1, 2, -1.0]], "linear": {"2": 0.5}}
        states = [[1, -1, 1], [-1, -1, -1]]
        sent = self.uploads()
        with tempfile.TemporaryDirectory() as d:
            spec_path, states_path = Path(d) / "problem.json", Path(d) / "states.json"
            spec_path.write_text(json.dumps(spec))
            states_path.write_text(json.dumps(states))
            out = self.run_main(["upload", str(spec_path), "--initial-states", str(states_path)])
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["problem.json", "states.json"])
            self.assertEqual(out, {"file_id": "file-123", "type": "ising", "vartype": "SPIN",
                                   "num_variables": 3, "num_interactions": 2, "num_initial_states": 2})
            (name, data), = sent
            self.assertRegex(name, r"^problem-[0-9a-f]{16}\.h5$")
            uploaded = Path(d) / "uploaded.h5"
            uploaded.write_bytes(data)
            with h5py.File(uploaded) as f:
                self.assertEqual(f["Spectrum/states"][()].tolist(), states)
                # E = s0 s1 - s1 s2 + 0.5 s2
                self.assertEqual(f["Spectrum/energies"][()].tolist(), [0.5, -0.5])
            model = lm.model_from_hdf5(uploaded)
        np.testing.assert_array_equal(model.biases, [0.0, 0.0, 0.5])
        self.assertEqual((model.rows.tolist(), model.cols.tolist(), model.values.tolist()),
                         ([0, 1], [1, 2], [1.0, -1.0]))

    def test_upload_npz_with_states_from_a_matrix(self):
        sent = self.uploads()
        with tempfile.TemporaryDirectory() as d:
            np.savez(Path(d) / "problem.npz", type="qubo", i=np.array([0, 1]), j=np.array([1, 2]),
                     value=np.array([1.0, -2.0]), linear=np.array([0.0, 0.5, 0.0]))
            np.save(Path(d) / "states.npy", np.array([[1, 0, 1]]))
            out = self.run_main(["upload", str(Path(d) / "problem.npz"),
                                 "--initial-states", str(Path(d) / "states.npy")])
        self.assertEqual((out["type"], out["num_variables"], out["num_initial_states"]), ("qubo", 3, 1))
        self.assertRegex(sent[0][0], r"^problem-[0-9a-f]{16}\.h5$")

    def test_upload_name_follows_the_model(self):
        sent = self.uploads()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "problem.json"
            for value in (1.0, 1.0, 2.0):
                path.write_text(json.dumps({"type": "ising", "quadratic": [[0, 1, value]]}))
                self.run_main(["upload", str(path)])
        names = [name for name, _ in sent]
        self.assertEqual(names[0], names[1])
        self.assertNotEqual(names[0], names[2])

    def test_upload_hdf5_name_follows_content(self):
        sent = self.uploads("file-h5")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "model.h5"
            for seed in (1, 2):
                sdk_hdf5(path, random_bqm(5, 0.5, "SPIN", 0.0, seed=seed))
                self.run_main(["upload", str(path)])
                self.assertEqual(sent[-1][1], path.read_bytes())
        names = [name for name, _ in sent]
        self.assertEqual(len(set(names)), 2)
        self.assertTrue(all(n.startswith("model-") and n.endswith(".h5") for n in names))

    def test_upload_hdf5_refuses_initial_states(self):
        with tempfile.TemporaryDirectory() as d:
            path, states = Path(d) / "model.h5", Path(d) / "s.json"
            sdk_hdf5(path, random_bqm(3, 1.0, "SPIN", 0.0, seed=1))
            states.write_text("[[1, 1, 1]]")
            with self.assertRaisesRegex(lm.ModelError, "cannot take --initial-states"):
                self.run_main(["upload", str(path), "--initial-states", str(states)])

    def test_initial_states_are_checked(self):
        model = lm.model_from_spec({"type": "ising", "quadratic": [[0, 1, 1.0]]})
        for states, message in (([1, 1], "must be a list of states"), ([], "at least one state"),
                                ([[1]], "has 1 values"), ([[1, 0]], "values other than -1 and"),
                                ([[True, 1]], "values other than -1 and"),
                                (np.array([[1.0, 1.0]]), "integer matrix"),
                                (np.array([[1, 1, 1]]), "have 3 values each"),
                                (np.array([[1, 1], [1, 0]]), "initial state 1 has values other")):
            with self.assertRaisesRegex(lm.ModelError, message):
                lm.initial_states(model, states)
        self.assertEqual(lm.initial_states(model, [[1, -1]]).dtype, np.int8)

    def result_job(self, states, energies):
        """Replace the SDK's job with one whose result file holds these samples."""
        def download_result(file):
            with tempfile.TemporaryDirectory() as d:
                write_result(Path(d) / "r.h5", states, energies, labels=range(len(states[0])))
                file.write((Path(d) / "r.h5").read_bytes())

        job = mock.Mock()
        job.download_result.side_effect = download_result
        patcher = mock.patch("veloxq_sdk.Job.from_id", return_value=job)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_result_writes_document_summary_and_brief(self):
        spec = {"type": "ising", "quadratic": [[0, 1, 1.0], [1, 2, -1.0]]}
        from_id = self.result_job([[1, -1, -1], [1, 1, 1]], [-2.0, 0.0])
        with tempfile.TemporaryDirectory() as d:
            spec_path, out_path = Path(d) / "problem.json", Path(d) / "result.json"
            spec_path.write_text(json.dumps(spec))
            brief = self.run_main(["result", "job-9", "--model", str(spec_path),
                                   "--out", str(out_path), "--top", "1"])
            from_id.assert_called_once_with("job-9")
            doc = json.loads(out_path.read_text())
            summary = json.loads((Path(d) / "summary.json").read_text())
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()),
                             ["problem.json", "result.json", "summary.json"])
        self.assertEqual(doc["best_sample"], [1, -1, -1])
        self.assertEqual(doc["best_objective"], -2.0)
        self.assertEqual(doc["top"], [{"objective": -2.0, "sample": [1, -1, -1]}])
        self.assertEqual(set(doc), {"type", "vartype", "num_variables", "num_samples", "best_objective",
                                    "best_sample", "num_samples_at_best", "top",
                                    "objective_distribution", "energy_check", "warnings", "result_info"})
        self.assertNotIn("top", brief)
        self.assertEqual(brief["best_objective"], -2.0)
        self.assertEqual(brief["summary"], str((Path(d) / "summary.json").resolve()))
        self.assertEqual(summary["job_id"], "job-9")
        # The report lists both samples though the document keeps one.
        self.assertEqual([t["sample"] for t in summary["result"]["top"]], [[1, -1, -1], [1, 1, 1]])

    def test_result_file_is_kept_and_read_again_without_the_api(self):
        spec = {"type": "ising", "quadratic": [[0, 1, 1.0]]}
        from_id = self.result_job([[1, -1], [1, 1]], [-1.0, 1.0])
        with tempfile.TemporaryDirectory() as d:
            spec_path, kept = Path(d) / "problem.json", Path(d) / "job.h5"
            spec_path.write_text(json.dumps(spec))
            argv = ["result", "job-9", "--model", str(spec_path), "--out", str(Path(d) / "r.json"),
                    "--result-file", str(kept)]
            first = self.run_main(argv)
            self.assertTrue(kept.exists())
            again = self.run_main(argv, env={})
        from_id.assert_called_once_with("job-9")
        self.assertEqual(first, again)

    def test_long_samples_go_to_a_file_beside_the_document(self):
        model = random_model(40, 60, "qubo", seed=3)
        states = random_states(model, 9, seed=4)
        self.result_job(2 * states - 1, lm.energies(model, states))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(lm, "SAMPLES_IN_JSON", 100):
            np.savez(Path(d) / "problem.npz", type="qubo", i=model.rows, j=model.cols,
                     value=model.values, linear=model.biases)
            out = Path(d) / "result.json"
            brief = self.run_main(["result", "job-9", "--model", str(Path(d) / "problem.npz"),
                                   "--out", str(out), "--top", "3"])
            doc = json.loads(out.read_text())
            with np.load(Path(d) / "result.npz") as stored:
                samples, objective = stored["samples"], stored["objective"]
            states_again = lm.load_states(out)
        self.assertEqual(doc["samples_file"], "result.npz")
        self.assertEqual(brief["samples_file"], str((Path(d) / "result.npz").resolve()))
        self.assertNotIn("best_sample", doc)
        self.assertEqual(doc["top"], [{"objective": x} for x in objective.tolist()])
        self.assertEqual((samples.shape, samples.dtype), ((3, 40), np.int8))
        np.testing.assert_allclose(lm.energies(model, samples), objective)
        self.assertEqual(objective[0], doc["best_objective"])
        np.testing.assert_array_equal(states_again, samples)

    def test_report_uploads_the_summary_with_the_view(self):
        sent = self.uploads("file-summary")
        summary = {"format": lm.SUMMARY_FORMAT, "job_id": "job-9", "result": {}}
        view = {"title": "t", "checks": []}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "summary.json").write_text(json.dumps(summary))
            (Path(d) / "view.json").write_text(json.dumps(view))
            out = self.run_main(["report", "--summary", str(Path(d) / "summary.json"),
                                 "--view", str(Path(d) / "view.json")])
            self.assertEqual(json.loads((Path(d) / "summary.json").read_text()), summary)
            plain = self.run_main(["report", "--summary", str(Path(d) / "summary.json")])
            (Path(d) / "other.json").write_text("{}")
            with self.assertRaisesRegex(SystemExit, "is not a summary written by"):
                self.run_main(["report", "--summary", str(Path(d) / "other.json")])
            with mock.patch.object(lm, "MAX_SUMMARY_BYTES", 20), \
                    self.assertRaisesRegex(SystemExit, "above the 20 the report tool takes"):
                self.run_main(["report", "--summary", str(Path(d) / "summary.json")])
        (name, data), (plain_name, plain_data) = sent
        self.assertRegex(name, r"^report-summary-[0-9a-f]{16}\.json$")
        self.assertEqual(json.loads(data), {**summary, "view": view})
        self.assertEqual(out, {"summary_file_id": "file-summary", "job_id": "job-9",
                               "bytes": len(data), "view": True})
        self.assertEqual(json.loads(plain_data), summary)
        self.assertNotEqual(name, plain_name)
        self.assertFalse(plain["view"])

    def test_states_from_result_document(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "result.json"
            path.write_text(json.dumps({"top": [{"sample": [0, 1], "objective": -1.0}]}))
            self.assertEqual(lm.load_states(path), [[0, 1]])
            path.write_text("{}")
            with self.assertRaisesRegex(lm.ModelError, "neither a list of states nor"):
                lm.load_states(path)

    def test_missing_token(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "problem.json"
            path.write_text('{"type": "qubo", "linear": [1.0]}')
            for env, message in (({}, "VELOXQ_TOKEN is not set"),
                                 ({"VELOXQ_TOKEN": "t"}, "VELOXQ_API_URL is not set")):
                with mock.patch.dict(os.environ, env, clear=True), \
                        self.assertRaisesRegex(SystemExit, message):
                    lm.main(["upload", str(path)])


if __name__ == "__main__":
    unittest.main()
