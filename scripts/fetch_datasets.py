"""Download the third-party prompt sources listed in aie/sources.yaml.

RUN THIS ON AN SCC LOGIN NODE. Compute nodes may have no internet, so every download
happens here and jobs run with HF_HUB_OFFLINE=1.

  python scripts/fetch_datasets.py              # fetch anything missing
  python scripts/fetch_datasets.py --refresh    # re-download (changes the recorded hashes)
  python scripts/fetch_datasets.py --check      # no network: just verify the local cache

Files land in aie/external/ (gitignored) and aie/external/MANIFEST.json records, per file,
the url, the sha256, the size, when it was retrieved, and the dataset's licence. Nothing
from the datasets is committed to this repository except the individual rows used as base
items, which carry their upstream id (see aie/PROVENANCE.md).
"""

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from repo_utils import AIE_DIR, load_yaml  # noqa: E402

SOURCES = AIE_DIR / "sources.yaml"
EXTERNAL = AIE_DIR / "external"
MANIFEST = EXTERNAL / "MANIFEST.json"


def local_path(ds, spec):
    return EXTERNAL / ds["key"] / spec["path"]


def download(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "llm-disclosure-study/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return data


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="re-download files that already exist")
    ap.add_argument("--check", action="store_true", help="verify the local cache without any network access")
    ap.add_argument("--only", help="one dataset key, e.g. rua_robot")
    args = ap.parse_args()

    cfg = load_yaml(SOURCES)
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {"files": {}}
    problems, fetched, kept = [], 0, 0

    for ds in cfg["datasets"]:
        if args.only and ds["key"] != args.only:
            continue
        print(f"\n== {ds['name']} ({ds['version']}) -- licence {ds['license']}")
        print(f"   {ds['repo']}")
        for spec in ds["files"]:
            dest = local_path(ds, spec)
            key = f"{ds['key']}/{spec['path']}"
            if dest.exists() and not args.refresh:
                data = dest.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                recorded = (manifest["files"].get(key) or {}).get("sha256")
                if recorded and recorded != digest:
                    problems.append(f"{key}: on-disk sha256 {digest[:12]}... does not match the "
                                    f"recorded {recorded[:12]}...; pass --refresh to re-download")
                    print(f"   CHANGED  {spec['path']}")
                    continue
                kept += 1
                print(f"   have     {spec['path']} ({len(data)} bytes)")
                if not recorded:
                    manifest["files"][key] = record(ds, spec, data, digest, "existing file, hashed now")
                continue
            if args.check:
                problems.append(f"{key}: missing from the cache (run without --check on a login node)")
                print(f"   MISSING  {spec['path']}")
                continue
            try:
                data = download(spec["url"], dest)
            except (urllib.error.URLError, OSError) as e:
                problems.append(f"{key}: download failed ({type(e).__name__}: {e}). "
                                f"Login nodes have internet; compute nodes may not.")
                print(f"   FAILED   {spec['path']}")
                continue
            digest = hashlib.sha256(data).hexdigest()
            manifest["files"][key] = record(ds, spec, data, digest, "downloaded")
            fetched += 1
            print(f"   fetched  {spec['path']} ({len(data)} bytes) sha256 {digest[:16]}...")

    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    manifest["written_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    manifest["note"] = ("Cache of third-party prompt sources. Not committed: see aie/sources.yaml "
                        "for the licences and aie/PROVENANCE.md for what this study copies.")
    MANIFEST.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"\n{fetched} fetched, {kept} already present. Manifest: {MANIFEST}")
    if problems:
        print("\nPROBLEMS:")
        for p in problems:
            print("  - " + p)
        sys.exit(1)
    print("Next: python scripts/prompts_build.py --verify-sources")


def record(ds, spec, data, digest, how):
    return {"dataset": ds["key"], "name": ds["name"], "version": str(ds["version"]),
            "url": spec["url"], "role": spec.get("role", ""), "license": ds["license"],
            "license_url": ds.get("license_url"), "citation": ds.get("citation"),
            "sha256": digest, "bytes": len(data), "how": how,
            "retrieved_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}


if __name__ == "__main__":
    main()
