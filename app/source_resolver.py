"""Curated URLs and reusable evidence first; synchronous search only on a miss."""
from __future__ import annotations
import csv
import datetime as dt
import json
import re
import threading
import time
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urlsplit
from . import search as S

_lock = threading.RLock()
_recent_failures = {}

class PageText(HTMLParser):
    def __init__(self):
        super().__init__(); self.skip = 0; self.parts = []
    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'nav', 'footer'): self.skip += 1
    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'nav', 'footer'): self.skip = max(0, self.skip-1)
    def handle_data(self, data):
        if not self.skip and data.strip(): self.parts.append(data.strip())

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Only the exact curated public URL is fetched.

def _read_page(url):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.username or not parsed.hostname:
        raise ValueError('Only curated HTTPS pages')
    req = urllib.request.Request(url, headers={'User-Agent': 'EducationalProgramAgent/1.0'})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=5) as response:
        if 'text/html' not in response.headers.get('Content-Type', ''):
            raise ValueError('Unsupported document type')
        data = response.read(512_001)
        if len(data) > 512_000: raise ValueError('Page too large')
        parser = PageText(); parser.feed(data.decode(response.headers.get_content_charset() or 'utf-8', errors='replace'))
    text = '\n'.join(parser.parts)
    if len(text) < 200 or re.search(r'captcha|verify you are human|access denied',text[:3000],re.I):
        raise ValueError('No usable source text')
    return text

def _tokens(text):
    return {w[:6] for w in re.findall(r'[a-zа-яё0-9]+',text.lower()) if len(w) >= 4}

def _relevant(item, query):
    need = _tokens(query)
    have = _tokens(('' if item.get('origin') == 'curated_page' else item.get('title',''))+' '+item.get('headline','')+' '+' '.join(item.get('passages',[])))
    return bool(need) and len(need & have) >= min(2,len(need))

def _evidence(row, text, query, checked=None):
    chunks = [text[i:i+800] for i in range(0,len(text),600)]
    need = _tokens(query)
    chunks.sort(key=lambda part:len(need & _tokens(part)),reverse=True)
    return {'title':row['название'],'url':row['url'],'domain':urlsplit(row['url']).hostname,
            'headline':chunks[0][:300], 'passages':chunks[:3], 'origin':'curated_page',
            'checked_at':dt.datetime.fromtimestamp(checked or time.time(),dt.timezone.utc).isoformat()}

def resolve(query, domains, fetch=None):
    """Share page text between modules without treating a whitelist entry as evidence."""
    with _lock:
        path = S.CACHE.with_name('source_pages.json')
        try: pages = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        except ValueError: pages = {}
        rows = []
        if S.SOURCES.exists():
            with S.SOURCES.open(encoding='utf-8-sig') as f:
                rows = [r for r in csv.DictReader(f,delimiter=';') if r.get('тип') != 'книга'
                        and r.get('url','').startswith('https://')
                        and S.is_trusted(urlsplit(r['url']).hostname or '', domains)]
        found = []
        now = time.time()
        # Saved evidence, including relevant results of earlier differently worded searches.
        for row in rows:
            saved = pages.get(row['url'],{})
            if now-saved.get('time',0) < 7*86400 and saved.get('text'):
                item = _evidence(row,saved['text'],query,saved['time'])
                if _relevant(item,query): found.append(item)
        if found: return {'results':found[:4], 'cached':True,'rub':0,'origin':'local_base'}
        for results in S._cache().values():
            for item in results:
                if S.is_trusted(urlsplit(item.get('url','')).hostname or '',domains) and _relevant(item,query):
                    if item['url'] not in {x['url'] for x in found}: found.append(item)
        if found: return {'results':found[:4],'cached':True,'rub':0,'origin':'search_cache'}
        # At most two bounded direct reads; failures are cached briefly, not mistaken for confirmation.
        for row in rows[:2]:
            url=row['url']
            if now-_recent_failures.get(url,0)<300: continue
            saved=pages.get(url,{})
            if now-saved.get('time',0)<7*86400 and saved.get('text'): continue
            try:
                text=(fetch or _read_page)(url)
                pages[url]={'time':now,'text':text}
                item=_evidence(row,text,query)
                if _relevant(item,query): found.append(item)
            except (OSError,ValueError): _recent_failures[url]=now
        if pages:
            path.parent.mkdir(parents=True,exist_ok=True)
            tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(pages,ensure_ascii=False),encoding='utf-8');tmp.replace(path)
        if found: return {'results':found[:4],'cached':False,'rub':0,'origin':'curated_page'}
        return S.search(query,domains)
