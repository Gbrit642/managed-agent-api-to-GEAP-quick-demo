"""Publish local SKILL.md folders to the Vertex AI Skill Registry.

The Skill Registry is an **aiplatform** collection and is NOT the Agent Registry
(worklog F-59):

    skills    https://{loc}-aiplatform.googleapis.com/v1beta1/
                projects/{p}/locations/{loc}/skills          <- mountable
    services  https://agentregistry.googleapis.com/v1/
                projects/{p}/locations/{loc}/services        <- A2A cards, NOT mountable

A skill's payload is `zippedFilesystem`: a base64-encoded ZIP whose root contains
`SKILL.md`. Once published, a skill is mounted into a Managed Agent by passing
`sources: [{type: "skill_registry", source: "<resourceName>", target:
"/workspace/.agent/skills"}]` -- see `agent_generator/tools.py`.

Usage:
    python3 upload_skills.py --dry-run          # print the plan, touch nothing
    python3 upload_skills.py                    # publish every skill under SKILL_ROOTS
    python3 upload_skills.py gcp-mcp-bigquery   # publish just one

Idempotent: an existing skill of the same id is updated in place via PATCH, so the
resource name -- and therefore any agent already mounting it -- stays valid.
"""

import argparse
import base64
import io
import json
import os
import sys
import urllib.error
import urllib.request
import zipfile

import google.auth
import google.auth.transport.requests

from agent_generator import config

PROJECT_ID = config.project_id()
LOCATION = config.REGIONAL_LOCATION   # Skill Registry is regional -- NOT global.
API_HOST = config.skill_registry_host()

# Directories scanned for `<skill-id>/SKILL.md`.
# Directories scanned for `<skill-id>/SKILL.md`. IDs must NOT start with "gcp-",
# which is a reserved Skill Registry prefix (F-68).
#
# `seed_skills/` replaced `gcp_mcp_skills` + `firmware_qa_skill` in Session 15.
# The firmware one was specific to the IoT demo; the three `mcp-*` ones described
# how to use MCP from a managed agent, and MCP is **measured inert** on this
# surface (F-63) — an agent that reads them is told to use a capability that
# silently does nothing. The replacements are domain-neutral and describe
# behaviour that actually works: /workspace persistence, analysis integrity,
# report structure.
SKILL_ROOTS = ["seed_skills"]


def _token():
    creds, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token


def _request(method, url, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {_token()}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"{method} {url} -> {e.code}\n{detail}") from None


def parse_front_matter(text):
    """Pull `name:` and `description:` out of the YAML front matter.

    Deliberately not a YAML dependency -- the front matter here is two flat keys,
    and the Agent Runtime container should not grow a parser for that.
    """
    meta = {}
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            for line in text[3:end].splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
    return meta


def discover(roots):
    """Find every `<dir>/SKILL.md` under the given roots."""
    found = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        # A root may itself be a skill (firmware_qa_skill/SKILL.md) or a
        # container of skills (gcp_mcp_skills/<id>/SKILL.md).
        if os.path.isfile(os.path.join(root, "SKILL.md")):
            found.append(os.path.join(root, "SKILL.md"))
        for entry in sorted(os.listdir(root)):
            path = os.path.join(root, entry, "SKILL.md")
            if os.path.isfile(path):
                found.append(path)
    return found


def build(path):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    meta = parse_front_matter(text)
    skill_id = meta.get("name") or os.path.basename(os.path.dirname(path))
    if not meta.get("description"):
        raise ValueError(f"{path}: front matter must define `description:`")

    # The registry stores a zipped filesystem, not a blob. SKILL.md must sit at
    # the ZIP root -- a nested directory yields a skill the sandbox cannot read.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("SKILL.md", text)

    return skill_id, {
        "displayName": meta.get("displayName") or skill_id,
        "description": meta["description"],
        "zippedFilesystem": base64.b64encode(buf.getvalue()).decode("ascii"),
    }


def publish(skill_id, body, dry_run=False):
    base = f"{API_HOST}/projects/{PROJECT_ID}/locations/{LOCATION}/skills"
    name = f"projects/{PROJECT_ID}/locations/{LOCATION}/skills/{skill_id}"

    exists = True
    try:
        _request("GET", f"{base}/{skill_id}")
    except RuntimeError as e:
        if " -> 404" not in str(e):
            raise
        exists = False

    verb = "UPDATE" if exists else "CREATE"
    size = len(body["zippedFilesystem"])
    print(f"  {verb:6} {skill_id:26} ({size:,} b64 chars)")
    if dry_run:
        return name

    if exists:
        # PATCH keeps the resource name stable, so agents already mounting this
        # skill keep working. Delete+recreate would break them.
        fields = "displayName,description,zippedFilesystem"
        _request("PATCH", f"{base}/{skill_id}?updateMask={fields}", body)
    else:
        _request("POST", f"{base}?skillId={skill_id}", body)
    return name


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("only", nargs="*", help="skill ids to publish (default: all)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan without writing to the registry")
    args = ap.parse_args()

    paths = discover(SKILL_ROOTS)
    if not paths:
        sys.exit(f"No SKILL.md found under {SKILL_ROOTS}")

    print(f"=== Skill Registry -> {PROJECT_ID} / {LOCATION}"
          f"{' (DRY RUN)' if args.dry_run else ''} ===")

    published = []
    for path in paths:
        skill_id, body = build(path)
        if args.only and skill_id not in args.only:
            continue
        published.append(publish(skill_id, body, args.dry_run))

    if not published:
        sys.exit(f"Nothing matched {args.only}")

    print(f"\n{len(published)} skill(s) {'planned' if args.dry_run else 'published'}. "
          f"Mount with:")
    for name in published:
        print(f'  {{"type":"skill_registry","source":"{name}",'
              f'"target":"/workspace/.agent/skills"}}')


if __name__ == "__main__":
    main()
