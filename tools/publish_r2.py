#!/usr/bin/env python3
"""
Publish the R2 font catalog (ADR 125 Am. 2) to the `motionmix-library` bucket
under `fonts/`, served at https://library.motionmix.app/fonts/.

    fonts/files/<sha256>.ttf       font/ttf     public, max-age=31536000, immutable
    fonts/previews/<sha256>.ttf    font/ttf     (same)
    fonts/licenses/<sha256>.txt    text/plain   (same)
    fonts/index/<sha256>.json      JSON         (same)          ← the pair-scorer index
    fonts/index.json               JSON         public, max-age=300   (alias of the above)
    fonts/manifest.json            JSON         public, max-age=300   ← uploaded LAST

Only objects not already listed by the previously published manifest
(r2/manifest.json at git HEAD, or --previous) are uploaded, unless --all.
Content-addressed keys never change meaning, so a re-upload is harmless, and
nothing is ever deleted: a retired file (e.g. a Fonts-API static a variable
style `replaces`) stays fetchable for documents and old manifests that pin it.
A variable style's file is `variable.file` (ADR 125 Am. 3).

After the upload every object this run uploaded is fetched back from the CDN
(status + content sha256 = its name), plus --verify sampled families.

Runs wrangler (OAuth login on this Mac; never pass tokens):
    NODE_OPTIONS=--dns-result-order=ipv4first npx -y wrangler@4 r2 bulk put …
It must run outside the agent sandbox.

Usage:
    tools/publish_r2.py --build <dir> [--all] [--dry-run] [--verify N]
"""

import argparse
import hashlib
import json
import os
import pathlib
import random
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import varfont  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
BUCKET = "motionmix-library"
PREFIX = "fonts"
CDN = "https://library.motionmix.app"
UA = "mx-library"   # the zone's Browser Integrity Check refuses library-default UAs
IMMUTABLE = "public, max-age=31536000, immutable"
SHORT = "public, max-age=300"
TYPES = {"ttf": "font/ttf", "txt": "text/plain; charset=utf-8", "json": "application/json; charset=utf-8"}


def resolve_wrangler():
    """Return a locally pinned wrangler binary (never `npx -y wrangler@4` floating fetch)."""
    override = os.environ.get("MX_WRANGLER_BIN")
    if override and pathlib.Path(override).is_file():
        return [override]
    pinned = ROOT.parent / "motionmix-server/node_modules/.bin/wrangler"
    if pinned.is_file():
        return [str(pinned)]
    on_path = shutil.which("wrangler")
    if on_path:
        return [on_path]
    raise SystemExit(
        f"wrangler not found at {pinned} or on PATH; install lockfile deps in motionmix-server (`npm ci`) "
        "or set MX_WRANGLER_BIN (refusing unpinned `npx -y wrangler@4`)"
    )


def env():
    e = dict(os.environ)
    e["NODE_OPTIONS"] = (e.get("NODE_OPTIONS", "") + " --dns-result-order=ipv4first").strip()
    return e


def objects_of(manifest):
    """Every immutable object a manifest references → {relative path}."""
    out = set()
    for fam in manifest.get("families", []):
        for s in fam.get("styles", []):
            out.add(varfont.style_source(s)[0])
        if fam.get("preview"):
            out.add(fam["preview"])
        if fam.get("licenseFile"):
            out.add(fam["licenseFile"])
    idx = manifest.get("index")
    if idx:
        out.add(idx["file"])
    return out


def previous_manifest(path):
    if path:
        return json.loads(pathlib.Path(path).read_text())
    shown = subprocess.run(["git", "-C", str(ROOT), "show", "HEAD:r2/manifest.json"],
                           capture_output=True, text=True)
    return json.loads(shown.stdout) if shown.returncode == 0 else {}


def run_wrangler(args, attempts=10):
    wrangler = resolve_wrangler()
    for attempt in range(1, attempts + 1):
        proc = subprocess.run(wrangler + args, env=env(), capture_output=True, text=True)
        tail = (proc.stdout + proc.stderr).strip().splitlines()[-3:]
        if proc.returncode == 0:
            return tail
        print(f"    wrangler failed (attempt {attempt}/{attempts}): {' | '.join(tail)[:300]}")
        time.sleep(min(30, 3 * attempt))
    raise SystemExit("wrangler kept failing — re-run publish_r2.py (uploads are idempotent)")


def bulk_put(entries, content_type, cache_control, chunk, concurrency, dry_run):
    """entries: [(key, local path)] — chunked bulk puts, each retried whole."""
    for start in range(0, len(entries), chunk):
        part = entries[start:start + chunk]
        print(f"  bulk put {start + 1}–{start + len(part)} / {len(entries)}  ({content_type})")
        if dry_run:
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump([{"key": k, "file": str(p)} for k, p in part], fh)
            listing = fh.name
        try:
            run_wrangler(["r2", "bulk", "put", BUCKET, "--filename", listing, "--remote", "-y",
                          "--concurrency", str(concurrency), "--ct", content_type, "--cc", cache_control])
        finally:
            os.unlink(listing)


def put_one(key, path, content_type, cache_control, dry_run):
    print(f"  put {key}")
    if not dry_run:
        run_wrangler(["r2", "object", "put", f"{BUCKET}/{key}", "--file", str(path), "--remote",
                      "--ct", content_type, "--cc", cache_control])


def get(url):
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status, r.read(), {k.lower(): v for k, v in r.headers.items()}


def verify_objects(rels):
    """Every content-addressed object: HTTP 200 and sha256(body) = the name's hash."""
    bad = 0
    for rel in sorted(rels):
        try:
            status, body, headers = get(f"{CDN}/{PREFIX}/{rel}")
            ok = status == 200 and rel.rsplit("/", 1)[-1].split(".")[0] == hashlib.sha256(body).hexdigest() \
                and "immutable" in (headers.get("cache-control") or "")
        except Exception as e:  # noqa: BLE001
            ok, status = False, str(e)
        if not ok:
            bad += 1
            print(f"  ✗ {rel}: {status}")
    print(f"verify: {len(rels)} uploaded objects, {bad} bad")
    return bad == 0


def verify(manifest, sample):
    fams = manifest["families"]
    picks = random.sample(fams, min(sample, len(fams)))
    bad = 0
    for fam in picks:
        for s in fam["styles"][:2]:
            file, sha, _, _ = varfont.style_source(s)
            try:
                status, body, _ = get(f"{CDN}/{PREFIX}/{file}")
                ok = status == 200 and hashlib.sha256(body).hexdigest() == sha
            except Exception as e:  # noqa: BLE001
                ok, status = False, str(e)
            if not ok:
                bad += 1
                print(f"  ✗ {fam['name']} {s['name']}: {status}")
        for rel in (fam.get("preview"), fam.get("licenseFile")):
            if rel:
                try:
                    status, body, _ = get(f"{CDN}/{PREFIX}/{rel}")
                    ok = status == 200 and rel.split("/")[-1].startswith(hashlib.sha256(body).hexdigest())
                except Exception as e:  # noqa: BLE001
                    ok, status = False, str(e)
                if not ok:
                    bad += 1
                    print(f"  ✗ {fam['name']} {rel}: {status}")
    status, body, headers = get(f"{CDN}/{PREFIX}/manifest.json")
    live = json.loads(body)
    print(f"  live manifest: {live.get('catalogVersion')} · {len(live.get('families', []))} families · "
          f"cache-control '{headers.get('cache-control')}'")
    print(f"verify: {len(picks)} families sampled, {bad} bad")
    return bad == 0 and live.get("catalogVersion") == manifest.get("catalogVersion")


def verify_signed_heads(heads):
    """Confirm each uploaded head and its .sig read back byte-identical from the CDN."""
    bad = 0
    nonce = time.time_ns()
    for key, local in heads:
        sig_path = local.with_name(local.name + SIG)
        for suffix, expected_path in ((SIG, sig_path), ("", local)):
            if not expected_path.is_file():
                continue
            try:
                status, body, _ = get(f"{CDN}/{key}{suffix}?mx-verify={nonce}")
                ok = status == 200 and hashlib.sha256(body).hexdigest() == hashlib.sha256(expected_path.read_bytes()).hexdigest()
            except Exception as e:  # noqa: BLE001
                ok, status = False, str(e)
            if not ok:
                bad += 1
                print(f"  ✗ {key}{suffix}: read-back mismatch ({status})")
    return bad == 0


# ADR 356 S2 part 2 — the catalog's index and manifest are signed (version 2: a sequence above every earlier publish of
# each, so an app refuses a stale edge's older, validly signed copy) with the engine's signer, and each .sig goes up
# BEFORE its file. Once a file is signed on the CDN, publishing a new body without a key is refused (the old .sig beside
# it would make every app refuse the new file). The signer: motionmix/skia/modules/motionmix/tools/mx-scripts/lib/
# trust_sign.py in the workspace beside this repository.
SIG = ".sig"


def trust_signer():
    import importlib.util
    lib = ROOT.parent / "motionmix/skia/modules/motionmix/tools/mx-scripts/lib/trust_sign.py"
    if not lib.is_file():
        raise SystemExit(f"no signer at {lib} (the workspace beside motionmix-fonts)")
    spec = importlib.util.spec_from_file_location("trust_sign", lib)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def served_signature(key):
    """The .sig the CDN serves beside [key]; None when there is none (a 404)."""
    import urllib.error
    try:
        status, body, _ = get(f"{CDN}/{key}{SIG}?mx-publish={time.time_ns()}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return body.decode(errors="replace") if status == 200 and body else None


def sign_catalog_file(ts, ossl, local, key, sign_key, sign_keychain):
    """Signs [local] at a sequence above the CDN's .sig for [key] and the one beside it; its .sig path."""
    served = ts.sequence_of(served_signature(key) or "")
    sig_path = local.with_name(local.name + SIG)
    beside = ts.sequence_of(sig_path.read_text()) if sig_path.is_file() else None
    known = [q for q in (served, beside) if q is not None]
    sequence = ts.next_sequence(max(known) if known else None, int(time.time()))
    ts.sign(ossl, [str(local)], ts.load_key(ossl, sign_key, sign_keychain), sequence=sequence)
    print(f"  signed {key} at sequence {sequence}")
    return sig_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", required=True)
    ap.add_argument("--manifest", default=str(ROOT / "r2/manifest.json"))
    ap.add_argument("--index", default=str(ROOT / "r2/index.json"))
    ap.add_argument("--previous", default="", help="previously published manifest (default: git HEAD)")
    ap.add_argument("--all", action="store_true", help="upload every referenced object")
    ap.add_argument("--chunk", type=int, default=30)
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify", type=int, default=25, help="families to spot-check on the CDN (0 = skip)")
    ap.add_argument("--sign-key", help="sign index.json and manifest.json with this Ed25519 key (outside every repo: "
                    "~/.motionmix/keys/motionmix-trust-production.pem)")
    ap.add_argument("--sign-keychain", help="... with this macOS keychain item instead")
    args = ap.parse_args()

    build = pathlib.Path(args.build)
    manifest_path = pathlib.Path(args.manifest)
    manifest = json.loads(manifest_path.read_text())
    wanted = objects_of(manifest)
    done = set() if args.all else objects_of(previous_manifest(args.previous))
    todo = sorted(wanted - done)
    missing = [rel for rel in todo if not (build / rel).exists()]
    idx_local = pathlib.Path(args.index)
    if manifest.get("index") and manifest["index"]["file"] in missing and idx_local.exists():
        missing.remove(manifest["index"]["file"])
    if missing:
        raise SystemExit(f"{len(missing)} referenced objects are not in the build dir, e.g. {missing[:3]}")
    print(f"{len(wanted)} objects referenced, {len(todo)} to upload")

    groups = {}
    for rel in todo:
        local = build / rel
        if manifest.get("index") and rel == manifest["index"]["file"]:
            local = idx_local
        groups.setdefault(rel.rsplit(".", 1)[1], []).append((f"{PREFIX}/{rel}", local))
    for ext in ("ttf", "txt", "json"):
        if groups.get(ext):
            bulk_put(groups[ext], TYPES[ext], IMMUTABLE, args.chunk, args.concurrency, args.dry_run)

    heads = ([(f"{PREFIX}/index.json", idx_local)] if manifest.get("index") and idx_local.exists() else []) + \
        [(f"{PREFIX}/manifest.json", manifest_path)]
    signing = bool(args.sign_key or args.sign_keychain)
    if not signing:
        signed = [key for key, _ in heads if served_signature(key)]
        local_sigs = [str(local) + SIG for _, local in heads if pathlib.Path(str(local) + SIG).exists()]
        if signed or local_sigs:
            raise SystemExit(f"{', '.join(signed or local_sigs)} already signed: publish with --sign-key "
                             "(a new body under an old signature is refused by every app)")
        print("  unsigned (no --sign-key): a store build refuses this catalog")
    ts = trust_signer() if signing else None
    ossl = ts.find_openssl() if ts else None
    for key, local in heads:
        if signing:
            if args.dry_run:
                print(f"  would sign {key} and upload {key}{SIG}")
            else:
                sig_path = sign_catalog_file(ts, ossl, local, key, args.sign_key, args.sign_keychain)
                put_one(f"{key}{SIG}", sig_path, TYPES["txt"], SHORT, args.dry_run)
        put_one(key, local, TYPES["json"], SHORT, args.dry_run)

    if not args.dry_run:
        time.sleep(2)
        ok = verify_objects(todo)
        if signing:
            ok = verify_signed_heads(heads) and ok
        if args.verify:
            ok = verify(manifest, args.verify) and ok
        if not ok:
            sys.exit(1)


if __name__ == "__main__":
    main()
