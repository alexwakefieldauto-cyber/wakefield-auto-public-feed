"""Wakefield Auto Gallery staging inventory feed. Validate before connecting Meta."""
import argparse, csv, logging, os, re, tempfile
from pathlib import Path
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

BASE="https://www.wakefield-autogallery.com"
URL=BASE+"/newandusedcars"
HEADERS={"User-Agent":"WakefieldAutoGallery-InventorySync/1.0"}
COLUMNS=["vehicle_id","vin","title","year","make","model","trim","price","mileage","url","image_url","availability","description"]
BAD=re.compile(r"\b(sold|deal pending|sale pending|reserved|unavailable)\b",re.I)
VIN=re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
PRICE=re.compile(r"\$\s*([0-9][0-9,]*)")
YEAR=re.compile(r"\b(19[89]\d|20[0-3]\d)\b")
MILES=re.compile(r"([\d,]+)\s*(?:miles|mi\b)",re.I)
LOG=logging.getLogger(__name__)
# Confirmed unavailable on inventory page; block until listing status matching is independently validated.
EXCLUDED_VINS={"1GKS2CKJXJR173505", "5J8TC2H64KL024345"}

def fetch(session,url):
    r=session.get(url,headers=HEADERS,timeout=25)
    r.raise_for_status()
    return BeautifulSoup(r.text,"html.parser")

def links(soup):
    found=set()
    for a in soup.select('a[href*="/vdp/"]'):
        href=urljoin(BASE,a.get("href",""))
        if href.startswith(BASE+"/vdp/"): found.add(href.split("?")[0])
    return found

def unavailable(soup):
    for el in soup.select('[class*="status"],[class*="badge"],[class*="sold"],[class*="pending"],h1,h2,h3'):
        if BAD.search(el.get_text(" ",strip=True)): return True
    return False

def listing_statuses(soup):
    """Find sold/pending markers and associate each with its nearest single-vehicle card."""
    statuses = {}
    markers = soup.select(
        '.badge, .deal-pending, [class*="status"], [class*="sold"], [class*="pending"]'
    )
    for marker in markers:
        if not BAD.search(marker.get_text(" ", strip=True)):
            continue
        for parent in list(marker.parents)[:12]:
            if parent.name in ("body", "html"):
                break
            hrefs = {
                urljoin(BASE, a.get("href", "")).split("?")[0]
                for a in parent.select('a[href*="/vdp/"]')
            }
            hrefs = {u for u in hrefs if u.startswith(BASE + "/vdp/")}
            if len(hrefs) == 1:
                statuses[next(iter(hrefs))] = "unavailable"
                break
            if len(hrefs) > 1:
                break
    return statuses


def labeled_mileage(soup):
    for node in soup.find_all(["strong", "b", "dt", "label", "li"]):
        label = node.get_text(" ", strip=True)
        if not re.search(r"\bMileage\s*:", label, re.I):
            continue
        if node.name == "li":
            nearby = label
        else:
            nearby = node.parent.get_text(" ", strip=True) if node.parent else label
        match = re.search(r"\bMileage\s*:\s*([\d,]+)\b", nearby, re.I)
        if match:
            return match.group(1).replace(",", "")
    return ""


def parse_vehicle(soup,url):
    if unavailable(soup): return None
    text=soup.get_text(" ",strip=True)
    vin=VIN.search(text)
    price=PRICE.search(text)
    year=YEAR.search(text)
    if not (vin and price and year): return None
    if vin.group() in EXCLUDED_VINS: return None
    # Do not publish suspicious prices; review these manually.
    if int(price.group(1).replace(",", "")) < 5000: return None
    heading=soup.find("h1")
    title=heading.get_text(" ",strip=True) if heading else ""
    if not title or not YEAR.search(title):
        title=text[max(0,year.start()-10):year.start()+110].strip()
    parts=title.split()
    yi=next((i for i,p in enumerate(parts) if YEAR.fullmatch(p)),None)
    make=parts[yi+1] if yi is not None and len(parts)>yi+1 else ""
    model=parts[yi+2] if yi is not None and len(parts)>yi+2 else ""
    if not make or not model: return None
    photos=[]
    for img in soup.select("img"):
        for key in ("data-src","src","data-original"):
            src=img.get(key,"")
            if "imagescdn.dealercarsearch.com/Media/5936/" in src and src.lower().split("?")[0].endswith((".jpg",".jpeg",".png",".webp")):
                photos.append(urljoin(BASE,src))
    if not photos: return None
    miles = labeled_mileage(soup)
    if not miles:
        return None
    return dict(vehicle_id=vin.group(),vin=vin.group(),title=title[:200],year=year.group(),make=make,model=model,trim=" ".join(parts[yi+3:])[:100] if yi is not None else "",price=price.group(1).replace(",","")+" USD",mileage=miles,url=url,image_url=photos[0],availability="in stock",description=title[:300])

def generate(output,min_count=10,max_pages=5,max_error_fraction=.15):
    s=requests.Session()
    urls=set()
    blocked=set()
    for page in range(1,max_pages+1):
        soup=fetch(s,URL+("?page="+str(page) if page>1 else ""))
        new=links(soup)
        blocked.update(url for url, status in listing_statuses(soup).items() if status == "unavailable")
        if not new: break
        before=len(urls);urls.update(new)
        if len(urls)==before: break
    if not urls: raise RuntimeError("No vehicle links; previous feed preserved")
    rows=[];errors=0
    LOG.info("Listing statuses: %s unavailable out of %s discovered URLs", len(blocked), len(urls))
    for url in sorted(urls - blocked):
        try:
            vehicle=parse_vehicle(fetch(s,url),url)
            if vehicle: rows.append(vehicle)
        except Exception as e:
            errors+=1;LOG.warning("%s: %s",url,e)
    if errors/len(urls)>max_error_fraction or len(rows)<min_count:
        raise RuntimeError(f"Unsafe feed: {len(rows)} vehicles from {len(urls)} links; {errors} errors. Previous feed preserved")
    output.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(dir=output.parent,prefix=".feed-",suffix=".csv")
    try:
        with os.fdopen(fd,"w",newline="",encoding="utf-8") as f:
            writer=csv.DictWriter(f,fieldnames=COLUMNS)
            writer.writeheader();writer.writerows(rows)
        os.replace(tmp,output)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    print(f"Wrote {len(rows)} vehicles to {output}")

if __name__=="__main__":
    logging.basicConfig(level=logging.INFO)
    p=argparse.ArgumentParser()
    p.add_argument("--output",type=Path,default=Path("public/vehicles.csv"))
    p.add_argument("--min-count",type=int,default=10)
    p.add_argument("--max-pages",type=int,default=5)
    args=p.parse_args()
    generate(args.output,args.min_count,args.max_pages)


def publish_meta():
    import io
    stage=Path("staging/vehicles.csv")
    generate(stage,min_count=35,max_pages=6,max_error_fraction=.10)
    with stage.open(newline="",encoding="utf-8") as f:
        incoming=list(csv.DictReader(f))
    dest=Path("meta-vehicles.csv")
    with dest.open(newline="",encoding="utf-8") as f:
        existing=list(csv.DictReader(f))
    if len(incoming)<max(35,int(len(existing)*.80)):
        raise RuntimeError("Large inventory decrease; existing public feed preserved")
    cols=["id","title","description","availability","condition","price","link","image_link","brand","manufacturer","model","year","mileage","vin"]
    result=[]
    for v in incoming:
        result.append(dict(id=v["vin"],title=v["title"],description=v["description"],
            availability="in stock",condition="used",price=v["price"],
            link=v["url"],image_link=v["image_url"],brand=v["make"],
            manufacturer=v["make"],model=v["model"],year=v["year"],
            mileage=v["mileage"],vin=v["vin"]))
    if len({x["id"] for x in result})!=len(result):
        raise RuntimeError("Duplicate VIN; feed preserved")
    with tempfile.NamedTemporaryFile("w",newline="",encoding="utf-8",dir=".",delete=False) as f:
        tmp=f.name
        writer=csv.DictWriter(f,fieldnames=cols)
        writer.writeheader()
        writer.writerows(result)
    os.replace(tmp,dest)
    print(f"Published {len(result)} verified-price vehicle rows")

if __name__=="__main__" and os.getenv("PUBLISH_META")=="1":
    publish_meta()
