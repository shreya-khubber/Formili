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

app = FastAPI(title="Brand Voice Enforcer API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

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
        "user": {"id": user.id, "email": user.email, "role": user.role}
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
        "user": {"id": user.id, "email": user.email, "role": user.role}
    }

@app.get("/auth/me")
def me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    company = db.query(Company).filter(Company.id == current_user.company_id).first()
    return {
        "user": {"id": current_user.id, "email": current_user.email, "role": current_user.role},
        "company": {"id": company.id, "name": company.name, "api_key": company.api_key, "plan": company.plan}
    }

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
