"""Run Pavilion with its bundled libraries ahead of the working directory."""
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'lib'))
sys.path.insert(1, str(Path.cwd()))
runpy.run_module('pavilion.main', run_name='__main__', alter_sys=True)
