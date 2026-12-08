# -*- coding: utf-8 -*-
# by @嗷呜&。
#
# 4k-av.com 加速版
#
# 站点本身在线播放就慢的原因（已实测）：
#   4k-av.com 的 m3u8 走 Cloudflare，分片是 2 秒一片的 fMP4（5178 片/部）。
#   实测单连接顺序拉取只有 ~776 KB/s，而片源峰值码率约 670 KB/s（4K 档 5.4 Mbps），
#   余量不足 20%，任何一次抖动都会导致播放器缓冲断档 → 表现为「一直转圈 / 卡顿」。
#   同一时刻把连接数提到 4/8/16，聚合吞吐分别升到 ~1586/3327/6520 KB/s，
#   说明瓶颈是「单连接往返延迟」而不是带宽上限。
#
# 本文件的做法：
#   1) 用 App 内置的本地代理（/proxy?do=py → base.spider.localProxy）把播放列表和分片
#      接管过来，由蜘蛛进程用多条 keep-alive 连接并行预取，播放器从 127.0.0.1 取数据，
#      彻底绕开上游的单连接限制。
#   2) 页面级请求改成共享 Session（keep-alive + 重试），列表/详情/搜索都少一次握手。
#   3) 详情页就预热播放流，点播放时首批分片已经在本地缓冲里，起播几乎无等待。
#   4) 本地代理不可用时自动回落到直连 m3u8，行为与原版一致，不会播不出来。
#
# init(extend) 可选参数（JSON 字符串或字典）：
#   {"proxy": 1}      是否启用本地代理加速，默认 1；填 0 退回直连
#   {"workers": 8}    预取并发连接数，默认 8（1~16）
#   {"window": 16}    预取前瞻分片数，默认 16（越大越稳，越吃内存）

import sys, urllib.parse, re, json, base64, threading, time, hashlib, socket
from pyquery import PyQuery as pq
sys.path.append('..')
from base.spider import Spider as BaseSpider
import requests
from requests.adapters import HTTPAdapter

UA = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0_2 like Mac OS X) AppleWebKit/605.1.15 '
      '(KHTML, like Gecko) Version/16.8 Mobile/15E148 Safari/604.1')


# --------------------------------------------------------------------------- #
# 多连接预取器
# --------------------------------------------------------------------------- #
class _Flow:
    """一条播放流的分片预取会话。

    上游 m3u8 → 解析出分片列表 → N 个线程各持一条 keep-alive 连接顺序抢占分片，
    播放器通过 localProxy 取分片时基本都能命中已预取好的数据。
    """

    def __init__(self, sid, playlist_url, segments, init_url, headers,
                 workers=8, window=24, warm=3):
        self.sid = sid
        self.playlist_url = playlist_url
        self.segments = segments
        self.init_url = init_url
        self.headers = headers
        self.window = window
        self.warm = warm              # 还没开始播放时只预取几片，别白下流量
        self.hot = False              # 播放器开始取片后才放开预取窗口
        self.playlist = ''            # 改写后的播放列表（交给播放器）
        self.init_data = b''
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.ready = {}               # idx -> bytes
        self.broken = set()           # 预取失败的序号
        self.cursor = 0               # 下一个待抢的分片
        self.pos = -1                 # 播放器已请求到的位置
        self.closed = False
        self.bytes = 0                # 已预取字节数（统计用）
        self._direct_sess = None
        self.threads = []
        for _ in range(max(1, workers)):
            t = threading.Thread(target=self._run, daemon=True)
            t.start()
            self.threads.append(t)

    # -- 内部 ------------------------------------------------------------- #
    def _run(self):
        sess = requests.Session()
        sess.headers.update(self.headers)
        ad = HTTPAdapter(pool_connections=1, pool_maxsize=1, max_retries=0)
        sess.mount('https://', ad)
        sess.mount('http://', ad)
        while True:
            with self.cond:
                while True:
                    if self.closed or self.cursor >= len(self.segments):
                        return
                    limit = self.pos + (self.window if self.hot else self.warm)
                    if self.cursor <= limit:
                        break
                    self.cond.wait(0.5)
                idx = self.cursor
                self.cursor += 1
            url = self.segments[idx]
            data = b''
            ok = False
            try:
                rsp = sess.get(url, timeout=(10, 25))
                if rsp.status_code == 200:
                    data = rsp.content
                    ok = True
            except Exception:
                ok = False
            with self.cond:
                if ok:
                    self.ready[idx] = data
                    self.bytes += len(data)
                else:
                    self.broken.add(idx)
                floor = self.pos - 12         # 播放器已经走过的分片及时释放
                if floor > 0:
                    for k in [k for k in self.ready if k < floor]:
                        self.ready.pop(k, None)
                self.cond.notify_all()

    def _direct(self, url):
        """预取失败/超时/已淘汰时的兜底：直接单发一次。"""
        if not url:
            return b''
        try:
            sess = self._direct_sess
            if sess is None:
                sess = requests.Session()
                sess.headers.update(self.headers)
                ad = HTTPAdapter(pool_connections=2, pool_maxsize=2, max_retries=0)
                sess.mount('https://', ad)
                sess.mount('http://', ad)
                self._direct_sess = sess
            rsp = sess.get(url, timeout=(10, 20))
            if rsp.status_code == 200:
                return rsp.content
        except Exception:
            pass
        return b''

    # -- 对外 ------------------------------------------------------------- #
    def note(self, idx):
        """播放器请求到某个分片时更新水位，唤醒预取线程向前推进。"""
        with self.cond:
            self.hot = True            # 确认开始播放，放开预取窗口
            if idx > self.pos:
                self.pos = idx
                # 播放器跳播：预取指针直接跳到目标位置，否则会从旧位置慢慢追
                if idx > self.cursor:
                    self.cursor = idx
                self.cond.notify_all()

    def get(self, idx, timeout=40):
        """取分片数据；优先用预取结果，失败则单发兜底。"""
        if idx < 0:                          # init.mp4
            if self.init_data:
                return self.init_data
            data = self._direct(self.init_url) if self.init_url else b''
            if data:
                self.init_data = data
            return data
        self.note(idx)
        deadline = time.time() + timeout
        with self.cond:
            while idx not in self.ready and idx not in self.broken:
                if idx < self.cursor:
                    break                    # 已预取过但被淘汰（回看/跳播）→ 直接补拉
                remain = deadline - time.time()
                if remain <= 0 or self.closed:
                    break
                self.cond.wait(min(0.5, remain))
            if idx in self.ready:
                return self.ready[idx]
        if idx >= len(self.segments):
            return b''
        return self._direct(self.segments[idx])

    def close(self):
        with self.cond:
            self.closed = True
            self.ready.clear()
            self.cond.notify_all()


# --------------------------------------------------------------------------- #
# Spider
# --------------------------------------------------------------------------- #
class Spider(BaseSpider):

    def init(self, extend=""):
        self._play_cache = {}
        self._flows = {}
        self._flow_lock = threading.Lock()
        self._session = self._new_session()
        opts = self._parse_extend(extend)
        self._proxy_on = bool(opts.get('proxy', 1))
        self._workers = max(1, min(16, int(opts.get('workers', 8) or 8)))
        self._window = max(4, min(120, int(opts.get('window', 16) or 16)))
        self._proxy_base = None

    # -- 基础工具 --------------------------------------------------------- #
    def _parse_extend(self, extend):
        if isinstance(extend, dict):
            return extend
        text = str(extend or '').strip()
        if not text:
            return {}
        try:
            data = json.loads(text)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _new_session(self):
        sess = requests.Session()
        sess.headers.update({
            'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'accept-language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'sec-ch-ua': '"Not/A)Brand";v="8", "Chromium";v="134", "Google Chrome";v="134"',
            'sec-ch-ua-platform': '"macOS"',
            'sec-fetch-dest': 'document',
            'user-agent': UA,
        })
        ad = HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=0)
        sess.mount('https://', ad)
        sess.mount('http://', ad)
        return sess

    def getName(self):
        pass

    def isVideoFormat(self, url):
        pass

    def manualVideoCheck(self):
        pass

    def destroy(self):
        if hasattr(self, '_play_cache'):
            self._play_cache.clear()
        with self._flow_lock:
            flows = list(self._flows.values())
            self._flows.clear()
        for flow in flows:
            try:
                flow.close()
            except Exception:
                pass

    headers = {
        'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
        'accept-language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'sec-ch-ua': '"Not/A)Brand";v="8", "Chromium";v="134", "Google Chrome";v="134"',
        'sec-ch-ua-platform': '"macOS"',
        'sec-fetch-dest': 'document',
        'user-agent': UA
    }

    host = "https://4k-av.com"

    # -- 首页 / 分类 ------------------------------------------------------ #
    def homeContent(self, filter):
        data = self.getpq()
        result = {}
        classes = []
        seen = set()
        years = []
        tags = []

        def add_class(name, href):
            name = str(name or '').strip()
            path = self._site_path(href)
            # AV 不作为主分类展示。
            if path == '/av/' or not name or not path or path in seen:
                return
            seen.add(path)
            classes.append({'type_name': name, 'type_id': path})

        # 只保留电视剧、电影两个主分类。
        for item in data('#category ul li').items():
            add_class(item.text(), item('a').attr('href'))

        # 年份和类型不再堆进主分类，而是生成 TVBox 筛选菜单。
        for link in data('a[href]').items():
            href = link.attr('href') or ''
            path = self._site_path(href)
            if re.fullmatch(r'/(?:19|20)\d{2}/', path):
                year = path.strip('/')
                if year not in years:
                    years.append(year)
            elif re.fullmatch(r'/tag/[^/]+/', path):
                name = link.text().strip()
                value = urllib.parse.unquote(path.rstrip('/').split('/')[-1])
                if name and value and value not in [x[1] for x in tags]:
                    tags.append((name, value))

        if not classes:
            classes = [
                {'type_name': '电视剧', 'type_id': '/tv/'},
                {'type_name': '电影', 'type_id': '/movie/'},
            ]
        result['class'] = classes

        year_values = [{'n': '全部', 'v': ''}]
        year_values += [{'n': f'{x}年', 'v': x} for x in years]
        tag_values = [{'n': '全部', 'v': ''}]
        tag_values += [{'n': name, 'v': value} for name, value in tags]
        filter_items = [
            {'key': 'tag', 'name': '类型', 'value': tag_values},
            {'key': 'year', 'name': '年份', 'value': year_values},
        ]
        result['filters'] = {item['type_id']: filter_items for item in classes}

        # 首页两个列表区：
        #   #MainContent_scrollul (recommlist/RTMitem) = 推荐视频(人工置顶旧片)
        #   #MainContent_newestlist .virow .NTMitem = 最新视频
        # 优先展示最新视频，让用户看到新片；为空时回退推荐区。
        latest = self.getlist(data('#MainContent_newestlist .virow .NTMitem'),
                               '.resyear label[title="年份"]')
        if latest:
            result['list'] = latest
        else:
            result['list'] = self.getlist(data('#MainContent_scrollul ul li'),
                                           '.poster span')
        return result

    def _site_path(self, value):
        """把站内完整链接统一为相对路径，避免 host 被重复拼接。"""
        value = str(value or '').strip()
        if not value:
            return ''
        if value.startswith(('http://', 'https://')):
            parsed = urllib.parse.urlsplit(value)
            path = parsed.path or '/'
            return f"{path}?{parsed.query}" if parsed.query else path
        return value if value.startswith('/') else f"/{value}"

    def homeVideoContent(self):
        pass

    def categoryContent(self, tid, pg, filter, extend):
        try:
            page = max(1, int(pg))
        except Exception:
            page = 1
        if not isinstance(extend, dict):
            extend = {}
        year = str(extend.get('year') or '').strip()
        tag = str(extend.get('tag') or '').strip()
        main_base = self._site_path(tid)
        if not main_base.endswith('/'):
            main_base += '/'

        # 站点年份、标签是独立目录。两个条件同时选择时，以标签页为数据源，
        # 再在结果中过滤年份；同时保留当前电视剧/电影主分类，不混入其他类型。
        if tag:
            base = f"/tag/{urllib.parse.quote(tag, safe='')}/"
        elif year:
            base = f"/{urllib.parse.quote(year, safe='')}/"
        else:
            base = main_base

        # 第一页使用目录本身；后续页为 page-N.html，年份和标签同样适用。
        path = base if page == 1 else f"{base}page-{page}.html"
        data = self.getpq(path)
        result = {}
        videos = self.getlist(data('#MainContent_newestlist .virow .NTMitem'))
        if (year or tag) and main_base in ('/tv/', '/movie/'):
            videos = [x for x in videos if str(x.get('vod_id') or '').startswith(main_base)]
        if year:
            videos = [x for x in videos if str(x.get('vod_year') or '').strip() == year]
        result['list'] = videos
        # 页面里可能有多个分页链接，取所有“页次 N/M”中的最大总页数。
        pagecount = 9999
        try:
            counts = [int(x) for x in re.findall(r'页次\s*\d+/(\d+)', data.outer_html())]
            if counts:
                pagecount = max(counts)
        except Exception:
            pass
        result['page'] = page
        result['pagecount'] = pagecount
        result['limit'] = 90
        result['total'] = pagecount * 90
        return result

    def detailContent(self, ids):
        data = self.getpq(ids[0])
        # 详情请求已经包含 m3u8，提前缓存，点击播放时不再重复请求本页。
        self._remember_play_url(ids[0], data)
        v = data('#videoinfo')
        vod = {
            'vod_name': data('#tophead h1').text().split(' ')[0],
            'type_name': v('#MainContent_tags.tags a').text(),
            'vod_year': v('#MainContent_videodetail.videodetail a').text(),
            'vod_remarks': v('#MainContent_titleh12 h2').text(),
            'vod_content': v('p.cnline').text(),
            'vod_play_from': '嗷呜',
            'vod_play_url': ''
        }
        vlist = data('#rtlist li')
        items = list(vlist.items())
        jn = f"{vod['vod_name']}_" if 'EP0' in vlist.eq(0)('span').text() else ''
        path = self._site_path(ids[0])
        # 电影页的 #rtlist 是「相关影视」而不是分集，直接当单集处理，
        # 否则会出现一条指向其它影视、甚至 href 为 None 的假剧集。
        if path.startswith('/movie/') or path.startswith('/av/'):
            vod['vod_play_url'] = f"{vod['vod_name']}${ids[0]}"
        elif items:
            c = []
            for i in items[1:]:
                href = i('a').attr('href')
                if not href:
                    continue
                c.append(f"{jn}{i('span').text()}${href}")
            c.insert(0, f"{jn}{vlist.eq(0)('span').text()}${ids[0]}")
            vod['vod_play_url'] = '#'.join(c)
        else:
            vod['vod_play_url'] = f"{vod['vod_name']}${ids[0]}"
        # 顺手把播放流预热起来：详情页阶段就开始并行预取首批分片，
        # 用户点播放时首批数据已经在本地，起播不再等上游。
        try:
            if self._proxy_on and self._proxy_endpoint():
                url = self._get_play_cache().get(self._site_path(ids[0]), '')
                if url:
                    self._ensure_flow(url)
        except Exception:
            pass
        return {'list': [vod]}

    def searchContent(self, key, quick, pg="1"):
        keyword = str(key or '').strip()
        if not keyword:
            return {'list': []}
        try:
            pg = str(int(pg) if pg else '1')
        except Exception:
            pg = '1'
        # 站点搜索表单 action="/s"，当前 input name="u"（旧参数 z 会返回 403）
        qk = urllib.parse.quote(keyword, safe='')
        data = self.getpq(f"/s?u={qk}")
        # 搜索页只有第一条带 .Main，不能限定 .NTMitem.Main，否则漏掉后续结果
        lst = self.getlist(data('#MainContent_newestlist .virow.search .NTMitem'))
        if not lst:
            lst = self.getlist(data('#MainContent_newestlist .virow .NTMitem'))
        # 站方搜索索引损坏(所有关键词均0条) → 抓分类页本地过滤兜底
        if not lst and int(pg) <= 3:
            lst = self._local_search(keyword, pg)
        return {'list': self._merge_search_episodes(lst)}

    def _merge_search_episodes(self, videos):
        """合并同剧、同年份、同海报的分集结果；详情页仍保留完整选集。"""
        merged = []
        seen = set()
        for video in videos:
            name = (video.get('vod_name') or '').strip()
            # 标题、年份和海报都相同才合并，避免误伤同名电影或不同版本。
            key = (
                name.casefold(),
                (video.get('vod_year') or '').strip(),
                (video.get('vod_pic') or '').strip(),
            ) if name else ('__single__', video.get('vod_id') or '')
            if key in seen:
                continue
            seen.add(key)
            merged.append(video)
        return merged

    def _local_search(self, keyword, pg):
        """站内搜索失效时: 并行抓电影/剧集分类页本地匹配关键词。"""
        kw = keyword.lower()
        results = []
        targets = ['/movie/', '/tv/']
        pages = []
        for tid in targets:
            for p in range(1, int(pg) + 1):
                pages.append(f"{tid}page-{p}.html" if p > 1 else tid)

        def work(path):
            try:
                data = self.getpq(path)
                return self.getlist(data('#MainContent_newestlist .virow .NTMitem'))
            except Exception:
                return []

        # 并行抓取：原来串行 2~6 个页面，现在一次并发完成
        chunks = []
        threads = []
        for path in pages:
            box = []
            chunks.append(box)

            def runner(p, b):
                b.extend(work(p))
            t = threading.Thread(target=runner, args=(path, box), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join()
        for box in chunks:
            for v in box:
                name = (v.get('vod_name') or '').lower()
                cid = v.get('vod_id') or ''
                if kw in name or kw in cid.lower():
                    results.append(v)
        return results

    # -- 播放 -------------------------------------------------------------- #
    def playerContent(self, flag, id, vipFlags):
        # 优先使用详情阶段缓存的直链，点击播放无需再次等待详情请求。
        key = self._site_path(id)
        cache = self._get_play_cache()
        url = cache.get(key, '')
        if not url:
            try:
                data = self.getpq(id)
                url = self._remember_play_url(id, data)
            except Exception as e:
                print(f"player err: {e}")
        if url:
            # 本地代理加速：播放器改走 127.0.0.1，分片由蜘蛛多连接并行预取。
            accelerated = self._accelerated_url(url)
            if accelerated:
                return {'parse': 0, 'url': accelerated, 'header': self._local_headers()}
            return {'parse': 0, 'url': url, 'header': self._play_headers()}
        # 只有未找到直链时才交给壳子解析，避免正常播放也承担嗅探耗时。
        full = id if str(id).startswith(('http://', 'https://')) else f"{self.host}/{str(id).lstrip('/')}"
        return {'parse': 1, 'url': full, 'header': self._play_headers()}

    def _get_play_cache(self):
        if not hasattr(self, '_play_cache'):
            self._play_cache = {}
        return self._play_cache

    def _remember_play_url(self, page_id, data):
        """从已取得的详情页保存直链；返回本次提取到的地址。"""
        source = data('#MainContent_videowindow source').attr('src')
        if not source:
            source = data('#MainContent_videowindow video').attr('src') or ''
        if not source:
            return ''
        page_url = page_id if str(page_id).startswith(('http://', 'https://')) else f"{self.host}/{str(page_id).lstrip('/')}"
        url = urllib.parse.urljoin(page_url, source.strip())
        cache = self._get_play_cache()
        cache[self._site_path(page_id)] = url
        # 只保留最近使用的详情直链，避免长期运行无限占用内存。
        while len(cache) > 100:
            cache.pop(next(iter(cache)))
        return url

    def _play_headers(self):
        return {
            'origin': self.host,
            'referer': f'{self.host}/',
            'sec-ch-ua-platform': '"macOS"',
            'user-agent': self.headers['user-agent'],
        }

    def _local_headers(self):
        # 本地代理不需要站点的 origin/referer，留 UA 即可
        return {'user-agent': self.headers['user-agent']}

    # ------------------------------------------------------------------ #
    # 本地代理（App 内置 /proxy?do=py → localProxy）
    # ------------------------------------------------------------------ #
    def localProxy(self, param):
        """引擎把 /proxy 请求转到这里。

        param 是请求参数（query + headers）的 JSON 字符串。
        返回 [状态码, Content-Type, 内容, 响应头]
        """
        try:
            params = self._proxy_params(param)
        except Exception:
            params = {}
        kind = str(params.get('k4t') or '')
        try:
            if kind == 'pl':
                return self._proxy_playlist(params)
            if kind == 'seg':
                return self._proxy_segment(params)
            if kind == 'ping':
                return [200, 'text/plain; charset=utf-8', 'ok', {'Cache-Control': 'no-store'}]
        except Exception as e:
            return [500, 'text/plain; charset=utf-8', f'proxy error: {e}', {}]
        return [404, 'text/plain; charset=utf-8', 'not found', {}]

    def _proxy_params(self, param):
        if isinstance(param, dict):
            return param
        text = str(param or '').strip()
        if not text:
            return {}
        if text.startswith('{'):
            try:
                data = json.loads(text)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        try:
            return {k: v[0] for k, v in urllib.parse.parse_qs(text).items()}
        except Exception:
            return {}

    def _proxy_segment(self, params):
        sid = str(params.get('k4s') or '')
        try:
            idx = int(params.get('k4i'))
        except Exception:
            idx = -1
        flow = self._get_flow(sid)
        if flow is None:
            return [404, 'text/plain; charset=utf-8', 'no flow', {}]
        data = flow.get(idx)
        if not data:
            return [404, 'text/plain; charset=utf-8', 'segment miss', {}]
        # 支持 Range 请求（部分播放器会带）
        rng = params.get('Range') or params.get('range')
        headers = {'Cache-Control': 'max-age=3600'}
        if rng:
            m = re.match(r'bytes=(\d+)-(\d*)', str(rng).strip())
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else len(data) - 1
                end = min(end, len(data) - 1)
                if start > end:
                    return [416, 'text/plain; charset=utf-8', '', {'Content-Range': f'bytes */{len(data)}'}]
                headers['Content-Range'] = f'bytes {start}-{end}/{len(data)}'
                return [206, 'video/iso.segment', data[start:end + 1], headers]
        return [200, 'video/iso.segment', data, headers]

    def _proxy_playlist(self, params):
        raw = str(params.get('k4u') or '')
        url = self._b64d(raw)
        if not url:
            return [400, 'text/plain; charset=utf-8', 'bad url', {}]
        flow = self._ensure_flow(url)
        if flow is None:
            return [502, 'text/plain; charset=utf-8', 'upstream playlist failed', {}]
        with flow.cond:                # 播放器来取列表了 → 放开预取窗口
            flow.hot = True
            flow.cond.notify_all()
        return [200, 'application/x-mpegURL; charset=utf-8', flow.playlist,
                {'Cache-Control': 'no-store'}]

    # -- 播放流管理 -------------------------------------------------------- #
    def _ensure_flow(self, playlist_url, window=None):
        """建立（或复用）播放流会话，返回 _Flow。失败返回 None。"""
        playlist_url = str(playlist_url or '').strip()
        if not playlist_url:
            return None
        sid = hashlib.md5(playlist_url.encode('utf-8')).hexdigest()[:10]
        with self._flow_lock:
            flow = self._flows.get(sid)
            if flow is not None and not flow.closed:
                if window and window > flow.window:
                    flow.window = window
                    with flow.cond:
                        flow.cond.notify_all()
                return flow
        try:
            text = self._fetch_text(playlist_url)
        except Exception as e:
            print(f"playlist fetch error: {e}")
            return None
        if not text or '#EXTM3U' not in text:
            return None
        # 主播放列表（含 EXT-X-STREAM-INF）→ 逐个变体走代理
        if '#EXT-X-STREAM-INF' in text:
            lines = []
            for raw in text.splitlines():
                s = raw.strip()
                if not s:
                    continue
                if s.startswith('#'):
                    lines.append(raw)
                else:
                    lines.append(self._proxy_link('pl', {'k4u': self._b64e(urllib.parse.urljoin(playlist_url, s))}))
            return self._master_flow(sid, playlist_url, lines)
        segments, init_url, lines = self._parse_media(text, playlist_url)
        if not segments:
            return None
        flow = _Flow(sid, playlist_url, segments, init_url, self._upstream_headers(),
                     self._workers, self._window)
        flow.playlist = self._render_playlist(lines, sid)
        self._store_flow(sid, flow)
        return flow

    def _master_flow(self, sid, playlist_url, lines):
        """主播放列表：本身没有分片，只做地址改写。"""
        flow = _Flow(sid, playlist_url, [], '', self._upstream_headers(), 1, 1)
        flow.playlist = '\n'.join(lines) + '\n'
        self._store_flow(sid, flow)
        return flow

    def _store_flow(self, sid, flow):
        with self._flow_lock:
            self._flows[sid] = flow
            stale = []
            if len(self._flows) > 2:
                for key, val in list(self._flows.items()):
                    if key != sid:
                        stale.append(val)
                        self._flows.pop(key, None)
                        if len(self._flows) <= 2:
                            break
        for val in stale:
            try:
                val.close()
            except Exception:
                pass

    def _get_flow(self, sid):
        with self._flow_lock:
            return self._flows.get(sid)

    def _parse_media(self, text, base_url):
        """解析媒体播放列表：返回 (分片绝对地址列表, init 地址, 行结构)。"""
        segments = []
        init_url = ''
        lines = []
        for raw in text.splitlines():
            s = raw.strip()
            if not s:
                continue
            if s.startswith('#'):
                m = re.search(r'#EXT-X-MAP:.*?URI="([^"]+)"', s)
                if m and not init_url:
                    init_url = urllib.parse.urljoin(base_url, m.group(1))
                    s = s.replace(m.group(1), '\x00INIT\x00')
                lines.append(('tag', s, raw))
            else:
                segments.append(urllib.parse.urljoin(base_url, s))
                lines.append(('seg', len(segments) - 1, raw))
        return segments, init_url, lines

    def _render_playlist(self, lines, sid):
        out = []
        for item in lines:
            if item[0] == 'seg':
                out.append(self._proxy_link('seg', {'k4s': sid, 'k4i': str(item[1])}))
            else:
                s = item[1]
                if '\x00INIT\x00' in s:
                    s = s.replace('\x00INIT\x00', self._proxy_link('seg', {'k4s': sid, 'k4i': '-1'}))
                out.append(s)
        return '\n'.join(out) + '\n'

    # -- 本地代理地址 ------------------------------------------------------ #
    def _proxy_link(self, kind, extra):
        base = self._proxy_endpoint()
        if not base:
            return ''
        parts = [f'{base}?do=py']
        site = self._site_key()
        if site:
            parts.append(f'siteKey={urllib.parse.quote(site, safe="")}')
        parts.append(f'k4t={kind}')
        for key, value in extra.items():
            parts.append(f'{key}={urllib.parse.quote(str(value), safe="")}')
        return '&'.join(parts)

    def _proxy_endpoint(self):
        """拿 App 内置本地代理的入口地址；拿不到返回 None（自动退回直连）。"""
        if self._proxy_base is not None:
            return self._proxy_base
        port = 0
        base = ''
        try:
            from com.github.catvod import Proxy as _CatProxy
            port = int(_CatProxy.getPort())
        except Exception:
            port = 0
        if port > 0:
            base = f'http://127.0.0.1:{port}/proxy'
        else:
            try:
                url = str(self.getProxyUrl() or '')   # base.spider 提供
                if url:
                    base = url.split('?')[0]
                    m = re.search(r':(\d+)/', base)
                    if m:
                        port = int(m.group(1))
            except Exception:
                base = ''
        if not base:
            base = 'http://127.0.0.1:9978/proxy'
            port = 9978
        # 确认端口真的在监听，避免把播放器指向一个不存在的代理
        if not self._port_alive(port):
            self._proxy_base = ''
            return ''
        self._proxy_base = base
        return base

    def _port_alive(self, port):
        try:
            if port <= 0:
                return False
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.6)
            s.connect(('127.0.0.1', port))
            s.close()
            return True
        except Exception:
            return False

    def _site_key(self):
        return str(getattr(self, 'siteKey', '') or '').strip()

    def _accelerated_url(self, upstream):
        """返回本地代理加速后的播放地址；不可用时返回 None。"""
        if not self._proxy_on:
            return None
        base = self._proxy_endpoint()
        if not base:
            return None
        try:
            flow = self._ensure_flow(upstream, self._window)
        except Exception as e:
            print(f"accelerate error: {e}")
            return None
        if flow is None or not flow.playlist:
            return None
        return self._proxy_link('pl', {'k4u': self._b64e(upstream)})

    # -- 工具 -------------------------------------------------------------- #
    def _b64e(self, text):
        return base64.urlsafe_b64encode(str(text).encode('utf-8')).decode('ascii').rstrip('=')

    def _b64d(self, text):
        text = str(text or '')
        if not text:
            return ''
        try:
            pad = '=' * (-len(text) % 4)
            return base64.urlsafe_b64decode(text + pad).decode('utf-8')
        except Exception:
            return ''

    def _upstream_headers(self):
        return {
            'user-agent': self.headers['user-agent'],
            'accept': '*/*',
            'accept-language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'referer': f'{self.host}/',
            'origin': self.host,
        }

    def _fetch_text(self, url):
        try:
            rsp = self._session.get(url, timeout=(8, 25))
        except requests.exceptions.SSLError:
            rsp = self._session.get(url, timeout=(8, 25), verify=False)
        rsp.raise_for_status()
        rsp.encoding = rsp.encoding or 'utf-8'
        return rsp.text

    def liveContent(self, url):
        pass

    def getlist(self, data, y='.resyear label[title="年份"]'):
        videos = []
        for i in data.items():
            try:
                ns = i('.title h2').text().split(' ')
                # 海报图：优先 src；懒加载站点真图在 data-src/data-original
                pic = i('.poster img').attr('src') or i('.poster img').attr('data-src') or i('.poster img').attr('data-original') or ''
                # 备注：优先用分辨率，其次标题第二段
                rem = i('.resyear label[title="分辨率"]').text() or (ns[-1] if len(ns) > 1 else '')
                videos.append({
                    'vod_id': i('.title a').attr('href'),
                    'vod_name': ns[0],
                    'vod_pic': pic,
                    'vod_remarks': rem,
                    'vod_year': i(y).text()
                })
            except Exception as e:
                print(f"getlist item error: {e}")
                continue
        return videos

    def getpq(self, path=''):
        path = str(path or '')
        if path.startswith(('http://', 'https://')):
            url = path
        else:
            url = f"{self.host}/{path.lstrip('/')}" if path else f"{self.host}/"
        data = ''
        try:
            try:
                rsp = self._session.get(url, timeout=(8, 20))
            except requests.exceptions.SSLError:
                rsp = self._session.get(url, timeout=(8, 20), verify=False)
            data = rsp.text
        except Exception as e:
            print(f"fetch error: {e}")
        try:
            return pq(data)
        except Exception as e:
            print(f"{str(e)}")
            return pq(data.encode('utf-8'))


if __name__ == '__main__':
    # 自测：python3 4kav.py
    import sys as _sys
    sp = Spider()
    sp.init('{}')
    print('proxy base =', sp._proxy_endpoint())
