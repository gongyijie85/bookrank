"""Keep the redistributed font and its unmodified upstream notices together."""

from hashlib import sha256
from pathlib import Path

FONT_DIR = Path(__file__).resolve().parents[1] / 'assets' / 'fonts'
# Byte hashes of Debian 0.2.0-beta-4's TTC/copyright and the upstream source tarball.
# A font/version/notice change must be reviewed as a unit.
EXPECTED = {
    'wqy-microhei.ttc': '2420e8078af796b19a3f6ef13de527a1a91c1e7171eea115926c614ced1009b3',
    'DEBIAN-COPYRIGHT.txt': 'aee4111b1e01dd3d36514ee7d1e5b144f45e72f4dba83045bb9ff6e47fa4e680',
    'LICENSE-APACHE-2.0.txt': '1c19d8eb506a0e9d501d882fc9fe94eca99bc7b2f69f5e64fa79b7ec48cee54d',
    'UPSTREAM-README.txt': '9b1f9a3d90f88041387700498296fc89d6d600d0ebc9b6258c119dd192eaf6b9',
    'LICENSE-GPL-3.0.txt': '8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903',
}


def test_redistributed_font_keeps_matching_upstream_license_and_copyright() -> None:
    for relative, expected in EXPECTED.items():
        path = FONT_DIR / relative
        assert path.is_file(), f'Missing bundled font or its licensing file: {relative}'
        assert sha256(path.read_bytes()).hexdigest() == expected, f'Unexpected font/license change: {relative}'
