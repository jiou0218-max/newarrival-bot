"""MLB 코리아 · 뉴에라 코리아 신상품 수집기
GitHub Actions에서 매주 실행 → data/latest.json, data/history/YYYY-MM-DD.json 저장
"""
import json, re, sys, time, datetime as dt
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, unquote_plus
from playwright.sync_api import sync_playwright

KST = dt.timezone(dt.timedelta(hours=9))
SAMPLES = {}  # 진단용: 페이지별 원본 카드 일부
OUT = Path("data"); DEBUG = Path("debug")

MLB = "https://www.mlb-korea.com"
NE = "https://www.neweracapkorea.com"

# 고정 대상 (확인된 URL) — 실행 시 홈 메뉴에서 NEW 카테고리를 추가로 탐색
TARGETS = [
    {"brand": "MLB", "category": "모자 신상", "url": f"{MLB}/display/MBMB03NEW"},
    {"brand": "NEW ERA", "category": "Men 신상품", "url": f"{NE}/shop/shopbrand.html?type=P&xcode=249"},
    {"brand": "NEW ERA", "category": "Women 신상품", "url": f"{NE}/shop/shopbrand.html?type=P&xcode=250"},
    {"brand": "NEW ERA", "category": "Kids 신상품", "url": f"{NE}/shop/shopbrand.html?type=P&xcode=091"},
    {"brand": "NEW ERA", "category": "BlackLabel 신상품", "url": f"{NE}/shop/shopbrand.html?type=P&xcode=248"},
]

PRODUCT_HREF = re.compile(r"(/product|/goods|shopdetail\.html|branduid=|/products/)", re.I)
PRICE = re.compile(r"(\d{1,3}(?:,\d{3})+)\s*원?")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
NE_PAGES = 2  # 뉴에라: 카테고리별 최신순 40개 × 2페이지 = 최근 80개


def with_retry(fn, label, tries=3, waits=(15, 45)):
    """일시 장애 대비: 실패하면 간격을 두고 재시도"""
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            if i == tries - 1:
                raise
            print(f"  재시도 {i + 1}/{tries - 1} [{label}] {type(e).__name__}: {e}"[:250])
            time.sleep(waits[min(i, len(waits) - 1)])


def http_get(url, referer, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Referer": referer, "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01", "Accept-Language": "ko-KR,ko;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


RELEASE_PATTERNS = {
    # MLB(Next.js): 상세 페이지 JSON에 "releaseDate":"2026.10" (년.월, 가끔 일까지)
    "MLB": re.compile(r'releaseDate\\?"\s*:\s*\\?"(\d{4})[.\-/](\d{1,2})(?:[.\-/](\d{1,2}))?'),
    # 뉴에라(메이크샵): 상품정보 표 <div class="tb-left">출시일</div> … <div class="tb-left">2026/11/18</div>
    #   일부 상품은 "2406/10"(연도 2자리+월/일 → 2024-06-10) 형식 → 칸 내용을 통째로 받아 parse_release로 해석
    "NEW ERA": re.compile(r'출시일\s*</div>.{0,400}?<div class="tb-left">\s*([^<]{1,40}?)\s*</div>', re.S),
}
DATE_FULL = re.compile(r'(\d{4})[.\-/](\d{1,2})(?:[.\-/](\d{1,2}))?')
DATE_YYMM = re.compile(r'(?<!\d)(\d{2})(\d{2})[.\-/](\d{1,2})(?!\d)')
GOOD_RELEASE = re.compile(r'^20\d\d-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?$')


def parse_release(text):
    """'2026/11/18'·'2026.10'·'2406/10' → 'YYYY-MM[-DD]', 해석 불가면 ''"""
    m = DATE_FULL.search(text)
    if m and 2000 <= int(m.group(1)) <= 2099:
        y, mo, d = int(m.group(1)), int(m.group(2)), m.group(3)
    else:
        m = DATE_YYMM.search(text)
        if not m:
            return ""
        y, mo, d = 2000 + int(m.group(1)), int(m.group(2)), m.group(3)
    ym = f"{y}-{mo:02d}"
    if not GOOD_RELEASE.match(ym):
        return ""
    full = ym + (f"-{int(d):02d}" if d else "")
    return full if GOOD_RELEASE.match(full) else ym
RELEASE_MAX = 200     # 한 번에 상세 페이지 최대 조회 수 (남은 건 다음 실행에서 이어서)
RELEASE_BUDGET = 240  # 출시일 조회에 쓰는 최대 시간(초). 넘으면 멈추고 저장 → 실행 시간 초과 방지


def fetch_release(item):
    """상품 상세 페이지에서 출시일 추출 → 'YYYY-MM-DD' 또는 'YYYY-MM'(MLB는 보통 월까지), 없으면 ''"""
    req = urllib.request.Request(item["url"], headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml", "Accept-Language": "ko-KR,ko;q=0.9"})
    with urllib.request.urlopen(req, timeout=10) as r:
        html = r.read().decode("utf-8", "replace")
    m = RELEASE_PATTERNS.get(item["brand"], RELEASE_PATTERNS["MLB"]).search(html)
    if not m:
        return ""
    return parse_release(m.group(0) if item["brand"] == "MLB" else m.group(1))


def fill_release(products, today):
    """출시일이 아직 없는 상품만 상세 페이지 조회 (이미 찾은 상품은 다시 안 봄).
    못 찾은 상품은 releaseChecked 날짜를 남기고 7일 뒤 다시 시도"""
    from concurrent.futures import ThreadPoolExecutor
    for p in products.values():  # 예전에 잘못 읽은 값(예: '2406-10')은 지우고 다시 조회
        if p.get("release") and not GOOD_RELEASE.match(p["release"]):
            p.pop("release", None)
            p.pop("releaseChecked", None)
    week_ago = (dt.date.fromisoformat(today) - dt.timedelta(days=7)).isoformat()
    todo = [p for p in products.values()
            if not p.get("release") and p.get("releaseChecked", "") <= week_ago][:RELEASE_MAX]
    if not todo:
        return
    found = failed = 0

    deadline = time.monotonic() + RELEASE_BUDGET

    def one(p):
        if time.monotonic() > deadline:
            return p, "", TimeoutError("시간 예산 초과")  # 남은 건 다음 실행에서
        try:
            return p, fetch_release(p), None  # 재시도 없음: 실패분은 다음 실행에서 다시
        except Exception as e:
            return p, "", e

    skipped = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for p, rel, err in ex.map(one, todo):
            if err:
                if isinstance(err, TimeoutError) and str(err) == "시간 예산 초과":
                    skipped += 1
                else:
                    failed += 1  # 접속 실패는 releaseChecked 없이 두고 다음 실행에서 재시도
                continue
            p["release"] = rel
            p["releaseChecked"] = today
            found += bool(rel)
    left = sum(1 for p in products.values() if not p.get("release") and not p.get("releaseChecked"))
    print(f"출시일: {len(todo)}개 대상 → {found}개 확인, {failed}개 접속 실패, {skipped}개 시간 초과로 미룸 (남은 {left}개는 다음 실행)")


def scrape_newera(t):
    """뉴에라(메이크샵): 목록 페이지가 내부적으로 부르는 product_list.action.html을 직접 호출.
    브라우저 불필요, sort=regdate(최신순)로 최근 등록 상품부터 받음."""
    xcode = parse_qs(urlparse(t["url"]).query)["xcode"][0]
    items = []
    for pg in range(1, NE_PAGES + 1):
        api = f"{NE}/shop/product_list.action.html?" + urlencode({
            "action_mode": "get_list", "page": pg, "xcode": xcode, "mcode": "", "scode": "",
            "type": "P", "sort": "regdate", "is_list_buy": "8",
        })
        data = json.loads(with_retry(lambda: http_get(api, t["url"]), f"NE {xcode} p{pg}"))
        cards = {}  # branduid → (이름, 이미지) : html 카드에서 추출
        for block in (data.get("html") or "").split('class="itemList"')[1:]:
            m = re.search(r"branduid=(\d+)", block)
            if not m:
                continue
            im = re.search(r'data-frz-src="([^"]+)"', block) or re.search(r'<img[^>]+src="([^"]+/shopimages/[^"]+)"', block)
            nm = re.search(r'class="prd-name">\s*(.*?)\s*</div>', block, re.S)
            cards.setdefault(m.group(1), (
                re.sub(r"<[^>]+>|\s+", " ", nm.group(1)).strip() if nm else "",
                urljoin("https:", im.group(1)) if im else "",
            ))
        rows = data.get("list") or [{"uid": u, "name": "", "price": ""} for u in cards]
        for p in rows:
            uid = str(p.get("uid", "")).strip()
            if not uid:
                continue
            name = unquote_plus(p.get("name") or "").strip() or cards.get(uid, ("", ""))[0]
            price = str(p.get("price") or "").replace(",", "")
            items.append({
                "id": f"ne-{uid}", "brand": t["brand"], "category": t["category"],
                "name": name, "price": int(price) if price.isdigit() else None,
                "url": f"{NE}/shop/shopdetail.html?branduid={uid}&xcode={xcode}",
                "img": cards.get(uid, ("", ""))[1],
            })
        if data.get("is_page_end"):
            break
    SAMPLES[t["url"]] = items[:3]
    return [i for i in items if i["name"]]


def product_id(brand, url):
    u = urlparse(url)
    q = parse_qs(u.query)
    if "branduid" in q:
        return f"ne-{q['branduid'][0]}"
    for k in ("goodsNo", "prdNo", "productNo", "no"):
        if k in q:
            return f"{brand[:3].lower()}-{q[k][0]}"
    tail = [p for p in u.path.split("/") if p][-1:] or ["x"]
    return f"{'mlb' if brand == 'MLB' else 'ne'}-{tail[0]}".lower()


def scroll(page, rounds=12):
    last = 0
    for _ in range(rounds):
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(900)
        h = page.evaluate("document.body.scrollHeight")
        if h == last:
            break
        last = h


EXTRACT_JS = r"""
(pat) => {
  const re = new RegExp(pat, 'i');
  const out = [];
  for (const a of document.querySelectorAll('a[href]')) {
    const href = a.href;
    if (!re.test(href)) continue;
    // 상품 카드 컨테이너: 이미지와 텍스트를 함께 가진 가장 가까운 조상
    let card = a;
    for (let i = 0; i < 5 && card.parentElement; i++) {
      if (card.querySelector('img') && card.innerText && card.innerText.length > 4) break;
      card = card.parentElement;
    }
    const img = card.querySelector('img');
    const text = (card.innerText || '').replace(/\s+/g, ' ').trim();
    if (!img && text.length < 3) continue;
    const own = a.querySelector('img');
    out.push({
      href,
      alt: img ? (img.alt || '') : '',
      img: img ? (img.dataset.original || img.dataset.src || img.currentSrc || img.src || '') : '',
      own_img: !!own,
      atext: (a.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 200),
      text: text.slice(0, 300),
      title: a.title || a.getAttribute('aria-label') || '',
    });
  }
  return out;
}
"""


def jsonld_items(page):
    items = []
    for raw in page.eval_on_selector_all(
        'script[type="application/ld+json"]', "els => els.map(e => e.textContent)"
    ):
        try:
            data = json.loads(raw)
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                if d.get("@type") == "Product" or ("offers" in d and "name" in d):
                    offers = d.get("offers") or {}
                    if isinstance(offers, list):
                        offers = offers[0] if offers else {}
                    items.append({
                        "name": d.get("name", ""),
                        "price": str(offers.get("price", "")),
                        "url": d.get("url") or offers.get("url") or "",
                        "img": (d.get("image")[0] if isinstance(d.get("image"), list) else d.get("image")) or "",
                    })
                stack.extend(v for v in d.values() if isinstance(v, (dict, list)))
            elif isinstance(d, list):
                stack.extend(d)
    return items


GENERIC = re.compile(r"섬네일|썸네일|thumbnail|^이미지$|^image$|^상품$|^product", re.I)
NOISE = re.compile(r"(?<![A-Za-z])(NEW|BEST|SALE|HOT|SOLD\s*OUT|review\s*\d*|\d+\s*%)(?![A-Za-z])|신상품|품절|\d{2}(FW|SS)|리뷰\s*\d*|\[즉시\s*배송\]", re.I)


def tidy(t):
    t = PRICE.sub(" ", t or "")
    t = NOISE.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip(" ·|")


def best_name(group):
    """같은 상품을 가리키는 링크들 중 가장 그럴듯한 이름 선택"""
    cands = []
    for c in group:
        for v in (c["alt"], c["title"], c["atext"]):
            v = tidy(v)
            if v and not GENERIC.search(v) and 2 < len(v) <= 70:
                cands.append(v)
    if cands:
        # 가장 자주 나온 이름, 동률이면 더 긴 것
        return max(set(cands), key=lambda v: (cands.count(v), len(v)))
    t = tidy(group[0]["text"])
    return t[:70] if 2 < len(t) <= 90 else ""


def is_junk(name, img):
    if not img or img.lower().endswith(".svg"):
        return True
    if name.startswith("[~") or re.search(r"할인|증정|쿠폰|이벤트|베네핏", name):
        return True
    return False


def scrape_target(page, t, net_log):
    page.goto(t["url"], wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3500)
    scroll(page)
    slug = re.sub(r"\W+", "_", t["category"])
    DEBUG.mkdir(exist_ok=True)
    page.screenshot(path=str(DEBUG / f"{t['brand'][:3]}_{slug}.png"), full_page=False)
    (DEBUG / f"{t['brand'][:3]}_{slug}.html").write_text(page.content(), encoding="utf-8")

    # 페이지 제목으로 카테고리명 확정 (예: "MLB 모자 신상 | MLB 공식 온라인몰" → "모자 신상")
    if t.get("auto_name"):
        title = page.title().split("|")[0].strip()
        title = re.sub(r"^MLB\s*", "", title).strip()
        if title:
            t["category"] = title

    cards = page.evaluate(EXTRACT_JS, PRODUCT_HREF.pattern)
    ld = {i["name"]: i for i in jsonld_items(page) if i["name"]}
    host = urlparse(t["url"]).netloc
    groups = {}
    for c in cards:
        if urlparse(c["href"]).netloc not in (host, host.replace("www.", "")):
            continue
        groups.setdefault(product_id(t["brand"], c["href"]), []).append(c)

    items, sample = [], []
    for pid, g in groups.items():
        name = best_name(g)
        img_c = next((c for c in g if c["own_img"] and c["img"]), g[0])
        img = urljoin(t["url"], img_c["img"]) if img_c["img"] else ""
        if not name or is_junk(name, img):
            continue
        prices = [p for c in g for p in PRICE.findall(c["text"])]
        price = prices[-1].replace(",", "") if prices else ""
        if not price and name in ld:
            price = ld[name]["price"]
        url = g[0]["href"].split("&scode")[0]
        items.append({
            "id": pid, "brand": t["brand"], "category": t["category"],
            "name": name, "price": int(price) if price.isdigit() else None,
            "url": url, "img": img,
        })
        if len(sample) < 3:
            sample.append(g[:3])
    SAMPLES[t["url"]] = sample
    # 카드 추출이 비었으면 JSON-LD로 대체
    if not items:
        for i in ld.values():
            u = urljoin(t["url"], i["url"]) if i["url"] else t["url"]
            items.append({
                "id": product_id(t["brand"], u) if i["url"] else f"{t['brand'][:3].lower()}-{abs(hash(i['name']))}",
                "brand": t["brand"], "category": t["category"], "name": i["name"],
                "price": int(float(i["price"])) if i["price"] else None, "url": u, "img": i["img"],
            })
    return items


def discover_mlb_new(page):
    """MLB 홈 메뉴에서 /display/...NEW 형태 신상품 카테고리 자동 탐색"""
    try:
        page.goto(MLB, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        links = page.eval_on_selector_all(
            "a[href*='/display/']",
            "els => els.map(e => ({href: e.href, text: (e.innerText||'').trim()}))",
        )
    except Exception as e:
        print("MLB 메뉴 탐색 실패:", e)
        return []
    found, known = [], {t["url"] for t in TARGETS}
    for l in links:
        path = urlparse(l["href"]).path
        if re.search(r"/display/MBMB\d{2}NEW$", path) and l["href"] not in known:
            known.add(l["href"])
            found.append({"brand": "MLB", "category": path.split("/")[-1],
                          "url": f"{MLB}{path}", "auto_name": True})
    return found


def update_products(result, src_by_id, now):
    """누적 DB(data/products.json) 갱신 → 이번 실행의 신규 상품 ID 목록 반환.
    - 처음 보는 상품 ID만 신규. firstSeen·week(그 주 월요일) 부여
    - 한 번도 수집에 성공한 적 없는 페이지(첫 실행, 새로 발견된 카테고리, 장애 후 첫 성공)의
      상품은 baseline=true로 등록 → 메일·신규 집계에서 제외"""
    path = OUT / "products.json"
    db = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    products = db.get("products", {})
    based = set(db.get("baselined_sources", []))
    today = now.date().isoformat()
    week = (now.date() - dt.timedelta(days=now.weekday())).isoformat()

    new_ids = []
    for it in result["items"]:
        rec = products.get(it["id"])
        if rec:
            for k in ("name", "price", "url", "img"):
                if it.get(k) not in (None, ""):
                    rec[k] = it[k]
            rec["lastSeen"] = today
            continue
        baseline = src_by_id.get(it["id"]) not in based
        products[it["id"]] = {**it, "week": week, "firstSeen": today, "lastSeen": today, "baseline": baseline}
        if not baseline:
            new_ids.append(it["id"])

    try:
        fill_release(products, today)
    except Exception as e:  # 출시일은 부가 정보 → 실패해도 수집 결과는 저장
        print(f"출시일 조회 중단: {type(e).__name__}: {e}"[:250])

    runs = db.get("runs", [])
    runs.append({"runAt": result["run_at"], "week": week, "newCount": len(new_ids),
                 "newIds": new_ids, "sources": result["sources"]})
    db = {
        "updated_at": result["run_at"],
        "baselined_sources": sorted(based | {s["url"] for s in result["sources"] if s["ok"]}),
        "runs": runs[-60:],
        "products": products,
    }
    path.write_text(json.dumps(db, ensure_ascii=False, indent=1), encoding="utf-8")
    return new_ids


def main():
    now = dt.datetime.now(KST)
    sources, all_items, src_by_id = [], {}, {}
    net_log = []
    ne_down = ""  # 뉴에라 접속 자체가 안 되면 나머지 페이지는 바로 실패 처리 (시간 낭비 방지)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(user_agent=UA, locale="ko-KR", viewport={"width": 1440, "height": 1000})
        page = ctx.new_page()
        targets = TARGETS + discover_mlb_new(page)
        for t in targets:
            rec = {k: v for k, v in t.items() if k != "auto_name"} | {"ok": False, "count": 0, "error": ""}
            try:
                if t["brand"] == "NEW ERA":
                    if ne_down:
                        raise RuntimeError(f"앞 페이지 접속 실패로 건너뜀 ({ne_down})")
                    items = scrape_newera(t)
                else:
                    items = with_retry(lambda: scrape_target(page, t, net_log), t["category"], waits=(10, 30))
                rec["category"] = t["category"]  # MLB 자동 탐색은 페이지 제목으로 바뀜
                for it in items:
                    if it["id"] not in all_items:
                        all_items[it["id"]] = it
                        src_by_id[it["id"]] = t["url"]
                rec.update(ok=bool(items), count=len(items),
                           error="" if items else "상품 0개 (차단 또는 페이지 구조 변경 가능)")
            except Exception as e:
                rec["error"] = f"{type(e).__name__}: {e}"[:300]
                if t["brand"] == "NEW ERA" and not ne_down and isinstance(e, (OSError, TimeoutError)):
                    ne_down = type(e).__name__
            print(f"[{rec['brand']}] {rec['category']}: {rec['count']}개 {rec['error']}")
            sources.append(rec)
        browser.close()

    result = {"run_at": now.isoformat(timespec="seconds"), "sources": sources,
              "items": list(all_items.values())}
    OUT.mkdir(exist_ok=True)
    (OUT / "history").mkdir(exist_ok=True)
    body = json.dumps(result, ensure_ascii=False, indent=1)
    (OUT / "latest.json").write_text(body, encoding="utf-8")
    (OUT / "history" / f"{now:%Y-%m-%d}.json").write_text(body, encoding="utf-8")
    (OUT / "debug_samples.json").write_text(json.dumps(SAMPLES, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"총 {len(all_items)}개 저장")
    if not all_items:
        sys.exit(1)  # 전부 실패 시 워크플로 실패 표시 (누적 DB는 건드리지 않음)
    new_ids = update_products(result, src_by_id, now)
    print(f"신규 {len(new_ids)}개 (누적 DB: data/products.json)")


if __name__ == "__main__":
    main()
