import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import casa_workflow as runner
import operation_log as log
import workflow_channels as channels
import workflow_science as science


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_thresholds(self):
        expected = dict(min_channels=30, min_usable_fraction=0.5,
                        min_channel_usable_fraction=0.1, min_span_fraction=0.5)
        self.assertEqual(channels._thresholds({}), expected)
        expected["min_channels"] = 10
        self.assertEqual(channels._thresholds({"thresholds": {"min_channels": 10}}), expected)
        for invalid in ({"min_channel": 2}, {"min_channels": 0}, {"min_span_fraction": True},
                        {"min_usable_fraction": float("nan")}, {"min_span_fraction": 2}):
            with self.assertRaises(ValueError):
                channels._thresholds({"thresholds": invalid})

    def test_avgtime(self):
        for value in (30, "30", "30s"):
            self.assertEqual(channels._avgtime(value), "30")
        self.assertEqual(channels._avgtime(""), "")
        for value in ("30min", "-1", True, None, "NaN", "0s"):
            with self.assertRaises(ValueError):
                channels._avgtime(value)

    def test_baseline_distribution(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("requires NumPy")
        from unittest.mock import Mock
        view = Mock()
        view.nrows.return_value = 5
        columns = {
            "UVW": np.array([[3, 6, 9, 12, 15], [4, 8, 12, 16, 20], [100] * 5]),
            "FLAG": np.array([[[False, False, True, False, False]]]),
            "DATA": np.array([[[1, 1, 1, np.nan, 1]]]),
            "WEIGHT": np.array([[1, 1, 1, 1, 0]]),
        }
        view.colnames.return_value = columns.keys()
        view.getcol.side_effect = lambda key, start, count: columns[key]
        chunks = list(channels._usable_uv_rows(view, "DATA", 299792458000.0))
        stats = channels._uv_distribution(chunks)
        self.assertEqual(stats["usable_rows"], 2)
        self.assertEqual(stats["klambda"]["median"], 7.5)
        self.assertEqual(stats["klambda"]["p90"], 9.5)
        self.assertIsNone(channels._uv_distribution([])["klambda"]["min"])
        columns["WEIGHT_SPECTRUM"] = np.array([[[0, 1, 1, 1, 0]]])
        view.iscelldefined.return_value = True
        chunks = list(channels._usable_uv_rows(view, "DATA", 149896229000.0))
        self.assertEqual(channels._uv_distribution(chunks)["klambda"]["max"], 5.0)

    def test_zoom_jobs(self):
        vis = self.root / "in.ms"
        vis.mkdir()
        out = self.root / "plots"
        out.mkdir()
        params = dict(ms=str(vis), field_spw=[[0, 1]],
                      jobs=[{}, {"avgtime": "30s", "plotrange": [5, 10, 0, 1], "uvrange": "<100m"},
                            {"avgtime": ""}])
        with patch.object(channels, "_casa_table_factory"), patch.object(channels, "_casa_version"), \
                patch.object(channels, "_identity", return_value={}), \
                patch.object(channels, "_baseline_report", return_value={"fields": []}) as report, \
                patch.object(channels, "_run_plotms_child") as worker:
            def check_report(*args, **kwargs):
                self.assertTrue((out / "baseline_distribution.json").exists())
                return "log"
            worker.side_effect = check_report
            channels._casa_version.return_value = "test"
            result = channels.plot_spectra(params, out)
        report.assert_called_once()
        self.assertEqual(report.call_args.args[2], [(0, 1)])
        first, second, off = [entry.args[0] for entry in worker.call_args_list]
        self.assertNotEqual(first["plotfile"], second["plotfile"])
        self.assertEqual(first["avgtime"], "100000")
        self.assertTrue(first["averagedata"])
        self.assertTrue(first["avgscan"])
        self.assertEqual(first["avgchannel"], "")
        self.assertEqual(second["avgtime"], "30")
        self.assertFalse(second["avgscan"])
        self.assertFalse(off["averagedata"])
        self.assertFalse(off["avgscan"])
        self.assertEqual(second["plotrange"], [5, 10, 0, 1])
        self.assertEqual(result["jobs"][1]["parameters"]["selection"]["uvrange"], "<100m")

    def test_flag_increase_recorded_by_default(self):
        result = self._trial_with_flag_increase()
        self.assertEqual(result["status"], "trial_applied")
        self.assertIsNone(result["qa"]["apply_flags"]["limit"])
        self.assertAlmostEqual(result["qa"]["apply_flags"]["increase"], 0.092)

    def test_explicit_flag_limit_stops_trial(self):
        with self.assertRaisesRegex(RuntimeError, "data_loss"):
            self._trial_with_flag_increase(max_flag_increase=0.02)
        report = json.loads((self.root / "out" / "apply_flags.json").read_text())
        self.assertAlmostEqual(report["increase"], 0.092)

    def _trial_with_flag_increase(self, **options):
        vis = self.root / "in.ms"
        vis.mkdir()
        out = self.root / "out"
        out.mkdir()
        params = dict(vis=str(vis), apply_vis=str(vis), field="0", spw="0",
                      refant="0", solint="inf", accept=True, **options)
        summaries = [dict(total=1000, spws=[0], fraction=f) for f in (0.244, 0.336)]
        with patch.object(science, "_has_nonzero_model", return_value=True), \
                patch.object(science, "_solution_summary", return_value={"valid_spws": [0]}), \
                patch.object(science, "_table_summary", return_value={"columns": ["CORRECTED_DATA"]}), \
                patch.object(science, "_flag_summary", side_effect=summaries), \
                patch.object(science, "_require_casa_tasks") as tasks:
            tasks.return_value.gaincal.side_effect = lambda **kw: Path(kw["caltable"]).mkdir()
            tasks.return_value.applycal.return_value = None
            result = science.selfcal_round(params, out)
        self.assertAlmostEqual(json.loads((out / "apply_flags.json").read_text())["increase"], 0.092)
        self.assertEqual(tasks.return_value.gaincal.call_args.kwargs["minsnr"], 3.0)
        return result

    def test_false_fails_with_and_without_log(self):
        event = dict(action="test", reason="regression", run_dir=".", stage_id="test", attempt="1")
        path = self.root / "operations.jsonl"
        with self.assertRaises(RuntimeError):
            with log.record_stage(path, event):
                log.call_casa_task("test", lambda: False)
        rows = list(map(json.loads, path.read_text().splitlines()))
        self.assertEqual([row["outcome"] for row in rows], ["failed", "failed"])
        with self.assertRaises(RuntimeError):
            log.call_casa_task("test", lambda: False)
        self.assertIsNone(log.call_casa_task("test", lambda: None))

    def test_signature(self):
        before = runner.input_signatures(str(self.root))
        (self.root / "table.lock").touch()
        self.assertEqual(before, runner.input_signatures(str(self.root)))
        (self.root / "table.dat").touch()
        self.assertNotEqual(before, runner.input_signatures(str(self.root)))
        with patch.object(runner, "tree_signature", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                runner.input_signatures(str(self.root))

    def test_identity_subset(self):
        channels._check_identity({"fields": [1, 2]}, {"fields": [1]})
        with self.assertRaises(ValueError):
            channels._check_identity({"fields": [1]}, {"fields": [1, 2]})

    def test_reject_failed_or_edited_selection(self):
        report = self.root / "validate_linefree.json"
        selection = dict(windows=[dict(field_id=0, spw_id=1, ranges=[[0, 32]], nchan=64,
                                       decision="accepted", evidence=["plot"])],
                         validation_report=str(report))
        for status in ("failed", "ok"):
            report.write_text(json.dumps(dict(task="validate-linefree", status=status,
                                              failures=[], line_free_selection=selection)))
            if status == "ok":
                selection["windows"][0]["ranges"] = [[1, 32]]
            with self.assertRaisesRegex(ValueError, "successful"):
                science._verify_linefree_identity(self.root, selection, [(0, 1)], "data")
        with self.assertRaises(ValueError):
            science._verify_linefree_identity(self.root, {}, [(0, 1)], "data")
        self.assertEqual(science._build_fitspec(selection, [(0, 1)])["0"]["1"]["chan"], "1~32")

    def test_spw_coverage(self):
        science._check_spwmap([[15, 15, 52]], [0, 2], [15, 52])
        with self.assertRaises(RuntimeError):
            science._check_spwmap([], [15, 16], [15])
        with self.assertRaises(ValueError):
            science._check_spwmap([15], [2], [15])
        out = self.root / "out"
        out.mkdir()
        vis = self.root / "in.ms"
        vis.mkdir()
        with self.assertRaisesRegex(ValueError, "spwmap"):
            science.selfcal_round(dict(vis=str(vis), apply_vis=str(vis), field="0", spw="0,1",
                                       refant="0", solint="inf", accept=True, combine="scan,spw"), out)
        self.assertFalse(list(out.iterdir()))

    # Local FITS I/O needs no remote storage backend. CASA Python 3.8 bundles an
    # incompatible optional fsspec that otherwise masks the Astropy branch.
    @patch.dict(sys.modules, {"fsspec": None})
    def test_fits_cube(self):
        try:
            import numpy as np
            from astropy.io import fits
        except ImportError:
            self.skipTest("requires Astropy and NumPy")
        cube = self.root / "cube.fits"
        hdu = fits.PrimaryHDU(np.ones((7, 4, 3), dtype="float32"))
        hdu.header.update(CTYPE1="RA---SIN", CTYPE2="DEC--SIN", CTYPE3="FREQ")
        hdu.writeto(cube)
        for reader in (science._fits_summary, science._fits_summary_stdlib):
            self.assertEqual(reader(cube)["spectral_axis_length"], 7)


if __name__ == "__main__":
    unittest.main()
