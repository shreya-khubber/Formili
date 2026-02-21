from sqlalchemy import Column, String, Integer, Boolean, DateTime, Text, ForeignKey, JSON
from sqlalchemy.orm import relationship
from database import Base
import uuid
from datetime import datetime

def generate_id():
    return str(uuid.uuid4())

class Company(Base):
    __tablename__ = "companies"
    id = Column(String, primary_key=True, default=generate_id)
    name = Column(String, nullable=False)
    slug = Column(String, unique=True, nullable=False)  # used as API key prefix
    api_key = Column(String, unique=True, nullable=False)
    stripe_customer_id = Column(String, nullable=True)
    stripe_subscription_id = Column(String, nullable=True)
    plan = Column(String, default="trial")  # trial | starter | growth | enterprise
    trial_ends_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    brand_kits = relationship("BrandKit", back_populates="company")
    users = relationship("User", back_populates="company")
    violations = relationship("ViolationLog", back_populates="company")

class BrandKit(Base):
    __tablename__ = "brand_kits"
    id = Column(String, primary_key=True, default=generate_id)
    company_id = Column(String, ForeignKey("companies.id"), nullable=False)
    name = Column(String, default="Default")  # companies can have multiple kits
    is_active = Column(Boolean, default=True)

    # Voice & Language
    tone_formal = Column(Integer, default=50)        # 0=casual, 100=formal
    tone_bold = Column(Integer, default=50)          # 0=gentle, 100=bold
    tone_concise = Column(Integer, default=50)       # 0=detailed, 100=concise
    banned_words = Column(JSON, default=list)        # ["synergy", "leverage"]
    preferred_alternatives = Column(JSON, default=dict)  # {"leverage": "use", "circle back": "follow up"}
    company_name_usage = Column(String, default="")  # "Always 'Acme', never 'the company'"
    customer_term = Column(String, default="customers")  # customers | clients | users | members
    oxford_comma = Column(Boolean, default=True)
    british_english = Column(Boolean, default=False)
    emoji_policy = Column(String, default="internal_only")  # never | internal_only | always_ok
    exclamation_policy = Column(String, default="sparingly")  # never | sparingly | ok
    reading_level = Column(String, default="professional")  # simple | professional | academic
    active_voice = Column(Boolean, default=True)

    # Visual Identity (stored as JSON for flexibility)
    primary_color = Column(String, default="")       # hex
    secondary_color = Column(String, default="")
    accent_color = Column(String, default="")
    approved_fonts = Column(JSON, default=list)      # ["DM Sans", "DM Mono"]
    logo_rules = Column(Text, default="")            # freeform description
    chart_colors = Column(JSON, default=list)        # ordered hex list for data series

    # Legal & Compliance
    banned_legal_phrases = Column(JSON, default=list)
    required_disclaimers = Column(JSON, default=dict)  # {"external_email": "Past performance..."}

    # Custom rules (freeform, goes into system prompt)
    custom_rules = Column(Text, default="")

    # Rules learned from uploaded brand documents (JSON array of rule objects)
    learned_custom_rules = Column(JSON, default=list)

    # Brand System Extensions
    brand_foundation    = Column(JSON, default=dict)   # mission, vision, promise, values, archetype, positioning, audience, is_not
    voice_tone_ext      = Column(JSON, default=dict)   # personality adjectives, context rules
    terminology_ext     = Column(JSON, default=dict)   # number/date/currency rules
    logo_system         = Column(JSON, default=dict)   # primary/secondary/icon/wordmark desc, clear space, min size, variants, dont_dos, approved_bgs, file_formats
    extended_colours    = Column(JSON, default=dict)   # primary/secondary/accent/neutral arrays with hex/rgb/cmyk/pantone, semantic, usage rules, forbidden combos
    typography_extended = Column(JSON, default=dict)   # type scale, weights, line heights, letter spacing, fallbacks, heading case, max line length
    imagery             = Column(JSON, default=dict)   # style, subjects, mood, colour treatment, avoid, sources, aspect ratios
    illustration        = Column(JSON, default=dict)   # style, stroke, corners, icon style, approved libs, usage rules
    graphic_elements    = Column(JSON, default=dict)   # brand device, pattern, dividers, asset locations
    layout_spacing      = Column(JSON, default=dict)   # grid columns, margins, spacing scale, border radius, shadow styles
    ui_components       = Column(JSON, default=dict)   # button styles, form styles, card styles, navigation, loading, empty, error states
    motion              = Column(JSON, default=dict)   # personality, easing, duration, reduced motion policy
    video               = Column(JSON, default=dict)   # style, pacing, music, thumbnails, captions, intro/outro, platforms
    print_stationery    = Column(JSON, default=dict)   # business card, letterhead, email signature, presentation template
    social_media_kit    = Column(JSON, default=dict)   # profile specs, post templates, hashtags, watermark, reply voice
    cobranding          = Column(JSON, default=dict)   # logo placement, size ratio, lockup rules, forbidden partner uses
    custom_sections     = Column(JSON, default=list)   # [{name: str, content: str}] user-defined brand sections

    # Compiled system prompt (generated from above, cached)
    compiled_prompt = Column(Text, default="")
    compiled_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    company = relationship("Company", back_populates="brand_kits")

class User(Base):
    __tablename__ = "users"
    id = Column(String, primary_key=True, default=generate_id)
    company_id = Column(String, ForeignKey("companies.id"), nullable=False)
    email = Column(String, unique=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    role = Column(String, default="member")  # admin | member
    is_active = Column(Boolean, default=True)
    onboarding_complete = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    company = relationship("Company", back_populates="users")

class ViolationLog(Base):
    __tablename__ = "violation_logs"
    id = Column(String, primary_key=True, default=generate_id)
    company_id = Column(String, ForeignKey("companies.id"), nullable=False)
    brand_kit_id = Column(String, nullable=True)
    context = Column(String, default="")  # email_external | slack | document | etc
    violation_types = Column(JSON, default=list)  # ["banned_word", "tone", "emoji"]
    violation_count = Column(Integer, default=0)
    was_fixed = Column(Boolean, default=False)
    source_tool = Column(String, default="")  # gmail | gdocs | notion | api
    created_at = Column(DateTime, default=datetime.utcnow)

    company = relationship("Company", back_populates="violations")

class WaitlistEntry(Base):
    __tablename__ = "waitlist_entries"
    id = Column(String, primary_key=True, default=generate_id)
    email = Column(String, unique=True, nullable=False)
    company_name = Column(String, default="")
    user_type = Column(String, default="")
    brand_challenge = Column(String, default="")
    joined_at = Column(DateTime, default=datetime.utcnow)
    ip_address = Column(String, default="")
