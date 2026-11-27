#!/usr/bin/env python3
"""Check production entrypoints against installed, matching OpenCode V2 types.

No permissive SDK stub can produce a compatibility verdict. Behavioral tests live
in tests/test_plugin_v2.py; historical normalized-engine tests are not V2 proof.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / ".opencode/plugins/awoki-continuity/index.ts"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--require-sdk", action="store_true", help="require installed matching V2 plugin/client types")
    args = parser.parse_args()
    modules = Path(os.environ.get("AWOKI_PLUGIN_NODE_MODULES") or ROOT / ".opencode/node_modules").resolve()
    tsc = modules / ".bin/tsc"
    packages = [modules / "@opencode" / name / "package.json" for name in ("plugin", "client")]
    if not tsc.is_file() or not all(path.is_file() for path in packages):
        message = "actual OpenCode V2 validation requires TypeScript and matching @opencode/plugin + @opencode/client"
        if args.require_sdk:
            raise SystemExit(message)
        print(message + "; compatibility NOT verified")
        return 0
    versions = [json.loads(path.read_text())["version"] for path in packages]
    if versions[0] != versions[1]:
        raise SystemExit("OpenCode V2 plugin/client versions must match")
    with tempfile.TemporaryDirectory(prefix="awoki-v2-tsc-") as td:
        temp = Path(td)
        # Describe only the process API this engine uses, not the host plugin API.
        # All hook/domain/event types resolve from the actual installed packages.
        process_types = temp / "process.d.ts"
        process_types.write_text('''declare const Bun: {
  spawn(args: string[], options: {cwd: string; env: Record<string, string>; stdin: Blob | "ignore"; stdout: "pipe"; stderr: "pipe"}): {
    stdout: ReadableStream<Uint8Array>; stderr: ReadableStream<Uint8Array>;
    exited: Promise<number>; kill(signal: string): void
  }
}
''')
        config = {"compilerOptions": {
            "target": "ES2022", "module": "ESNext", "moduleResolution": "Bundler",
            "strict": True, "skipLibCheck": True, "lib": ["ES2023", "DOM"],
            "noEmit": True, "allowImportingTsExtensions": True,
            "paths": {
                "@opencode/plugin": [str(modules / "@opencode/plugin/dist/promise/index.d.ts")],
                "@opencode/plugin/*": [str(modules / "@opencode/plugin/dist/*")],
                "@opencode/client": [str(modules / "@opencode/client/dist/promise/index.d.ts")],
            },
            "typeRoots": [str(modules / "@types")], "types": ["node"],
        }, "files": [str(process_types), str(PLUGIN)]}
        config_path = temp / "tsconfig.json"
        config_path.write_text(json.dumps(config))
        env = {"HOME": td, "TMPDIR": os.environ.get("TMPDIR", td),
               "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "LANG": "C.UTF-8"}
        subprocess.run([str(tsc), "--project", str(config_path)], cwd=ROOT, env=env, check=True)
    print(f"Production continuity entrypoints checked against actual OpenCode V2 plugin/client {versions[0]}")
    print("Type compatibility only; behavioral and live-runtime parity gates are separate")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
