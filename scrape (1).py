"""MLB 코리아 · 뉴에라 코리아 신상품 수집기
GitHub Actions에서 매주 실행 → data/latest.json, data/history/YYYY-MM-DD.json 저장
"""
import json, re, sys, datetime as dt
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs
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


def main():
    now = dt.datetime.now(KST)
    sources, all_items = [], {}
    net_log = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(user_agent=UA, locale="ko-KR", viewport={"width": 1440, "height": 1000})
        page = ctx.new_page()
        targets = TARGETS + discover_mlb_new(page)
        for t in targets:
            rec = {"ok": False, "count": 0, "error": ""}
            try:
                items = scrape_target(page, t, net_log)
                rec = {k: v for k, v in t.items() if k != "auto_name"} | rec
                for it in items:
                    all_items.setdefault(it["id"], it)
                rec.update(ok=bool(items), count=len(items),
                           error="" if items else "상품 0개 (차단 또는 페이지 구조 변경 가능)")
            except Exception as e:
                rec = {k: v for k, v in t.items() if k != "auto_name"} | rec
                rec["error"] = f"{type(e).__name__}: {e}"[:300]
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
        sys.exit(1)  # 전부 실패 시 워크플로 실패 표시


if __name__ == "__main__":
    main()
