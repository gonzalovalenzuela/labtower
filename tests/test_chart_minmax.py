"""Gráficos: registro más bajo y más alto de cada serie en el rango elegido (charts.js, copia idéntica en cada módulo).
EN: Charts: lowest and highest record of each series in the chosen range (charts.js, identical copy in each module)."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "nut-monitor/static/charts.js"

class Engine(unittest.TestCase):
    def test_draw_shows_marks_and_line(self):
        src = SRC.read_text()
        self.assertIn("const ext = extremes(pts, S);", src)
        self.assertIn("minMaxMarks(ctx, ext,", src)
        self.assertIn("minMaxLine(cv, ext, pts)", src)
        self.assertEqual(src.count("minMaxLine(cv, [], [])"), 2)          # sin datos se limpia / cleared without data
        self.assertIn("min: 'Mín', max: 'Máx'", src)
        self.assertIn("min: 'Min', max: 'Max'", src)
        self.assertNotIn("innerHTML", src.split("function minMaxLine")[1].split("function minMaxMarks")[0])

    # Ejecuta extremes() con Node sobre puntos con huecos, empates y dos series. / EN: Runs extremes() with Node.
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_extremes(self):
        pts = [{"ts": 1, "a": 5, "b": None}, {"ts": 2, "a": 2, "b": 7}, {"ts": 3, "a": None, "b": 1},
               {"ts": 4, "a": 9, "b": 7}, {"ts": 5, "a": 2, "b": "x"}, {"ts": 6, "a": 9}]
        series = [{"k": "a"}, {"k": "b"}, {"k": "c"}]
        js = ("const window={};" + SRC.read_text() +
              f";const r=window.VC.extremes({json.dumps(pts)},{json.dumps(series)});"
              "console.log(JSON.stringify(r.map(e=>[e.s.k,e.lo,e.hi,e.vl,e.vh])))")
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20, check=True).stdout
        self.assertEqual(json.loads(out), [["a", 1, 3, 2, 9], ["b", 2, 1, 1, 7]])

if __name__ == "__main__":
    unittest.main()
