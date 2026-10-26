"""Final review (real-data run 2): every service URL setting must be set for containers.

The gateway had no NEXUS_VAULT_URL, so inside the container it called its own localhost:8006 and every private
upload failed with 502. Any *_url setting that points at localhost must be overridden in env/common.env.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_every_localhost_service_url_is_set_in_common_env() -> None:
    config = (ROOT / "packages/nexus-common/src/nexus_common/config.py").read_text(encoding="utf-8")
    urls = re.findall(r"^    ([a-z_]+_url): str = \"http://localhost", config, flags=re.M)
    env = (ROOT / "deploy/compose/env/common.env").read_text(encoding="utf-8")
    defined = set(re.findall(r"^NEXUS_([A-Z_]+_URL)=", env, flags=re.M))
    missing = sorted(name for name in urls if name.upper() not in defined)
    assert urls
    assert missing == []
