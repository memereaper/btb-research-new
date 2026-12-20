#!/usr/bin/env python3
"""Upload finished lineage parquet tables to HF under sources/congress/lineage/<table>/ with a sha256 manifest.
Only files whose names start with the given prefixes are sent (e.g. bill_text_versions_107- bill_text_sections_107-). Never touches data/base, catalog or README."""
import argparse, hashlib, json, os, re
from datetime import date
from pathlib import Path
from huggingface_hub import HfApi, CommitOperationAdd
ap = argparse.ArgumentParser(); ap.add_argument('--out', required=True); ap.add_argument('--tag', required=True)
ap.add_argument('--prefix', nargs='+', required=True); a = ap.parse_args()
repo = 'AbhayHarika/between-the-bills-congress'; ops, files = [], []
for f in sorted(Path(a.out, 'tables').glob('*.parquet')):
    if not any(f.name.startswith(p) for p in a.prefix): continue
    tbl = re.match(r'(bill_text_versions|bill_text_sections|law_texts|law_sections)', f.name)[1]
    dest = f'sources/congress/lineage/{tbl}/{f.name}'
    files.append(dict(path=dest, sha256=hashlib.sha256(f.read_bytes()).hexdigest(), bytes=f.stat().st_size))
    ops.append(CommitOperationAdd(dest, str(f)))
man = dict(release=a.tag, date=str(date.today()), scripts='scripts/lineage in memereaper/btb-research-new',
           note='Raw source text, regex/XML sections, no links yet. Not promoted to data/base.', files=files)
mp = Path(a.out) / f'manifest_{a.tag}.json'; mp.write_text(json.dumps(man, indent=1))
ops.append(CommitOperationAdd(f'sources/congress/lineage/manifest_{a.tag}.json', str(mp)))
r = HfApi().create_commit(repo, ops, repo_type='dataset', commit_message=f'Add lineage source tables ({a.tag})')
print(len(files), r.commit_url)
