"""O que vale para o repositório inteiro, e não para um pedaço do código."""

from __future__ import annotations

import subprocess

from app.config import REPO_DIR

OTHER_PROGRAM = "v" + "mix"  # em pedaços, para este arquivo não ser o culpado


def test_ninguem_fala_do_outro_programa():
    """Este sistema é do OBS: nome de outro programa em tela, texto ou código só confunde quem usa."""
    listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=REPO_DIR, capture_output=True,
                            check=True).stdout.decode("utf-8")
    files = [REPO_DIR / name for name in listed.split("\0") if name and (REPO_DIR / name).is_file()]
    assert len(files) > 50
    guilty = [str(path.relative_to(REPO_DIR)) for path in files
              if OTHER_PROGRAM.encode() in path.read_bytes().lower() or OTHER_PROGRAM in str(path.relative_to(REPO_DIR)).lower()]
    assert guilty == []
