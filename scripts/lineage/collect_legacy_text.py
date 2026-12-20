#!/usr/bin/env python3
"""Resumable collector for bill text versions of the 101st-112th Congresses.

Task list comes from the HF text_versions tables (one row per version; URL from the Congress.gov API for 101-107,
GovInfo BILLSTATUS for 108-112). Sources fetched, in order of preference:
  * the URL given (congress.gov plain-text .htm for 101-107; govinfo xml for 108-112)
  * for rows with no URL and congress >= 103: https://www.govinfo.gov/content/pkg/<pkg>/html/<pkg>.htm
PDF-only versions are recorded, not fetched. Output per chunk of CHUNK versions: bill_text_versions_<c>-cNNN.parquet
and bill_text_sections_<c>-cNNN.parquet plus checkpoints/<c>-cNNN.json. Rerun skips finished chunks.
Rate limits are per host (--cw congress.gov req/s, --gw govinfo req/s); blocks (403/429) back off and abort the run.
Usage: collect_legacy_text.py --tv DIR_WITH_text_versions_parquets --out OUT --congress 101 102 ... [--host congress|govinfo]
"""
import argparse, hashlib, json, re, sys, threading, time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import duckdb, requests
import pyarrow as pa, pyarrow.parquet as pq
from lxml import etree, html as lhtml
sys.path.insert(0, str(Path(__file__).parent))
import collect_bill_text as cbt

UA = 'BetweenTheBills-research/1.0 (public-records research)'
CHUNK = 500
URLRE = re.compile(r'BILLS-(?:\d+)?([a-z]+?)(\d+)([a-z]+\d*)\.(htm|xml|pdf|txt)$')
SEC = re.compile(r'(?m)^[ \t]*(SECTION|SEC\.)[ \t]+(\d+[A-Za-z]?)\.?[ \t]*(.*)$')

class Limiter:
    def __init__(self, rate): self.gap, self.t, self.l = 1.0 / rate, 0.0, threading.Lock()
    def wait(self):
        with self.l:
            now = time.monotonic(); self.t = max(self.t + self.gap, now); d = self.t - now
        if d > 0: time.sleep(d)

class Blocked(Exception): pass
LIM = {}; BLOCKS = Counter(); S = threading.local()

def get(url, host):
    s = getattr(S, 's', None)
    if s is None: s = S.s = requests.Session(); s.headers['User-Agent'] = UA
    for i in range(5):
        LIM[host].wait()
        try:
            r = s.get(url, timeout=90, allow_redirects=False)
        except requests.RequestException:
            time.sleep(2 ** i); continue
        if r.status_code == 200: BLOCKS[host] = 0; return 200, r.content
        if r.status_code in (301, 302, 404): return r.status_code, b''
        if r.status_code in (403, 429):
            BLOCKS[host] += 1
            if BLOCKS[host] >= 15: raise Blocked(f'{host} returned {r.status_code} repeatedly at {url}')
            time.sleep(min(60, 5 * 2 ** i)); continue
        time.sleep(2 ** i)
    return 0, b''

def plain(raw):
    t = lhtml.fromstring(raw)
    for e in t.xpath('//script|//style'): e.getparent().remove(e)
    return t.text_content()

def sections(vid, bill_id, text):
    ms = list(SEC.finditer(text)); rows = []
    for i, m in enumerate(ms):
        body = text[m.start(): ms[i + 1].start() if i + 1 < len(ms) else len(text)]
        t = cbt.norm(body)
        rows.append(dict(version_id=vid, bill_id=bill_id, section_index=i, section_xml_id=None, enum=f'{m[1]} {m[2]}.',
                         header=cbt.norm(m[3])[:200], word_count=len(t.split()), text_sha256=hashlib.sha256(t.encode()).hexdigest(),
                         text=t, section_method='regex_heading'))
    return rows

def do(task):
    c, typ, num, code, name, date, url, src_url = task
    bill_id = f'{c}-{typ}{num}'; vid = f'{bill_id}-{code}'
    base = dict(version_id=vid, bill_id=bill_id, congress=c, bill_type=typ, bill_number=int(num), version_code=code, version_name=name,
                stage_attr=None, dc_title=None, dc_date=date, legis_num=None, official_title=None, session=None,
                word_count=None, text_sha256=None, xml_sha256=None, source_url=src_url, zip_member=None, source_format=None, fetch_status=None)
    if src_url and src_url.endswith('.pdf'):
        base.update(fetch_status='pdf_only_not_fetched', source_format='pdf'); return base, []
    host = 'govinfo' if 'govinfo.gov' in src_url else 'congress'
    st, raw = get(src_url, host)
    fmt = 'govinfo_xml' if src_url.endswith('.xml') else ('govinfo_html' if host == 'govinfo' else 'congress_gov_txt')
    if st != 200 and fmt == 'govinfo_xml':   # xml absent for older GovInfo packages: fall back to html rendition
        pkg = f'BILLS-{c}{typ}{num}{code}'; src_url = f'https://www.govinfo.gov/content/pkg/{pkg}/html/{pkg}.htm'
        st, raw = get(src_url, 'govinfo'); fmt = 'govinfo_html'; base['source_url'] = src_url
    if st != 200:
        base.update(fetch_status=f'http_{st}', source_format=fmt); return base, []
    base.update(source_format=fmt, fetch_status='ok', xml_sha256=hashlib.sha256(raw).hexdigest())
    if fmt == 'govinfo_xml':
        r = cbt.parse(f'BILLS-{c}{typ}{num}{code}.xml', raw, src_url, c, 0)
        if r:
            v, s = r; v.update(version_name=name, session=None, source_format=fmt, fetch_status='ok'); v.pop('zip_member', None)
            v['zip_member'] = None
            for x in s: x['section_method'] = 'xml'
            return {**base, **{k: v[k] for k in v if k in base}}, s
    text = plain(raw); full = cbt.norm(text)
    legis = re.search(r'(?m)^\s*(H\.|S\.)[A-Z .]*\d+\s*$', text)
    base.update(word_count=len(full.split()), text_sha256=hashlib.sha256(full.encode()).hexdigest(), legis_num=cbt.norm(legis[0]) if legis else None)
    return base, sections(vid, bill_id, text)

def tasks_for(c, tvdir, cmap):
    d = duckdb.connect()
    rows = d.execute(f"select bill_id, version, date, url from read_parquet('{tvdir}/congress_{c:03d}.parquet') order by bill_id, version, url").fetchall()
    out = []; seen = set()
    for bid, name, date, url in rows:
        _, typ, num = bid.split('-')
        m = URLRE.search(url or '')
        code = m[3] if m else cmap.get(name)
        if not code: continue   # recorded in the unmapped count by the caller
        key = (typ, num, code)
        if key in seen and not url:      # same-named later version with no URL: GovInfo suffixes 2, 3 ...
            for k in (2, 3, 4):
                key = (typ, num, f'{code}{k}')
                if key not in seen: code = f'{code}{k}'; break
        if key in seen: continue
        seen.add(key)
        src = url
        if not src:
            if c < 103: continue
            pkg = f'BILLS-{c}{typ}{num}{code}'; src = f'https://www.govinfo.gov/content/pkg/{pkg}/html/{pkg}.htm'
        out.append((c, typ, num, code, name, date, url, src))
    return out, len(rows)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--tv', required=True); ap.add_argument('--out', required=True)
    ap.add_argument('--congress', nargs='+', type=int, required=True)
    ap.add_argument('--host', choices=['congress', 'govinfo', 'both'], default='both')
    ap.add_argument('--cw', type=float, default=4.0); ap.add_argument('--gw', type=float, default=6.0); ap.add_argument('--threads', type=int, default=8)
    a = ap.parse_args(); out = Path(a.out); tv = a.tv
    LIM['congress'] = Limiter(a.cw); LIM['govinfo'] = Limiter(a.gw)
    d = duckdb.connect(); cm = Counter()
    for c in range(101, 113):
        for n, u in d.execute(f"select version, url from read_parquet('{tv}/congress_{c:03d}.parquet') where url is not null").fetchall():
            m = URLRE.search(u)
            if m: cm[(n, m[3])] += 1
    cmap = {}
    for (n, code), k in sorted(cm.items(), key=lambda x: -x[1]): cmap.setdefault(n, code)
    for c in a.congress:
        tasks, nrows = tasks_for(c, tv, cmap)
        tasks = [t for t in tasks if a.host == 'both' or (a.host == 'congress') == ('congress.gov' in t[7])]
        print(f'{c}: {len(tasks)} tasks of {nrows} source rows', flush=True)
        for ci in range(0, len(tasks), CHUNK):
            key = f'{c}-{a.host}-c{ci // CHUNK:03d}'; ck = out / 'checkpoints' / f'{key}.json'
            if ck.exists(): continue
            chunk = tasks[ci: ci + CHUNK]
            with ThreadPoolExecutor(a.threads) as ex: res = list(ex.map(do, chunk))
            vrows = [r[0] for r in res]; srows = [s for r in res for s in r[1]]
            t = out / 'tables'; t.mkdir(parents=True, exist_ok=True)
            pq.write_table(pa.Table.from_pylist(vrows), t / f'bill_text_versions_{key}.parquet', compression='zstd')
            if srows: pq.write_table(pa.Table.from_pylist(srows), t / f'bill_text_sections_{key}.parquet', compression='zstd')
            st = Counter(v['fetch_status'] for v in vrows)
            ck.parent.mkdir(parents=True, exist_ok=True)
            tmp = ck.with_suffix('.tmp'); tmp.write_text(json.dumps(dict(unit=key, versions=len(vrows), sections=len(srows), status=dict(st),
                retrieved_at=datetime.now(timezone.utc).isoformat()), indent=1)); tmp.replace(ck)
            print(key, len(vrows), len(srows), dict(st), flush=True)

if __name__ == '__main__': main()
