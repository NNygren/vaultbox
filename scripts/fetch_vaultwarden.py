#!/usr/bin/env python3
"""Download the arm64 Vaultwarden binary + web vault from the official Docker Hub image
without needing Docker. Layer digests are verified. Usage: fetch_vaultwarden.py DEST [TAG]"""
import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request

REPO = "vaultwarden/server"
REG = "https://registry-1.docker.io/v2/%s" % REPO
ACCEPT = ",".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json"])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def token():
    url = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:%s:pull" % REPO
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)["token"]


def get(url, tok, accept=None, raw=False):
    """GET with bearer token; follows registry redirects WITHOUT forwarding the token."""
    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok, **({"Accept": accept} if accept else {})})
    try:
        r = opener.open(req, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            r = urllib.request.urlopen(e.headers["Location"], timeout=60)
        else:
            raise
    return r if raw else json.load(r)


class HashingReader:
    def __init__(self, f):
        self.f, self.h = f, hashlib.sha256()

    def read(self, n=-1):
        b = self.f.read(n)
        self.h.update(b)
        return b


def main():
    dest = sys.argv[1]
    tag = sys.argv[2] if len(sys.argv) > 2 else "latest"
    tok = token()
    m = get("%s/manifests/%s" % (REG, tag), tok, ACCEPT)
    if "manifests" in m:
        pick = next((x for x in m["manifests"] if x["platform"]["os"] == "linux" and x["platform"]["architecture"] == "arm64"), None)
        if not pick:
            sys.exit("no linux/arm64 image for tag " + tag)
        m = get("%s/manifests/%s" % (REG, pick["digest"]), tok, ACCEPT)
    os.makedirs(dest, exist_ok=True)
    # Stage next to the destination (SD card): /tmp is RAM-backed on Trixie and too small.
    stage = tempfile.mkdtemp(prefix=".vw-stage-", dir=dest)
    try:
        for layer in m["layers"]:
            digest = layer["digest"]
            print("  layer %s (%.1f MB)" % (digest[:19], layer.get("size", 0) / 1e6), flush=True)
            resp = get("%s/blobs/%s" % (REG, digest), tok, raw=True)
            hr = HashingReader(resp)
            with tarfile.open(fileobj=hr, mode="r|gz") as tar:
                for member in tar:
                    name = member.name.lstrip("./")
                    if not (name == "vaultwarden" or name.startswith("web-vault")):
                        continue
                    if member.issym() or member.islnk() or ".." in name.split("/"):
                        continue
                    tar.extract(member, stage, filter="data") if sys.version_info >= (3, 12) else tar.extract(member, stage)
            while hr.read(1 << 20):  # drain so the digest covers the whole layer
                pass
            if "sha256:" + hr.h.hexdigest() != digest:
                sys.exit("digest mismatch for layer " + digest)
        binary = os.path.join(stage, "vaultwarden")
        if not os.path.exists(binary):
            sys.exit("vaultwarden binary not found in image")
        os.makedirs(dest, exist_ok=True)
        shutil.copy2(binary, os.path.join(dest, "vaultwarden.new"))
        os.chmod(os.path.join(dest, "vaultwarden.new"), 0o755)
        os.replace(os.path.join(dest, "vaultwarden.new"), os.path.join(dest, "vaultwarden"))
        wv = os.path.join(dest, "web-vault")
        shutil.rmtree(wv, ignore_errors=True)
        shutil.copytree(os.path.join(stage, "web-vault"), wv)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    print("vaultwarden installed to", dest)


if __name__ == "__main__":
    main()
