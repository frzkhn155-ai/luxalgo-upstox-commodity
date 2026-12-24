#!/usr/bin/env python3
"""Rebuild luxalgo_upstox_multi_tf_commodity.py from gzip+base64 chunks."""
from pathlib import Path
import base64, gzip
parts = sorted(Path('.script_parts').glob('engine.b64.*'))
if not parts:
    raise SystemExit('no .script_parts/engine.b64.* found')
b64 = ''.join(p.read_text().strip() for p in parts)
raw = gzip.decompress(base64.b64decode(b64))
Path('luxalgo_upstox_multi_tf_commodity.py').write_bytes(raw)
print(f'decoded {len(raw)} bytes from {len(parts)} chunks')
