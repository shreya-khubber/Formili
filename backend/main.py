from fastapi import FastAPI, Depends, HTTPException, Header, Request, BackgroundTasks, UploadFile, File, Form
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from datetime import datetime, timedelta
import os, uuid, json, stripe, io
from collections import defaultdict

try:
    import PyPDF2
except ImportError:
    PyPDF2 = None

try:
    from bs4 import BeautifulSoup
    import requests as http_requests
except ImportError:
    BeautifulSoup = None
    http_requests = None
from dotenv import load_dotenv
from passlib.context import CryptContext
from jose import jwt, JWTError
from pydantic import BaseModel, EmailStr
from typing import Optional, List
from database import engine, get_db, Base
from models import Company, BrandKit, User, ViolationLog, WaitlistEntry
from enforcer import enforce, compile_system_prompt

load_dotenv()

Base.metadata.create_all(bind=engine)

# ── SQLite column migrations ───────────────────────────────────
from sqlalchemy import text as _sql_text
with engine.connect() as _mc:
    for _stmt in [
        "ALTER TABLE users ADD COLUMN onboarding_complete BOOLEAN DEFAULT 0",
        (
            "CREATE TABLE IF NOT EXISTS moodboard_sessions ("
            "id TEXT PRIMARY KEY, company_id TEXT NOT NULL, "
            "created_at TEXT, business_description TEXT DEFAULT '', "
            "customer_type TEXT DEFAULT '', feelings TEXT DEFAULT '[]', "
            "admired_brands TEXT DEFAULT '', result_count INTEGER DEFAULT 0)"
        ),
    ]:
        try:
            _mc.execute(_sql_text(_stmt)); _mc.commit()
        except Exception:
            pass  # column already exists

app = FastAPI(title="Brand Voice Enforcer API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Force browsers to never cache HTML pages — prevents stale sidebar/JS issues
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response as StarletteResponse

class NoCacheHTMLMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.endswith('.html') or path == '/' or not '.' in path.split('/')[-1]:
            response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate'
            response.headers['Pragma'] = 'no-cache'
        return response

app.add_middleware(NoCacheHTMLMiddleware)

@app.exception_handler(Exception)
async def debug_exception_handler(request: Request, exc: Exception):
    # For SQLAlchemy errors, show the underlying DB error (not the long SQL)
    orig = getattr(exc, "orig", None)
    short = str(orig) if orig else str(exc)[:400]
    return JSONResponse(status_code=500, content={
        "detail": short,
        "type": type(exc).__name__,
    })

stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
JWT_SECRET = os.getenv("JWT_SECRET", "change-this-secret")
pwd_context = CryptContext(schemes=["pbkdf2_sha256"], deprecated="auto")

# ─── Auth Helpers ───────────────────────────────────────────────

def hash_password(password: str) -> str:
    return pwd_context.hash(password)

def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)

def create_token(user_id: str, company_id: str, role: str) -> str:
    return jwt.encode(
        {"sub": user_id, "company_id": company_id, "role": role, "exp": datetime.utcnow() + timedelta(days=30)},
        JWT_SECRET, algorithm="HS256"
    )

def get_current_user(authorization: str = Header(None), db: Session = Depends(get_db)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Not authenticated")
    token = authorization.split(" ")[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        user = db.query(User).filter(User.id == payload["sub"]).first()
        if not user:
            raise HTTPException(401, "User not found")
        return user
    except JWTError:
        raise HTTPException(401, "Invalid token")

def get_admin_user(current_user: User = Depends(get_current_user)):
    if current_user.role != "admin":
        raise HTTPException(403, "Admin access required")
    return current_user

def get_company_by_api_key(x_api_key: str = Header(None), db: Session = Depends(get_db)):
    if not x_api_key:
        raise HTTPException(401, "API key required. Pass X-API-Key header.")
    company = db.query(Company).filter(Company.api_key == x_api_key).first()
    if not company:
        raise HTTPException(401, "Invalid API key")
    # Check plan is active
    if company.plan == "trial" and company.trial_ends_at and company.trial_ends_at < datetime.utcnow():
        raise HTTPException(402, "Trial expired. Please subscribe at app.brandvoiceenforcer.com")
    return company

# ─── Pydantic Schemas ────────────────────────────────────────────

class SignupRequest(BaseModel):
    company_name: str
    email: EmailStr
    password: str

class LoginRequest(BaseModel):
    email: EmailStr
    password: str

class BrandKitUpdate(BaseModel):
    name: Optional[str] = None
    tone_formal: Optional[int] = None
    tone_bold: Optional[int] = None
    tone_concise: Optional[int] = None
    banned_words: Optional[List[str]] = None
    preferred_alternatives: Optional[dict] = None
    company_name_usage: Optional[str] = None
    customer_term: Optional[str] = None
    oxford_comma: Optional[bool] = None
    british_english: Optional[bool] = None
    emoji_policy: Optional[str] = None
    exclamation_policy: Optional[str] = None
    reading_level: Optional[str] = None
    active_voice: Optional[bool] = None
    primary_color: Optional[str] = None
    secondary_color: Optional[str] = None
    accent_color: Optional[str] = None
    approved_fonts: Optional[List[str]] = None
    logo_rules: Optional[str] = None
    chart_colors: Optional[List[str]] = None
    banned_legal_phrases: Optional[List[str]] = None
    required_disclaimers: Optional[dict] = None
    custom_rules: Optional[str] = None
    brand_foundation: Optional[dict] = None
    voice_tone_ext: Optional[dict] = None
    terminology_ext: Optional[dict] = None
    logo_system: Optional[dict] = None
    extended_colours: Optional[dict] = None
    typography_extended: Optional[dict] = None
    imagery: Optional[dict] = None
    illustration: Optional[dict] = None
    graphic_elements: Optional[dict] = None
    layout_spacing: Optional[dict] = None
    ui_components: Optional[dict] = None
    motion: Optional[dict] = None
    video: Optional[dict] = None
    print_stationery: Optional[dict] = None
    social_media_kit: Optional[dict] = None
    cobranding: Optional[dict] = None
    custom_sections: Optional[list] = None

class EnforceRequest(BaseModel):
    text: str
    context: Optional[str] = "general"
    mode: Optional[str] = "both"  # flag_only | rewrite | both
    brand_kit_id: Optional[str] = None  # if not provided, uses active kit

class InviteUserRequest(BaseModel):
    email: EmailStr
    role: Optional[str] = "member"

class LearnedRule(BaseModel):
    rule: str
    category: str  # tone | terminology | formatting | legal | general
    confidence: float  # 0.0–1.0

class SaveLearnedRulesRequest(BaseModel):
    rules: List[LearnedRule]
    kit_id: Optional[str] = None

class WaitlistRequest(BaseModel):
    email: EmailStr
    company_name: Optional[str] = ""
    user_type: Optional[str] = ""
    brand_challenge: Optional[str] = ""

# ─── Rate Limiting (in-memory, per IP) ───────────────────────────
_ip_submit_cache: dict = defaultdict(list)

def check_rate_limit(ip: str, max_req: int = 3, window_hours: int = 1) -> bool:
    now = datetime.utcnow()
    cutoff = now - timedelta(hours=window_hours)
    _ip_submit_cache[ip] = [t for t in _ip_submit_cache[ip] if t > cutoff]
    if len(_ip_submit_cache[ip]) >= max_req:
        return False
    _ip_submit_cache[ip].append(now)
    return True

# ─── Auth Routes ─────────────────────────────────────────────────

@app.post("/auth/signup")
def signup(req: SignupRequest, db: Session = Depends(get_db)):
    if db.query(User).filter(User.email == req.email).first():
        raise HTTPException(400, "Email already registered")

    slug = req.company_name.lower().replace(" ", "-").replace("'", "")[:30]
    # ensure slug is unique
    base_slug = slug
    i = 1
    while db.query(Company).filter(Company.slug == slug).first():
        slug = f"{base_slug}-{i}"
        i += 1

    company = Company(
        name=req.company_name,
        slug=slug,
        api_key=f"bve_{uuid.uuid4().hex}",
        plan="trial",
        trial_ends_at=datetime.utcnow() + timedelta(days=14)
    )
    db.add(company)
    db.flush()

    # Create default brand kit
    kit = BrandKit(company_id=company.id, name="Default")
    kit.compiled_prompt = compile_system_prompt(kit)
    kit.compiled_at = datetime.utcnow()
    db.add(kit)

    user = User(
        company_id=company.id,
        email=req.email,
        hashed_password=hash_password(req.password),
        role="admin"
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token = create_token(user.id, company.id, user.role)
    return {
        "token": token,
        "company": {"id": company.id, "name": company.name, "api_key": company.api_key, "plan": company.plan},
        "user": {"id": user.id, "email": user.email, "role": user.role, "onboarding_complete": False}
    }

@app.post("/auth/login")
def login(req: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == req.email).first()
    if not user or not verify_password(req.password, user.hashed_password):
        raise HTTPException(401, "Invalid email or password")

    token = create_token(user.id, user.company_id, user.role)
    company = db.query(Company).filter(Company.id == user.company_id).first()
    return {
        "token": token,
        "company": {"id": company.id, "name": company.name, "api_key": company.api_key, "plan": company.plan},
        "user": {"id": user.id, "email": user.email, "role": user.role,
                 "onboarding_complete": bool(user.onboarding_complete)}
    }

@app.get("/auth/me")
def me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    company = db.query(Company).filter(Company.id == current_user.company_id).first()
    return {
        "user": {"id": current_user.id, "email": current_user.email, "role": current_user.role,
                 "onboarding_complete": bool(current_user.onboarding_complete)},
        "company": {"id": company.id, "name": company.name, "api_key": company.api_key, "plan": company.plan}
    }

@app.post("/user/complete-onboarding")
def complete_onboarding(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    current_user.onboarding_complete = True
    db.commit()
    return {"ok": True}

# ─── Waitlist Route ───────────────────────────────────────────

@app.post("/waitlist")
def join_waitlist(req: WaitlistRequest, request: Request, db: Session = Depends(get_db)):
    ip = request.client.host if request.client else "unknown"
    if not check_rate_limit(ip):
        raise HTTPException(429, "Too many requests. Please try again later.")
    existing = db.query(WaitlistEntry).filter(WaitlistEntry.email == req.email).first()
    if existing:
        return {"success": True}  # silent duplicate — show confirmation anyway
    entry = WaitlistEntry(
        email=req.email,
        company_name=req.company_name or "",
        user_type=req.user_type or "",
        brand_challenge=req.brand_challenge or "",
        ip_address=ip,
    )
    db.add(entry)
    db.commit()
    return {"success": True}

# ─── Brand Kit Routes ─────────────────────────────────────────

@app.get("/brand-kit")
def get_brand_kits(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    kits = db.query(BrandKit).filter(BrandKit.company_id == current_user.company_id).all()
    return kits

@app.get("/brand-kit/{kit_id}")
def get_brand_kit(kit_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    kit = db.query(BrandKit).filter(BrandKit.id == kit_id, BrandKit.company_id == current_user.company_id).first()
    if not kit:
        raise HTTPException(404, "Brand kit not found")
    return kit

@app.put("/brand-kit/{kit_id}")
def update_brand_kit(kit_id: str, req: BrandKitUpdate, current_user: User = Depends(get_admin_user), db: Session = Depends(get_db)):
    kit = db.query(BrandKit).filter(BrandKit.id == kit_id, BrandKit.company_id == current_user.company_id).first()
    if not kit:
        raise HTTPException(404, "Brand kit not found")

    update_data = req.dict(exclude_unset=True)
    for key, value in update_data.items():
        setattr(kit, key, value)

    # Recompile system prompt
    kit.compiled_prompt = compile_system_prompt(kit)
    kit.compiled_at = datetime.utcnow()
    kit.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(kit)
    return kit

@app.post("/brand-kit")
def create_brand_kit(req: BrandKitUpdate, current_user: User = Depends(get_admin_user), db: Session = Depends(get_db)):
    company = db.query(Company).filter(Company.id == current_user.company_id).first()
    if company.plan == "starter" and db.query(BrandKit).filter(BrandKit.company_id == company.id).count() >= 1:
        raise HTTPException(402, "Upgrade to Growth plan for multiple brand kits")

    kit = BrandKit(company_id=current_user.company_id)
    update_data = req.dict(exclude_unset=True)
    for key, value in update_data.items():
        setattr(kit, key, value)
    kit.compiled_prompt = compile_system_prompt(kit)
    kit.compiled_at = datetime.utcnow()
    db.add(kit)
    db.commit()
    db.refresh(kit)
    return kit

# ─── Learn From Samples ───────────────────────────────────────

def _extract_text_from_file(filename: str, content: bytes) -> str:
    """Extracts plain text from PDF, DOCX, or TXT file bytes."""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    if ext == "pdf":
        if PyPDF2 is None:
            return "[PDF extraction unavailable — install pypdf2]"
        try:
            reader = PyPDF2.PdfReader(io.BytesIO(content))
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception as e:
            return f"[PDF parse error: {e}]"

    if ext in ("docx", "doc"):
        try:
            import zipfile, xml.etree.ElementTree as ET
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                with z.open("word/document.xml") as f:
                    root = ET.parse(f).getroot()
                    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                    return "\n".join(t.text or "" for t in root.findall(".//w:t", ns))
        except Exception as e:
            return f"[DOCX parse error: {e}]"

    # TXT, EML, or unknown — decode as UTF-8
    try:
        return content.decode("utf-8", errors="replace")
    except Exception:
        return "[Could not decode file]"


def _extract_text_from_url(url: str) -> str:
    """Scrapes visible text from a URL using requests + BeautifulSoup."""
    if http_requests is None or BeautifulSoup is None:
        return "[URL scraping unavailable — install requests and beautifulsoup4]"
    try:
        resp = http_requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        return soup.get_text(separator="\n", strip=True)[:8000]
    except Exception as e:
        return f"[URL fetch error: {e}]"


# ─── Import source helpers ─────────────────────────────────────

def _extract_from_pptx(content: bytes) -> str:
    """Extract colour theme and fonts from a PPTX file."""
    try:
        from pptx import Presentation
        from pptx.util import Pt
        import zipfile, xml.etree.ElementTree as ET

        prs = Presentation(io.BytesIO(content))
        lines = []

        # Try to get theme colours from the XML directly
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                theme_path = "ppt/theme/theme1.xml"
                if theme_path in z.namelist():
                    root = ET.fromstring(z.read(theme_path))
                    ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
                    clr_scheme = root.find(".//a:clrScheme", ns)
                    if clr_scheme is not None:
                        for child in clr_scheme:
                            tag = child.tag.split("}")[-1]
                            srgb = child.find("a:srgbClr", ns)
                            if srgb is not None:
                                lines.append(f"THEME_COLOR {tag}: #{srgb.get('val', '')}")
                    # Font scheme
                    font_scheme = root.find(".//a:fontScheme", ns)
                    if font_scheme is not None:
                        major = font_scheme.find(".//a:majorFont/a:latin", ns)
                        minor = font_scheme.find(".//a:minorFont/a:latin", ns)
                        if major is not None: lines.append(f"HEADING_FONT: {major.get('typeface','')}")
                        if minor is not None: lines.append(f"BODY_FONT: {minor.get('typeface','')}")
        except Exception:
            pass

        # Extract text from slides for voice analysis
        slide_texts = []
        for slide in list(prs.slides)[:5]:
            for shape in slide.shapes:
                if shape.has_text_frame:
                    for para in shape.text_frame.paragraphs:
                        t = "".join(r.text for r in para.runs).strip()
                        if t: slide_texts.append(t)
        if slide_texts:
            lines.append("SLIDE_TEXT:\n" + "\n".join(slide_texts[:30]))

        return "\n".join(lines) if lines else "[PPTX: no content extracted]"
    except ImportError:
        return "[PPTX extraction requires python-pptx — not installed]"
    except Exception as e:
        return f"[PPTX parse error: {e}]"


def _extract_from_zip(content: bytes) -> str:
    """Extract brand assets from a ZIP file and return a description."""
    import zipfile as _zf
    lines = []
    try:
        with _zf.ZipFile(io.BytesIO(content)) as z:
            names = z.namelist()
            images, fonts, pdfs, others = [], [], [], []
            for name in names:
                lower = name.lower()
                if lower.endswith((".png", ".jpg", ".jpeg", ".svg", ".ai", ".eps")):
                    images.append(name)
                elif lower.endswith((".ttf", ".otf", ".woff", ".woff2")):
                    fonts.append(name)
                elif lower.endswith(".pdf"):
                    pdfs.append(name)
                else:
                    others.append(name)

            if images:
                logo_hints = [n for n in images if any(k in n.lower() for k in ("logo","icon","mark","symbol"))]
                lines.append(f"ZIP_IMAGES ({len(images)} total):")
                for n in logo_hints[:5]: lines.append(f"  LOGO_CANDIDATE: {n}")
                for n in [x for x in images if x not in logo_hints][:5]: lines.append(f"  IMAGE: {n}")
            if fonts:
                lines.append(f"ZIP_FONTS ({len(fonts)} total):")
                for n in fonts[:10]: lines.append(f"  FONT_FILE: {n}")
            if pdfs:
                # Extract text from first PDF found
                for pdf_name in pdfs[:1]:
                    pdf_bytes = z.read(pdf_name)
                    extracted = _extract_text_from_file(pdf_name, pdf_bytes)
                    lines.append(f"PDF_IN_ZIP ({pdf_name}):\n{extracted[:3000]}")
    except Exception as e:
        return f"[ZIP parse error: {e}]"
    return "\n".join(lines) if lines else "[ZIP: empty or unreadable]"


def _extract_from_email_sig(html: str) -> str:
    """Extract brand info from email signature HTML."""
    import re
    lines = ["EMAIL_SIGNATURE_ANALYSIS:"]
    if BeautifulSoup:
        soup = BeautifulSoup(html, "html.parser")
        # Colours from inline styles
        colours = set()
        for tag in soup.find_all(style=True):
            for match in re.findall(r'color\s*:\s*(#[0-9a-fA-F]{3,6}|rgb\([^)]+\))', tag.get("style", "")):
                colours.add(match)
        if colours:
            lines.append(f"COLOURS_FOUND: {', '.join(list(colours)[:8])}")
        # Fonts
        fonts = set()
        for tag in soup.find_all(style=True):
            for match in re.findall(r'font-family\s*:\s*([^;}"\']+)', tag.get("style", "")):
                fonts.add(match.strip().split(",")[0].strip('"\''))
        if fonts:
            lines.append(f"FONTS_FOUND: {', '.join(list(fonts)[:5])}")
        # Images (potential logos)
        imgs = [i.get("src","") for i in soup.find_all("img") if i.get("src","").startswith("http")]
        if imgs:
            lines.append(f"LOGO_URLS: {imgs[0]}")
        # Visible text
        text = soup.get_text(separator=" ", strip=True)
        lines.append(f"SIGNATURE_TEXT: {text[:500]}")
    else:
        # Fallback: regex
        lines.append(f"RAW_HTML: {html[:1000]}")
    return "\n".join(lines)


def _extract_favicon_colours(domain: str) -> str:
    """Fetch favicon and return dominant colour info."""
    if http_requests is None:
        return "[Favicon extraction requires requests library]"
    import re
    colours = []
    try:
        if not domain.startswith("http"):
            domain = "https://" + domain
        # First try /favicon.ico
        favicon_url = domain.rstrip("/") + "/favicon.ico"
        resp = http_requests.get(favicon_url, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code != 200:
            # Try parsing homepage for favicon link
            home = http_requests.get(domain, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
            if BeautifulSoup:
                soup = BeautifulSoup(home.text, "html.parser")
                icon_link = soup.find("link", rel=lambda r: r and "icon" in " ".join(r).lower())
                if icon_link and icon_link.get("href"):
                    href = icon_link["href"]
                    if not href.startswith("http"):
                        href = domain.rstrip("/") + "/" + href.lstrip("/")
                    resp = http_requests.get(href, timeout=8, headers={"User-Agent": "Mozilla/5.0"})

        # Try PIL for colour extraction
        try:
            from PIL import Image
            import struct
            img = Image.open(io.BytesIO(resp.content)).convert("RGB")
            img = img.resize((50, 50))
            pixels = list(img.getdata())
            # Simple most-common-colour heuristic
            from collections import Counter
            # Quantize to reduce noise
            quantized = [((r // 32) * 32, (g // 32) * 32, (b // 32) * 32) for r, g, b in pixels]
            common = Counter(quantized).most_common(5)
            colours = ["#%02x%02x%02x" % c[0] for c in common if max(c[0]) > 20]  # skip near-black/white
        except Exception:
            pass
    except Exception as e:
        return f"[Favicon fetch error: {e}]"

    if colours:
        return f"FAVICON_COLOURS: {', '.join(colours[:5])}"
    return "[Favicon: could not extract colours]"


def _extract_from_website_enhanced(url: str) -> str:
    """Enhanced website extraction: CSS colours, fonts, og:image, and voice copy."""
    import re
    if http_requests is None or BeautifulSoup is None:
        return _extract_text_from_url(url)
    lines = [f"WEBSITE: {url}"]
    try:
        resp = http_requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        # CSS colours
        css_text = ""
        for tag in soup.find_all("style"):
            css_text += tag.string or ""
        colours = set(re.findall(r'#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b', css_text))
        colours.update(re.findall(r'--[\w-]+:\s*(#[0-9a-fA-F]{6}|#[0-9a-fA-F]{3})', css_text))
        if colours:
            lines.append(f"CSS_COLOURS: {', '.join(['#'+c if not c.startswith('#') else c for c in list(colours)[:12]])}")

        # Fonts
        fonts = set(re.findall(r"font-family\s*:\s*([^;{}\"']+)", css_text))
        gfonts = re.findall(r'fonts\.googleapis\.com/css[^\"]+family=([^\"&]+)', resp.text)
        if fonts or gfonts:
            font_list = list(fonts)[:3] + [g.replace("+", " ") for g in gfonts[:3]]
            lines.append(f"FONTS: {', '.join(font_list[:5])}")

        # OG image (potential logo)
        og_img = soup.find("meta", property="og:image")
        if og_img and og_img.get("content"):
            lines.append(f"OG_IMAGE: {og_img['content']}")

        # OG title / description for brand voice
        og_title = soup.find("meta", property="og:title")
        og_desc = soup.find("meta", property="og:description")
        if og_title: lines.append(f"OG_TITLE: {og_title.get('content','')}")
        if og_desc: lines.append(f"OG_DESC: {og_desc.get('content','')}")

        # Main copy for voice analysis
        for tag in soup(["script","style","nav","footer","header"]):
            tag.decompose()
        copy = soup.get_text(separator=" ", strip=True)[:3000]
        lines.append(f"PAGE_COPY:\n{copy}")

    except Exception as e:
        lines.append(f"[Fetch error: {e}]")
    return "\n".join(lines)


@app.post("/brand-kit/learn-from-samples")
async def learn_from_samples(
    files: List[UploadFile] = File(default=[]),
    url: Optional[str] = Form(default=None),
    email_sig_html: Optional[str] = Form(default=None),
    favicon_domain: Optional[str] = Form(default=None),
    source: Optional[str] = Form(default="docs"),
    has_moodboard: Optional[str] = Form(default="false"),
    current_user: User = Depends(get_admin_user),
    db: Session = Depends(get_db)
):
    """
    Accepts brand content from multiple sources (files, URLs, email sig, favicon domain).
    Returns structured brand rules + field proposals for the admin to review.
    Source types: docs | website | pptx | zip | email_sig | favicon | notion | figma_mock
    """
    import requests as _req

    texts = []

    for f in files:
        content = await f.read()
        fname = f.filename or ""
        ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
        if ext == "pptx":
            extracted = _extract_from_pptx(content)
        elif ext == "zip":
            extracted = _extract_from_zip(content)
        else:
            extracted = _extract_text_from_file(fname, content)
        if extracted.strip():
            texts.append(f"--- FILE ({source}): {fname} ---\n{extracted[:5000]}")

    if url and url.strip():
        if source == "website":
            extracted = _extract_from_website_enhanced(url.strip())
        else:
            extracted = _extract_text_from_url(url.strip())
        if extracted.strip():
            texts.append(f"--- URL ({source}): {url.strip()} ---\n{extracted[:5000]}")

    if email_sig_html and email_sig_html.strip():
        extracted = _extract_from_email_sig(email_sig_html.strip())
        texts.append(f"--- EMAIL SIGNATURE ---\n{extracted}")

    if favicon_domain and favicon_domain.strip():
        extracted = _extract_favicon_colours(favicon_domain.strip())
        texts.append(f"--- FAVICON ({favicon_domain.strip()}) ---\n{extracted}")

    if source == "figma_mock":
        texts.append("--- FIGMA (mock) ---\nFIGMA_COLOURS: #1A1A2E, #16213E, #0F3460, #E94560\nFIGMA_FONTS: Inter, Inter Bold\nFIGMA_LOGO: Logo component found (mock)")

    if not texts:
        raise HTTPException(400, "No readable content found in the provided sources.")

    combined_text = "\n\n".join(texts)[:14000]

    analysis_prompt = f"""You are a brand voice analyst. I'm giving you brand documents/assets from a company.

Your job is to return two things:

1. A JSON array of "rules" — specific, actionable brand voice rules for checking employee writing.
Each rule: {{"rule": "...", "category": "tone|terminology|formatting|legal|general", "confidence": 0.0-1.0, "source_hint": "..."}}
Extract 5–20 rules, confidence >= 0.4.

2. A JSON array of "field_proposals" — values to populate the brand kit fields.
Each proposal: {{"field_id": "...", "section": "...", "field_label": "...", "proposed_value": "...", "confidence": 0.0-1.0, "source": "..."}}

Valid field_ids and their sections:
- brand_mission (Foundation), brand_vision (Foundation), brand_promise (Foundation), brand_positioning (Foundation)
- tone_formal (Voice & Tone) — integer 0-100 (0=casual, 100=formal)
- tone_bold (Voice & Tone) — integer 0-100
- tone_concise (Voice & Tone) — integer 0-100
- brand_personality (Voice & Tone) — comma-separated adjectives
- company_name_usage (Terminology)
- customer_term (Terminology) — one of: customers|clients|users|members
- primary_color (Colours) — hex code
- secondary_color (Colours) — hex code
- accent_color (Colours) — hex code
- type_primary (Typography) — font name
- type_heading_case (Typography) — Title Case|ALL CAPS|Sentence case
- imagery_style (Imagery) — description

Return valid JSON in this exact format:
{{"rules": [...], "field_proposals": [...]}}

BRAND CONTENT:
{combined_text}
"""

    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if not api_key or api_key.startswith("sk-ant-..."):
        # Mock response for dev — varies by source type
        mock_field_proposals = [
            {"field_id": "brand_mission", "section": "Foundation", "field_label": "Brand Mission", "proposed_value": "To make brand communication effortless and consistent for every team, everywhere.", "confidence": 0.88, "source": source or "docs"},
            {"field_id": "tone_formal", "section": "Voice & Tone", "field_label": "Formality", "proposed_value": "65", "confidence": 0.75, "source": source or "docs"},
            {"field_id": "tone_bold", "section": "Voice & Tone", "field_label": "Boldness", "proposed_value": "70", "confidence": 0.72, "source": source or "docs"},
            {"field_id": "brand_personality", "section": "Voice & Tone", "field_label": "Brand Personality", "proposed_value": "Confident, clear, approachable, innovative", "confidence": 0.82, "source": source or "docs"},
            {"field_id": "customer_term", "section": "Terminology", "field_label": "Customer Term", "proposed_value": "clients", "confidence": 0.91, "source": source or "docs"},
            {"field_id": "company_name_usage", "section": "Terminology", "field_label": "Company Name Usage", "proposed_value": "Always use 'Formili' — never abbreviate or lowercase", "confidence": 0.95, "source": source or "docs"},
            {"field_id": "type_primary", "section": "Typography", "field_label": "Primary Font", "proposed_value": "DM Sans", "confidence": 0.89, "source": source or "docs"},
        ]
        if source in ("website", "favicon"):
            mock_field_proposals += [
                {"field_id": "primary_color", "section": "Colours", "field_label": "Primary Colour", "proposed_value": "#0066FF", "confidence": 0.83, "source": source},
                {"field_id": "secondary_color", "section": "Colours", "field_label": "Secondary Colour", "proposed_value": "#1A1A2E", "confidence": 0.76, "source": source},
            ]
        if source == "pptx":
            mock_field_proposals += [
                {"field_id": "primary_color", "section": "Colours", "field_label": "Primary Colour (from PPTX theme)", "proposed_value": "#003366", "confidence": 0.92, "source": "PPTX theme"},
                {"field_id": "type_primary", "section": "Typography", "field_label": "Heading Font (from PPTX)", "proposed_value": "Calibri", "confidence": 0.88, "source": "PPTX fontScheme"},
            ]
        return {
            "rules": [
                {"rule": "Use conversational but professional tone in all communications", "category": "tone", "confidence": 0.9, "source_hint": "Brand guidelines document"},
                {"rule": "Always refer to the product by its full name on first mention", "category": "terminology", "confidence": 0.85, "source_hint": "Style guide"},
                {"rule": "Avoid passive voice — write active, direct sentences", "category": "tone", "confidence": 0.8, "source_hint": "Writing guidelines"},
                {"rule": "Use Oxford comma in all lists", "category": "formatting", "confidence": 0.75, "source_hint": "Grammar guidelines"},
                {"rule": "Never use jargon without defining it first", "category": "general", "confidence": 0.7, "source_hint": "Brand voice doc"},
            ],
            "field_proposals": mock_field_proposals,
            "mock": True,
        }

    resp = _req.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": "claude-sonnet-4-6",
            "max_tokens": 4000,
            "messages": [{"role": "user", "content": analysis_prompt}],
        },
        timeout=60,
    )
    resp.raise_for_status()
    raw = resp.json()["content"][0]["text"].strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]

    result = json.loads(raw)
    return {
        "rules": result.get("rules", []),
        "field_proposals": result.get("field_proposals", []),
        "mock": False,
    }


@app.post("/brand-kit/save-learned-rules")
def save_learned_rules(
    req: SaveLearnedRulesRequest,
    current_user: User = Depends(get_admin_user),
    db: Session = Depends(get_db)
):
    """Saves accepted learned rules to the brand kit and recompiles the system prompt."""
    kit_query = db.query(BrandKit).filter(BrandKit.company_id == current_user.company_id)
    if req.kit_id:
        kit = kit_query.filter(BrandKit.id == req.kit_id).first()
    else:
        kit = kit_query.filter(BrandKit.is_active == True).first()

    if not kit:
        raise HTTPException(404, "No active brand kit found")

    kit.learned_custom_rules = [r.dict() for r in req.rules]
    kit.compiled_prompt = compile_system_prompt(kit)
    kit.compiled_at = datetime.utcnow()
    kit.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(kit)
    return {"ok": True, "rule_count": len(req.rules)}


# ─── Import Routes ────────────────────────────────────────────

# ── Pydantic models for import requests ──
class ImportWebsiteRequest(BaseModel):
    url: str

class ImportFaviconRequest(BaseModel):
    domain: str

class ImportEmailSigRequest(BaseModel):
    html: str

class ImportNotionRequest(BaseModel):
    url: str

class ImportFigmaExtractRequest(BaseModel):
    token: str
    file_key: str

class ImportApplyField(BaseModel):
    field_id: str
    proposed_value: str
    source: Optional[str] = ""

class ImportApplyRequest(BaseModel):
    kit_id: Optional[str] = None
    fields: List[ImportApplyField]
    rules: Optional[List[dict]] = []

# ── Moodboard helpers ──────────────────────────────────────────

def _extract_dominant_colours(image_bytes: bytes, n: int = 5) -> list:
    """Extract dominant non-white/non-black colours from an image."""
    try:
        from PIL import Image
        import io as _io
        img = Image.open(_io.BytesIO(image_bytes)).convert("RGB")
        img = img.resize((100, 100))
        pixels = list(img.getdata())
        from collections import Counter
        quantized = [(r // 32 * 32, g // 32 * 32, b // 32 * 32) for r, g, b in pixels]
        counts = Counter(quantized).most_common(40)
        colours = []
        for (r, g, b), _ in counts:
            if r > 220 and g > 220 and b > 220: continue  # near-white
            if r < 25 and g < 25 and b < 25: continue     # near-black
            h = f"#{r:02x}{g:02x}{b:02x}"
            if h not in colours:
                colours.append(h)
            if len(colours) >= n:
                break
        return colours
    except Exception:
        return []


def _call_claude_vision_moodboard(image_b64s: list, media_types: list) -> dict:
    """Call Claude vision to extract brand signals from moodboard images."""
    import requests as _req
    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if not api_key or api_key.startswith("sk-ant-..."):
        return None
    content = []
    for b64, mt in zip(image_b64s[:4], media_types[:4]):
        content.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": b64}})
    content.append({"type": "text", "text": (
        "Analyse these brand moodboard images. Extract visual brand identity signals.\n\n"
        "Return ONLY valid JSON (no markdown, no explanation):\n"
        '{"field_proposals":[{"field_id":"...","section":"...","field_label":"...","proposed_value":"...","confidence":0.0,"source":"moodboard"}],'
        '"style_summary":"one sentence max 40 words","mood_keywords":["word1","word2"]}\n\n'
        "Valid field_ids: brand_personality (comma-separated adjectives), imagery_style (description), imagery_avoid (what to avoid).\n"
        "Do NOT include colour field_ids — colours are extracted separately.\n"
        "mood_keywords: 3-6 single adjectives only."
    )})
    try:
        resp = _req.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": "claude-sonnet-4-6", "max_tokens": 800,
                  "messages": [{"role": "user", "content": content}]},
            timeout=60,
        )
        resp.raise_for_status()
        raw = resp.json()["content"][0]["text"].strip()
        if raw.startswith("```"):
            raw = "\n".join(raw.split("\n")[1:])
            if raw.endswith("```"):
                raw = raw[:-3].strip()
        return json.loads(raw)
    except Exception:
        return None


# ── Shared Claude extraction helper ──
def _call_claude_extract(combined_text: str, source: str) -> dict:
    """Call Claude to extract structured field proposals and rules from brand content."""
    import requests as _req
    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if not api_key or api_key.startswith("sk-ant-..."):
        return None  # Caller handles mock

    full_field_list = """
Valid field_ids:
brand_mission, brand_vision, brand_promise, brand_positioning, brand_differentiators, brand_archetype,
brand_audience_primary, brand_audience_secondary, brand_is_not,
tone_formal (0-100 int), tone_bold (0-100 int), tone_concise (0-100 int),
brand_personality (comma-separated adjectives),
reading_level (simple|professional|academic), emoji_policy (never|internal_only|always_ok),
exclamation_policy (never|sparingly|ok), active_voice (true|false),
oxford_comma (true|false), british_english (true|false),
banned_words (JSON array of strings), customer_term (customers|clients|users|members),
company_name_usage, preferred_alternatives (JSON object mapping banned->approved),
primary_color (hex), secondary_color (hex), accent_color (hex), chart_colors (JSON array of hex),
type_primary (font name), type_secondary (font name), type_mono (font name),
type_heading_case (Title Case|ALL CAPS|Sentence case),
approved_fonts (JSON array of font names),
imagery_style, imagery_subjects, imagery_avoid,
logo_rules, custom_rules
"""

    prompt = f"""You are a brand analyst. Extract structured brand kit data from the content below.

Return ONLY valid JSON matching this format exactly:
{{"field_proposals": [{{"field_id": "...", "section": "...", "field_label": "...", "proposed_value": "...", "confidence": 0.0-1.0, "source": "{source}"}}], "rules": [{{"rule": "...", "category": "tone|terminology|formatting|legal|general", "confidence": 0.0-1.0, "source_hint": "..."}}]}}

{full_field_list}

Only include fields you can confidently extract. Colours must be valid hex codes.
For JSON array fields (banned_words, approved_fonts, chart_colors), proposed_value must be valid JSON array string.
For JSON object fields (preferred_alternatives), proposed_value must be valid JSON object string.

CONTENT:
{combined_text[:10000]}"""

    try:
        resp = _req.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": "claude-sonnet-4-6", "max_tokens": 3000, "messages": [{"role": "user", "content": prompt}]},
            timeout=60,
        )
        resp.raise_for_status()
        raw = resp.json()["content"][0]["text"].strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"): raw = raw[4:]
        return json.loads(raw)
    except Exception:
        return None

# ── Field→BrandKit mapping ──
def _apply_field_to_kit(kit: BrandKit, field_id: str, value: str) -> bool:
    """Map a field_id+value to the correct BrandKit column. Returns True if applied."""
    # Direct scalar columns
    _scalar = {
        "primary_color": "primary_color", "secondary_color": "secondary_color",
        "accent_color": "accent_color", "company_name_usage": "company_name_usage",
        "customer_term": "customer_term", "logo_rules": "logo_rules",
        "custom_rules": "custom_rules", "reading_level": "reading_level",
        "emoji_policy": "emoji_policy", "exclamation_policy": "exclamation_policy",
    }
    _int_cols = {"tone_formal": "tone_formal", "tone_bold": "tone_bold", "tone_concise": "tone_concise"}
    _bool_cols = {"active_voice": "active_voice", "oxford_comma": "oxford_comma", "british_english": "british_english"}
    _json_list = {"banned_words": "banned_words", "approved_fonts": "approved_fonts", "chart_colors": "chart_colors",
                  "banned_legal_phrases": "banned_legal_phrases"}
    _json_dict = {"preferred_alternatives": "preferred_alternatives"}

    # brand_foundation JSON keys
    _foundation = {"brand_mission": "mission", "brand_vision": "vision", "brand_promise": "promise",
                   "brand_positioning": "positioning", "brand_differentiators": "differentiators",
                   "brand_archetype": "archetype", "brand_audience_primary": "audience_primary",
                   "brand_audience_secondary": "audience_secondary", "brand_is_not": "is_not"}
    # voice_tone_ext JSON keys
    _voice_ext = {"brand_personality": "personality", "tone_context_rules": "context_rules"}
    # typography_extended JSON keys
    _typo_ext = {"type_primary": "primary_font", "type_secondary": "secondary_font",
                 "type_mono": "mono_font", "type_heading_case": "heading_case",
                 "type_fallbacks": "fallbacks", "type_max_line": "max_line"}
    # imagery JSON keys
    _imagery = {"imagery_style": "style", "imagery_subjects": "subjects", "imagery_colour": "colour_treatment",
                "imagery_avoid": "avoid", "imagery_sources": "sources", "imagery_ratios": "aspect_ratios",
                "imagery_composition": "composition"}

    try:
        if field_id in _scalar:
            setattr(kit, _scalar[field_id], value)
            return True
        if field_id in _int_cols:
            setattr(kit, _int_cols[field_id], int(float(value)))
            return True
        if field_id in _bool_cols:
            setattr(kit, _bool_cols[field_id], value.lower() in ("true", "1", "yes"))
            return True
        if field_id in _json_list:
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    setattr(kit, _json_list[field_id], parsed)
                else:
                    setattr(kit, _json_list[field_id], [value])
            except Exception:
                setattr(kit, _json_list[field_id], [v.strip() for v in value.split(",") if v.strip()])
            return True
        if field_id in _json_dict:
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict):
                    setattr(kit, _json_dict[field_id], parsed)
            except Exception:
                pass
            return True
        if field_id in _foundation:
            bf = dict(kit.brand_foundation or {})
            bf[_foundation[field_id]] = value
            kit.brand_foundation = bf
            return True
        if field_id in _voice_ext:
            vt = dict(kit.voice_tone_ext or {})
            vt[_voice_ext[field_id]] = value
            kit.voice_tone_ext = vt
            return True
        if field_id in _typo_ext:
            te = dict(kit.typography_extended or {})
            te[_typo_ext[field_id]] = value
            kit.typography_extended = te
            # Also add to approved_fonts list for primary/secondary/mono fonts
            if field_id in ("type_primary", "type_secondary", "type_mono"):
                fonts = list(kit.approved_fonts or [])
                if value and value not in fonts:
                    fonts.append(value)
                    kit.approved_fonts = fonts
            return True
        if field_id in _imagery:
            im = dict(kit.imagery or {})
            im[_imagery[field_id]] = value
            kit.imagery = im
            return True
    except Exception:
        return False
    return False

# ── Website import ──
@app.post("/import/website")
def import_website(
    req: ImportWebsiteRequest,
    current_user: User = Depends(get_admin_user),
):
    """Scrape website and extract brand data."""
    extracted = _extract_from_website_enhanced(req.url.strip())
    result = _call_claude_extract(extracted, "website")
    if result is None:
        # Mock fallback
        result = {"field_proposals": [
            {"field_id": "primary_color", "section": "Colours", "field_label": "Primary Colour", "proposed_value": "#0066FF", "confidence": 0.78, "source": "website CSS"},
            {"field_id": "type_primary", "section": "Typography", "field_label": "Primary Font", "proposed_value": "Inter", "confidence": 0.72, "source": "website CSS"},
            {"field_id": "imagery_style", "section": "Imagery", "field_label": "Imagery Style", "proposed_value": "Clean, minimal, modern product photography.", "confidence": 0.65, "source": "website OG image"},
        ], "rules": [], "mock": True}
    result["source"] = "website"
    return result

# ── Favicon import ──
@app.post("/import/favicon")
def import_favicon(
    req: ImportFaviconRequest,
    current_user: User = Depends(get_admin_user),
):
    """Extract dominant colours from a site's favicon."""
    extracted = _extract_favicon_colours(req.domain.strip())
    colours = []
    if "FAVICON_COLOURS:" in extracted:
        raw = extracted.split("FAVICON_COLOURS:")[1].strip()
        colours = [c.strip() for c in raw.split(",") if c.strip().startswith("#")]

    proposals = []
    if colours:
        proposals.append({"field_id": "primary_color", "section": "Colours", "field_label": "Primary Colour", "proposed_value": colours[0], "confidence": 0.82, "source": f"favicon ({req.domain})"})
        if len(colours) > 1:
            proposals.append({"field_id": "secondary_color", "section": "Colours", "field_label": "Secondary Colour", "proposed_value": colours[1], "confidence": 0.70, "source": f"favicon ({req.domain})"})
        if len(colours) > 2:
            proposals.append({"field_id": "chart_colors", "section": "Colours", "field_label": "Chart Colours", "proposed_value": json.dumps(colours[:5]), "confidence": 0.60, "source": f"favicon ({req.domain})"})

    return {"source": "favicon", "colours": colours, "field_proposals": proposals, "rules": []}

# ── PPTX import ──
@app.post("/import/pptx")
async def import_pptx(
    file: UploadFile = File(...),
    current_user: User = Depends(get_admin_user),
):
    """Extract colour theme and fonts from a PowerPoint file."""
    content = await file.read()
    extracted = _extract_from_pptx(content)

    colours, fonts = [], []
    for line in extracted.splitlines():
        if line.startswith("THEME_COLOR"):
            hex_match = line.split(":")[-1].strip()
            if hex_match.startswith("#") and len(hex_match) in (4, 7):
                colours.append(hex_match)
        elif line.startswith("HEADING_FONT:"):
            fonts.append(line.split(":", 1)[1].strip())
        elif line.startswith("BODY_FONT:"):
            fonts.append(line.split(":", 1)[1].strip())

    proposals = []
    color_roles = ["primary_color", "secondary_color", "accent_color"]
    color_labels = ["Primary Colour", "Secondary Colour", "Accent Colour"]
    for i, (col, label) in enumerate(zip(colour_roles, color_labels)):
        if i < len(colours):
            proposals.append({"field_id": col, "section": "Colours", "field_label": label, "proposed_value": colours[i], "confidence": 0.88, "source": "PPTX theme"})
    if len(colours) > 3:
        proposals.append({"field_id": "chart_colors", "section": "Colours", "field_label": "Chart Colours", "proposed_value": json.dumps(colours[:6]), "confidence": 0.75, "source": "PPTX theme"})
    if fonts:
        proposals.append({"field_id": "type_primary", "section": "Typography", "field_label": "Heading Font", "proposed_value": fonts[0], "confidence": 0.90, "source": "PPTX fontScheme"})
    if len(fonts) > 1:
        proposals.append({"field_id": "type_secondary", "section": "Typography", "field_label": "Body Font", "proposed_value": fonts[1], "confidence": 0.88, "source": "PPTX fontScheme"})

    # Send slide text to Claude for voice analysis
    if "SLIDE_TEXT:" in extracted:
        slide_text = extracted.split("SLIDE_TEXT:")[1].strip()
        result = _call_claude_extract(slide_text, "pptx")
        if result:
            # Merge voice/terminology proposals, keep our colour/font ones
            for fp in result.get("field_proposals", []):
                if fp["field_id"] not in [p["field_id"] for p in proposals]:
                    proposals.append(fp)

    return {"source": "pptx", "colours": colours, "fonts": fonts, "field_proposals": proposals, "rules": []}

# ── Email signature import ──
@app.post("/import/email-signature")
def import_email_sig(
    req: ImportEmailSigRequest,
    current_user: User = Depends(get_admin_user),
):
    """Extract brand info from email signature HTML."""
    import re
    extracted = _extract_from_email_sig(req.html)
    proposals = []

    colours, fonts, logo_urls = [], [], []
    for line in extracted.splitlines():
        if line.startswith("COLOURS_FOUND:"):
            raw = line.split(":", 1)[1].strip()
            colours = [c.strip() for c in raw.split(",") if c.strip()]
        elif line.startswith("FONTS_FOUND:"):
            raw = line.split(":", 1)[1].strip()
            fonts = [f.strip() for f in raw.split(",") if f.strip()]
        elif line.startswith("LOGO_URLS:"):
            logo_urls.append(line.split(":", 1)[1].strip())

    color_roles = ["primary_color", "secondary_color", "accent_color"]
    color_labels = ["Primary Colour", "Secondary Colour", "Accent Colour"]
    hex_colours = [c for c in colours if c.startswith("#")]
    for i, (col, label) in enumerate(zip(color_roles, color_labels)):
        if i < len(hex_colours):
            proposals.append({"field_id": col, "section": "Colours", "field_label": label, "proposed_value": hex_colours[i], "confidence": 0.75, "source": "email signature"})
    if fonts:
        proposals.append({"field_id": "type_primary", "section": "Typography", "field_label": "Primary Font", "proposed_value": fonts[0], "confidence": 0.72, "source": "email signature"})

    # Also try to extract company name + tagline
    sig_text = ""
    for line in extracted.splitlines():
        if line.startswith("SIGNATURE_TEXT:"):
            sig_text = line.split(":", 1)[1].strip()

    if sig_text:
        result = _call_claude_extract(f"EMAIL SIGNATURE TEXT:\n{sig_text}", "email_signature")
        if result:
            for fp in result.get("field_proposals", []):
                if fp["field_id"] not in [p["field_id"] for p in proposals]:
                    proposals.append(fp)

    return {"source": "email_signature", "colours": colours, "fonts": fonts, "logo_urls": logo_urls, "field_proposals": proposals, "rules": []}

# ── Notion import ──
@app.post("/import/notion")
def import_notion(
    req: ImportNotionRequest,
    current_user: User = Depends(get_admin_user),
):
    """Fetch a public Notion page and extract brand data."""
    extracted = _extract_text_from_url(req.url.strip())
    if extracted.startswith("["):
        raise HTTPException(400, extracted)
    result = _call_claude_extract(extracted, "notion")
    if result is None:
        result = {"field_proposals": [], "rules": [], "mock": True}
    result["source"] = "notion"
    return result

# ── ZIP import ──
@app.post("/import/zip")
async def import_zip(
    file: UploadFile = File(...),
    current_user: User = Depends(get_admin_user),
):
    """Extract brand assets from a ZIP file."""
    content = await file.read()
    extracted = _extract_from_zip(content)
    result = _call_claude_extract(extracted, "zip")
    if result is None:
        result = {"field_proposals": [], "rules": [], "mock": True}

    # Parse asset inventory from extracted text for the preview
    assets = {"logos": [], "fonts": [], "pdfs": []}
    for line in extracted.splitlines():
        if "LOGO_CANDIDATE:" in line:
            assets["logos"].append(line.split("LOGO_CANDIDATE:")[-1].strip())
        elif "FONT_FILE:" in line:
            assets["fonts"].append(line.split("FONT_FILE:")[-1].strip())
        elif "PDF_IN_ZIP" in line:
            assets["pdfs"].append(line.split("(")[1].split(")")[0] if "(" in line else line)

    result["source"] = "zip"
    result["assets"] = assets
    return result

# ── Figma: list files ──
@app.get("/import/figma/files")
def figma_list_files(
    token: str,
    current_user: User = Depends(get_current_user),
):
    """Proxy: list Figma files the user has recently accessed."""
    if not http_requests:
        raise HTTPException(503, "requests library not available")
    try:
        # Figma doesn't expose a "list all files" endpoint without team context.
        # Return the user's info + ask them to paste a file URL instead.
        me_resp = http_requests.get("https://api.figma.com/v1/me", headers={"X-Figma-Token": token}, timeout=10)
        if me_resp.status_code == 403:
            raise HTTPException(401, "Invalid Figma token")
        me = me_resp.json()
        return {
            "user": me.get("name", ""),
            "email": me.get("email", ""),
            "note": "Paste any Figma file URL below to extract its brand styles.",
            "files": []
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Figma API error: {str(e)}")

# ── Figma: extract from file ──
@app.post("/import/figma/extract")
def figma_extract(
    req: ImportFigmaExtractRequest,
    current_user: User = Depends(get_admin_user),
):
    """Extract colours, fonts and logo component from a Figma file."""
    if not http_requests:
        raise HTTPException(503, "requests library not available")

    headers = {"X-Figma-Token": req.token}
    file_key = req.file_key

    # Get file styles
    styles_resp = http_requests.get(f"https://api.figma.com/v1/files/{file_key}/styles", headers=headers, timeout=15)
    if styles_resp.status_code == 403:
        raise HTTPException(401, "Invalid Figma token or no access to this file")
    if not styles_resp.ok:
        raise HTTPException(styles_resp.status_code, "Figma API error on /styles")

    styles_data = styles_resp.json().get("meta", {}).get("styles", [])

    # For colour styles, fetch their node fill data
    colour_node_ids = [s["node_id"] for s in styles_data if s.get("style_type") == "FILL"][:20]
    font_styles = [s for s in styles_data if s.get("style_type") == "TEXT"]

    colours = []
    fonts = []

    if colour_node_ids:
        ids_param = ",".join(colour_node_ids)
        nodes_resp = http_requests.get(f"https://api.figma.com/v1/files/{file_key}/nodes?ids={ids_param}", headers=headers, timeout=15)
        if nodes_resp.ok:
            nodes = nodes_resp.json().get("nodes", {})
            for node_id, node_data in nodes.items():
                if not node_data:
                    continue
                doc = node_data.get("document", {})
                fills = doc.get("fills", [])
                for fill in fills:
                    if fill.get("type") == "SOLID":
                        c = fill.get("color", {})
                        r, g, b = int(c.get("r", 0) * 255), int(c.get("g", 0) * 255), int(c.get("b", 0) * 255)
                        hex_col = f"#{r:02x}{g:02x}{b:02x}"
                        if hex_col not in colours:
                            colours.append(hex_col)
                        break

    for s in font_styles[:10]:
        name = s.get("name", "")
        if name and name not in fonts:
            fonts.append(name)

    # Check for logo component
    components_resp = http_requests.get(f"https://api.figma.com/v1/files/{file_key}/components", headers=headers, timeout=15)
    logo_component = None
    if components_resp.ok:
        comps = components_resp.json().get("meta", {}).get("components", [])
        for comp in comps:
            cname = (comp.get("name") or "").lower()
            if any(k in cname for k in ("logo", "wordmark", "brand mark")):
                logo_component = {"name": comp["name"], "node_id": comp["node_id"]}
                break

    # Build field proposals
    proposals = []
    color_roles = [("primary_color", "Primary Colour"), ("secondary_color", "Secondary Colour"),
                   ("accent_color", "Accent Colour")]
    for i, (field_id, label) in enumerate(color_roles):
        if i < len(colours):
            proposals.append({"field_id": field_id, "section": "Colours", "field_label": label,
                               "proposed_value": colours[i], "confidence": 0.92, "source": "Figma styles"})
    if len(colours) > 3:
        proposals.append({"field_id": "chart_colors", "section": "Colours", "field_label": "Chart Colours",
                          "proposed_value": json.dumps(colours[:6]), "confidence": 0.80, "source": "Figma styles"})
    if colours:
        proposals.append({"field_id": "approved_fonts", "section": "Typography", "field_label": "Approved Fonts",
                          "proposed_value": json.dumps(fonts[:5]), "confidence": 0.88, "source": "Figma text styles"})
    if fonts:
        proposals.append({"field_id": "type_primary", "section": "Typography", "field_label": "Primary Font",
                          "proposed_value": fonts[0], "confidence": 0.88, "source": "Figma text styles"})

    return {
        "source": "figma",
        "colours": colours,
        "fonts": fonts,
        "logo_component": logo_component,
        "field_proposals": proposals,
        "rules": [],
    }

# ── Apply import proposals to brand kit ──
@app.post("/import/apply")
def import_apply(
    req: ImportApplyRequest,
    current_user: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Apply accepted field proposals to the active brand kit and save."""
    kit_query = db.query(BrandKit).filter(BrandKit.company_id == current_user.company_id)
    if req.kit_id:
        kit = kit_query.filter(BrandKit.id == req.kit_id).first()
    else:
        kit = kit_query.filter(BrandKit.is_active == True).first()

    if not kit:
        raise HTTPException(404, "No active brand kit found")

    applied, skipped = [], []
    for field in req.fields:
        ok = _apply_field_to_kit(kit, field.field_id, field.proposed_value)
        if ok:
            applied.append(field.field_id)
        else:
            skipped.append(field.field_id)

    # Merge rules into learned_custom_rules
    if req.rules:
        existing = list(kit.learned_custom_rules or [])
        for r in req.rules:
            existing.append({"rule": r.get("rule", ""), "category": r.get("category", "general"),
                             "confidence": r.get("confidence", 0.7)})
        kit.learned_custom_rules = existing

    kit.compiled_prompt = compile_system_prompt(kit)
    kit.compiled_at = datetime.utcnow()
    kit.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(kit)

    return {
        "ok": True,
        "applied_fields": applied,
        "skipped_fields": skipped,
        "kit_id": kit.id,
    }


# ─── Moodboard Route ──────────────────────────────────────────

@app.post("/moodboard/analyse")
async def moodboard_analyse(
    files: List[UploadFile] = File(...),
    current_user: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Extract brand colour + style signals from moodboard images."""
    import base64 as _b64

    if not files:
        raise HTTPException(400, "No images provided")

    all_colours: list = []
    image_b64s: list = []
    media_types: list = []

    for f in files[:8]:
        content = await f.read()
        mt = (f.content_type or "image/jpeg").lower()
        if mt not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            continue
        colours = _extract_dominant_colours(content)
        all_colours.extend(colours)
        image_b64s.append(_b64.b64encode(content).decode())
        media_types.append(mt)

    # Deduplicate colours, keep order
    seen: set = set()
    unique_colours: list = []
    for c in all_colours:
        if c not in seen:
            seen.add(c)
            unique_colours.append(c)
    unique_colours = unique_colours[:6]

    # Build colour field proposals
    field_proposals = []
    colour_map = [
        ("primary_color", "Colours", "Primary Colour", 0.72),
        ("secondary_color", "Colours", "Secondary Colour", 0.65),
        ("accent_color", "Colours", "Accent Colour", 0.60),
    ]
    for i, (fid, sec, lbl, conf) in enumerate(colour_map):
        if i < len(unique_colours):
            field_proposals.append({"field_id": fid, "section": sec, "field_label": lbl,
                                     "proposed_value": unique_colours[i], "confidence": conf, "source": "moodboard"})

    style_summary = ""
    mood_keywords: list = []

    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if api_key and not api_key.startswith("sk-ant-...") and image_b64s:
        vision = _call_claude_vision_moodboard(image_b64s, media_types)
        if vision:
            field_proposals.extend(vision.get("field_proposals", []))
            style_summary = vision.get("style_summary", "")
            mood_keywords = vision.get("mood_keywords", [])
    else:
        # Dev mock
        mood_keywords = ["clean", "minimal", "confident", "modern"]
        style_summary = "The moodboard suggests a clean, minimal aesthetic with confident structure and contemporary styling."
        field_proposals += [
            {"field_id": "brand_personality", "section": "Voice & Tone", "field_label": "Brand Personality",
             "proposed_value": "clean, minimal, confident, modern", "confidence": 0.65, "source": "moodboard"},
            {"field_id": "imagery_style", "section": "Imagery", "field_label": "Imagery Style",
             "proposed_value": "Clean, structured photography with natural lighting and minimal props.",
             "confidence": 0.60, "source": "moodboard"},
        ]

    return {
        "colours": unique_colours,
        "style_summary": style_summary,
        "mood_keywords": mood_keywords,
        "field_proposals": field_proposals,
        "rules": [],
    }


# ─── Moodboard Discovery ──────────────────────────────────────

class MoodboardDiscoverRequest(BaseModel):
    business_description: str
    customer_type: str
    feelings: List[str]
    admired_brands: Optional[str] = None

class MoodboardAddUrlRequest(BaseModel):
    url: str

class MoodboardAddImageUrlRequest(BaseModel):
    image_url: str

class MoodboardAnalyseSelectedRequest(BaseModel):
    selected_websites: List[dict] = []
    selected_images: List[dict] = []
    uploaded_image_data: List[dict] = []  # [{b64, media_type}]

class MoodboardChatRequest(BaseModel):
    message: str
    session_context: Optional[List[dict]] = []

class MoodboardFindSimilarRequest(BaseModel):
    selected_cards: List[dict] = []


def _call_tinyfish(url: str, api_key: str):
    """Call TinyFish AI to extract brand data from a URL. Returns dict or None."""
    import requests as _req
    try:
        goal = (
            "Extract from this website: "
            "1) The 4 most prominent brand colours as hex codes, name them primary/secondary/accent/background. "
            "2) The heading font family name. "
            "3) The body font family name. "
            "4) One sentence describing the overall visual style and mood. "
            "5) The main headline or tagline text on the page."
        )
        resp = _req.post(
            "https://agent.tinyfish.ai/v1/automation/run",
            headers={"X-API-Key": api_key},
            json={"url": url, "goal": goal},
            timeout=35,
        )
        resp.raise_for_status()
        data = resp.json()
        # TinyFish may nest the result under various keys
        result = data.get("result") or data.get("output") or data.get("data") or data
        if isinstance(result, str):
            try:
                import json as _json2
                result = _json2.loads(result)
            except Exception:
                import re as _re2, json as _json2
                m = _re2.search(r"\{.*\}", result, _re2.DOTALL)
                result = _json2.loads(m.group()) if m else {}
        # Parse colours — handle dict or list
        raw_c = result.get("colours") or result.get("colors") or result.get("brand_colours") or {}
        colours = {}
        if isinstance(raw_c, dict):
            colours = {k: raw_c.get(k, "") for k in ("primary", "secondary", "accent", "background")}
        elif isinstance(raw_c, list):
            names = ["primary", "secondary", "accent", "background"]
            for i, c in enumerate(raw_c[:4]):
                if isinstance(c, dict):
                    colours[c.get("name", names[i])] = c.get("hex") or c.get("value") or c.get("color") or ""
                else:
                    colours[names[i]] = str(c)
        return {
            "colours": colours,
            "heading_font": result.get("heading_font") or result.get("headingFont") or "",
            "body_font": result.get("body_font") or result.get("bodyFont") or "",
            "visual_summary": result.get("visual_summary") or result.get("visualSummary") or result.get("description") or "",
            "tagline": result.get("tagline") or result.get("headline") or "",
        }
    except Exception:
        return None


def _bs4_fallback(url: str) -> dict:
    """Fallback colour/font extraction using requests + BeautifulSoup."""
    import requests as _req, re as _re
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"}
        resp = _req.get(url, headers=headers, timeout=15)
        from bs4 import BeautifulSoup as _BS
        soup = _BS(resp.text, "html.parser")
        style_text = " ".join(t.get_text() for t in soup.find_all("style"))
        style_text += " ".join(t.get("style", "") for t in soup.find_all(style=True))
        hex_re = _re.compile(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")
        seen_c, raw_colours = set(), []
        for m in hex_re.finditer(style_text):
            h = "#" + m.group(1).upper()
            if h not in seen_c and h not in ("#FFFFFF", "#000000", "#FFF", "#000"):
                seen_c.add(h); raw_colours.append(h)
        fonts = list(dict.fromkeys(_re.findall(r"font-family\s*:\s*['\"]?([^,;'\"]+)", style_text)))[:2]
        h1 = soup.find("h1")
        tagline = h1.get_text(strip=True)[:120] if h1 else (soup.title.string or "" if soup.title else "")
        names = ["primary", "secondary", "accent", "background"]
        colours = {names[i]: c for i, c in enumerate(raw_colours[:4])}
        return {
            "colours": colours,
            "heading_font": fonts[0].strip() if fonts else "",
            "body_font": fonts[1].strip() if len(fonts) > 1 else "",
            "visual_summary": "",
            "tagline": tagline,
            "tinyfish_failed": True,
        }
    except Exception:
        return {"colours": {}, "heading_font": "", "body_font": "", "visual_summary": "", "tagline": "", "tinyfish_failed": True}


def _tinyfish_worker(item: dict, api_key: str):
    """ThreadPoolExecutor worker — runs TinyFish for one URL item."""
    result = _call_tinyfish(item["url"], api_key)
    if result is None:
        return None
    return {**item, **result, "source": "website"}


@app.post("/moodboard/discover")
async def moodboard_discover(
    req: MoodboardDiscoverRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    import requests as _req, json as _json
    from concurrent.futures import ThreadPoolExecutor

    api_key      = os.getenv("ANTHROPIC_API_KEY", "")
    tf_key       = os.getenv("TINYFISH_API_KEY", "")
    unsplash_key = os.getenv("UNSPLASH_ACCESS_KEY", "")
    dribbble_tok = os.getenv("DRIBBBLE_ACCESS_TOKEN", "")

    has_claude   = api_key   and not api_key.startswith("sk-ant-...")
    has_tf       = tf_key    and not tf_key.startswith("tf_...")
    has_unsplash = unsplash_key and not unsplash_key.startswith("your_unsplash")
    has_dribbble = dribbble_tok and not dribbble_tok.startswith("your_dribbble")

    # ── 1. Claude → website suggestions ──────────────────────
    websites_raw = []
    if has_claude:
        prompt = (
            f"You are a brand design expert. Suggest exactly 10 real, currently active websites with strong brand "
            f"identities matching this brief. Only suggest websites you are highly confident exist right now. "
            f"Return ONLY a JSON array, no other text:\n"
            f'[{{"url":"https://...","name":"Site Name","reason":"One sentence why this matches",'
            f'"aesthetic_tags":["tag1","tag2","tag3"],"industry":"industry name"}}]\n\n'
            f"Business: {req.business_description}\nCustomers: {req.customer_type}\n"
            f"Desired feeling: {', '.join(req.feelings)}\n"
            f"Brands they admire: {req.admired_brands or 'none specified'}"
        )
        try:
            r = _req.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": "claude-sonnet-4-6", "max_tokens": 1500,
                      "messages": [{"role": "user", "content": prompt}]},
                timeout=30,
            )
            r.raise_for_status()
            raw = r.json()["content"][0]["text"].strip()
            if raw.startswith("```"): raw = "\n".join(raw.split("\n")[1:])
            if raw.rstrip().endswith("```"): raw = raw.rstrip()[:-3].strip()
            websites_raw = _json.loads(raw)
        except Exception:
            pass

    if not websites_raw:
        websites_raw = [
            {"url": "https://stripe.com",  "name": "Stripe",  "reason": "Clean, trustworthy fintech aesthetic", "aesthetic_tags": ["minimal","professional","blue"],    "industry": "fintech"},
            {"url": "https://linear.app",  "name": "Linear",  "reason": "Modern, precise product design",        "aesthetic_tags": ["dark","minimal","precise"],         "industry": "saas"},
            {"url": "https://notion.so",   "name": "Notion",  "reason": "Calm, structured workspace feel",       "aesthetic_tags": ["neutral","clean","structured"],     "industry": "productivity"},
        ]

    # ── 2. TinyFish in parallel ────────────────────────────────
    websites = []
    if has_tf:
        with ThreadPoolExecutor(max_workers=5) as ex:
            futures = [ex.submit(_tinyfish_worker, item, tf_key) for item in websites_raw]
            for f in futures:
                res = f.result()
                if res is not None:
                    websites.append(res)
    else:
        mock_colours = {"primary": "#0066FF", "secondary": "#1a1a2e", "accent": "#e8f4fd", "background": "#ffffff"}
        for item in websites_raw:
            websites.append({**item, "colours": mock_colours, "heading_font": "Inter", "body_font": "Inter",
                              "visual_summary": "Clean, professional aesthetic with confident use of colour and whitespace.",
                              "tagline": "Built for modern teams", "source": "website"})

    # ── 3. Claude → Unsplash queries ──────────────────────────
    unsplash_queries = []
    if has_claude:
        try:
            qp = (f"Generate 4 short Unsplash search queries for brand photography for this brief. "
                  f"Return ONLY a JSON array of strings. Focus on mood and visual aesthetic, not business terms. "
                  f"Brief: {req.business_description}, feeling: {', '.join(req.feelings)}")
            r = _req.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": "claude-haiku-4-5-20251001", "max_tokens": 200,
                      "messages": [{"role": "user", "content": qp}]},
                timeout=15,
            )
            r.raise_for_status()
            raw = r.json()["content"][0]["text"].strip()
            if raw.startswith("```"): raw = "\n".join(raw.split("\n")[1:])
            if raw.rstrip().endswith("```"): raw = raw.rstrip()[:-3].strip()
            unsplash_queries = _json.loads(raw)[:4]
        except Exception:
            pass
    if not unsplash_queries:
        unsplash_queries = ["minimal professional workspace", "trustworthy business photography",
                            "clean modern office", "confident professional portrait"]

    # ── 4. Unsplash API ───────────────────────────────────────
    photos = []
    if has_unsplash:
        seen_ids: set = set()
        for query in unsplash_queries:
            if len(photos) >= 8:
                break
            try:
                r = _req.get(
                    "https://api.unsplash.com/search/photos",
                    params={"query": query, "per_page": 3, "orientation": "landscape", "content_filter": "high"},
                    headers={"Authorization": f"Client-ID {unsplash_key}"},
                    timeout=15,
                )
                if r.status_code == 200:
                    for p in r.json().get("results", []):
                        if p.get("id") not in seen_ids and len(photos) < 8:
                            seen_ids.add(p["id"])
                            photos.append({
                                "url": p["urls"]["regular"],
                                "attribution_name": p["user"]["name"],
                                "attribution_url": p["user"]["links"]["html"],
                                "unsplash_page": p["links"]["html"],
                                "dominant_colour": p.get("color", "#888888"),
                                "alt_description": p.get("alt_description") or p.get("description") or query,
                                "source": "unsplash",
                            })
            except Exception:
                pass
    else:
        photos = [
            {"url": "https://images.unsplash.com/photo-1497366216548-37526070297c?w=800",
             "attribution_name": "Unsplash", "attribution_url": "https://unsplash.com",
             "unsplash_page": "https://unsplash.com", "dominant_colour": "#c5cdd4",
             "alt_description": "professional office workspace", "source": "unsplash"},
            {"url": "https://images.unsplash.com/photo-1497366754035-f200968a6e72?w=800",
             "attribution_name": "Unsplash", "attribution_url": "https://unsplash.com",
             "unsplash_page": "https://unsplash.com", "dominant_colour": "#d4c5c0",
             "alt_description": "modern meeting room", "source": "unsplash"},
        ]

    # ── 5. Dribbble API ───────────────────────────────────────
    design_work = []
    if has_dribbble:
        try:
            r = _req.get(
                "https://api.dribbble.com/v2/shots",
                params={"q": f"{req.business_description} brand identity", "per_page": 6},
                headers={"Authorization": f"Bearer {dribbble_tok}"},
                timeout=15,
            )
            if r.status_code == 200:
                for shot in r.json():
                    design_work.append({
                        "url": shot["images"]["normal"],
                        "title": shot.get("title", ""),
                        "dribbble_url": shot.get("html_url", ""),
                        "source": "dribbble",
                    })
        except Exception:
            pass

    total = len(websites) + len(photos) + len(design_work)

    # Save session record so return visitors see the chat experience
    import json as _jsess, uuid as _uuid
    try:
        db.execute(_sql_text(
            "INSERT INTO moodboard_sessions (id, company_id, created_at, business_description, "
            "customer_type, feelings, admired_brands, result_count) VALUES "
            "(:id, :company_id, :created_at, :biz, :ctype, :feelings, :admired, :count)"
        ), {
            "id": str(_uuid.uuid4()),
            "company_id": current_user.company_id,
            "created_at": datetime.utcnow().isoformat(),
            "biz": req.business_description,
            "ctype": req.customer_type,
            "feelings": _jsess.dumps(req.feelings),
            "admired": req.admired_brands or "",
            "count": total,
        })
        db.commit()
    except Exception:
        pass

    return {
        "websites": websites,
        "photos": photos,
        "design_work": design_work,
        "total_count": total,
    }


@app.post("/moodboard/add-url")
async def moodboard_add_url(
    req: MoodboardAddUrlRequest,
    current_user: User = Depends(get_current_user),
):
    from urllib.parse import urlparse
    parsed = urlparse(req.url)
    domain = parsed.netloc or parsed.path
    name = domain.replace("www.", "").split(".")[0].capitalize()
    base = {"url": req.url, "name": name, "reason": "Manually added URL",
            "aesthetic_tags": [], "industry": "", "source": "website"}

    tf_key = os.getenv("TINYFISH_API_KEY", "")
    has_tf = tf_key and not tf_key.startswith("tf_...")
    if has_tf:
        tf = _call_tinyfish(req.url, tf_key)
        if tf:
            return {**base, **tf}
    bs4 = _bs4_fallback(req.url)
    return {**base, **bs4}


@app.post("/moodboard/add-image-url")
async def moodboard_add_image_url(
    req: MoodboardAddImageUrlRequest,
    current_user: User = Depends(get_current_user),
):
    import requests as _req, base64 as _b64
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"}
    try:
        resp = _req.get(req.image_url, headers=headers, timeout=20)
        resp.raise_for_status()
        content = resp.content
        ct = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
        if ct not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            ct = "image/jpeg"
    except Exception as e:
        raise HTTPException(400, f"Could not download image: {str(e)}")

    colours = _extract_dominant_colours(content)
    style_summary = ""
    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if api_key and not api_key.startswith("sk-ant-..."):
        b64 = _b64.b64encode(content).decode()
        vision = _call_claude_vision_moodboard([b64], [ct])
        if vision:
            style_summary = vision.get("style_summary", "")

    return {
        "url": req.image_url,
        "colours": colours,
        "style_summary": style_summary,
        "dominant_colour": colours[0] if colours else "#888888",
        "alt_description": "Manually added image",
        "source": "manual_url",
    }


@app.post("/moodboard/analyse-selected")
async def moodboard_analyse_selected(
    req: MoodboardAnalyseSelectedRequest,
    current_user: User = Depends(get_current_user),
):
    import requests as _req, base64 as _b64, json as _json

    all_colours: list = []
    enriched_images = []

    # Download + extract colours from remote images (Unsplash / Dribbble / manual_url)
    for img in req.selected_images:
        enriched = dict(img)
        if img.get("source") in ("unsplash", "dribbble", "manual_url") and img.get("url"):
            try:
                r = _req.get(img["url"], headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
                if r.status_code == 200:
                    c = _extract_dominant_colours(r.content)
                    enriched["colours"] = c
                    all_colours.extend(c)
            except Exception:
                pass
        elif isinstance(img.get("colours"), list):
            all_colours.extend(img["colours"])
        enriched_images.append(enriched)

    # Colours from file uploads
    image_b64s, media_types = [], []
    for ud in req.uploaded_image_data:
        if ud.get("b64") and ud.get("media_type"):
            image_b64s.append(ud["b64"])
            media_types.append(ud["media_type"])
            all_colours.extend(_extract_dominant_colours(_b64.b64decode(ud["b64"])))

    # Colours from selected websites
    for site in req.selected_websites:
        sc = site.get("colours", {})
        if isinstance(sc, dict):
            all_colours.extend(v for v in sc.values() if v and isinstance(v, str) and v.startswith("#"))
        elif isinstance(sc, list):
            all_colours.extend(sc)

    # Deduplicate
    seen: set = set()
    unique_colours = [c for c in all_colours if c and c not in seen and not seen.add(c)][:6]  # type: ignore[func-returns-value]

    field_proposals = []
    for i, (fid, sec, lbl, conf) in enumerate([
        ("primary_color", "Colours", "Primary Colour", 0.72),
        ("secondary_color", "Colours", "Secondary Colour", 0.65),
        ("accent_color", "Colours", "Accent Colour", 0.60),
    ]):
        if i < len(unique_colours):
            field_proposals.append({"field_id": fid, "section": sec, "field_label": lbl,
                                     "proposed_value": unique_colours[i], "confidence": conf, "source": "moodboard"})

    style_summary, mood_keywords = "", []
    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if api_key and not api_key.startswith("sk-ant-..."):
        vision_summary = ""
        if image_b64s:
            v = _call_claude_vision_moodboard(image_b64s, media_types)
            if v:
                vision_summary = _json.dumps(v)

        site_data = [{k: v for k, v in s.items() if k in ("name","url","colours","heading_font","body_font","visual_summary","aesthetic_tags")} for s in req.selected_websites]
        img_data  = [{k: v for k, v in i.items() if k in ("dominant_colour","alt_description","style_summary","colours")} for i in enriched_images]

        prompt = (
            f"Analyse this brand inspiration moodboard and generate brand kit proposals.\n\n"
            f"SELECTED WEBSITES ({len(req.selected_websites)}):\n{_json.dumps(site_data, indent=2)}\n\n"
            f"SELECTED IMAGERY ({len(enriched_images)} items):\n{_json.dumps(img_data, indent=2)}\n\n"
            f"UPLOADED IMAGE ANALYSIS:\n{vision_summary or 'None'}\n\n"
            f"Synthesise all signals. Weight website data heavily for colours and fonts. Weight imagery for mood and personality.\n"
            f"Return ONLY valid JSON (no markdown):\n"
            f'{{"field_proposals":[{{"field_id":"...","section":"...","field_label":"...","proposed_value":"...","confidence":0.0,"source":"moodboard"}}],'
            f'"style_summary":"one sentence","mood_keywords":["word1","word2"]}}\n\n'
            f"Valid field_ids beyond colours: brand_personality, imagery_style, imagery_avoid, approved_fonts, reading_level, tone_formal (0-100 integer)."
        )
        content_blocks = []
        for b64, mt in zip(image_b64s[:2], media_types[:2]):
            content_blocks.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": b64}})
        content_blocks.append({"type": "text", "text": prompt})
        try:
            import requests as _req2
            r = _req2.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": "claude-sonnet-4-6", "max_tokens": 1500,
                      "messages": [{"role": "user", "content": content_blocks}]},
                timeout=60,
            )
            r.raise_for_status()
            raw = r.json()["content"][0]["text"].strip()
            if raw.startswith("```"): raw = "\n".join(raw.split("\n")[1:])
            if raw.rstrip().endswith("```"): raw = raw.rstrip()[:-3].strip()
            parsed = _json.loads(raw)
            field_proposals.extend(parsed.get("field_proposals", []))
            style_summary = parsed.get("style_summary", "")
            mood_keywords = parsed.get("mood_keywords", [])
        except Exception:
            mood_keywords = ["clean", "minimal", "confident"]
            style_summary = "The moodboard suggests a clean, professional aesthetic."
    else:
        mood_keywords = ["clean", "minimal", "confident", "modern"]
        style_summary = "The moodboard suggests a clean, minimal aesthetic with confident structure."
        field_proposals += [
            {"field_id": "brand_personality", "section": "Voice & Tone", "field_label": "Brand Personality",
             "proposed_value": "clean, minimal, confident, modern", "confidence": 0.65, "source": "moodboard"},
            {"field_id": "imagery_style", "section": "Imagery", "field_label": "Imagery Style",
             "proposed_value": "Clean, structured photography with natural lighting.", "confidence": 0.60, "source": "moodboard"},
        ]

    return {
        "colours": unique_colours,
        "style_summary": style_summary,
        "mood_keywords": mood_keywords,
        "field_proposals": field_proposals,
        "rules": [],
    }


@app.get("/moodboard/sessions")
async def get_moodboard_sessions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    import json as _json
    rows = db.execute(_sql_text(
        "SELECT id, created_at, business_description, customer_type, feelings, admired_brands, result_count "
        "FROM moodboard_sessions WHERE company_id = :cid ORDER BY created_at DESC LIMIT 10"
    ), {"cid": current_user.company_id}).fetchall()
    result = []
    for row in rows:
        feelings = []
        try:
            feelings = _json.loads(row[4] or "[]")
        except Exception:
            pass
        result.append({
            "id": row[0],
            "created_at": row[1],
            "business_description": row[2] or "",
            "customer_type": row[3] or "",
            "feelings": feelings,
            "admired_brands": row[5] or "",
            "result_count": row[6] or 0,
        })
    return result


def _run_moodboard_apis(
    *,
    website_description: str,
    unsplash_queries: list,
    dribbble_query: str,
    n_websites: int,
    n_photos: int,
    n_dribbble: int,
    api_key: str,
    tf_key: str,
    unsplash_key: str,
    dribbble_tok: str,
):
    """Shared helper: calls Claude→TinyFish, Unsplash, Dribbble based on weighting params."""
    import requests as _req, json as _json
    from concurrent.futures import ThreadPoolExecutor

    has_claude   = bool(api_key)   and not api_key.startswith("sk-ant-...")
    has_tf       = bool(tf_key)    and not tf_key.startswith("tf_...")
    has_unsplash = bool(unsplash_key) and not unsplash_key.startswith("your_unsplash")
    has_dribbble = bool(dribbble_tok) and not dribbble_tok.startswith("your_dribbble")

    websites, photos, design_work = [], [], []

    # Websites
    if n_websites > 0:
        websites_raw = []
        if has_claude:
            try:
                site_prompt = (
                    f"Suggest {n_websites} real, currently active websites with strong brand identities. "
                    f"Return ONLY a JSON array:\n"
                    f'[{{"url":"https://...","name":"Name","reason":"One sentence","aesthetic_tags":[],"industry":""}}]\n\n'
                    f"Request: {website_description}"
                )
                r = _req.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                    json={"model": "claude-haiku-4-5-20251001", "max_tokens": 800,
                          "messages": [{"role": "user", "content": site_prompt}]},
                    timeout=20,
                )
                r.raise_for_status()
                raw = r.json()["content"][0]["text"].strip()
                if raw.startswith("```"): raw = "\n".join(raw.split("\n")[1:])
                if raw.rstrip().endswith("```"): raw = raw.rstrip()[:-3].strip()
                websites_raw = _json.loads(raw)[:n_websites]
            except Exception:
                pass
        if not websites_raw:
            websites_raw = [{"url": "https://stripe.com", "name": "Stripe",
                              "reason": "Clean, professional aesthetic", "aesthetic_tags": [], "industry": ""}]
        if has_tf:
            with ThreadPoolExecutor(max_workers=4) as ex:
                futures = [ex.submit(_tinyfish_worker, item, tf_key) for item in websites_raw]
                for f in futures:
                    res = f.result()
                    if res: websites.append(res)
        else:
            mock_colours = {"primary": "#0066FF", "secondary": "#1a1a2e", "accent": "#e8f4fd"}
            for item in websites_raw:
                websites.append({**item, "colours": mock_colours, "heading_font": "Inter",
                                  "body_font": "Inter", "visual_summary": "Professional aesthetic.", "source": "website"})

    # Unsplash
    if n_photos > 0 and has_unsplash:
        seen_ids: set = set()
        queries = unsplash_queries[:3] or ["minimal professional photography"]
        per_q = max(3, (n_photos + len(queries) - 1) // len(queries))
        for query in queries:
            if len(photos) >= n_photos:
                break
            try:
                r = _req.get(
                    "https://api.unsplash.com/search/photos",
                    params={"query": query, "per_page": per_q, "orientation": "landscape"},
                    headers={"Authorization": f"Client-ID {unsplash_key}"},
                    timeout=15,
                )
                if r.status_code == 200:
                    for p in r.json().get("results", []):
                        if p.get("id") not in seen_ids and len(photos) < n_photos:
                            seen_ids.add(p["id"])
                            photos.append({
                                "url": p["urls"]["regular"],
                                "attribution_name": p["user"]["name"],
                                "attribution_url": p["user"]["links"]["html"],
                                "unsplash_page": p["links"]["html"],
                                "dominant_colour": p.get("color", "#888888"),
                                "alt_description": p.get("alt_description") or query,
                                "source": "unsplash",
                            })
            except Exception:
                pass
    elif n_photos > 0:
        photos = [{"url": "https://images.unsplash.com/photo-1497366216548-37526070297c?w=800",
                   "attribution_name": "Unsplash", "attribution_url": "https://unsplash.com",
                   "unsplash_page": "https://unsplash.com", "dominant_colour": "#c5cdd4",
                   "alt_description": "professional workspace", "source": "unsplash"}]

    # Dribbble
    if n_dribbble > 0 and has_dribbble:
        try:
            r = _req.get(
                "https://api.dribbble.com/v2/shots",
                params={"q": dribbble_query, "per_page": n_dribbble},
                headers={"Authorization": f"Bearer {dribbble_tok}"},
                timeout=15,
            )
            if r.status_code == 200:
                for shot in r.json():
                    design_work.append({
                        "url": shot["images"]["normal"],
                        "title": shot.get("title", ""),
                        "dribbble_url": shot.get("html_url", ""),
                        "source": "dribbble",
                    })
        except Exception:
            pass

    return websites, photos, design_work


@app.post("/moodboard/chat")
async def moodboard_chat(
    req: MoodboardChatRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    import requests as _req, json as _json

    api_key      = os.getenv("ANTHROPIC_API_KEY", "")
    tf_key       = os.getenv("TINYFISH_API_KEY", "")
    unsplash_key = os.getenv("UNSPLASH_ACCESS_KEY", "")
    dribbble_tok = os.getenv("DRIBBBLE_ACCESS_TOKEN", "")
    has_claude   = bool(api_key) and not api_key.startswith("sk-ant-...")

    # Get brand kit summary for context
    brand_kit = db.query(BrandKit).filter(
        BrandKit.company_id == current_user.company_id,
        BrandKit.is_active == True
    ).first()
    brand_summary = "No brand kit yet"
    if brand_kit:
        parts = []
        if brand_kit.primary_color: parts.append(f"Primary colour: {brand_kit.primary_color}")
        if brand_kit.tone_formal is not None: parts.append(f"Tone: {brand_kit.tone_formal}/100 formal")
        if brand_kit.customer_term: parts.append(f"Customers called: {brand_kit.customer_term}")
        if parts: brand_summary = ", ".join(parts)

    # Step 1: Claude interprets intent
    intent = {
        "understood": "Looking for brand inspiration matching your request",
        "search_focus": "general",
        "website_description": req.message,
        "unsplash_queries": [req.message],
        "dribbble_query": req.message,
        "style_keywords": [],
    }

    if has_claude:
        try:
            ctx_str = _json.dumps((req.session_context or [])[-6:])  # last 6 exchanges
            interpret_prompt = (
                f"You are helping a user explore brand moodboard inspiration.\n"
                f"Brand kit: {brand_summary}\n"
                f"Recent conversation: {ctx_str}\n"
                f'New message: "{req.message}"\n\n'
                f"Return ONLY valid JSON (no other text):\n"
                f'{{"understood":"one sentence confirming what you understood",'
                f'"search_focus":"typography|colours|photography|websites|logos|general",'
                f'"website_description":"description for website discovery",'
                f'"unsplash_queries":["2-3 Unsplash search terms"],'
                f'"dribbble_query":"one Dribbble search term",'
                f'"style_keywords":["3-5 style keywords"]}}'
            )
            r = _req.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": "claude-haiku-4-5-20251001", "max_tokens": 500,
                      "messages": [{"role": "user", "content": interpret_prompt}]},
                timeout=20,
            )
            r.raise_for_status()
            raw = r.json()["content"][0]["text"].strip()
            if raw.startswith("```"): raw = "\n".join(raw.split("\n")[1:])
            if raw.rstrip().endswith("```"): raw = raw.rstrip()[:-3].strip()
            intent = _json.loads(raw)
        except Exception:
            pass

    focus = intent.get("search_focus", "general")

    # Weighting by focus
    weights = {
        "typography":   (3, 2, 6),
        "colours":      (3, 6, 2),
        "photography":  (2, 8, 2),
        "websites":     (8, 2, 2),
        "logos":        (3, 2, 6),
        "general":      (4, 4, 4),
    }
    n_websites, n_photos, n_dribbble = weights.get(focus, (4, 4, 4))

    dribbble_q = intent.get("dribbble_query", req.message)
    if focus == "typography": dribbble_q = f"typography {dribbble_q}"
    if focus == "logos": dribbble_q = f"logo {dribbble_q}"

    websites, photos, design_work = _run_moodboard_apis(
        website_description=intent.get("website_description", req.message),
        unsplash_queries=intent.get("unsplash_queries", [req.message]),
        dribbble_query=dribbble_q,
        n_websites=n_websites, n_photos=n_photos, n_dribbble=n_dribbble,
        api_key=api_key, tf_key=tf_key, unsplash_key=unsplash_key, dribbble_tok=dribbble_tok,
    )

    return {
        "understood": intent.get("understood", "Got it! Here are some inspirations."),
        "search_focus": focus,
        "results": {"websites": websites, "photos": photos, "design_work": design_work},
        "total_count": len(websites) + len(photos) + len(design_work),
    }


@app.post("/moodboard/find-similar")
async def moodboard_find_similar(
    req: MoodboardFindSimilarRequest,
    current_user: User = Depends(get_current_user),
):
    import requests as _req, json as _json

    api_key      = os.getenv("ANTHROPIC_API_KEY", "")
    tf_key       = os.getenv("TINYFISH_API_KEY", "")
    unsplash_key = os.getenv("UNSPLASH_ACCESS_KEY", "")
    dribbble_tok = os.getenv("DRIBBBLE_ACCESS_TOKEN", "")
    has_claude   = bool(api_key) and not api_key.startswith("sk-ant-...")

    # Summarise selected cards
    summary_parts = []
    for c in req.selected_cards[:6]:
        src = c.get("source", "")
        if src == "website":
            summary_parts.append(f"Website: {c.get('name','')} — {c.get('reason','')} — tags: {c.get('aesthetic_tags',[])}")
        elif src in ("unsplash", "manual_url"):
            summary_parts.append(f"Photo: {c.get('alt_description','')} colour:{c.get('dominant_colour','')}")
        elif src == "dribbble":
            summary_parts.append(f"Design: {c.get('title','')}")
    cards_str = "\n".join(summary_parts) or "mixed brand inspiration"

    intent = {
        "understood": "Finding similar inspirations based on your selection",
        "website_description": "similar brand aesthetic",
        "unsplash_queries": ["similar aesthetic photography"],
        "dribbble_query": "brand identity design",
    }

    if has_claude:
        try:
            prompt = (
                f"Analyse these selected inspiration cards and generate search params to find similar content.\n"
                f"Selected:\n{cards_str}\n\n"
                f"Return ONLY valid JSON:\n"
                f'{{"understood":"brief description of pattern you see",'
                f'"website_description":"to find similar sites",'
                f'"unsplash_queries":["2-3 Unsplash terms"],'
                f'"dribbble_query":"one term"}}'
            )
            r = _req.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": "claude-haiku-4-5-20251001", "max_tokens": 400,
                      "messages": [{"role": "user", "content": prompt}]},
                timeout=20,
            )
            r.raise_for_status()
            raw = r.json()["content"][0]["text"].strip()
            if raw.startswith("```"): raw = "\n".join(raw.split("\n")[1:])
            if raw.rstrip().endswith("```"): raw = raw.rstrip()[:-3].strip()
            intent = _json.loads(raw)
        except Exception:
            pass

    websites, photos, design_work = _run_moodboard_apis(
        website_description=intent.get("website_description", "similar brand aesthetic"),
        unsplash_queries=intent.get("unsplash_queries", ["minimal photography"]),
        dribbble_query=intent.get("dribbble_query", "brand identity"),
        n_websites=3, n_photos=3, n_dribbble=3,
        api_key=api_key, tf_key=tf_key, unsplash_key=unsplash_key, dribbble_tok=dribbble_tok,
    )

    return {
        "understood": intent.get("understood", "Finding similar inspirations based on your selection"),
        "results": {"websites": websites, "photos": photos, "design_work": design_work},
        "total_count": len(websites) + len(photos) + len(design_work),
    }


# ─── Test / Sandbox Route ─────────────────────────────────────

@app.post("/sandbox")
def sandbox(req: EnforceRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Brand managers use this to test their rules before rolling out."""
    if len(req.text) > 5000:
        raise HTTPException(400, "Text too long. Max 5000 characters.")

    kit_query = db.query(BrandKit).filter(BrandKit.company_id == current_user.company_id)
    if req.brand_kit_id:
        kit = kit_query.filter(BrandKit.id == req.brand_kit_id).first()
    else:
        kit = kit_query.filter(BrandKit.is_active == True).first()

    if not kit:
        raise HTTPException(404, "No active brand kit found")

    result = enforce(req.text, kit, req.context, req.mode)
    return result

# ─── Public API (used by extension + external integrations) ──────

@app.post("/v1/enforce")
def enforce_endpoint(
    req: EnforceRequest,
    background_tasks: BackgroundTasks,
    company: Company = Depends(get_company_by_api_key),
    db: Session = Depends(get_db)
):
    """
    Main enforcement endpoint. Called by Chrome extension and external integrations.
    Requires X-API-Key header with company API key.
    """
    if len(req.text) > 10000:
        raise HTTPException(400, "Text too long. Max 10000 characters.")
    if not req.text.strip():
        return {"brand_score": 100, "violations": [], "rewritten": req.text, "summary": "No text to analyze."}

    kit_query = db.query(BrandKit).filter(BrandKit.company_id == company.id)
    if req.brand_kit_id:
        kit = kit_query.filter(BrandKit.id == req.brand_kit_id).first()
    else:
        kit = kit_query.filter(BrandKit.is_active == True).first()

    if not kit:
        raise HTTPException(404, "No active brand kit configured")

    result = enforce(req.text, kit, req.context, req.mode)

    # Log violation in background (non-blocking)
    def log_violation():
        log = ViolationLog(
            company_id=company.id,
            brand_kit_id=kit.id,
            context=req.context,
            violation_types=[v["type"] for v in result.get("violations", [])],
            violation_count=len(result.get("violations", [])),
            was_fixed=False,
            source_tool=req.context
        )
        db.add(log)
        db.commit()

    if result.get("violations"):
        background_tasks.add_task(log_violation)

    return result

@app.get("/v1/brand-kit")
def get_active_kit_public(company: Company = Depends(get_company_by_api_key), db: Session = Depends(get_db)):
    """Returns the active brand kit config (for extension to show settings to user)."""
    kit = db.query(BrandKit).filter(BrandKit.company_id == company.id, BrandKit.is_active == True).first()
    if not kit:
        raise HTTPException(404, "No active brand kit")
    # Return safe subset — don't expose compiled system prompt
    return {
        "id": kit.id,
        "name": kit.name,
        "primary_color": kit.primary_color,
        "approved_fonts": kit.approved_fonts,
        "customer_term": kit.customer_term,
        "emoji_policy": kit.emoji_policy
    }

# ─── Analytics Routes ─────────────────────────────────────────

@app.get("/analytics/overview")
def analytics_overview(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from sqlalchemy import func

    logs = db.query(ViolationLog).filter(ViolationLog.company_id == current_user.company_id)

    total_checks = logs.count()
    total_violations = db.query(func.sum(ViolationLog.violation_count)).filter(
        ViolationLog.company_id == current_user.company_id
    ).scalar() or 0

    # Last 30 days
    thirty_days_ago = datetime.utcnow() - timedelta(days=30)
    recent = logs.filter(ViolationLog.created_at >= thirty_days_ago)

    # Most common violation types
    all_logs = logs.all()
    type_counts = {}
    for log in all_logs:
        for vtype in (log.violation_types or []):
            type_counts[vtype] = type_counts.get(vtype, 0) + 1

    top_violations = sorted(type_counts.items(), key=lambda x: x[1], reverse=True)[:5]

    # Daily counts for last 30 days
    daily = db.query(
        func.date(ViolationLog.created_at).label("date"),
        func.count(ViolationLog.id).label("count")
    ).filter(
        ViolationLog.company_id == current_user.company_id,
        ViolationLog.created_at >= thirty_days_ago
    ).group_by(func.date(ViolationLog.created_at)).all()

    return {
        "total_checks": total_checks,
        "total_violations": total_violations,
        "recent_checks": recent.count(),
        "top_violation_types": [{"type": t, "count": c} for t, c in top_violations],
        "daily_counts": [{"date": str(d.date), "count": d.count} for d in daily]
    }

# ─── Team Management ──────────────────────────────────────────

@app.get("/team")
def list_team(current_user: User = Depends(get_admin_user), db: Session = Depends(get_db)):
    users = db.query(User).filter(User.company_id == current_user.company_id).all()
    return [{"id": u.id, "email": u.email, "role": u.role, "is_active": u.is_active} for u in users]

@app.post("/team/invite")
def invite_user(req: InviteUserRequest, current_user: User = Depends(get_admin_user), db: Session = Depends(get_db)):
    if db.query(User).filter(User.email == req.email).first():
        raise HTTPException(400, "Email already registered")

    # Create user with temp password — they'll reset it
    temp_password = uuid.uuid4().hex[:12]
    user = User(
        company_id=current_user.company_id,
        email=req.email,
        hashed_password=hash_password(temp_password),
        role=req.role
    )
    db.add(user)
    db.commit()

    # In production: send email with temp_password
    # For now: return it so admin can share manually
    return {"email": req.email, "temp_password": temp_password, "message": "Share this password with the user. They can change it after logging in."}

@app.delete("/team/{user_id}")
def remove_team_member(user_id: str, current_user: User = Depends(get_admin_user), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id, User.company_id == current_user.company_id).first()
    if not user:
        raise HTTPException(404, "User not found")
    if user.id == current_user.id:
        raise HTTPException(400, "Cannot remove yourself")
    db.delete(user)
    db.commit()
    return {"ok": True}

# ─── Stripe Routes ────────────────────────────────────────────

@app.post("/stripe/checkout")
def create_checkout(
    plan: str,
    current_user: User = Depends(get_admin_user),
    db: Session = Depends(get_db)
):
    company = db.query(Company).filter(Company.id == current_user.company_id).first()

    price_map = {
        "starter": os.getenv("STRIPE_PRICE_ID_STARTER"),
        "growth": os.getenv("STRIPE_PRICE_ID_GROWTH"),
    }
    price_id = price_map.get(plan)
    if not price_id:
        raise HTTPException(400, "Invalid plan")

    session = stripe.checkout.Session.create(
        payment_method_types=["card"],
        mode="subscription",
        customer_email=current_user.email,
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=f"{os.getenv('FRONTEND_URL')}/dashboard.html?subscribed=1",
        cancel_url=f"{os.getenv('FRONTEND_URL')}/dashboard.html?cancelled=1",
        metadata={"company_id": company.id}
    )
    return {"checkout_url": session.url}

@app.post("/stripe/webhook")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    payload = await request.body()
    sig = request.headers.get("stripe-signature")

    try:
        event = stripe.Webhook.construct_event(payload, sig, os.getenv("STRIPE_WEBHOOK_SECRET"))
    except Exception:
        raise HTTPException(400, "Invalid webhook")

    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        company_id = session["metadata"]["company_id"]
        company = db.query(Company).filter(Company.id == company_id).first()
        if company:
            company.stripe_customer_id = session.get("customer")
            company.stripe_subscription_id = session.get("subscription")
            # Determine plan from price
            # You'd check the line items in production
            company.plan = "starter"  # update based on actual price
            db.commit()

    if event["type"] in ["customer.subscription.deleted", "customer.subscription.paused"]:
        sub = event["data"]["object"]
        company = db.query(Company).filter(Company.stripe_subscription_id == sub["id"]).first()
        if company:
            company.plan = "trial"
            db.commit()

    return {"ok": True}

@app.get("/health")
def health():
    return {"status": "ok", "version": "1.0.0"}

# Serve frontend static files — must be last so API routes take priority
import os as _os
_frontend_dir = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "frontend")
if _os.path.isdir(_frontend_dir):
    app.mount("/", StaticFiles(directory=_frontend_dir, html=True), name="frontend")
