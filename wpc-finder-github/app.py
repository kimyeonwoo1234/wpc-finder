"""현대모비스 WPC 헤드램프 품번 조회 (여러 차대번호 / 파일·사진 입력 지원)
계정 정보는 저장/로깅하지 않고 요청 처리 중에만 메모리에 존재한다.
"""
import asyncio, re, base64, io, os, sys
from typing import List
from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from playwright.async_api import async_playwright

LOGIN_URL = "https://www.mobis-as.com/wpc_login_new.do"
TARGETS = [
    "램프어셈블리-헤드,좌측", "램프어셈블리-헤드,우측",
    "서브어셈블리-헤드램프,좌측", "서브어셈블리-헤드램프,우측",
]
PART_RE = re.compile(r"\b[0-9A-Z]{5}-[0-9A-Z]{5}\b")
VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
MAX_VINS = 10
sem = asyncio.Semaphore(2)
app = FastAPI()
BASE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))

class Req(BaseModel):
    user_id: str
    password: str
    vins: List[str]
    maker: str = "auto"   # auto | hyundai | kia
    price_right: bool = False
    debug: bool = False

def norm(s: str) -> str:
    return re.sub(r"\s", "", s.replace("－", "-").replace("–", "-").replace("―", "-"))

# ---------- 차대번호 추출 (파일/사진) ----------
def _hamming(a, b):
    return sum(x != y for x, y in zip(a, b))

def find_vins(text: str, fuzzy: bool = False) -> List[str]:
    """텍스트에서 차대번호(17자리)를 찾는다.
    - 한글 라벨 등이 영문자로 오인식되어 앞에 붙어도, KM/KN/KL로 시작하는 위치부터 17자를 잡는다.
    - fuzzy=True(사진 OCR): 여러 번 읽은 결과 중 거의 같은데 덜 나온 것은 오인식으로 보고 합친다.
    """
    chunks = []
    for line in text.upper().splitlines():
        for chunk in re.split(r"[,\t;|]", line):
            c = re.sub(r"[^A-Z0-9]", "", chunk)
            c = c.replace("O", "0").replace("Q", "0").replace("I", "1")  # VIN엔 O,Q,I 없음
            if c:
                chunks.append(c)
    cands = [(c, None) for c in chunks]
    # 두 줄로 쪼개진 경우: 줄 경계에 걸친 창만 인정 (이중 집계 방지)
    cands += [(chunks[i] + chunks[i + 1], len(chunks[i])) for i in range(len(chunks) - 1)]
    counts = {}
    for c, bound in cands:
        wins = [i for i in range(len(c) - 16) if VIN_RE.fullmatch(c[i:i + 17])]
        if bound is not None:
            wins = [i for i in wins if i < bound < i + 17]
        good = [i for i in wins if c[i:i + 2] in ("KM", "KN", "KL")]
        joined = bound is not None
        pick = good if (good or joined) else wins[:1]
        last_end = 0
        for i in pick:
            if i >= last_end:
                v = c[i:i + 17]
                counts[v] = counts.get(v, 0) + 1
                last_end = i + 17
    vins = list(counts)
    if fuzzy:
        vins.sort(key=lambda v: -counts[v])
        kept = []
        for v in vins:
            if any(_hamming(v, k) <= 3 and counts[v] < counts[k] for k in kept):
                continue
            kept.append(v)
        vins = kept
    return vins

_ocr = None
def ocr_image(data: bytes) -> str:
    """RapidOCR(ONNX) - 별도 프로그램 설치 없이 동작. 확대/대비 보정 후 2회 시도."""
    global _ocr
    import numpy as np
    from PIL import Image, ImageOps
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR()
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    if img.width > 2400:
        img = img.resize((2400, int(img.height * 2400 / img.width)))
    elif img.width < 1200:
        img = img.resize((1200, int(img.height * 1200 / img.width)))
    lines = []
    for variant in (img, ImageOps.autocontrast(img.convert("L")).convert("RGB")):
        res, _ = _ocr(np.array(variant))
        lines += [r[1] for r in (res or [])]
    return "\n".join(lines)

@app.post("/api/extract")
async def extract(file: UploadFile = File(...)):
    data = await file.read()
    fuzzy = False
    name = (file.filename or "").lower()
    try:
        if name.endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp")):
            text = ocr_image(data); fuzzy = True
        elif name.endswith(".xlsx"):
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            text = "\n".join(",".join(str(c) for c in row if c is not None)
                             for ws in wb for row in ws.iter_rows(values_only=True))
        else:  # txt / csv
            try: text = data.decode("utf-8-sig")
            except UnicodeDecodeError: text = data.decode("cp949", errors="ignore")
    except Exception as e:
        raise HTTPException(400, f"파일을 읽지 못했습니다: {e}")
    vins = find_vins(text, fuzzy)[:MAX_VINS]
    if not vins:
        raise HTTPException(404, "차대번호(17자리)를 찾지 못했습니다. 사진이 흐리면 직접 입력해 주세요.")
    return {"vins": vins}

# ---------- WPC 자동 조회 ----------
async def settle(page):
    try: await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception: pass

PRICE_URL = "https://www.mobis-as.com/simple_search_part.do"
MONEY = re.compile(r"\d{1,3}(?:,\d{3})+|\d{4,}")

def detect_maker(vin, maker):
    if maker in ("hyundai", "kia"):
        return maker
    if vin.startswith("KN"): return "kia"
    if vin.startswith("KM"): return "hyundai"
    return None

async def read_price(pg):
    """결과표에서 '가격(부가세포함)' 열의 값을 읽는다."""
    for fr in pg.frames:
        try:
            ths = fr.locator("th", has_text="부가세")
            if await ths.count():
                th = ths.first
                idx = await th.evaluate("e => Array.prototype.indexOf.call(e.parentElement.children, e)")
                rows = th.locator("xpath=ancestor::table[1]").locator("tbody tr")
                for i in range(await rows.count()):
                    cells = await rows.nth(i).locator("td").all_inner_texts()
                    if len(cells) > idx and MONEY.search(cells[idx]):
                        return MONEY.search(cells[idx]).group() + "원"
                    for c in cells:
                        if re.search(r"\d,\d{3}", c):
                            return MONEY.search(c).group() + "원"
        except Exception:
            pass
    for fr in pg.frames:
        try:
            t = await fr.locator("body").inner_text()
            m = re.search(r"부가세\s*포함\)?\s*[\r\n]+\s*([\d,]{4,})", t)
            if m: return m.group(1) + "원"
        except Exception:
            pass
    return None

async def price_for(ctx, maker, part_no, shot, tag):
    pg = await ctx.new_page()
    try:
        await pg.goto(PRICE_URL, wait_until="domcontentloaded"); await settle(pg)
        await pg.get_by_text("부품번호로 검색", exact=True).first.click()
        await pg.get_by_text("현대" if maker == "hyundai" else "기아", exact=True).first.click()
        await asyncio.sleep(1)
        inp = pg.get_by_placeholder(re.compile("부품번호"))
        if await inp.count() == 0:
            inp = pg.locator("input[type=text]:visible")
            inp = inp.last if await inp.count() else inp
        await inp.first.fill(re.sub(r"[\s-]", "", part_no).upper())
        await pg.get_by_text("검색하기", exact=True).first.click()
        await settle(pg); await asyncio.sleep(2)
        await shot(pg, f"{tag}_price_{part_no}")
        return await read_price(pg) or "조회불가"
    except Exception as e:
        return f"오류: {str(e)[:40]}"
    finally:
        await pg.close()

async def dismiss_modals(page, rounds=4):
    """'커스터마이징 장착 차량' 등 안내창의 OK 버튼을 자동으로 누른다."""
    for _ in range(rounds):
        clicked = False
        for fr in page.frames:
            for loc in (fr.get_by_role("button", name=re.compile(r"^\s*OK\s*$", re.I)),
                        fr.locator("text=/^\\s*OK\\s*$/")):
                try:
                    if await loc.count() and await loc.first.is_visible():
                        await loc.first.click(timeout=3000)
                        clicked = True
                        await asyncio.sleep(1)
                        break
                except Exception:
                    pass
        if not clicked:
            break

async def lookup_one(ctx, page, vin, shot, maker="auto", price_right=False):
    # 개인정보 수정 → 차대번호 저장
    await page.goto(LOGIN_URL, wait_until="domcontentloaded"); await settle(page)
    await page.get_by_text("개인정보 수정").first.click(); await settle(page)
    await shot(page, f"{vin}_profile")
    vin_input = page.locator(
        "xpath=(//*[normalize-space(text())='차대번호']/following::input[not(@type='hidden')])[1]")
    await vin_input.fill(vin)
    await page.get_by_role("button", name="확인").last.click(); await settle(page)

    # WPC 접속하기 → 팝업 → 차량 선택 → 확인
    await page.goto(LOGIN_URL, wait_until="domcontentloaded"); await settle(page)
    btn = page.get_by_text("WPC 접속하기").first
    if await btn.count() == 0: btn = page.get_by_text("WPC").first
    async with ctx.expect_page(timeout=15000) as pi:
        await btn.click()
    pop = await pi.value; await settle(pop)
    await shot(pop, f"{vin}_popup")
    radio = pop.locator("input[type=radio]").first
    if await radio.count(): await radio.check()
    await pop.get_by_text("확인", exact=True).first.click()
    await asyncio.sleep(3)

    cat = None
    for _ in range(20):
        for pg in ctx.pages:
            try:
                if pg is not page and await pg.get_by_text("일렉트릭", exact=True).count():
                    cat = pg; break
            except Exception: pass
        if cat: break
        await asyncio.sleep(1)
    if not cat: raise RuntimeError("WPC 카탈로그 화면을 찾지 못했습니다(차대번호 확인).")
    try:
        await asyncio.sleep(2)
        await dismiss_modals(cat)
        await cat.get_by_text("일렉트릭", exact=True).first.click(); await settle(cat)
        await dismiss_modals(cat)
        hl = cat.get_by_text("헤드 램프", exact=True)
        if await hl.count() == 0:
            hl = cat.get_by_text("헤드 램프")
        await hl.first.click(); await settle(cat)
        await dismiss_modals(cat)
        await asyncio.sleep(2)
        await dismiss_modals(cat)
        await shot(cat, f"{vin}_headlamp")
        found = {}
        for fr in cat.frames:
            try:
                trs = await fr.locator("tr, [role=row]").all()
            except Exception:
                continue
            for tr in trs:
                try:
                    cells = [c.strip() for c in await tr.locator(
                        "td, th, [role=cell], [role=gridcell]").all_inner_texts()]
                except Exception:
                    continue
                for t in TARGETS:
                    name_cell = next((c for c in cells if t in norm(c)), None)
                    if not name_cell:
                        continue
                    for c in cells:
                        k = re.sub(r"[\s-]", "", c).upper()
                        if c is not name_cell and re.fullmatch(r"[0-9A-Z]{9,13}", k) and re.search(r"\d", k):
                            found[(t, k)] = {"name": t, "part_no": c.strip()}
                            break
    finally:
        for pg in list(ctx.pages):  # 다음 차량을 위해 부가 창 정리
            if pg is not page:
                try: await pg.close()
                except Exception: pass
    parts = list(found.values())
    mk = detect_maker(vin, maker)
    cache = {}
    for p in parts:
        want = ("좌측" in p["name"]) or price_right
        if not want:
            p["price"] = "-"
        elif not mk:
            p["price"] = "제조사 선택 필요"
        else:
            if p["part_no"] not in cache:
                cache[p["part_no"]] = await price_for(ctx, mk, p["part_no"], shot, vin)
            p["price"] = cache[p["part_no"]]
    return parts

async def run(req: Req):
    shots, results = [], []
    async with async_playwright() as p:
        try:  # 설치된 크롬을 우선 사용 (exe 배포용), 없으면 번들 chromium
            browser = await p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = await browser.new_context(viewport={"width": 1400, "height": 900})
        ctx.on("dialog", lambda d: asyncio.ensure_future(d.accept()))
        page = await ctx.new_page()

        async def shot(pg, name):
            if req.debug:
                shots.append({"name": name, "png": base64.b64encode(await pg.screenshot()).decode()})
        try:
            await page.goto(LOGIN_URL, wait_until="domcontentloaded")
            await page.get_by_placeholder("아이디").fill(req.user_id)
            await page.get_by_placeholder("비밀번호").fill(req.password)
            await page.get_by_role("button", name="로그인").click(); await settle(page)
            if await page.get_by_placeholder("비밀번호").count():
                raise RuntimeError("로그인 실패: 아이디/비밀번호를 확인하세요.")
            for vin in req.vins:  # 로그인은 한 번만, 차량별로 반복
                try:
                    results.append({"vin": vin, "parts": await lookup_one(ctx, page, vin, shot, req.maker, req.price_right), "error": None})
                except Exception as e:
                    results.append({"vin": vin, "parts": [], "error": str(e)})
            return {"results": results, "screenshots": shots}
        finally:
            await browser.close()

@app.post("/api/search")
async def search(req: Req):
    vins = [v.strip().upper() for v in req.vins if v.strip()]
    bad = [v for v in vins if not VIN_RE.fullmatch(v)]
    if not (req.user_id and req.password and vins):
        raise HTTPException(400, "아이디/비밀번호/차대번호를 입력하세요.")
    if bad: raise HTTPException(400, f"차대번호 형식 오류(17자리, I/O/Q 제외): {', '.join(bad)}")
    if len(vins) > MAX_VINS: raise HTTPException(400, f"한 번에 최대 {MAX_VINS}대까지 가능합니다.")
    req.vins = list(dict.fromkeys(vins))
    async with sem:
        try: return await asyncio.wait_for(run(req), timeout=120 * len(req.vins))
        except asyncio.TimeoutError: raise HTTPException(504, "시간 초과")
        except Exception as e: raise HTTPException(500, str(e))

app.mount("/static", StaticFiles(directory=os.path.join(BASE, "static")), name="static")
@app.get("/")
def index(): return FileResponse(os.path.join(BASE, "static", "index.html"))
