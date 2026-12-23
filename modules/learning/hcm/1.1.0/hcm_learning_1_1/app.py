import json
import pathlib

from hcm_common.learning_app import create

from . import EngineV1_1

MANIFEST = json.loads((pathlib.Path(__file__).parent / "manifest.json").read_text())
app = create(EngineV1_1(), MANIFEST)
