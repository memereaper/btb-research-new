#!/usr/bin/env python3
"""Resumable collector for public-law text of the 104th-112th Congresses (GovInfo PLAW html renditions).
URL: https://www.govinfo.gov/content/pkg/PLAW-{c}publ{n}/html/PLAW-{c}publ{n}.htm, n = 1.. until 8 consecutive misses.
Output: law_texts_legacy_<c>.parquet, law_sections_legacy_<c>.parquet, checkpoints/plaw-legacy-<c>.json (rerun skips done Congresses)."""
import argparse, hashlib, json, re, sys
from datetime import datetime, timezone
from pathlib import Path
import pyarrow as pa, pyarrow.parquet as pq
sys.path.insert(0, str(Path(__file__).parent))
import collect_legacy_text as L
import collect_bill_text as cbt
SECL = re.compile(r'(?mi)^[ \t]*(SECTION|SEC\.)[ \t]+(\d+[A-Za-z]?)\.?[ \t]*(.*)$')
NOTE = re.compile(r'<<NOTE:\s*([A-Z][a-z]{2,4}\.?\s+\d{1,2},\s+\d{4})')

def run(c, out):
    ck = out / 'checkpoints' / f'plaw-legacy-{c}.json'
    if ck.exists(): return json.loads(ck.read_text())
    rows, srows, miss, n, other = [], [], 0, 0, {}
    while miss < 8:
        n += 1
        pkg = f'PLAW-{c}publ{n}'; url = f'https://www.govinfo.gov/content/pkg/{pkg}/html/{pkg}.htm'
        st, raw = L.get(url, 'govinfo')
        if st != 200:
            miss += 1; other[n] = st; continue
        miss = 0
        text = L.plain(raw); full = cbt.norm(text); lid = f'{c}-pl-{n}'
        date = NOTE.search(text); head = re.search(r'(?s)(An Act|Joint Resolution)\s*\n+(.*?)(?:<<NOTE|\n\s*\n\s*Be it)', text)
        rows.append(dict(law_id=lid, congress=c, law_number=n, title=cbt.norm(head[2])[:500] if head else None,
                         approved_date=date[1] if date else None, citations=None, word_count=len(full.split()),
                         text_sha256=hashlib.sha256(full.encode()).hexdigest(), xml_sha256=hashlib.sha256(raw).hexdigest(),
                         source_url=url, zip_member=None, source_format='govinfo_html', fetch_status='ok'))
        ms = list(SECL.finditer(text))
        for i, m in enumerate(ms):
            body = cbt.norm(text[m.start(): ms[i + 1].start() if i + 1 < len(ms) else len(text)])
            srows.append(dict(law_id=lid, section_index=i, section_xml_id=None, enum=f'{m[1]} {m[2]}.', header=cbt.norm(m[3])[:200],
                              word_count=len(body.split()), text_sha256=hashlib.sha256(body.encode()).hexdigest(), text=body, section_method='regex_heading'))
    d = out / 'tables'; d.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), d / f'law_texts_legacy_{c}.parquet', compression='zstd')
    if srows: pq.write_table(pa.Table.from_pylist(srows), d / f'law_sections_legacy_{c}.parquet', compression='zstd')
    meta = dict(unit=f'plaw-legacy-{c}', laws=len(rows), sections=len(srows), last_law_number=max(r['law_number'] for r in rows) if rows else 0,
                missing_numbers_before_last=[k for k in other if rows and k < max(r['law_number'] for r in rows)], retrieved_at=datetime.now(timezone.utc).isoformat())
    ck.parent.mkdir(parents=True, exist_ok=True); t = ck.with_suffix('.tmp'); t.write_text(json.dumps(meta, indent=1)); t.replace(ck)
    return meta

if __name__ == '__main__':
    ap = argparse.ArgumentParser(); ap.add_argument('--out', required=True); ap.add_argument('--congress', nargs='+', type=int, default=list(range(112, 103, -1)))
    ap.add_argument('--gw', type=float, default=3.0); a = ap.parse_args()
    L.LIM['govinfo'] = L.Limiter(a.gw)
    for c in a.congress:
        m = run(c, Path(a.out)); print(m, flush=True)
