"""Core logic for War Planner MCOC API (shared by Vercel Serverless & local server.py)."""
from urllib.parse import urlparse, urlencode
from urllib.request import Request, urlopen
from html.parser import HTMLParser
from pathlib import Path
import html as html_mod
import os, json, re, time, hashlib, hmac, gzip, zlib, threading, tempfile

IS_VERCEL = bool(os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'))
ROOT = Path(__file__).resolve().parent.parent

if IS_VERCEL:
    CACHE = Path(tempfile.gettempdir()) / 'war_planner_cache'
else:
    CACHE = ROOT / '.cache'

CACHE.mkdir(parents=True, exist_ok=True)
IMG_CACHE = CACHE / 'img'
IMG_CACHE.mkdir(parents=True, exist_ok=True)

_raw_codes = os.environ.get('WAR_PLANNER_CODES') or os.environ.get('WAR_PLANNER_CODE') or 'theboys'
AUTH_CODES = [c.strip().lower() for c in _raw_codes.split(',') if c.strip()] or ['theboys']
AUTH_CODE = AUTH_CODES[0]
AUTH_SECRET = os.environ.get('WAR_PLANNER_SECRET', f"war-planner-hmac-v1-{','.join(AUTH_CODES)}").encode('utf-8')
TOKEN_TTL_SECONDS = 2592000  # 30 days
CEREBRO_SEMAPHORE = threading.Semaphore(8)


def verify_access_code(code):
    """Validates an access code against configured WAR_PLANNER_CODES / WAR_PLANNER_CODE."""
    if not code:
        return False
    candidate = str(code).strip().lower()
    return any(hmac.compare_digest(candidate, valid) for valid in AUTH_CODES)

MAP_URLS = {
    'STANDARD': 'https://cerebro-bot.com/war-videos?map=STANDARD',
    'BIG_THING': 'https://cerebro-bot.com/war-videos?map=BIG_THING',
}

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
    'Accept-Encoding': 'gzip, deflate',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
}


def create_auth_token():
    """Creates a stateless HMAC-SHA256 signed session token (works on Vercel & local)."""
    exp = str(int(time.time()) + TOKEN_TTL_SECONDS)
    sig = hmac.new(AUTH_SECRET, exp.encode('utf-8'), hashlib.sha256).hexdigest()
    return f'{exp}.{sig}'


def verify_auth_token(token):
    """Verifies a stateless HMAC-SHA256 session token."""
    if not token or '.' not in token:
        return False
    try:
        exp_str, sig = token.split('.', 1)
        if int(exp_str) < int(time.time()):
            return False
        expected = hmac.new(AUTH_SECRET, exp_str.encode('utf-8'), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False


def fetch_until_marker(url, stop_marker='</main>', retries=1, timeout=14):
    """Streaming HTTP fetch with incremental gzip/deflate decompression.
    Stops reading as soon as `stop_marker` appears to avoid downloading trailing RSC payloads.
    """
    for attempt in range(retries + 1):
        try:
            req = Request(url, headers=HEADERS)
            with urlopen(req, timeout=timeout) as resp:
                enc = (resp.headers.get('Content-Encoding') or '').lower()
                dec = None
                if 'gzip' in enc:
                    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
                elif 'deflate' in enc:
                    dec = zlib.decompressobj()

                parts = []
                tail = ''
                first_chunk = True
                while True:
                    chunk = resp.read(16384)
                    if not chunk:
                        break
                    if first_chunk:
                        first_chunk = False
                        if dec is None and len(chunk) > 2 and chunk[:2] == b'\x1f\x8b':
                            dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    data_bytes = dec.decompress(chunk) if dec is not None else chunk
                    if not data_bytes:
                        continue
                    text = data_bytes.decode('utf-8', errors='replace')
                    parts.append(text)
                    window = tail + text
                    if stop_marker and stop_marker in window:
                        break
                    tail = text[-64:]
                return ''.join(parts)
        except Exception as e:
            if attempt == retries:
                raise e
            time.sleep(0.25)


def fetch(url, retries=2, timeout=14):
    """Realiza peticion HTTP con soporte gzip y reintentos automaticos."""
    for attempt in range(retries + 1):
        try:
            req = Request(url, headers=HEADERS)
            with urlopen(req, timeout=timeout) as resp:
                content = resp.read()
                if resp.headers.get('Content-Encoding') == 'gzip' or (len(content) > 2 and content[:2] == b'\x1f\x8b'):
                    content = gzip.decompress(content)
                return content.decode('utf-8', errors='replace')
        except Exception as e:
            if attempt == retries:
                raise e
            time.sleep(0.35)


def fetch_bytes(url, retries=1, timeout=12):
    """Descarga binarios (imagenes) con reintentos."""
    for attempt in range(retries + 1):
        try:
            req = Request(url, headers=HEADERS)
            with urlopen(req, timeout=timeout) as resp:
                content = resp.read()
                if resp.headers.get('Content-Encoding') == 'gzip' or (len(content) > 2 and content[:2] == b'\x1f\x8b'):
                    content = gzip.decompress(content)
                return content
        except Exception as e:
            if attempt == retries:
                raise e
            time.sleep(0.25)


def _slug_from_champ(name, portrait_url=''):
    m = re.search(r'/([^/]+)_primary\.(?:png|webp|jpg)$', portrait_url or '')
    if m:
        return m.group(1)
    return re.sub(r'[^a-z0-9]+', '_', (name or '').lower()).strip('_')


def parse_champions_from_html(raw):
    """Extrae la lista de campeones del esquema Next.js actual (y fallback al anterior)."""
    rows = []

    # 1. Nuevo esquema CereBro War Archive: \"champions\":[{\"id\":476,\"name\":\"...\",\"class\":\"...\",\"portraitUrl\":\"...\"}]
    marker = '\\"champions\\":['
    idx = raw.find(marker)
    if idx != -1:
        start = idx + len(marker) - 1
        end = raw.find('}]', start)
        if end != -1:
            try:
                chunk = raw[start:end + 2].replace('\\"', '"')
                arr = json.loads(chunk)
                for item in arr:
                    if isinstance(item, dict) and item.get('name') and item.get('class'):
                        img = item.get('portraitUrl') or ''
                        rows.append({
                            'id': int(item.get('id', 0)),
                            'name': item['name'],
                            'slug': item.get('slug') or _slug_from_champ(item['name'], img),
                            'image': img,
                            'class': str(item['class']).upper()
                        })
            except Exception:
                pass

    # 2. Regex fallback para el nuevo esquema
    if not rows:
        pat_new = r'\{\\"id\\":(\d+),\\"name\\":\\"([^\\"]+)\\",\\"class\\":\\"([^\\"]+)\\",\\"portraitUrl\\":\\"([^\\"]+)\\"\}'
        for i, n, c, img in re.findall(pat_new, raw):
            rows.append({
                'id': int(i),
                'name': n,
                'slug': _slug_from_champ(n, img),
                'image': img,
                'class': c.upper()
            })

    # 3. Fallback esquema antiguo (por compatibilidad)
    if not rows:
        pat_old = r'\{\\\"id\\\":(\d+),(?:\\\"gameId\\\":\\\"[^\\]+\\\",)?\\\"name\\\":\\\"([^\\]+)\\\",\\\"slug\\\":\\\"([^\\]+)\\\",\\\"images\\\":\{.*?\\\"p_64\\\":\\\"([^\\]+)\\\".*?\\\"class\\\":\\\"([^\\]+)\\\"'
        for i, n, s, img, c in re.findall(pat_old, raw):
            rows.append({'id': int(i), 'name': n, 'slug': s, 'image': img, 'class': c.upper()})

    # Deduplicate by id (fallback to lowercase name)
    dedup = {}
    for x in rows:
        key = x['id'] if x['id'] else x['name'].lower()
        dedup[key] = x
    return sorted(dedup.values(), key=lambda x: x['name'].lower())


def champions():
    """Obtiene la lista completa de campeones MCOC desde CereBro."""
    cache = CACHE / 'v2_champions.json'
    if cache.exists() and time.time() - cache.stat().st_mtime < 86400:
        try:
            data = json.loads(cache.read_text(encoding='utf-8'))
            if data and len(data) > 50 and 'class' in data[0]:
                return data, True
        except Exception:
            pass

    try:
        with CEREBRO_SEMAPHORE:
            raw = fetch(MAP_URLS['STANDARD'])
        rows = parse_champions_from_html(raw)
        if rows:
            try:
                cache.write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
            except Exception:
                pass
            return rows, True
    except Exception as e:
        print(f"[WARN] Error consultando campeones de CereBro: {e}")
        for fallback_cache in (cache, CACHE / 'champions.json'):
            if fallback_cache.exists():
                try:
                    return json.loads(fallback_cache.read_text(encoding='utf-8')), False
                except Exception:
                    pass
    return [], False


class LegacyTableRows(HTMLParser):
    """Parseador HTML legacy para tabla <tbody> (fallback)."""
    def __init__(self):
        super().__init__()
        self.in_tr = 0
        self.in_td = 0
        self.td_index = 0
        self.td_images = {}
        self.rows = []

    def handle_starttag(self, t, a):
        attrs = dict(a)
        if t == 'tr':
            self.in_tr += 1
            self.td_index = 0
            self.td_images = {}
        elif t == 'td' and self.in_tr:
            self.in_td += 1
            self.td_index += 1
            self.td_images.setdefault(self.td_index, [])
        elif t == 'img' and self.in_tr and self.in_td:
            alt = attrs.get('alt', '')
            if alt and alt != 'CereBro Logo':
                self.td_images[self.td_index].append(alt)

    def handle_endtag(self, t):
        if t == 'td' and self.in_td:
            self.in_td -= 1
        elif t == 'tr' and self.in_tr:
            if self.td_images:
                self.rows.append(dict(self.td_images))
            self.in_tr -= 1


_RE_ARCHIVE_LI = re.compile(r'<li[^>]*class="[^"]*archive_result[^"]*"[^>]*>(.*?)</li>', re.S)
_RE_BRIEFING_NAMES = re.compile(r'<div[^>]*class="[^"]*briefing_names[^"]*"[^>]*>(.*?)</div>', re.S)
_RE_STRONG = re.compile(r'<strong[^>]*>(.*?)</strong>', re.S)
_RE_PREFIGHT_SPAN = re.compile(r'<span[^>]*class="[^"]*videos_prefight[^"]*"[^>]*>(.*?)</span>\s*(?=<span[^>]*class="[^"]*videos_|</div>)', re.S)
_RE_PREFIGHT_START = re.compile(r'<span[^>]*class="[^"]*videos_prefight[^"]*"[^>]*>', re.S)
_RE_SR_ONLY = re.compile(r'<span[^>]*class="[^"]*sr-only[^"]*"[^>]*>.*?</span>', re.S)
_RE_TAGS = re.compile(r'<[^>]+>')


def _extract_prefights_from_li(li_html):
    """Extrae nombres de campeones prefight de cada <span class="videos_prefight...">."""
    found = []
    pos = 0
    while True:
        m = _RE_PREFIGHT_START.search(li_html, pos)
        if not m:
            break
        # Walk nested <span> tags cleanly until the matching closing </span>
        start = m.end()
        depth = 1
        cursor = start
        end = -1
        for tm in re.finditer(r'<(/?)span\b[^>]*>', li_html[start:], re.I):
            if tm.group(1) == '/':
                depth -= 1
                if depth == 0:
                    end = start + tm.start()
                    pos = start + tm.end()
                    break
            else:
                depth += 1
        if end == -1:
            break
        inner = li_html[start:end]
        inner = _RE_SR_ONLY.sub('', inner)
        text = html_mod.unescape(_RE_TAGS.sub('', inner)).strip()
        if text:
            found.append(text)
    return found


def parse_archive_items(raw_html):
    """Parsea los cards <li class="archive_result..."> del nuevo CereBro War Archive.
    Retorna lista de dicts: {'attacker': str, 'defender': str, 'prefights': [str, ...]}.
    """
    main_start = raw_html.find('<main')
    if main_start != -1:
        main_end = raw_html.find('</main>', main_start)
        scope = raw_html[main_start:main_end + 7] if main_end != -1 else raw_html[main_start:]
    else:
        scope = raw_html

    items = []
    for li_m in _RE_ARCHIVE_LI.finditer(scope):
        li_html = li_m.group(1)
        nm = _RE_BRIEFING_NAMES.search(li_html)
        if not nm:
            continue
        strongs = _RE_STRONG.findall(nm.group(1))
        if len(strongs) < 2:
            continue
        attacker = html_mod.unescape(_RE_TAGS.sub('', strongs[0])).strip()
        defender = html_mod.unescape(_RE_TAGS.sub('', strongs[1])).strip()
        if not attacker or not defender:
            continue
        pfs = _extract_prefights_from_li(li_html) if 'videos_prefight' in li_html else []
        items.append({'attacker': attacker, 'defender': defender, 'prefights': pfs})
    return items


def parse_fight_rows(raw_html, target_defender):
    """Parsea el HTML de CereBro (nuevo War Archive + fallback legacy <tbody>) y extrae conteos de atacantes y preluchas."""
    counts = {}
    prefights = {}
    target_lower = (target_defender or '').strip().lower()

    archive_items = parse_archive_items(raw_html)
    if archive_items:
        for it in archive_items:
            if target_lower and it['defender'].lower() != target_lower:
                continue
            atk = it['attacker']
            counts[atk] = counts.get(atk, 0) + 1
            for pf in it['prefights']:
                if atk not in prefights:
                    prefights[atk] = {}
                prefights[atk][pf] = prefights[atk].get(pf, 0) + 1
        return counts, prefights

    # Fallback: legacy <tbody> table parser
    start = raw_html.find('<tbody')
    if start != -1:
        end = raw_html.find('</tbody>', start)
        snippet = raw_html[start:end + 8] if end != -1 else raw_html[start:]
        parser = LegacyTableRows()
        parser.feed(snippet)
        for row in parser.rows:
            atk_list = row.get(4, [])
            def_list = row.get(5, [])
            pre_list = row.get(6, [])
            if not atk_list or not def_list:
                continue
            attacker = atk_list[0]
            found_def = def_list[0]
            if target_lower and found_def.lower() != target_lower:
                continue
            counts[attacker] = counts.get(attacker, 0) + 1
            if pre_list:
                if attacker not in prefights:
                    prefights[attacker] = {}
                for pf in pre_list:
                    prefights[attacker][pf] = prefights[attacker].get(pf, 0) + 1
    return counts, prefights


def counters(node, defender, map_type='STANDARD'):
    """Busca counters para un defensor en un nodo especifico en CereBro.
    Usa streaming hasta </main> en 1 sola peticion para maxima velocidad.
    Retorna (result_list, fetch_success).
    """
    key = re.sub(r'[^a-z0-9]+', '_', defender.lower()).strip('_')
    map_prefix = 'bt' if map_type == 'BIG_THING' else 'std'
    cache_file = CACHE / f'v3_{map_prefix}_n{node}_{key}.json'
    if cache_file.exists() and time.time() - cache_file.stat().st_mtime < 604800:
        try:
            data = json.loads(cache_file.read_text(encoding='utf-8'))
            if data is not None:
                return data, True
        except Exception:
            pass

    base_url = MAP_URLS.get(map_type, MAP_URLS['STANDARD'])
    query = {'node': node, 'defender': defender, 'outcome': 'solo'}
    url = base_url + '&' + urlencode(query)

    counts, prefights = {}, {}
    fetch_success = False
    try:
        with CEREBRO_SEMAPHORE:
            raw = fetch_until_marker(url, stop_marker='</main>', retries=1, timeout=14)
        counts, prefights = parse_fight_rows(raw, defender)
        fetch_success = True
    except Exception as e:
        print(f"[WARN] Error consultando counters para nodo {node} {defender}: {e}")

    result = []
    for name, fight_count in sorted(counts.items(), key=lambda x: (-x[1], x[0])):
        entry = {'name': name, 'fights': fight_count}
        if name in prefights:
            pf_sorted = sorted(prefights[name].items(), key=lambda x: -x[1])
            entry['prefights'] = [{'name': pn, 'count': pc} for pn, pc in pf_sorted]
        result.append(entry)

    if fetch_success:
        try:
            cache_file.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
        except Exception:
            pass
    elif cache_file.exists():
        try:
            return json.loads(cache_file.read_text(encoding='utf-8')), False
        except Exception:
            pass

    return result, fetch_success


def node_defenders(node, map_type='STANDARD'):
    """Obtiene los defensores mas colocados en un nodo especifico segun peleas reales en CereBro.
    Retorna (result_list, fetch_success) con [{name, count}, ...].
    """
    map_prefix = 'bt' if map_type == 'BIG_THING' else 'std'
    cache_file = CACHE / f'v3_nodedefs_{map_prefix}_n{node}.json'
    if cache_file.exists() and time.time() - cache_file.stat().st_mtime < 604800:
        try:
            data = json.loads(cache_file.read_text(encoding='utf-8'))
            if data is not None:
                return data, True
        except Exception:
            pass

    base_url = MAP_URLS.get(map_type, MAP_URLS['STANDARD'])
    url = base_url + '&' + urlencode({'node': node})

    def_counts = {}
    fetch_success = False
    try:
        with CEREBRO_SEMAPHORE:
            raw = fetch_until_marker(url, stop_marker='</main>', retries=1, timeout=14)
        for it in parse_archive_items(raw):
            d = it['defender']
            def_counts[d] = def_counts.get(d, 0) + 1
        fetch_success = True
    except Exception as e:
        print(f"[WARN] Error consultando defensores frecuentes para nodo {node}: {e}")

    result = [
        {'name': name, 'count': cnt}
        for name, cnt in sorted(def_counts.items(), key=lambda x: (-x[1], x[0]))[:16]
    ]

    if fetch_success:
        try:
            cache_file.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
        except Exception:
            pass
    elif cache_file.exists():
        try:
            return json.loads(cache_file.read_text(encoding='utf-8')), False
        except Exception:
            pass

    return result, fetch_success


def fetch_cached_image(url):
    """Descarga y cachea una imagen remota de forma segura."""
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise ValueError('Invalid image URL')
    url_hash = hashlib.md5(url.encode('utf-8')).hexdigest()
    lower = parsed.path.lower()
    ext = '.png' if lower.endswith('.png') else '.webp' if lower.endswith('.webp') else '.jpg'
    cached = IMG_CACHE / (url_hash + ext)
    if cached.exists() and time.time() - cached.stat().st_mtime < 604800:
        img_data = cached.read_bytes()
    else:
        img_data = fetch_bytes(url)
        try:
            cached.write_bytes(img_data)
        except Exception:
            pass
    ct = {'png': 'image/png', 'webp': 'image/webp', 'jpg': 'image/jpeg'}
    content_type = ct.get(ext.lstrip('.'), 'image/png')
    return img_data, content_type
