# -*- coding: utf-8 -*-
"""千千影视（www.qqys01.com）归零box / TVBox 手机版 Python 源
站点为苹果CMS(maccms) 系 + mxprocms 模板，全部端点经实测：
  首页      /
  分类库    /vodshow/{tid}-----------.html       tid: 1电影 2连续剧 3综艺 4动漫
  分类分页  /vodshow/{tid}--------{pg}---.html
  筛选      /vodshow/{tid}-{地区}-{排序}-{类型}-{语言}...{年份}.html  （12 段定长）
  专题      /label/new.html、/label/hot.html
  详情      /voddetail{id}.html
  播放页    /vodplay/{id}-{线路}-{集}.html        player_*.url 为 base64(%编码后的直链)
  搜索      /vodsearch/-------------.html?wd={kw}  翻页 /vodsearch/page/{pg}/wd/{kw}.html
"""

try:
    from base.spider import Spider as BaseSpider
except Exception:
    class BaseSpider(object):
        pass

import re
import json
import base64
import time
import ssl
import socket
import requests
from urllib.parse import quote, unquote, urljoin, urlsplit

try:
    import urllib3
    urllib3.disable_warnings()
except Exception:
    pass


class Spider(BaseSpider):
    name = '千千影视'
    RAW_SITE = 'https://www.qqys01.com'
    CACHE_TTL = 90
    UA = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
          'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')

    SKIP_WORDS = ['萝莉', '幼女', '未成年', 'loli']

    CATS = [('1', '电影'), ('2', '连续剧'), ('3', '综艺'), ('4', '动漫')]
    TOPICS = [('label:new', '今日更新'), ('label:hot', '热榜')]

    AREAS = ['大陆', '香港', '台湾', '美国', '韩国', '日本', '英国', '法国',
             '德国', '泰国', '印度', '其他']
    LANGS = ['国语', '粤语', '英语', '日语', '韩语', '泰语', '闽南语', '其它']
    YEARS = ['2026', '2025', '2024', '2023', '2022', '2021', '2020', '2019', '2018']

    def __init__(self):
        self.siteUrl = self.RAW_SITE
        self.session = None
        self._cats_ready = False
        self._classes = []
        self._cache = {}
        self._tls_cache = {}

    def getDependence(self):
        return []

    def getName(self):
        return self.name

    def init(self, *args, **kwargs):
        try:
            self.session = requests.Session()
            self.session.headers.update({
                'User-Agent': self.UA,
                'Accept': 'text/html,application/xhtml+xml,*/*;q=0.8',
                'Accept-Language': 'zh-CN,zh;q=0.9',
                'Accept-Encoding': 'gzip, deflate',
            })
        except Exception:
            self.session = None
        return ''

    def destroy(self):
        try:
            if self.session:
                self.session.close()
        except Exception:
            pass
        return ''

    def isVideoFormat(self, url):
        try:
            u = str(url or '').lower()
            if not u:
                return False
            return bool(re.search(r'\.(m3u8|mp4|flv|mkv|ts|m4v|avi|mov|webm|mp3|m4a)(\?|$)', u))
        except Exception:
            return False

    def manualVideoCheck(self):
        return False

    # ------------------------------------------------------------------ 基础
    def _get(self, url, referer=None, timeout=15):
        """带 90 秒内存缓存的 GET：切页/回退不重复拉取，缓存超 300 条自动清空。"""
        try:
            if not self.session:
                self.init()
            full = url if url.startswith('http') else urljoin(self.siteUrl, url)
            full = quote(full, safe=':/?&=#%+,;()')
            now = time.time()
            hit = self._cache.get(full)
            if hit and now - hit[0] < self.CACHE_TTL:
                return hit[1]
            h = {'Referer': referer or (self.siteUrl + '/')}
            r = self.session.get(full, headers=h, timeout=timeout, verify=False)
            if r.status_code == 200:
                r.encoding = 'utf-8'
                if len(self._cache) > 300:
                    self._cache.clear()
                self._cache[full] = (now, r.text)
                return r.text
        except Exception:
            pass
        return ''

    def _abs(self, u):
        try:
            u = str(u or '').strip()
            if not u:
                return ''
            if u.startswith('//'):
                return 'https:' + u
            if u.startswith('http'):
                return u
            return urljoin(self.siteUrl, u)
        except Exception:
            return ''

    def _skip(self, text):
        try:
            t = str(text or '')
            return any(w.lower() in t.lower() for w in self.SKIP_WORDS)
        except Exception:
            return False

    def _clean(self, raw):
        try:
            t = re.sub(r'<[^>]+>', '', str(raw or ''))
            t = t.replace('&nbsp;', ' ').replace('&amp;', '&').replace('&quot;', '"')
            t = t.replace('&#39;', "'").replace('&lt;', '<').replace('&gt;', '>')
            return re.sub(r'\s+', ' ', t).strip()
        except Exception:
            return ''

    def _pic(self, seg):
        try:
            m = re.search(r'data-original="([^"]+)"', seg)
            if not m:
                m = re.search(r'data-src="([^"]+)"', seg)
            if not m:
                m = re.search(r'src="([^"]+\.(?:jpg|jpeg|png|webp)[^"]*)"', seg)
            return self._abs(m.group(1)) if m else ''
        except Exception:
            return ''

    # -------------------------------------------------------------- 列表解析
    def _parse_items(self, html):
        """兼容「海报卡」与「搜索结果卡」两种结构，按出现顺序去重。"""
        out = []
        seen = set()
        if not html:
            return out
        try:
            # 1) 海报卡：<a href="/voddetail{id}.html" title="片名" class="module-poster-item ...">
            for m in re.finditer(r'<a\b[^>]*class="module-poster-item[^"]*"[^>]*>', html):
                tag = m.group(0)
                if 'href' not in tag:
                    continue
                link = re.search(r'href="([^"]*?/voddetail(\d+)\.html)"', tag)
                if not link:
                    continue
                vid = link.group(2)
                if vid in seen:
                    continue
                title = re.search(r'title="([^"]*)"', tag)
                name = self._clean(title.group(1) if title else '')
                seg = html[m.end():m.end() + 1200]
                if not name:
                    mt = re.search(r'module-poster-item-title[^>]*>(.*?)<', seg, re.S)
                    name = self._clean(mt.group(1) if mt else '')
                if not name or self._skip(name):
                    continue
                note = re.search(r'module-item-note[^>]*>(.*?)<', seg, re.S)
                seen.add(vid)
                out.append({
                    'vod_id': vid,
                    'vod_name': name,
                    'vod_pic': self._pic(seg),
                    'vod_remarks': self._clean(note.group(1) if note else ''),
                })

            # 2) 搜索结果卡：<div class="module-card-item ..."> ... </div>
            for m in re.finditer(r'<div class="module-card-item[^"]*"[^>]*>', html):
                seg = html[m.start():m.start() + 2600]
                link = re.search(r'href="([^"]*?/voddetail(\d+)\.html)"', seg)
                if not link:
                    continue
                vid = link.group(2)
                if vid in seen:
                    continue
                name = ''
                mt = re.search(r'module-card-item-title[^>]*>(.*?)</div>', seg, re.S)
                if mt:
                    name = self._clean(mt.group(1))
                if not name:
                    mt = re.search(r'<img[^>]*alt="([^"]*)"', seg)
                    name = self._clean(mt.group(1) if mt else '')
                if not name or self._skip(name):
                    continue
                note = re.search(r'module-item-note[^>]*>(.*?)<', seg, re.S)
                seen.add(vid)
                out.append({
                    'vod_id': vid,
                    'vod_name': name,
                    'vod_pic': self._pic(seg),
                    'vod_remarks': self._clean(note.group(1) if note else ''),
                })
        except Exception:
            pass
        return out

    def _pagecount(self, html, pg, has_items):
        """优先取「尾页」链接里的页码，其次取页码区最大数字。"""
        try:
            m = re.search(r'title="尾页"[^>]*href="[^"]*"|href="([^"]*)"[^>]*title="尾页"', html)
            tail = ''
            if m:
                tail = m.group(1) or ''
            if not tail:
                mt = re.search(r'href="([^"]+)"[^>]*title="尾页"', html)
                tail = mt.group(1) if mt else ''
            if tail:
                seg = tail.split('/vodshow/')[-1].replace('.html', '')
                parts = seg.split('-')
                if len(parts) >= 9 and parts[8].isdigit():
                    n = int(parts[8])
                    if 1 <= n <= 99999:
                        return n
            nums = [int(x) for x in re.findall(r'/vodshow/[^"\'<>]*?-(\d+)---\.html', html)]
            nums = [n for n in nums if 1 <= n <= 99999]
            if nums:
                return max(nums)
        except Exception:
            pass
        return int(pg) if has_items else 1

    # ------------------------------------------------------------------ 首页
    def homeContent(self, filter=False):
        result = {'class': [], 'filters': {}, 'list': []}
        try:
            home = self._get(self.siteUrl + '/')
            classes = []
            try:
                nav = re.search(r'<ul class="navbar-items[^"]*">(.*?)</ul>', home, re.S)
                block = nav.group(1) if nav else home
                for tid, name in re.findall(r'href="/vodtype/(\d+)\.html"[^>]*>(.*?)</a>', block, re.S):
                    n = self._clean(name)
                    if not n or self._skip(n):
                        continue
                    if tid not in [c[0] for c in classes]:
                        classes.append((tid, n))
            except Exception:
                classes = []
            if not classes:
                classes = list(self.CATS)
            classes = self._probe_cats(classes)
            classes = [{'type_id': t, 'type_name': n} for t, n in classes]
            classes.extend([{'type_id': t, 'type_name': n} for t, n in self.TOPICS])
            result['class'] = classes
            result['filters'] = self._build_filters(classes)
            result['list'] = self._parse_items(home)[:30]
        except Exception:
            result = {'class': [{'type_id': '1', 'type_name': '电影'}],
                      'filters': {}, 'list': []}
        return result

    def _probe_one(self, item):
        """单类探活：True=有数据，False=确实空，None=网络失败（保留不剔除）。"""
        tid, name = item
        try:
            r = requests.get(self._cat_url(tid, 1, {}),
                             headers={'User-Agent': self.UA,
                                      'Accept-Language': 'zh-CN,zh;q=0.9'},
                             timeout=8, verify=False)
            if r.status_code == 200:
                r.encoding = 'utf-8'
                return tid, name, bool(self._parse_items(r.text))
            return tid, name, None
        except Exception:
            return tid, name, None

    def _probe_cats(self, cats):
        """并发探活并缓存，剔除实测空列表的分类；全失败时保留原分类，避免空壳首页。"""
        try:
            if self._cats_ready and self._classes:
                return self._classes
            self._cats_ready = True
            jobs = [(str(t), n) for t, n in cats]
            flags = {}
            try:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=4) as ex:
                    for tid, name, has in ex.map(self._probe_one, jobs):
                        flags[tid] = has
            except Exception:
                for j in jobs:
                    tid, name, has = self._probe_one(j)
                    flags[tid] = has
            kept = [c for c in jobs if flags.get(c[0]) is not False]
            self._classes = kept if kept else jobs
        except Exception:
            self._classes = list(cats)
        return self._classes

    def _build_filters(self, classes):
        """按分类生成「地区 / 语言 / 年份」下拉，值即 vodshow 路径字段原值。"""
        filters = {}
        try:
            for c in classes:
                tid = str(c.get('type_id', ''))
                if not tid.isdigit():
                    continue
                filters[tid] = [
                    {'key': 'area', 'name': '地区',
                     'value': [{'n': '全部', 'v': ''}] + [{'n': a, 'v': a} for a in self.AREAS]},
                    {'key': 'lang', 'name': '语言',
                     'value': [{'n': '全部', 'v': ''}] + [{'n': l, 'v': l} for l in self.LANGS]},
                    {'key': 'year', 'name': '年份',
                     'value': [{'n': '全部', 'v': ''}] + [{'n': y, 'v': y} for y in self.YEARS]},
                ]
        except Exception:
            filters = {}
        return filters

    def homeVideoContent(self):
        try:
            return {'list': self._parse_items(self._get(self.siteUrl + '/'))[:30]}
        except Exception:
            return {'list': []}

    # ------------------------------------------------------------------ 分类
    def _cat_url(self, tid, pg, extend):
        """按 12 段定长规则拼分类页地址（实测：1-地区-排序-类型-语言-...-页码-...-年份）。"""
        tid = str(tid or '1')
        f = [''] * 12
        f[0] = tid
        if isinstance(extend, dict):
            area = str(extend.get('area') or '').strip()
            by = str(extend.get('by') or '').strip()
            cls = str(extend.get('class') or extend.get('cls') or '').strip()
            lang = str(extend.get('lang') or '').strip()
            year = str(extend.get('year') or '').strip()
            if area and area != '全部':
                f[1] = area
            if by and by != '全部':
                f[2] = by
            if cls and cls != '全部':
                f[3] = cls
            if lang and lang != '全部':
                f[4] = lang
            if year and year != '全部' and year.isdigit():
                f[11] = year
        if pg > 1:
            f[8] = str(pg)
        segs = [quote(x, safe='') if x else '' for x in f]
        return '%s/vodshow/%s.html' % (self.siteUrl, '-'.join(segs))

    def categoryContent(self, tid, pg='1', filter=False, extend=None):
        result = {'page': 1, 'pagecount': 1, 'limit': 30, 'total': 0, 'list': []}
        try:
            try:
                pg = int(pg)
            except Exception:
                pg = 1
            if pg < 1:
                pg = 1
            tid = str(tid or '1')
            if tid.startswith('label:'):
                name = tid.split(':', 1)[1] or 'new'
                url = '%s/label/%s.html' % (self.siteUrl, quote(name, safe=''))
                html = self._get(url)
                lst = self._parse_items(html)
                result = {'page': 1, 'pagecount': 1, 'limit': len(lst) or 30,
                          'total': len(lst), 'list': lst}
                return result
            html = self._get(self._cat_url(tid, pg, extend))
            lst = self._parse_items(html)
            if not lst and pg > 1:
                html = self._get(self._cat_url(tid, 1, extend))
                lst = self._parse_items(html)
                pg = 1
            pagecount = self._pagecount(html, pg, bool(lst)) if lst else pg
            result = {'page': pg, 'pagecount': max(pagecount, pg),
                      'limit': len(lst) or 30,
                      'total': pagecount * 30, 'list': lst}
        except Exception:
            pass
        return result

    # ------------------------------------------------------------------ 详情
    def detailContent(self, ids):
        result = {'list': []}
        try:
            id_list = list(ids) if isinstance(ids, (list, tuple)) else [ids]
            for vid in id_list:
                try:
                    one = self._detail_one(str(vid))
                    if one:
                        result['list'].append(one)
                except Exception:
                    continue
        except Exception:
            pass
        return result

    def _meta(self, html, label):
        try:
            m = re.search(r'module-info-item-title">' + label + r'</span>(.*?)</div>\s*</div>', html, re.S)
            if not m:
                m = re.search(label + r'</span>(.*?)</div>', html, re.S)
            if m:
                return self._clean(m.group(1)).strip('：: /')
        except Exception:
            pass
        return ''

    def _detail_one(self, vid):
        vid = re.sub(r'\D', '', str(vid))
        if not vid:
            return None
        html = self._get('%s/voddetail%s.html' % (self.siteUrl, vid),
                         referer=self.siteUrl + '/')
        if not html:
            return None
        name = ''
        m = re.search(r'<h1[^>]*>(.*?)</h1>', html, re.S)
        if m:
            name = self._clean(m.group(1)).strip('《》').strip()
        if not name:
            mt = re.search(r'<title>(.*?)</title>', html, re.S)
            if mt:
                name = self._clean(mt.group(1)).split('-')[0].split('_')[0].strip()
        if not name or self._skip(name):
            return None
        if '系统提示' in name or name in ('页面未找到', '找不到页面', '404'):
            return None

        pic = ''
        for pat in (r'<div class="module-item-pic"><img[^>]*data-original="([^"]+)"',
                    r'data-original="([^"]+)"'):
            mp = re.search(pat, html)
            if mp and 'load.png' not in mp.group(1):
                pic = self._abs(mp.group(1))
                break

        content = ''
        mc = re.search(r'module-info-introduction-content[^>]*>(.*?)</div>', html, re.S)
        if mc:
            content = self._clean(mc.group(1))

        froms, urls = self._playlist(html, vid)

        return {
            'vod_id': vid, 'vod_name': name, 'vod_pic': pic,
            'type_name': '', 'vod_year': '', 'vod_area': '',
            'vod_remarks': self._meta(html, '集数：') or self._meta(html, '更新：'),
            'vod_actor': self._meta(html, '主演：'),
            'vod_director': self._meta(html, '导演：'),
            'vod_content': content,
            'vod_play_from': '$$$'.join(froms),
            'vod_play_url': '$$$'.join(urls),
        }

    def _playlist(self, html, vid):
        """线路名按 tab 顺序、剧集按 panel 顺序配对；两者数量不符时退化为「线路N」。"""
        froms, urls = [], []
        try:
            tabs = []
            for m in re.finditer(r'<div class="module-tab-item\b[^"]*"[^>]*>(.*?)</div>', html, re.S):
                nm = self._clean(re.sub(r'<small[^>]*>.*?</small>', '', m.group(1), flags=re.S))
                if nm:
                    tabs.append(nm)

            groups = []
            cur = None
            for m in re.finditer(r'<a[^>]*class="module-play-list-link"[^>]*href="(/vodplay/'
                                 + vid + r'-(\d+)-(\d+)\.html)"[^>]*>(.*?)</a>', html, re.S):
                sid, nid = m.group(2), int(m.group(3))
                ename = self._clean(m.group(4)) or ('第%d集' % nid)
                if cur is None or cur[0] != sid:
                    cur = (sid, [])
                    groups.append(cur)
                cur[1].append((nid, ename, m.group(1)))
            # 同一线路若被推荐区打断，合并回同一组
            merged = {}
            order = []
            for sid, eps in groups:
                if sid not in merged:
                    merged[sid] = []
                    order.append(sid)
                merged[sid].extend(eps)

            for i, sid in enumerate(order):
                eps = sorted(merged[sid], key=lambda x: x[0])
                if not eps:
                    continue
                uniq = []
                used = set()
                for nid, ename, href in eps:
                    if nid in used:
                        continue
                    used.add(nid)
                    uniq.append('%s$%s' % (ename, href))
                froms.append(tabs[i] if i < len(tabs) else ('线路%s' % sid))
                urls.append('#'.join(uniq))
            if not froms:
                eps = re.findall(r'href="(/vodplay/' + vid + r'-\d+-\d+\.html)"[^>]*>\s*<span>([^<]*)</span>', html)
                if eps:
                    froms.append(tabs[0] if tabs else '线路1')
                    urls.append('#'.join('%s$%s' % (self._clean(e[1]) or '正片', e[0]) for e in eps))
        except Exception:
            pass
        try:
            # 把需全网解析的第三方线路（腾讯/芒果等）统一后置，保证默认线路是可直连的 m3u8
            third = ('腾讯', '爱奇艺', '优酷', '芒果', 'PPTV', '哔哩', '搜狐', '乐视')
            pairs = list(zip(froms, urls))
            direct = [p for p in pairs if not any(w in p[0] for w in third)]
            jx = [p for p in pairs if any(w in p[0] for w in third)]
            if direct and jx:
                pairs = direct + jx
                froms = [p[0] for p in pairs]
                urls = [p[1] for p in pairs]
        except Exception:
            pass
        return froms, urls

    # ------------------------------------------------------------------ 搜索
    def searchContent(self, key, quick=False):
        result = {'list': []}
        try:
            kw = str(key or '').strip()
            if not kw or self._skip(kw):
                return result
            url = '%s/vodsearch/-------------.html?wd=%s' % (self.siteUrl, quote(kw))
            lst = self._parse_items(self._get(url, referer=self.siteUrl + '/'))
            if not lst:
                lst = self._parse_items(self._get(
                    '%s/vodsearch.html?wd=%s' % (self.siteUrl, quote(kw)),
                    referer=self.siteUrl + '/'))
            if not lst:
                # 站点搜索不可用时兜底：遍历主分类第一页做包含匹配
                seen = set()
                for tid, _name in self.CATS:
                    try:
                        page = self._parse_items(self._get(self._cat_url(tid, 1, {})))
                    except Exception:
                        page = []
                    for x in page:
                        if kw.lower() in str(x.get('vod_name', '')).lower() and x['vod_id'] not in seen:
                            seen.add(x['vod_id'])
                            lst.append(x)
            result['list'] = lst
        except Exception:
            pass
        return result

    # ------------------------------------------------------------------ 播放
    def playerContent(self, flag, id, vipFlags=None):
        result = {'parse': 1, 'jx': 1, 'url': '', 'header': {}}
        header = {'User-Agent': self.UA,
                  'Referer': self.siteUrl + '/',
                  'Origin': self.siteUrl}
        play_url = ''
        try:
            raw = str(id or '').strip()
            if '$' in raw:
                raw = raw.split('$')[-1]
            if raw.startswith('http') and re.search(r'\.(m3u8|mp4|flv|mkv|ts|m4v)(\?|$)', raw.lower()):
                return {'parse': 0, 'jx': 0, 'url': raw, 'header': header}
            play_url = raw if raw.startswith('http') else urljoin(self.siteUrl, raw)

            html = self._get(play_url, referer=self.siteUrl + '/')
            real = ''
            # 第一层：播放页 player_* 变量（本站 encrypt=2，值为 base64 后的 %编码直链）
            m = re.search(r'var\s+player_[A-Za-z0-9_]*\s*=\s*(\{.*?\})\s*</script>', html, re.S)
            if not m:
                m = re.search(r'player_[A-Za-z0-9_]*\s*=\s*(\{.*?\})\s*[,;]', html, re.S)
            if m:
                info = {}
                try:
                    info = json.loads(m.group(1))
                except Exception:
                    info = {}
                real = str(info.get('url') or '')
                enc = str(info.get('encrypt', '0'))
                if real and enc in ('1', '2'):
                    try:
                        real = unquote(base64.b64decode(real).decode('utf-8', 'ignore'))
                    except Exception:
                        pass
            # 第二层：页内直链
            if not real:
                mm = re.search(r'(https?://[^\s"\'\\]+\.(?:m3u8|mp4|flv)[^\s"\'\\]*)', html)
                if mm:
                    real = mm.group(1)
            # 第三层：iframe / video 标签
            if not real:
                mm = re.search(r'<(?:iframe|video)[^>]+src="([^"]+)"', html)
                if mm:
                    real = mm.group(1)
            # 第四层：JSON 里 url / src / video 字段
            if not real:
                mm = re.search(r'"(?:url|src|video)"\s*:\s*"(https?[^"]+)"', html)
                if mm:
                    real = mm.group(1)
            if real:
                real = real.replace('\\/', '/').strip()
                if real.startswith('//'):
                    real = 'https:' + real
                low = real.lower()
                if real.startswith('http') and not re.search(r'\.(m3u8|mp4|flv|mkv|ts|m4v)', low):
                    # 落到第三方视频站页面（腾讯/爱奇艺等），交给壳的全网解析
                    return {'parse': 1, 'jx': 1, 'url': real, 'header': header}
                if real.startswith('http'):
                    if not self._tls_ok(real):
                        # CDN 证书失效（如源站证书过期）：直连必黑屏，降级交壳解析
                        return {'parse': 1, 'jx': 1, 'url': real, 'header': header}
                    return {'parse': 0, 'jx': 0, 'url': real, 'header': header}
        except Exception:
            pass
        return {'parse': 1, 'jx': 1, 'url': play_url, 'header': header}

    def _tls_ok(self, url):
        """m3u8 域名的证书是否有效（按域名缓存 30 分钟），失效则不再直连。"""
        try:
            host = urlsplit(str(url or '')).hostname
            if not host:
                return True
            now = time.time()
            hit = self._tls_cache.get(host)
            if hit and now - hit[0] < 1800:
                return hit[1]
            ok = True
            try:
                ctx = ssl.create_default_context()
                with socket.create_connection((host, 443), timeout=4) as raw:
                    ctx.wrap_socket(raw, server_hostname=host)
            except Exception:
                ok = not str(url).lower().startswith('https')
            self._tls_cache[host] = (now, ok)
            return ok
        except Exception:
            return True

    def localProxy(self, param):
        return [404, 'text/plain', '']

    def liveContent(self, url=''):
        return ''