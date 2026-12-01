# Existing registry export: field rules and origin travel with capability metadata.
import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "backend"))
from mariposa.capabilities.registry import REGISTRY
from mariposa.capabilities.input_schemas import schema_for

sources = ["backend/mariposa/capabilities/registry.py", "backend/mariposa/capabilities/input_schemas.py",
           "backend/mariposa/capabilities/transport.py", "backend/mariposa/memory/extras.py",
           "backend/mariposa/memory/categories.py", "backend/mariposa/memory/service.py", "backend/mariposa/memory/relations.py",
           "backend/mariposa/plans/service.py", "backend/mariposa/canonical.py",
           "backend/mariposa/recall/models.py", "backend/mariposa/retrieval/query_plan.py",
           "backend/mariposa/recall/round2.py", "backend/mariposa/config.py",
           "backend/mariposa/memory/diary.py", "backend/mariposa/memory/listing.py", "scripts/export_contracts.py"]
receipt_files = [
    "contracts/diary-receipts.json", "contracts/diary-receipts.mjs", "contracts/diary-receipts.d.mts",
    "contracts/diary-operations.mjs", "contracts/diary-operations.d.mts",
]
sources.extend(receipt_files)
receipts = json.loads((root / receipt_files[0]).read_text())


def diary_output(name):
    if not name.startswith("memory.diary."):
        return {}
    action = name.removeprefix("memory.diary.").removeprefix("owner.")
    shape = receipts["actions"].get(action)
    if shape is None:
        return {}
    return {"output_schema": shape}


source_commit = subprocess.check_output(["git", "log", "-1", "--format=%H", "--", *sources], cwd=root, text=True).strip()
out = {
    "contract_version": "1.1",
    "generated_from": "backend/mariposa/capabilities/registry.py",
    "source_commit": source_commit,
    "source_files": {path: hashlib.sha256((root/path).read_bytes()).hexdigest() for path in sources},
    "$defs": receipts["$defs"],
    "capabilities": [
        {"canonical_name": name, "transport_name": "mariposa_" + name.replace(".", "_"),
         "allowed_principals": sorted(cap.allowed_principals), "write": cap.write,
         "status": cap.status, "idempotent": cap.idempotent, "description": cap.description,
         "input_schema": schema_for(name), **diary_output(name)}
        for name, cap in sorted(REGISTRY.items())
    ],
}
parser = argparse.ArgumentParser()
parser.add_argument("--check", action="store_true")
args = parser.parse_args()
dest = root / "contracts" / "capabilities.v1.json"
text = json.dumps(out, ensure_ascii=False, indent=2) + "\n"
if args.check:
    if not dest.exists() or dest.read_text(encoding="utf-8") != text:
        raise SystemExit("Contract is stale: run scripts/export_contracts.py")
else:
    dest.write_text(text, encoding="utf-8")
print(f"{'checked' if args.check else 'exported'} {len(out['capabilities'])} capabilities")
