import os
import tempfile

# Os testes nunca escrevem na pasta de layouts de verdade do usuário.
os.environ["OBS_LAYOUTS_DIR"] = os.path.join(tempfile.mkdtemp(prefix="obs-controller-"), "layouts")
