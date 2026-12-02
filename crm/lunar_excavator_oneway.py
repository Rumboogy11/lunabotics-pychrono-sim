#!/usr/bin/env python3
"""One-way CRM -> FEA lunar excavator structural driver.

This variant avoids the unstable two-way SPH/flex-BCE coupling in
``lunar_excavator_crm_fea.py``.  A rigid-body Chrono::CRM run first records the
soil wrench (force and torque) acting on the drum at every timestep with
``--loads-file``.  This driver then replays that wrench on the solid PLA mesh:

* the same motor-driven spindle provides the prescribed descent and spin;
* hub nodes are tied to the spindle with ``ChLinkNodeFrame``;
* the soil wrench is transformed into the drum's local frame and distributed
  over exterior solid nodes as equivalent nodal forces (minimum-norm, lumped
  mass weighted), reproducing both the net force and the net torque;
* no CRMTerrain/SPH system is created, so flexible BCE markers cannot corrupt
  the contact solution.

The result is a structural response to measured rigid-CRM soil loads, not a
fully coupled FSI result.  It is intended as a defensible engineering estimate
of PLA stress while the two-way coupled path remains under investigation.
PardisoMKL is used by default when available because it is much faster than
Eigen SparseLU and gives identical results for this model; GMRES does not
enforce the spindle/hub constraints accurately with this stiffness matrix.

Usage
-----
    # 1. rigid CRM production run with wrench export
    ./crm/run.sh --duration 0.2 --spacing 0.012 --dt 0.00025 \\
        --loads-file Output_OneWay/crm/soil_loads.csv --output-dir Output_OneWay/crm

    # 2. replay the wrench on the FEA drum (default dt=2e-3 s, PardisoMKL;
    #    recorded times are snapped to a 1 ms grid)
    ./crm/run_oneway_fea.sh --duration 0.2 \\
        --loads Output_OneWay/crm/soil_loads.csv \\
        --output-dir Output_OneWay/fea

Use identical motion options (settle time, descent speed, bed height, spin axis,
and omega) in both runs; the driver checks that the recorded drum trajectory
matches the FEA motion.  If ``--duration`` reaches past the last CRM load
frame, the replay stops at that frame and prints a notice instead of holding a
stale wrench.  In a full-study concurrent run the orchestrator passes
``--wait-for-crm`` plus a liveness marker: the replay then follows newly
written load frames while CRM is running and applies the ordinary duration/frame
cap once CRM exits.  The console prints one detailed ``[FEA] frame`` line per
output time plus a short ``[FEA] t=...`` line only at t=0 and each whole second,
matching rigid CRM's progress cadence.  The reported peak stress excludes
tetrahedra below ``--min-stress-volume`` (default 1e-12 m^3) to avoid
sliver-element artifacts; the raw peak is also written to the CSV.

The fast default writes scalar summaries only.  Pass ``--export-vtk`` (or use
the UI toggle) to additionally write a full 3D stress/deformation animation to
``<output-dir>/vtk`` as per-frame VTU files plus ``fea.pvd``.  This path is
expensive: every exported frame gets its own element stress scan and VTU file.
The main stress scan fills the VTU stress array, and a separate writer process
builds/writes the VTK files from copied arrays so disk I/O overlaps later solver
steps.  ``--vtk-stride N`` exports every Nth frame plus the final frame.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import multiprocessing as mp
import os
import queue
import signal
import sys
import time
import traceback
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# FEA timestamps are reported on a 1 ms grid.  Solver steps stop at output
# targets so a coarse structural dt (for example 5 ms) cannot leak into the
# printed and CSV times.
FEA_TIME_QUANTUM_S = 0.001

# Live (concurrent) replays poll the CRM marker and the growing loads CSV at
# this interval while they wait for the next soil-wrench frame.
CRM_FRAME_POLL_S = 0.1

# The GUI stops a skipped FEA stage with SIGTERM.  Handling it in-process lets
# the background VTK writer release its multiprocessing queues before exit;
# an abrupt SIGTERM leaves the resource tracker reporting leaked semaphores.
# The handler only records the request: raising here can unwind through a
# native Chrono/MKL solve and crash inside ``DoStepDynamics()``.  The replay
# checks this flag between solver steps and at its wait points.
_TERMINATING = False


def request_clean_termination(_signum=None, _frame=None) -> None:
    """Record a termination request without unwinding the current call stack."""
    global _TERMINATING
    _TERMINATING = True


def termination_requested() -> bool:
    """True after SIGTERM; read only at safe points in the replay loop."""
    return _TERMINATING


def install_termination_handler() -> None:
    """Install deferred SIGTERM/SIGINT handlers on POSIX systems."""
    if os.name != "nt":
        signal.signal(signal.SIGTERM, request_clean_termination)
        signal.signal(signal.SIGINT, request_clean_termination)


import lunar_excavator_crm as rigid  # noqa: E402
import lunar_excavator_crm_fea as fea_driver  # noqa: E402
from lunar_excavator_config import DEFAULT as MOTION_DEFAULT  # noqa: E402
import run_status  # noqa: E402

ONEWAY_FIELDS = [
    "frame",
    "time_s",
    "wall_s",
    "drum_z_m",
    "spin_deg",
    "omega_rad_s",
    "linear_motor_pos_m",
    "kinematic_descent_error_m",
    "motor_angle_rad",
    "motor_angle_error_rad",
    "motor_speed_rad_s",
    "applied_force_n",
    "applied_torque_nm",
    "applied_axis_torque_nm",
    "input_power_w",
    "work_j",
    "max_deformation_m",
    "max_von_mises_pa",
    "max_von_mises_raw_pa",
    "hot_element_volume_m3",
]

# Force-driven CRM runs record a non-analytic trajectory and actuator telemetry.
# These extra columns are emitted only for those runs so kinematic output stays
# byte-for-byte compatible with earlier studies.
FORCE_ONEWAY_FIELDS = [
    "descent_mode",
    "descent_state",
    "actuator_force_n",
    "vertical_speed_m_s",
    "recorded_trajectory_error_m",
]


def oneway_fields(run) -> list[str]:
    return ONEWAY_FIELDS + (FORCE_ONEWAY_FIELDS if run.descent_mode == "force" else [])


def output_target_time(index: int, fps: float) -> float:
    """Return output *index*'s simulated time rounded to whole milliseconds."""
    if fps <= 0:
        raise ValueError("FEA output fps must be positive")
    return round(index / fps, 3)


def next_output_time(index: int, fps: float, after: float) -> tuple[int, float]:
    """Return the first output index/target strictly after *after*.

    Rounding two consecutive indices to the same millisecond (possible at very
    high fps) is skipped so the replay loop always advances.
    """
    while True:
        target = output_target_time(index, fps)
        if target > after + 1.0e-12:
            return index, target
        index += 1


def step_to_target(t: float, target: float, dt: float) -> tuple[float, float]:
    """Advance simulated time by at most *dt* without overshooting *target*."""
    h = min(dt, max(target - t, 0.0))
    return t + h, h


def fea_duration_from_crm_frames(
    requested_duration: float, last_frame_time: float, frame_count: int
) -> tuple[float, str | None]:
    """Bound the FEA replay by the CRM load frames that actually exist.

    A one-way replay can only use soil wrenches recorded in ``soil_loads.csv``.
    If the requested FEA duration reaches past the last recorded frame, stop at
    that frame instead of inventing a tail by holding the final wrench.  This is
    a normal shorter run, not an error: the second return value is a notice for
    the user (``None`` when the requested duration is already covered).
    """
    if last_frame_time + 1.0e-12 < requested_duration:
        return last_frame_time, (
            "NOTICE: one-way FEA duration limited by the available CRM load frames: "
            f"{frame_count} samples end at {last_frame_time:g} s, so the replay stops "
            f"at {last_frame_time:g} s instead of the requested {requested_duration:g} s. "
            "Continuing with the shorter run (this is not a failure)."
        )
    return requested_duration, None


def should_wait_for_load_frame(target: float, last_frame_time: float, crm_alive: bool) -> bool:
    """True when a live replay must hold its next output time for CRM frames."""
    return crm_alive and target > last_frame_time + 1.0e-12


def crm_stage_alive(marker: Path | None) -> bool:
    """True while the study runner's CRM-liveness marker is current.

    The runner writes the CRM process PID into the marker and removes it when
    the stage ends.  Checking the PID as well as the file means a crashed
    runner cannot leave a live replay waiting forever on a stale marker.
    """
    if marker is None:
        return False
    try:
        if not marker.is_file():
            return False
        token = marker.read_text(encoding="utf-8", errors="replace").strip()
        if token.startswith("pid:"):
            token = token[4:].strip()
        if token:
            os.kill(int(token), 0)
    except (OSError, ValueError, UnicodeError):
        return False
    return True


def load_samples_ready(path: Path, minimum: int = 2) -> bool:
    """True once a (possibly still growing) loads CSV has usable samples."""
    try:
        handle = path.open(newline="", encoding="utf-8", errors="replace")
    except OSError:
        return False
    with handle:
        reader = csv.DictReader(handle)
        required = {"time_s", "drum_z_m", *LoadHistory.FIELDS}
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            return False
        count = 0
        for row in reader:
            try:
                float(row["time_s"])
                float(row["drum_z_m"])
                for name in LoadHistory.FIELDS:
                    float(row[name])
            except (TypeError, ValueError):
                # Ignore a partially written trailing row.
                continue
            count += 1
            if count >= minimum:
                return True
    return False


def wait_for_load_history(path: Path, *, alive_check, poll: float = CRM_FRAME_POLL_S) -> LoadHistory:
    """Wait for the first CRM load samples, then return their history.

    Used only for a concurrent full study: CRM has just been started and may
    still be creating ``soil_loads.csv``.  A finished CRM with no samples is a
    hard error because there is nothing to replay.
    """
    while True:
        if load_samples_ready(path):
            return LoadHistory(path)
        if not alive_check():
            raise SystemExit(
                f"CRM finished before {path} contained at least two load samples; "
                "no one-way replay is possible"
            )
        time.sleep(poll)


def read_tetgen_ele(path: Path) -> np.ndarray:
    """Read TetGen .ele connectivity as a (n_tet, 4) int64 array (0-based)."""
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        header = handle.readline().split()
        if not header:
            return np.empty((0, 4), dtype=np.int64)
        n_elem = int(header[0])
        conn = np.empty((n_elem, 4), dtype=np.int64)
        i = 0
        for line in handle:
            parts = line.split()
            if len(parts) < 5:
                continue
            conn[i, 0] = int(parts[1]) - 1
            conn[i, 1] = int(parts[2]) - 1
            conn[i, 2] = int(parts[3]) - 1
            conn[i, 3] = int(parts[4]) - 1
            i += 1
            if i >= n_elem:
                break
        return conn[:i]


def clear_fea_vtk_export(vtk_dir: Path) -> None:
    """Remove only files generated by this driver's FEA VTK series."""
    vtk_dir = Path(vtk_dir)
    if not vtk_dir.is_dir():
        return
    pvd = vtk_dir / "fea.pvd"
    if pvd.is_file():
        pvd.unlink()
    # The writer stores frames under frames/, but older layouts put them next
    # to the PVD.  Remove both generated locations without touching user files.
    for pattern in ("frame_*.vtu", "frames/frame_*.vtu"):
        for frame in vtk_dir.glob(pattern):
            try:
                frame.unlink()
            except OSError:
                pass


def _vtk_append_array(data, name: str, values: np.ndarray, components: int = 1) -> None:
    import vtk  # type: ignore
    from vtk.util.numpy_support import numpy_to_vtk

    flat = np.ascontiguousarray(values, dtype=float).reshape(-1)
    arr = numpy_to_vtk(flat, deep=True, array_type=vtk.VTK_DOUBLE)
    arr.SetName(name)
    arr.SetNumberOfComponents(components)
    data.AddArray(arr)


@dataclass
class FeaVtkFrameSnapshot:
    """Plain-array copy of one FEA frame, safe to send to a writer process.

    No Chrono object is retained: the simulation mutates the mesh on the very
    next solver step, so the worker must only see copied NumPy data.
    """

    frame_index: int
    time_s: float
    points: np.ndarray
    disp: np.ndarray
    disp_mag: np.ndarray
    vm: np.ndarray


def _run_vtk_writer(exporter, task_queue, result_queue, stop_event) -> None:
    """Process entry point: consume snapshots in order and write VTU/PVD files."""
    # The runner signals the whole process group on Skip/Stop.  Writer shutdown
    # must come from its own stop event: SIGTERM could interrupt a native VTK
    # write and leave the queue's semaphores with the resource tracker.
    if os.name != "nt":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        while not stop_event.is_set():
            try:
                snapshot = task_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if snapshot is None or stop_event.is_set():
                break
            path = exporter.write_snapshot(snapshot)
            result_queue.put(("ok", snapshot.frame_index, str(path), len(exporter.entries)))
    except BaseException:
        result_queue.put(("error", -1, traceback.format_exc(), 0))


class BackgroundVtkWriter:
    """Bounded-queue writer process for opt-in 3D FEA exports.

    The simulation process snapshots each frame and enqueues plain arrays; VTK
    grid construction and disk writes happen in a separate process so they do
    not block the next ``DoStepDynamics()`` call.  A separate process is needed
    because the Chrono SWIG wrapper holds the GIL during solver steps.
    """

    def __init__(self, exporter: "FeaVtkExporter"):
        self.exporter = exporter
        # ``spawn`` avoids forking an initialized Chrono/MKL/CUDA process.
        self._ctx = mp.get_context("spawn")
        self._tasks = self._ctx.Queue(maxsize=2)
        self._results = self._ctx.Queue()
        self._stop = self._ctx.Event()
        self._process = self._ctx.Process(
            target=_run_vtk_writer,
            args=(exporter, self._tasks, self._results, self._stop),
            daemon=True,
        )
        self._process.start()
        self.completed = 0
        self.failure: str | None = None
        self.closed = False

    def _drain_results(self) -> None:
        while True:
            try:
                message = self._results.get_nowait()
            except queue.Empty:
                break
            if message[0] == "ok":
                self.completed = message[3]
            else:
                self.failure = message[2]

    def _raise_if_failed(self) -> None:
        self._drain_results()
        if self.failure is not None:
            raise RuntimeError(f"FEA VTK writer failed:\n{self.failure}")
        if not self._process.is_alive() and self._process.exitcode is not None and not self.closed:
            raise RuntimeError(f"FEA VTK writer exited unexpectedly (code {self._process.exitcode})")

    def submit(self, snapshot: FeaVtkFrameSnapshot) -> None:
        """Enqueue a copied frame, waiting briefly if the writer is behind."""
        if self.closed or termination_requested():
            return
        if not self._process.is_alive():
            self._raise_if_failed()
        while True:
            try:
                self._tasks.put(snapshot, timeout=0.1)
                break
            except queue.Full:
                if not self._process.is_alive():
                    self._raise_if_failed()
                    raise RuntimeError("FEA VTK writer exited unexpectedly")
                self._raise_if_failed()
        self._raise_if_failed()

    def _kill_writer(self) -> None:
        """Last-resort stop after the writer has ignored its graceful stop."""
        if self._process.is_alive():
            self._process.kill()
            self._process.join(timeout=10)
        self._drain_results()

    def close(self, terminating: bool = False) -> None:
        """Flush queued frames and join the writer before final output.

        On an interrupted run, discard queued frames and let the writer finish
        its current VTU write before it exits.  The writer ignores the runner's
        group SIGTERM, so shutdown comes only from ``_stop`` and never unwinds
        a native VTK call.
        """
        if self.closed and not terminating:
            return
        self.closed = True
        if terminating:
            self._stop.set()
            self._process.join(timeout=30)
            if self._process.is_alive():
                self._kill_writer()
            else:
                self._drain_results()
            return
        deadline = time.monotonic() + 30.0
        while True:
            try:
                self._tasks.put(None, timeout=0.1)
                break
            except queue.Full:
                if not self._process.is_alive():
                    break
                if time.monotonic() >= deadline:
                    self._kill_writer()
                    raise RuntimeError("FEA VTK writer did not accept shutdown in time")
        self._process.join(timeout=120)
        if self._process.is_alive():
            self._kill_writer()
            raise RuntimeError("FEA VTK writer did not finish in time")
        self._drain_results()
        if self.failure is not None:
            raise RuntimeError(f"FEA VTK writer failed:\n{self.failure}")
        if self._process.exitcode not in (0, None):
            raise RuntimeError(f"FEA VTK writer exited unexpectedly (code {self._process.exitcode})")


class FeaVtkExporter:
    """Write per-frame FEA unstructured-grid VTU files and a PVD collection.

    This is the opt-in full 3D stress/deformation path.  It is deliberately
    lazy about importing VTK so the fast scalar-only run does not depend on it.
    """

    def __init__(self, out_dir: Path, connectivity: np.ndarray, ref_positions: np.ndarray):
        self.out_dir = Path(out_dir)
        self.frames_dir = self.out_dir / "frames"
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.connectivity = np.asarray(connectivity, dtype=np.int64)
        self.ref_positions = np.asarray(ref_positions, dtype=float)
        # VTK 9.6 no longer accepts InsertNextCell(type, int) from Python.
        # Precompute the legacy cell array once and import it in bulk per frame.
        n_cells = len(self.connectivity)
        self.cells = np.empty(n_cells * 5, dtype=np.int64)
        self.cells.reshape(n_cells, 5)[:, 0] = 4
        self.cells.reshape(n_cells, 5)[:, 1:] = self.connectivity
        self.entries: list[tuple[float, str]] = []
        # A shorter rerun must not leave frames from the earlier, longer run in
        # the directory; ParaView would otherwise see stale animation frames.
        clear_fea_vtk_export(self.out_dir)

    def snapshot_frame(self, fea, mesh, nodes, local_positions: np.ndarray,
                       spindle, frame_index: int, time_s: float,
                       vm: np.ndarray | None = None) -> FeaVtkFrameSnapshot:
        """Copy the live Chrono state into plain arrays before the next step.

        ``vm`` can be supplied by the caller when the main stress scan already
        computed the full per-element array.  It is copied so the writer never
        sees a buffer reused by a later frame.
        """
        n_nodes = len(nodes)
        points = np.empty((n_nodes, 3), dtype=float)
        for i, node in enumerate(nodes):
            points[i] = _vec3(node.GetPos())

        # Deformation relative to the current rigid spindle pose.
        q_tuple = rigid.quat_parts(spindle.GetRot())
        center = np.asarray(_vec3(spindle.GetPos()), dtype=float)
        expected = rotate_vectors(q_tuple, local_positions) + center
        disp = points - expected
        disp_mag = np.linalg.norm(disp, axis=1)

        if vm is None:
            n_elem = mesh.GetNumElements()
            vm = np.zeros(n_elem, dtype=float)
            for i in range(n_elem):
                element = fea.CastToChElementTetraCorot_4(mesh.GetElement(i))
                if element is None:
                    continue
                vm[i] = fea_driver.von_mises_pa(element.GetStress())

        return FeaVtkFrameSnapshot(
            frame_index=int(frame_index),
            time_s=float(time_s),
            points=np.array(points, dtype=float, copy=True),
            disp=np.array(disp, dtype=float, copy=True),
            disp_mag=np.array(disp_mag, dtype=float, copy=True),
            vm=np.ascontiguousarray(vm, dtype=float).copy(),
        )

    def write_snapshot(self, frame: FeaVtkFrameSnapshot) -> Path:
        """Build and write VTK objects from a snapshot (runs in the writer)."""
        try:
            import vtk  # type: ignore
            from vtk.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray
        except Exception as exc:  # pragma: no cover - environment dependent
            raise RuntimeError(f"VTK export unavailable: {exc}") from exc

        grid = vtk.vtkUnstructuredGrid()
        vtk_points = vtk.vtkPoints()
        vtk_points.SetData(numpy_to_vtk(np.ascontiguousarray(frame.points), deep=True))
        grid.SetPoints(vtk_points)

        cell_array = vtk.vtkCellArray()
        cell_array.ImportLegacyFormat(numpy_to_vtkIdTypeArray(self.cells, deep=True))
        grid.SetCells(vtk.VTK_TETRA, cell_array)

        _vtk_append_array(grid.GetPointData(), "Displacement", frame.disp, components=3)
        _vtk_append_array(grid.GetPointData(), "DisplacementMagnitude", frame.disp_mag, components=1)
        _vtk_append_array(grid.GetPointData(), "Deformation_mm", frame.disp_mag * 1.0e3, components=1)

        # Per-element von Mises stress (Pa) for a true 3D stress animation.
        _vtk_append_array(grid.GetCellData(), "von_mises_pa", frame.vm, components=1)
        _vtk_append_array(grid.GetCellData(), "von_mises_MPa", frame.vm * 1.0e-6, components=1)
        grid.GetCellData().SetActiveScalars("von_mises_pa")

        out_path = self.frames_dir / f"frame_{frame.frame_index:06d}.vtu"
        writer = vtk.vtkXMLUnstructuredGridWriter()
        writer.SetFileName(str(out_path))
        writer.SetInputData(grid)
        if hasattr(writer, "SetDataModeToBinary"):
            writer.SetDataModeToBinary()
        elif hasattr(writer, "SetDataModeToAppended"):
            writer.SetDataModeToAppended()
        writer.Write()

        self.entries.append((float(frame.time_s), str(out_path)))
        self._write_pvd()
        return out_path

    def write_frame(self, fea, mesh, nodes, local_positions: np.ndarray,
                    spindle, frame_index: int, time_s: float) -> Path:
        """Synchronous convenience path: snapshot then write in this process."""
        snapshot = self.snapshot_frame(fea, mesh, nodes, local_positions, spindle, frame_index, time_s)
        return self.write_snapshot(snapshot)

    def _write_pvd(self) -> None:
        pvd = self.out_dir / "fea.pvd"
        lines = [
            '<?xml version="1.0"?>',
            '<VTKFile type="Collection" version="0.1" byte_order="LittleEndian">',
            '  <Collection>',
        ]
        for t, file in self.entries:
            rel = f"frames/{Path(file).name}"
            lines.append(f'    <DataSet timestep="{t:.9g}" group="" part="0" file="{rel}"/>')
        lines += ['  </Collection>', '</VTKFile>', '']
        pvd.write_text("\n".join(lines), encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    p = fea_driver.build_parser()
    p.description = __doc__
    # Two-way CRM options do not apply here: no SPH terrain is constructed.
    for action in list(p._actions):
        flags = set(action.option_strings)
        if flags & {"--use-contact-skin", "--contact-obj", "--bce-layers",
                    "--check-fea-embedded", "--initial-gap", "--loads-file",
                    "--save-particles", "--smoke-test", "--mesh", "--mesh-file",
                    "--detector-auto-size", "--detector-radius", "--detector-length"}:
            p._remove_action(action)
        elif "--spin-ramp-time" in flags:
            # The recorded rigid-CRM load assumes instant spin after settling.
            action.default = 0.0
            action.help = "spin ramp in s (default: 0, matching the rigid CRM load)"
        elif "--dt" in flags:
            action.help = "FEA structural step in s (default: 2e-3)"
        elif "--duration" in flags:
            action.help = ("FEA replay length in s (default: 60); capped at the last recorded "
                           "CRM load frame when the load history is shorter")
        elif "--solver" in flags:
            # PardisoMKL, MUMPS, and cuDSS live in optional pychrono submodules.
            action.choices = ("gmres", "sparse-lu", "sparse-qr", "pardiso-mkl", "mumps", "cudss")
            action.help = ("MBS linear solver for the FEA stiffness matrix; pardiso-mkl uses "
                           "pychrono.pardisomkl, mumps uses pychrono.mumps, cudss uses "
                           "pychrono.cudss (default: pardiso-mkl)")
    p.add_argument("--loads", type=Path, required=True,
                   help="soil_loads.csv written by lunar_excavator_crm.py --loads-file")
    p.add_argument("--load-radius-fraction", type=float, default=0.8,
                   help="distribute loads on nodes with r >= fraction * drum radius (default: 0.8)")
    p.add_argument("--load-scale", type=float, default=1.0,
                   help="multiply all recorded soil loads by this factor (default: 1)")
    p.add_argument("--min-stress-volume", type=float, default=1.0e-12,
                   help="exclude tetrahedra smaller than this volume m^3 from the reported peak stress "
                        "(default: 1e-12; raw peak is still reported separately)")
    p.add_argument("--no-lock-sparsity-pattern", action="store_true",
                   help="disable direct-solver sparsity-pattern locking; the one-way system structure is "
                        "constant, so locking is enabled by default")
    p.add_argument("--export-vtk", action="store_true",
                   help="export the full 3D FEA stress/deformation animation as per-frame VTU files "
                        "(expensive; default off)")
    p.add_argument("--no-export-vtk", action="store_false", dest="export_vtk",
                   help="disable 3D FEA VTU export (default)")
    p.add_argument("--vtk-dir", type=Path, default=None,
                   help="FEA VTU output directory (default: <output-dir>/vtk)")
    p.add_argument("--vtk-stride", type=int, default=1,
                   help="write every Nth recorded FEA frame as a VTU frame (default: 1 = full animation; "
                        "the final frame is always included)")
    p.add_argument("--wait-for-crm", action="store_true",
                   help="live replay mode for a concurrent full study: wait for new load frames "
                        "while rigid CRM is running instead of stopping at the initially available "
                        "frames; once CRM exits, keep the usual minimum(duration, frames) limit")
    p.add_argument("--crm-alive-file", type=Path, default=None,
                   help="marker file maintained by the study runner while CRM is active; contains "
                        "the CRM PID. Implies a live replay when used with --wait-for-crm "
                        "(default: <study>/crm/crm_running.flag)")
    p.set_defaults(export_vtk=False)
    p.add_argument("--raw-stress-every", type=int, default=1,
                   help="compute the unfiltered raw peak von Mises (stride 1, no volume filter) "
                        "every N recorded frames and reuse the last value otherwise (default: 1, "
                        "every frame). Use 0 to compute only on the first and last recorded frames.")
    # GMRES does not enforce the spindle/hub constraints accurately with this
    # stiffness matrix. PardisoMKL and SparseLU give the commanded kinematics;
    # PardisoMKL is much faster and is available through pychrono.pardisomkl.
    p.set_defaults(solver="pardiso-mkl", output_dir=Path("Output_CRM_OneWay_FEA"))
    return p


class LoadHistory:
    """Time-interpolated rigid-CRM soil wrench."""

    FIELDS = ("force_x_n", "force_y_n", "force_z_n",
              "torque_x_nm", "torque_y_nm", "torque_z_nm")

    def __init__(self, path: Path):
        path = path.resolve()
        if not path.is_file():
            raise SystemExit(f"missing soil loads file: {path}")
        signature = self._file_signature(path)
        times: list[float] = []
        drum_z: list[float] = []
        values: list[np.ndarray] = []
        modes: list[str] = []
        states: list[str] = []
        actuator: list[float] = []
        vertical: list[float] = []
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            required = ("time_s", "drum_z_m", *self.FIELDS)
            missing = [name for name in required if name not in (reader.fieldnames or [])]
            if missing:
                raise SystemExit(f"{path} is missing columns: {', '.join(missing)}")
            columns = reader.fieldnames or []
            has_force_meta = "descent_mode" in columns
            for row in reader:
                times.append(float(row["time_s"]))
                drum_z.append(float(row["drum_z_m"]))
                values.append(np.array([float(row[name]) for name in self.FIELDS], dtype=float))
                if has_force_meta:
                    modes.append((row.get("descent_mode") or "kinematic").strip())
                    states.append((row.get("descent_state") or "descend").strip())
                    actuator.append(float(row.get("actuator_force_n") or 0.0))
                    vertical.append(float(row.get("vertical_speed_m_s") or 0.0))
        if modes and any(mode != modes[0] for mode in modes):
            raise SystemExit(f"{path} has inconsistent descent_mode values")
        if len(times) < 2:
            raise SystemExit(f"{path} has fewer than two load samples")
        if any(times[i + 1] < times[i] for i in range(len(times) - 1)):
            raise SystemExit(f"{path} is not sorted by time")
        self.path = path
        self.times = times
        self.drum_z = np.asarray(drum_z, dtype=float)
        self.values = np.asarray(values)
        self.mode = modes[0] if modes else "kinematic"
        self.states = states
        self.actuator = np.asarray(actuator, dtype=float)
        self.vertical = np.asarray(vertical, dtype=float)
        self.warned = False
        self._signature = signature

    def _file_signature(self, path: Path | None = None) -> tuple[int, int] | None:
        try:
            stat = (path or self.path).stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def refresh(self) -> bool:
        """Reload newly written rows from a live CRM loads file.

        Returns True when the history changed.  A partially written trailing
        row is ignored by retrying on the next poll, so the replay never reads
        a torn sample.  This is a no-op for ordinary completed-load studies.
        """
        signature = self._file_signature()
        if signature is None or signature == self._signature:
            return False
        try:
            updated = LoadHistory(self.path)
        except (SystemExit, ValueError, TypeError):
            return False
        self.times = updated.times
        self.drum_z = updated.drum_z
        self.values = updated.values
        self.mode = updated.mode
        self.states = updated.states
        self.actuator = updated.actuator
        self.vertical = updated.vertical
        self._signature = signature
        return True

    @property
    def t_end(self) -> float:
        return self.times[-1]

    def validate_motion(self, motion) -> None:
        """Reject load histories recorded with a different descent trajectory."""
        recorded = np.asarray(self.drum_z, dtype=float)
        if self.mode == "force":
            # A force-driven CRM trajectory is not analytic.  The one-way FEA
            # replay follows the recorded Z samples instead, so only basic
            # sanity checks are needed here.
            if not np.all(np.isfinite(recorded)):
                raise SystemExit(f"{self.path} has non-finite drum_z_m samples")
            if recorded[0] > motion.drum_center_z0 + 2.0e-4:
                raise SystemExit(
                    f"{self.path} starts at drum_z_m={recorded[0]:.6g} m, above the "
                    f"expected initial height {motion.drum_center_z0:.6g} m"
                )
            if np.min(recorded) < motion.z_target - 2.0e-4:
                raise SystemExit(
                    f"{self.path} descends below the target {motion.z_target:.6g} m"
                )
            return
        expected = np.asarray([motion.drum_z(t) for t in self.times], dtype=float)
        error = float(np.max(np.abs(recorded - expected)))
        if error > 2.0e-4:
            raise SystemExit(
                f"load history descent trajectory differs from the FEA motion by {error:.3g} m; "
                "rerun the rigid CRM with the same --settle-time, --descent-speed, and --bed-height"
            )

    @staticmethod
    def _interpolate(times: list[float], values, t: float) -> float:
        index = bisect.bisect_right(times, min(max(t, times[0]), times[-1])) - 1
        index = max(0, min(index, len(times) - 2))
        t0, t1 = times[index], times[index + 1]
        alpha = 0.0 if t1 <= t0 else (min(max(t, t0), t1) - t0) / (t1 - t0)
        return float(values[index] * (1.0 - alpha) + values[index + 1] * alpha)

    def z_at(self, t: float) -> float:
        return self._interpolate(self.times, self.drum_z, t)

    def telemetry_at(self, t: float) -> dict:
        """Optional force-mode telemetry interpolated at ``t``."""
        if self.mode != "force":
            return {}
        index = max(0, min(
            bisect.bisect_right(self.times, min(max(t, self.times[0]), self.times[-1])) - 1,
            len(self.times) - 1,
        ))
        return {
            "descent_mode": self.mode,
            "descent_state": self.states[index],
            "actuator_force_n": f"{self._interpolate(self.times, self.actuator, t):.6g}",
            "vertical_speed_m_s": f"{self._interpolate(self.times, self.vertical, t):.6g}",
        }

    def at(self, t: float) -> tuple[np.ndarray, np.ndarray]:
        if t > self.times[-1] + 1.0e-12 and not self.warned:
            print(f"WARNING: t={t:g} s exceeds the load history ({self.times[-1]:g} s); "
                  "holding the final wrench", flush=True)
            self.warned = True
        index = bisect.bisect_right(self.times, min(max(t, self.times[0]), self.times[-1])) - 1
        index = max(0, min(index, len(self.times) - 2))
        t0, t1 = self.times[index], self.times[index + 1]
        alpha = 0.0 if t1 <= t0 else (min(max(t, t0), t1) - t0) / (t1 - t0)
        value = self.values[index] * (1.0 - alpha) + self.values[index + 1] * alpha
        return value[:3], value[3:]


def rotate_vectors(q_tuple, vectors: np.ndarray) -> np.ndarray:
    """Rotate vectors by a Chrono-style quaternion (w, x, y, z)."""
    w, x, y, z = q_tuple
    vectors = np.asarray(vectors, dtype=float)
    q_vec = np.array((x, y, z), dtype=float)
    cross_q_v = np.cross(q_vec, vectors)
    return vectors + 2.0 * (w * cross_q_v + np.cross(q_vec, cross_q_v))


def _vec3(value) -> tuple[float, float, float]:
    """Fast 3-vector extraction for Chrono vectors/positions."""
    try:
        return (float(value.x), float(value.y), float(value.z))
    except AttributeError:
        return rigid.vec_parts(value)


def nonfinite_fea_values(values: dict[str, object]) -> list[str]:
    """Return the names of scalar/vector FEA quantities that are not finite."""
    bad: list[str] = []
    for name, value in values.items():
        array = np.asarray(value, dtype=float)
        if array.size == 0 or not np.all(np.isfinite(array)):
            bad.append(name)
    return bad


def require_finite_fea_state(t: float, values: dict[str, object]) -> None:
    """Stop before recording/exporting a poisoned solver state."""
    bad = nonfinite_fea_values(values)
    if not bad:
        return
    raise SystemExit(
        f"FEA solver state became non-finite at t={t:g} s "
        f"({', '.join(bad)}). Stopping before continuing to step on invalid "
        "state. Try a smaller FEA timestep, the HHT timestepper, or a better-"
        "quality mesh."
    )


def worst_deformation(
    nodes,
    local_positions: np.ndarray,
    spindle,
    out_buf: np.ndarray | None = None,
) -> tuple[int, float, np.ndarray]:
    """Largest displacement relative to the prescribed rigid spindle motion.

    ``GetX0()`` includes the initial pose but never advances with the spindle, so
    comparing live positions to ``GetX0()`` mostly measures rigid spin.  Here the
    reference is the current spindle pose applied to each node's local arm.
    """
    q_tuple = rigid.quat_parts(spindle.GetRot())
    center = np.asarray(_vec3(spindle.GetPos()), dtype=float)
    expected = rotate_vectors(q_tuple, local_positions) + center
    actual = out_buf if out_buf is not None else np.empty((len(nodes), 3), dtype=float)
    for i, node in enumerate(nodes):
        p = node.GetPos()
        actual[i, 0] = p.x
        actual[i, 1] = p.y
        actual[i, 2] = p.z
    delta = actual - expected
    mag2 = np.einsum("ij,ij->i", delta, delta)
    index = int(np.argmax(mag2))
    return index, float(math.sqrt(mag2[index])), delta[index]


def build_load_mapping(nodes, local_positions: np.ndarray, masses: np.ndarray,
                       min_radius: float):
    """Return load-node indices and a matrix mapping (F, T) to nodal forces.

    For selected exterior nodes with local arms r_i we solve the minimum-norm
    lumped-mass-weighted problem

        sum f_i = F,       sum r_i x f_i = T

    exactly in the least-squares sense.  The matrix is constant because the
    load nodes rotate rigidly with the spindle; only the wrench is transformed
    into the local frame at each step.
    """
    radii = np.linalg.norm(local_positions[:, :2], axis=1)
    indices = np.nonzero(radii >= min_radius)[0]
    if len(indices) < 6:
        raise SystemExit(
            f"only {len(indices)} solid nodes at r >= {min_radius:g} m; "
            "lower --load-radius-fraction"
        )
    arms = local_positions[indices]
    weights = np.maximum(masses[indices], 1.0e-12)
    count = len(indices)

    A = np.zeros((6, 3 * count), dtype=float)
    for i, (x, y, z) in enumerate(arms):
        column = slice(3 * i, 3 * i + 3)
        A[0:3, column] = np.eye(3)
        # r x f = skew(r) @ f
        A[3:6, column] = [[0.0, -z, y], [z, 0.0, -x], [-y, x, 0.0]]

    WAt = A.T * weights.repeat(3)[:, None]
    normal = A @ WAt
    # A small diagonal regularizer only protects against degenerate meshes;
    # the 6 wrench rows are otherwise solved exactly.
    try:
        inverse = np.linalg.solve(normal, np.eye(6))
    except np.linalg.LinAlgError:
        inverse = np.linalg.lstsq(normal, np.eye(6), rcond=None)[0]
    if not np.all(np.isfinite(inverse)):
        raise SystemExit("cannot invert the load-distribution matrix")
    matrix = WAt @ inverse
    residual = float(np.max(np.abs(A @ matrix - np.eye(6))))
    if residual > 1.0e-8:
        raise SystemExit(f"load mapping does not reproduce the net wrench (residual={residual:.3g})")
    return indices, matrix, residual


def apply_loads(chrono, load_nodes, matrix: np.ndarray,
                wrench: tuple[np.ndarray, np.ndarray], q_tuple, scale: float) -> None:
    """Distribute a spindle-local wrench as world-frame nodal forces.

    Force computation is vectorized; applying forces still requires one
    SetForce call per load node (Chrono FEA nodes have no bulk force API).
    """
    force_local, torque_local = wrench
    target = np.concatenate((force_local, torque_local))
    nodal = (matrix @ target).reshape(-1, 3) * scale
    rotated = rotate_vectors(q_tuple, nodal)
    # Reuse one ChVector3d: allocating ~45k temporaries per dynamics step is a
    # significant Python-side cost on large meshes.
    force = chrono.ChVector3d()
    for node, (fx, fy, fz) in zip(load_nodes, rotated.tolist()):
        force.x = fx
        force.y = fy
        force.z = fz
        node.SetForce(force)


def write_config(path: Path, args, run, pla, motion, node_path: Path, ele_path: Path,
                 mesh, hub_nodes, loads: LoadHistory, load_indices, load_scale: float,
                 vtk_dir: Path) -> None:
    config = {
        "model": "one-way CRM -> FEA (rigid soil wrench replayed on solid drum)",
        "loads_file": str(loads.path),
        "loads_duration_s": loads.t_end,
        "load_node_count": len(load_indices),
        "load_radius_fraction": args.load_radius_fraction,
        "load_scale": load_scale,
        "spin_ramp_time_s": args.spin_ramp_time,
        "soil": asdict(rigid.make_soil(args)),
        "run": asdict(run),
        "gravity_m_s2": run.gravity,
        "pla": asdict(pla),
        "motion": asdict(motion),
        "fea_mesh": {"node": str(node_path), "ele": str(ele_path),
                     "nodes": mesh.GetNumNodes(), "elements": mesh.GetNumElements(),
                     "hub_nodes": len(hub_nodes)},
        "solver": {"name": args.solver, "iterations": args.solver_iterations,
                   "tolerance": args.solver_tolerance, "timestepper": args.timestepper,
                   "threads": args.num_threads,
                   "lock_sparsity_pattern": not args.no_lock_sparsity_pattern},
        "vtk_export": {"enabled": bool(args.export_vtk), "dir": str(vtk_dir),
                       "stride": int(args.vtk_stride)},
        "min_stress_volume_m3": args.min_stress_volume,
        "caveat": "Structural response to rigid CRM loads; not two-way coupled FSI.",
    }
    with path.open("w", encoding="utf-8") as handle:
        json.dump(config, handle, indent=2)
        handle.write("\n")


def main() -> int:
    args = build_parser().parse_args()
    selected_gpu = rigid.apply_gpu_selection(getattr(args, "gpu", None))
    install_termination_handler()
    if selected_gpu is not None:
        print(f"GPU selection: CUDA_VISIBLE_DEVICES={selected_gpu}", flush=True)
    # --smoke-test is removed from the one-way CLI, but the shared CRM run
    # parameter builder still reads the attribute.
    args.smoke_test = False
    if args.dt is None:
        args.dt = 2.0e-3
    if args.load_radius_fraction <= 0.0 or args.load_radius_fraction > 1.0:
        raise SystemExit("--load-radius-fraction must be in (0, 1]")
    if args.load_scale <= 0.0:
        raise SystemExit("--load-scale must be positive")
    if args.min_stress_volume < 0.0:
        raise SystemExit("--min-stress-volume cannot be negative")
    if args.raw_stress_every < 0:
        raise SystemExit("--raw-stress-every cannot be negative")
    if args.vtk_stride < 1:
        raise SystemExit("--vtk-stride must be at least 1")

    soil = rigid.make_soil(args)
    # The one-way replay has no SPH fluid, so the rigid-CRM CFL limit does not
    # apply to its structural timestep.
    run = rigid.make_run_params(args, validate_sph_dt=False)
    pla = fea_driver.make_pla(args)
    if args.print_soil:
        print(soil.summary())
        return 0
    # Options removed from the two-way parser still need values for the shared
    # mesh validator and status messages.
    args.use_contact_skin = False
    args.bce_layers = 1
    args.check_fea_embedded = False
    args.initial_gap = 0.0
    node_path, ele_path = fea_driver.resolve_fea_mesh(args)
    requested_duration = run.duration
    live_crm = bool(args.wait_for_crm)
    alive_file = args.crm_alive_file or (
        Path(args.output_dir).parent / "crm" / "crm_running.flag"
    )
    if live_crm:
        print(
            "Live CRM overlap: waiting for the first CRM soil-load frames "
            f"(marker: {alive_file})",
            flush=True,
        )
        loads = wait_for_load_history(
            args.loads, alive_check=lambda: crm_stage_alive(alive_file)
        )
        if crm_stage_alive(alive_file):
            # CRM is still producing frames: do not cap to the short CSV yet.
            effective_duration = requested_duration
            duration_notice = None
            print(
                "Live CRM overlap: the replay will follow new CRM load frames until "
                "CRM exits, then stop at the usual duration/frame limit.",
                flush=True,
            )
        else:
            effective_duration, duration_notice = fea_duration_from_crm_frames(
                requested_duration, loads.t_end, len(loads.times)
            )
    else:
        loads = LoadHistory(args.loads)
        effective_duration, duration_notice = fea_duration_from_crm_frames(
            requested_duration, loads.t_end, len(loads.times)
        )
    if duration_notice is not None:
        print(duration_notice, flush=True)
        run = replace(run, duration=effective_duration)

    motion = replace(
        MOTION_DEFAULT,
        t_max=run.duration,
        settle_time=run.settle_time,
        lower_speed=run.descent_speed,
        drum_omega=run.omega,
        gravity=run.gravity,
        bed_height=run.bed_height,
        drum_spin_axis=run.spin_axis,
        drum_radius=run.drum_radius,
        drum_half_length=run.drum_half_length,
    )
    if run.descent_mode == "force" and loads.mode != "force":
        raise SystemExit(
            "force-mode FEA replay needs a force-mode rigid CRM loads file with "
            "descent_mode/actuator_force_n columns"
        )
    if run.descent_mode == "kinematic" and loads.mode == "force":
        raise SystemExit(
            "the loads file was recorded with force descent; pass --descent-mode force "
            "so FEA replays the recorded trajectory"
        )
    loads.validate_motion(motion)

    print(soil.summary(), flush=True)
    print(pla.summary(), flush=True)
    print(
        "\nOne-way CRM -> FEA run: "
        f"dt={run.dt:g} s, duration={run.duration:g} s, fps={run.fps:g} "
        f"(output times on a {FEA_TIME_QUANTUM_S:g} s grid)\n"
        f"loads: {loads.path} ({len(loads.times)} samples to {loads.t_end:g} s)\n"
        f"mesh: {node_path.name} / {ele_path.name}, load radius >= "
        f"{args.load_radius_fraction * motion.drum_radius:.4g} m, scale={args.load_scale:g}\n"
        f"spindle: omega={run.omega:g} rad/s about {run.spin_axis.upper()}, "
        f"spin ramp={args.spin_ramp_time:g} s\n"
        f"gravity: gz={run.gravity:g} m/s^2 on the FEA drum\n"
        + (
            "descent: replaying force-driven CRM trajectory from the loads file"
            if run.descent_mode == "force"
            else f"descent: prescribed {run.descent_speed:g} m/s from the FEA motion"
        ),
        flush=True,
    )

    chrono, _fsi, _veh = rigid.import_crm_modules()
    try:
        import pychrono.fea as fea
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise SystemExit("this PyChrono build does not expose pychrono.fea") from exc

    q0 = rigid.initial_chrono_quat(chrono, motion)

    out_dir = args.output_dir.resolve()
    vtk_dir = (args.vtk_dir.expanduser().resolve() if args.vtk_dir
               else (out_dir / "vtk"))
    if args.export_vtk and args.no_output:
        print("WARNING: --export-vtk ignored with --no-output", flush=True)
        args.export_vtk = False
    if not args.no_output:
        out_dir.mkdir(parents=True, exist_ok=True)
        if args.export_vtk:
            vtk_dir.mkdir(parents=True, exist_ok=True)
        else:
            # Turning the UI toggle off must also retire a previous 3D series.
            clear_fea_vtk_export(vtk_dir)
    chrono.SetChronoOutputPath(str(out_dir) + "/")

    system = chrono.ChSystemNSC()
    system.SetNumThreads(args.num_threads, 1, args.num_threads)
    system.SetGravitationalAcceleration(chrono.ChVector3d(0.0, 0.0, run.gravity))
    if hasattr(system, "SetCollisionSystemType") and hasattr(chrono, "ChCollisionSystem"):
        system.SetCollisionSystemType(chrono.ChCollisionSystem.Type_BULLET)
    if args.timestepper == "hht":
        system.SetTimestepperType(chrono.ChTimestepper.Type_HHT)
        hht = chrono.CastToChTimestepperHHT(system.GetTimestepper())
        hht.SetAlpha(-0.2)
        hht.SetMaxIters(5)
        hht.SetAbsTolerances(1.0e-2)
        hht.SetStepControl(False)
        # Output-aligned steps can be shorter than the nominal dt; keep the
        # HHT floor well below the 1 ms grid so partial steps are not clamped
        # back up and timestamps stay on the requested grid.
        hht.SetMinStepSize(min(run.dt, FEA_TIME_QUANTUM_S / 100.0))
    else:
        system.SetTimestepperType(chrono.ChTimestepper.Type_EULER_IMPLICIT_LINEARIZED)
    if args.solver == "sparse-lu":
        solver = chrono.ChSolverSparseLU()
    elif args.solver == "sparse-qr":
        solver = chrono.ChSolverSparseQR()
    elif args.solver == "pardiso-mkl":
        try:
            import pychrono.pardisomkl as pardiso
        except ImportError:
            print(
                "WARNING: pychrono.pardisomkl is unavailable; falling back to SparseLU. "
                "Use a PyChrono build with PardisoMKL for the faster supported path.",
                flush=True,
            )
            args.solver = "sparse-lu"
            solver = chrono.ChSolverSparseLU()
        else:
            solver = pardiso.ChSolverPardisoMKL(args.num_threads)
    elif args.solver == "mumps":
        try:
            import pychrono.mumps as mumps
        except ImportError:
            print(
                "WARNING: pychrono.mumps is unavailable; falling back to SparseLU. "
                "Rebuild Chrono with MUMPS enabled for multithreaded MUMPS.",
                flush=True,
            )
            args.solver = "sparse-lu"
            solver = chrono.ChSolverSparseLU()
        else:
            solver = mumps.ChSolverMumps(args.num_threads)
            if hasattr(chrono.ChDirectSolverLS, "MatrixSymmetryType_SYMMETRIC_INDEF"):
                solver.SetMatrixSymmetryType(chrono.ChDirectSolverLS.MatrixSymmetryType_SYMMETRIC_INDEF)
    elif args.solver == "cudss":
        try:
            import pychrono.cudss as cudss
        except ImportError:
            print(
                "WARNING: pychrono.cudss is unavailable; falling back to SparseLU. "
                "Rebuild Chrono with cuDSS and nvidia-cudss-cu12 for GPU solving.",
                flush=True,
            )
            args.solver = "sparse-lu"
            solver = chrono.ChSolverSparseLU()
        else:
            solver = cudss.ChSolverCudss()
    else:
        solver = chrono.ChSolverGMRES()
        solver.SetMaxIterations(args.solver_iterations)
        solver.SetTolerance(args.solver_tolerance)
        solver.EnableDiagonalPreconditioner(True)
    if args.solver in ("sparse-lu", "sparse-qr", "pardiso-mkl", "mumps", "cudss") and not args.no_lock_sparsity_pattern:
        # The one-way model never changes topology, so re-analyzing the matrix
        # pattern every step is wasted work. This does not make Eigen's LU
        # multithreaded, but it avoids repeated setup overhead.
        solver.LockSparsityPattern(True)
    system.SetSolver(solver)

    drive = fea_driver.create_spindle(chrono, system, motion)
    spindle = drive["spindle"]
    position_function = None
    if run.descent_mode == "force":
        position_function = fea_driver.build_recorded_position_function(
            chrono, loads.times, loads.drum_z, motion.drum_center_z0, run.duration
        )
    fea_driver.configure_spindle_drive(
        chrono, system, motion, drive, args.spin_ramp_time, run.duration,
        position_function=position_function,
        descent_mode="kinematic",  # recorded trajectory is replayed by a position motor
    )
    mesh, nodes, hub_nodes, _material = fea_driver.load_fea_drum(
        chrono, fea, system, motion, node_path, ele_path, pla
    )
    if not args.no_initial_solid_velocity:
        fea_driver.set_solid_initial_velocity(
            chrono, nodes, motion, 0.0, args.spin_ramp_time,
            descent_mode=run.descent_mode,
        )
    links = fea_driver.attach_hub_nodes(fea, system, spindle, hub_nodes)
    if hasattr(system, "Setup"):
        system.Setup()
    print(
        f"FEA drum: {mesh.GetNumNodes()} nodes, {mesh.GetNumElements()} tets, "
        f"{len(hub_nodes)} hub nodes, {3 * len(links)} spindle constraints",
        flush=True,
    )

    # Local load arms from the undeformed mesh (the FEA loader applies the same
    # translation/rotation to every node, so GetX0() is the reference pose).
    center0 = np.array((0.0, 0.0, motion.drum_center_z0), dtype=float)
    q0_tuple = rigid.quat_parts(q0)
    local_positions = np.array([
        rigid.quat_rotate(rigid.quat_conj(q0_tuple),
                          tuple(_vec3(node.GetX0())[k] - center0[k] for k in range(3)))
        for node in nodes
    ], dtype=float)
    masses = np.array([node.GetMass() for node in nodes], dtype=float)
    load_indices, matrix, mapping_residual = build_load_mapping(
        nodes, local_positions, masses, args.load_radius_fraction * motion.drum_radius
    )
    load_nodes = [nodes[int(i)] for i in load_indices]
    print(
        f"One-way loads on {len(load_indices)} exterior nodes; "
        f"total lumped load mass={masses[load_indices].sum():.6g} kg; "
        f"wrench residual={mapping_residual:.3g}",
        flush=True,
    )

    writer = None
    state_file = None
    vtk_exporter = None
    vtk_writer = None
    if not args.no_output:
        write_config(out_dir / "config.json", args, run, pla, motion, node_path, ele_path,
                     mesh, hub_nodes, loads, load_indices, args.load_scale, vtk_dir)
        state_file = (out_dir / "summary.csv").open("w", newline="", encoding="utf-8")
        writer = csv.DictWriter(state_file, fieldnames=oneway_fields(run))
        writer.writeheader()
        if args.export_vtk:
            try:
                connectivity = read_tetgen_ele(ele_path)
                if not len(connectivity):
                    raise ValueError(f"no tetrahedra found in {ele_path}")
                ref0 = np.array([_vec3(node.GetX0()) for node in nodes], dtype=float)
                vtk_exporter = FeaVtkExporter(vtk_dir, connectivity, ref0)
                vtk_writer = BackgroundVtkWriter(vtk_exporter)
                print(
                    f"FEA 3D VTK: {vtk_dir} (background writer; every {args.vtk_stride} "
                    f"recorded frame(s), {len(connectivity)} tets, final frame always included)",
                    flush=True,
                )
            except Exception as exc:
                print(f"FEA 3D VTK export disabled (init failed): {exc}", flush=True)
                vtk_exporter = None

    work_j = 0.0
    last_row = {}
    frame = 0
    last_vtk_frame = -1
    wall_start = time.perf_counter()
    axis = np.array(fea_driver.spin_axis_tuple(motion), dtype=float)
    raw_stress = 0.0
    # Pre-cast elements once so per-frame stress scans avoid 280k SWIG casts,
    # and pre-allocate the deformation scratch buffer.
    tetra_elements = fea_driver.cache_tetra_elements(fea, mesh)
    deform_buf = np.empty((len(nodes), 3), dtype=float)

    # A full-element scan is only reusable for VTU export when the summary scan
    # itself visits every element; otherwise snapshot_frame() scans the mesh.
    vtu_stresses = (np.zeros(mesh.GetNumElements(), dtype=float)
                    if vtk_writer is not None and args.stress_stride == 1 else None)

    def record(t: float, applied_force, applied_torque, motor_speed: float,
               is_final: bool = False) -> None:
        nonlocal frame, last_row, raw_stress, last_vtk_frame, vtk_writer, vtk_exporter
        every = args.raw_stress_every
        do_raw = (
            (args.stress_stride == 1 and args.min_stress_volume == 0.0)
            or frame == 0
            or is_final
            or (every > 0 and frame % every == 0)
        )
        if do_raw:
            (index, max_stress, element_volume, _center), (_raw_index, raw_stress, _raw_volume, _raw_center) = (
                fea_driver.scan_stress_info(
                    fea, mesh, args.stress_stride, args.min_stress_volume, vtu_stresses,
                    elements=tetra_elements, include_raw=True,
                )
            )
        else:
            index, max_stress, element_volume, _center = fea_driver.scan_stress_info(
                fea, mesh, args.stress_stride, args.min_stress_volume, vtu_stresses,
                elements=tetra_elements, include_raw=False,
            )
        _deform_index, max_deformation, _delta = worst_deformation(
            nodes, local_positions, spindle, out_buf=deform_buf
        )
        motor = drive["rotation_motor"]
        linear = drive["linear_motor"]
        if run.descent_mode == "force":
            command_z = loads.z_at(t) - motion.drum_center_z0
        else:
            command_z = motion.drum_z(t) - motion.drum_center_z0
        command_angle = fea_driver.spin_ramp_angle(motion, t, args.spin_ramp_time)
        descent_error = abs(float(linear.GetMotorPos()) - command_z)
        angle_error = abs(float(motor.GetMotorAngle()) - command_angle)
        # NaN comparisons are always false, so the kinematics guard alone would
        # let a poisoned solve continue until Chrono fails inside a native
        # solver call.  Check every reported state before writing the frame.
        state_values = {
            "max deformation": max_deformation,
            "von Mises stress": max_stress,
            "raw von Mises stress": raw_stress,
            "hot element volume": element_volume,
            "spindle position": _vec3(spindle.GetPos()),
            "spindle rotation": rigid.quat_parts(spindle.GetRot()),
            "linear motor position": linear.GetMotorPos(),
            "rotation motor angle": motor.GetMotorAngle(),
            "motor speed": motor_speed,
            "applied force": applied_force,
            "applied torque": applied_torque,
            "commanded height": command_z,
            "commanded angle": command_angle,
            "accumulated work": work_j,
        }
        if vtu_stresses is not None:
            state_values["VTU stress field"] = vtu_stresses
        require_finite_fea_state(t, state_values)
        if descent_error > 2.0e-4 or angle_error > 2.0e-2:
            source = "recorded force-mode trajectory" if run.descent_mode == "force" else "FEA motion"
            raise SystemExit(
                f"spindle kinematics are not tracking the {source} at t={t:g} s: "
                f"descent error={descent_error:.3g} m, spin error={angle_error:.3g} rad. "
                "Use --solver sparse-lu; GMRES is not accurate enough for this constrained system."
            )
        axis_torque = float(np.dot(applied_torque, axis)) * args.load_scale
        row = {
            "frame": frame,
            "time_s": f"{t:.3f}",
            "wall_s": f"{time.perf_counter() - wall_start:.3f}",
            "drum_z_m": f"{rigid.vec_parts(spindle.GetPos())[2]:.7f}",
            "spin_deg": f"{math.degrees(fea_driver.spin_ramp_angle(motion, t, args.spin_ramp_time)):.3f}",
            "omega_rad_s": f"{motor_speed:.6g}",
            "linear_motor_pos_m": f"{linear.GetMotorPos():.6g}",
            "kinematic_descent_error_m": f"{descent_error:.6g}",
            "motor_angle_rad": f"{motor.GetMotorAngle():.6g}",
            "motor_angle_error_rad": f"{angle_error:.6g}",
            "motor_speed_rad_s": f"{motor_speed:.6g}",
            "applied_force_n": f"{np.linalg.norm(applied_force) * args.load_scale:.6g}",
            "applied_torque_nm": f"{np.linalg.norm(applied_torque) * args.load_scale:.6g}",
            "applied_axis_torque_nm": f"{axis_torque:.6g}",
            "input_power_w": f"{max(0.0, -axis_torque * motor_speed):.6g}",
            "work_j": f"{work_j:.6g}",
            "max_deformation_m": f"{max_deformation:.6g}",
            "max_von_mises_pa": f"{max_stress:.6g}",
            "max_von_mises_raw_pa": f"{raw_stress:.6g}",
            "hot_element_volume_m3": f"{element_volume:.6g}",
        }
        if run.descent_mode == "force":
            row.update(loads.telemetry_at(t))
            row["recorded_trajectory_error_m"] = f"{descent_error:.6g}"
        if writer is not None:
            writer.writerow(row)
            state_file.flush()
        last_row = row
        # Optional full 3D FEA export (stress + deformation) for ParaView.
        # Snapshot before the next solver step, then let the writer process do
        # the VTK grid construction and disk write in parallel with simulation.
        if (vtk_writer is not None and vtk_exporter is not None and frame != last_vtk_frame
                and (frame % args.vtk_stride == 0 or is_final)):
            try:
                snapshot = vtk_exporter.snapshot_frame(
                    fea, mesh, nodes, local_positions, spindle, frame, t, vtu_stresses
                )
                vtk_writer.submit(snapshot)
                last_vtk_frame = frame
            except Exception as exc:
                print(f"  FEA 3D VTK export frame {frame} failed: {exc}", flush=True)
                try:
                    vtk_writer.close(terminating=_TERMINATING)
                except Exception as close_exc:
                    print(f"  FEA 3D VTK writer shutdown failed: {close_exc}", flush=True)
                vtk_writer = None
                vtk_exporter = None
        frame += 1
        print(
            run_status.frame_status(
                "FEA", frame - 1, t,
                f"F={np.linalg.norm(applied_force) * args.load_scale:.4g}N  "
                f"tau={axis_torque:.4g}Nm  deform={max_deformation:.4g}m  "
                f"vm={max_stress / 1e6:.4g}MPa (raw {raw_stress / 1e6:.4g}MPa)  "
                f"hot={index} (V={element_volume:.3g}m^3)",
            ),
            flush=True,
        )

    force_world, torque_world = loads.at(0.0)
    record(0.0, force_world, torque_world, 0.0)
    # Like rigid CRM, print the short coarse line at t=0 and then only when
    # the replay crosses a whole second.  The detailed [FEA] frame line above
    # already reports every output time.
    print(run_status.time_progress("FEA", 0.0, run.duration), flush=True)
    next_progress = 1.0
    output_index, next_output = next_output_time(1, run.fps, 0.0)
    next_output = min(next_output, run.duration)

    def refresh_live_loads() -> None:
        """Pick up frames CRM wrote since the last solver step."""
        if not live_crm or not loads.refresh():
            return
        if run.descent_mode == "force":
            # The recorded-Z position motor was built from the first two
            # samples.  Rebuild it as CRM extends the trajectory.
            drive["linear_motor"].SetMotionFunction(
                fea_driver.build_recorded_position_function(
                    chrono, loads.times, loads.drum_z,
                    motion.drum_center_z0, requested_duration,
                )
            )

    t = 0.0
    last_wait_notice = 0.0
    interrupted = False
    try:
        while t < run.duration - 1.0e-12:
            # SIGTERM only sets a flag.  Check it at Python-controlled points so
            # a stop never raises through a native PardisoMKL solver call.
            if termination_requested():
                interrupted = True
                break
            target = min(next_output, run.duration)
            if live_crm:
                refresh_live_loads()
                # While CRM is alive, keep the replay process alive even when
                # the current loads CSV ends before the next output time.
                while should_wait_for_load_frame(target, loads.t_end,
                                                  crm_stage_alive(alive_file)):
                    if termination_requested():
                        interrupted = True
                        break
                    time.sleep(CRM_FRAME_POLL_S)
                    refresh_live_loads()
                    if time.monotonic() - last_wait_notice >= 5.0:
                        print(
                            f"  waiting for CRM load frames: replay t={target:g}s, "
                            f"last CRM frame t={loads.t_end:g}s",
                            flush=True,
                        )
                        last_wait_notice = time.monotonic()
                if interrupted:
                    break
                if target > loads.t_end + 1.0e-12:
                    # CRM has exited.  Restore the ordinary rule: stop at the
                    # minimum of the requested duration and the frames it wrote.
                    capped, notice = fea_duration_from_crm_frames(
                        requested_duration, loads.t_end, len(loads.times)
                    )
                    if notice is not None:
                        print(notice, flush=True)
                    run = replace(run, duration=max(t, capped))
                    target = min(next_output, run.duration)
                    if target <= t + 1.0e-12:
                        break
            step_start = t
            t, h = step_to_target(t, target, run.dt)
            if h > 1.0e-12:
                force_world, torque_world = loads.at(step_start)
                q_tuple = rigid.quat_parts(spindle.GetRot())
                q_inv = rigid.quat_conj(q_tuple)
                wrench = (
                    rigid.quat_rotate(q_inv, tuple(force_world)),
                    rigid.quat_rotate(q_inv, tuple(torque_world)),
                )
                apply_loads(chrono, load_nodes, matrix, wrench, q_tuple, args.load_scale)
                system.DoStepDynamics(h)
                if termination_requested():
                    interrupted = True
                    break
                motor_speed = drive["rotation_motor"].GetMotorAngleDt()
                axis_torque = float(np.dot(torque_world, axis)) * args.load_scale
                work_j += max(0.0, -axis_torque * motor_speed) * h
            else:
                t = target
                motor_speed = drive["rotation_motor"].GetMotorAngleDt()

            if t >= target - 1.0e-12:
                t = target
                # Report the wrench at the output time, not the wrench used at
                # the start of the step that got us here.
                report_force, report_torque = loads.at(t)
                record(t, report_force, report_torque, motor_speed,
                       is_final=(t >= run.duration - 1.0e-12))
                due_progress, next_progress = run_status.integer_progress_times(
                    t, next_progress)
                for stamp in due_progress:
                    print(run_status.time_progress("FEA", stamp, run.duration),
                          flush=True)
                output_index, next_raw = next_output_time(
                    output_index + 1, run.fps, t)
                next_output = min(next_raw, run.duration)
            if termination_requested():
                interrupted = True
                break
    finally:
        if vtk_writer is not None:
            try:
                vtk_writer.close(terminating=termination_requested())
            except Exception as exc:
                print(f"FEA 3D VTK writer shutdown failed: {exc}", flush=True)
        if state_file is not None:
            state_file.close()

    if interrupted or termination_requested():
        print(
            f"One-way CRM -> FEA stopped by termination request after {frame} frame(s).",
            flush=True,
        )
        return 130

    print(
        "\nOne-way CRM -> FEA run complete: "
        f"max_deformation={last_row.get('max_deformation_m')} m "
        f"max_von_mises={last_row.get('max_von_mises_pa')} Pa "
        f"applied_axis_torque={last_row.get('applied_axis_torque_nm')} Nm "
        f"work={work_j:.4g} J",
        flush=True,
    )
    if vtk_exporter is not None:
        completed = vtk_writer.completed if vtk_writer is not None else len(vtk_exporter.entries)
        print(f"FEA 3D VTK animation: {completed} frame(s) -> "
              f"{vtk_exporter.out_dir / 'fea.pvd'}", flush=True)
    if not args.no_output:
        print(f"Output: {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
