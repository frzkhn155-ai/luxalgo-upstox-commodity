#!/usr/bin/env python3
from pathlib import Path
parts = sorted(Path(".script_parts").glob("part*.txt"))
text = "".join(p.read_text() for p in parts)
Path("luxalgo_upstox_multi_tf_commodity.py").write_text(text)
print(f"assembled {len(text)} bytes from {len(parts)} parts")
