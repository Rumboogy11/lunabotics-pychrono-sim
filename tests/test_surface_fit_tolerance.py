#!/usr/bin/env python3
"""Regression coverage for measured STEP exterior-fit tolerance."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PY = ROOT / "chrono-env" / "bin" / "python"


@unittest.skipUnless(ENV_PY.is_file(), "chrono-env Python is not installed")
class SurfaceFitMeasurementTest(unittest.TestCase):
    def test_parser_default_and_bidirectional_error(self) -> None:
        code = r"""
import json
import numpy as np
import step_to_chrono_fea as mesher

parser = mesher.build_parser()
args = parser.parse_args(["model.step"])
assert args.surface_fit_tolerance == 0.001
assert args.mesh_backend == "gmsh"
assert args.mesh_size == 0.006

raw_points = np.array([[2, 0, 0], [3, 0, 0], [3, 1, 0], [2, 1, 0]], dtype=float)
raw_faces = np.array([[0, 1, 2], [0, 2, 3]], dtype=np.int32)
candidate_points = raw_points.copy()
candidate_points[1, 2] = 0.002
raw_mesh = mesher.polydata_from_triangles(raw_points, raw_faces)

result = mesher.measure_exterior_fit(
    raw_points, raw_faces, raw_mesh, candidate_points, raw_faces,
    axis=2, exterior_radius_cad=0.1, unit_scale=1.0, tolerance_m=0.001,
)
print(json.dumps({
    "default": args.surface_fit_tolerance,
    "error": result["error_m"],
    "passed": result["passed"],
    "c2b": result["candidate_to_raw"]["max_m"],
    "b2c": result["raw_to_candidate"]["max_m"],
}))
"""
        run = subprocess.run(
            [str(ENV_PY), "-c", code], cwd=ROOT, capture_output=True,
            text=True, timeout=120,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        data = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual(data["default"], 0.001)
        self.assertFalse(data["passed"])
        self.assertGreater(data["error"], 0.0015)
        self.assertGreater(data["c2b"], 0.0015)
        self.assertGreater(data["b2c"], 0.0015)

    def test_gmsh_boundary_face_nodes(self) -> None:
        code = r"""
import json
import numpy as np
import step_to_chrono_fea as mesher

# Two tets sharing face 1-2-3: every node still belongs to some exterior face,
# and the helper must return a sorted unique set for the Gmsh surface node IDs.
tets = np.array([[0, 1, 2, 3], [1, 2, 3, 4]], dtype=np.int32)
nodes = mesher.boundary_face_nodes(tets)
print(json.dumps({"nodes": nodes.tolist()}))
"""
        run = subprocess.run(
            [str(ENV_PY), "-c", code], cwd=ROOT, capture_output=True,
            text=True, timeout=120,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        data = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual(data["nodes"], [0, 1, 2, 3, 4])

    def test_surface_subdivision_is_backend_specific(self) -> None:
        code = r"""
import json
import step_to_chrono_fea as mesher

print(json.dumps({
    "gmsh": mesher.surface_subdivision_max_edge_cad("gmsh", 0.006, 1.0),
    "tetgen": mesher.surface_subdivision_max_edge_cad("tetgen", 0.006, 1.0),
    "tetgen_mm": mesher.surface_subdivision_max_edge_cad("tetgen", 0.006, 0.001),
}))
"""
        run = subprocess.run(
            [str(ENV_PY), "-c", code], cwd=ROOT, capture_output=True,
            text=True, timeout=120,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        data = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertIsNone(data["gmsh"])
        self.assertAlmostEqual(data["tetgen"], 0.006)
        self.assertAlmostEqual(data["tetgen_mm"], 6.0)

    def test_surface_deflection_refinement(self) -> None:
        code = r"""
import json
import step_to_chrono_fea as mesher

parser = mesher.build_parser()
args = parser.parse_args(["model.step"])
help_text = parser.format_help()
print(json.dumps({
    "first": mesher.next_surface_deflection(0.001),
    "fine": mesher.next_surface_deflection(0.00005),
    "floor": mesher.MIN_SURFACE_DEFLECTION_M,
    "candidates": mesher.gmsh_mesh_size_candidates(0.02),
    "fine_candidates": mesher.gmsh_mesh_size_candidates(0.003),
    "help_mentions_refinement": "automatically refined until watertight" in help_text,
    "help_mentions_gmsh_retry": "coarse Gmsh targets are retried" in help_text,
    "help_mentions_gmsh_contact_surface": "Gmsh leaves the CRM contact surface" in help_text,
}))
"""
        run = subprocess.run(
            [str(ENV_PY), "-c", code], cwd=ROOT, capture_output=True,
            text=True, timeout=120,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        data = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertAlmostEqual(data["first"], 0.0005)
        self.assertAlmostEqual(data["fine"], data["floor"])
        self.assertEqual(data["candidates"], [0.02, 0.006, 0.004])
        self.assertEqual(data["fine_candidates"], [0.003])
        self.assertTrue(data["help_mentions_refinement"])
        self.assertTrue(data["help_mentions_gmsh_retry"])
        self.assertTrue(data["help_mentions_gmsh_contact_surface"])


if __name__ == "__main__":
    unittest.main()
