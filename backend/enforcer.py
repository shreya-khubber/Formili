import requests
import json
import os
from models import BrandKit

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
CLAUDE_MODEL = "claude-sonnet-4-6"

MOCK_MODE = not ANTHROPIC_API_KEY or ANTHROPIC_API_KEY.startswith("sk-ant-...")


def _call_claude(system_prompt: str, user_message: str, max_tokens: int = 2000) -> str:
    """Direct HTTP POST to the Anthropic Messages API. No SDK needed."""
    resp = requests.post(
        ANTHROPIC_URL,
        headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        },
        json={
            "model": CLAUDE_MODEL,
            "max_tokens": max_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_message}],
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["content"][0]["text"]


def _format_learned_rules(rules) -> str:
    if not rules:
        return ""
    lines = ["LEARNED BRAND RULES (extracted from your brand documents):"]
    for r in rules:
        rule_text = r.get("rule", "")
        category = r.get("category", "general")
        if rule_text:
            lines.append(f"- [{category.upper()}] {rule_text}")
    return "\n".join(lines) if len(lines) > 1 else ""


def compile_system_prompt(kit: BrandKit) -> str:
    tone_formal  = kit.tone_formal  if kit.tone_formal  is not None else 50
    tone_bold    = kit.tone_bold    if kit.tone_bold    is not None else 50
    tone_concise = kit.tone_concise if kit.tone_concise is not None else 50

    tone_description = []
    if tone_formal > 70:
        tone_description.append("formal and professional")
    elif tone_formal < 30:
        tone_description.append("casual and conversational")
    else:
        tone_description.append("balanced — not too formal, not too casual")

    if tone_bold > 70:
        tone_description.append("bold and confident")
    elif tone_bold < 30:
        tone_description.append("gentle and empathetic")

    if tone_concise > 70:
        tone_description.append("concise and punchy — short sentences, no fluff")
    elif tone_concise < 30:
        tone_description.append("detailed and thorough — explain fully")

    banned = ", ".join(kit.banned_words) if kit.banned_words else "none specified"

    alternatives_text = ""
    if kit.preferred_alternatives:
        pairs = [f'"{k}" → "{v}"' for k, v in kit.preferred_alternatives.items()]
        alternatives_text = "Preferred alternatives: " + "; ".join(pairs)

    emoji_rule = {
        "never": "Never use emojis under any circumstances.",
        "internal_only": "Emojis are only acceptable in internal communications, never in external ones.",
        "always_ok": "Emojis are acceptable but use sparingly."
    }.get(kit.emoji_policy, "")

    exclamation_rule = {
        "never": "Never use exclamation marks.",
        "sparingly": "Use exclamation marks very sparingly — maximum one per message, only when genuinely enthusiastic.",
        "ok": "Exclamation marks are fine."
    }.get(kit.exclamation_policy, "")

    english_variant = "British English (use -ise spellings, 'whilst', etc.)" if kit.british_english else "American English"

    prompt = f"""You are a brand voice enforcement system for a company.

BRAND VOICE PROFILE:
Tone: {', '.join(tone_description)}
English variant: {english_variant}
Oxford comma: {"always use it" if kit.oxford_comma else "do not use it"}
Voice: {"Prefer active voice over passive voice." if kit.active_voice else "Passive voice is acceptable."}
Reading level: {kit.reading_level}

COMPANY TERMINOLOGY:
- Refer to the company as: {kit.company_name_usage if kit.company_name_usage else "as specified in context"}
- Refer to customers/users as: {kit.customer_term}

BANNED WORDS AND PHRASES (never use these):
{banned}

{alternatives_text}

EMOJI POLICY:
{emoji_rule}

EXCLAMATION MARKS:
{exclamation_rule}

{"LEGAL — BANNED PHRASES (flag as high severity): " + ", ".join(kit.banned_legal_phrases) if kit.banned_legal_phrases else ""}

ADDITIONAL BRAND RULES:
{kit.custom_rules if kit.custom_rules else "None."}

{_format_learned_rules(kit.learned_custom_rules)}

---

YOUR TASK:
You will receive text and must return a JSON object with this exact structure:

{{
  "brand_score": <integer 0-100, where 100 = perfect brand compliance>,
  "violations": [
    {{
      "id": "<unique string like 'v1', 'v2'>",
      "type": "<one of: banned_word | tone | emoji | exclamation | legal | formatting | terminology>",
      "severity": "<low | medium | high>",
      "original_text": "<exact substring from input that has the issue>",
      "message": "<one sentence explaining the issue>",
      "suggestion": "<the corrected version of just that substring>"
    }}
  ],
  "rewritten": "<the full text rewritten to comply with brand guidelines>",
  "summary": "<one sentence summary of the main issues found>"
}}

If there are no violations, return brand_score: 100, empty violations array, rewritten = original text, and summary = "No brand issues found."

IMPORTANT:
- original_text must be an EXACT substring of the input text (copy it character for character)
- Keep rewrites minimal — only change what violates guidelines, preserve the meaning and structure
- Only flag real violations, do not invent issues
- Return ONLY the JSON object, no other text
"""
    return prompt


def _mock_enforce(text: str) -> dict:
    import random
    mock_violations_pool = [
        {"id": "v1", "type": "banned_word", "severity": "medium", "original_text": "circle back", "message": "'circle back' is a banned phrase.", "suggestion": "follow up"},
        {"id": "v2", "type": "tone", "severity": "low", "original_text": "Hey!", "message": "Greeting is too casual for external communications.", "suggestion": "Hello,"},
        {"id": "v3", "type": "banned_word", "severity": "high", "original_text": "leverage", "message": "'leverage' is a banned buzzword.", "suggestion": "use"},
        {"id": "v4", "type": "exclamation", "severity": "low", "original_text": "synergy!", "message": "Exclamation mark used — policy allows maximum one per message.", "suggestion": "synergy"},
        {"id": "v5", "type": "terminology", "severity": "medium", "original_text": "users", "message": "Refer to 'users' as 'clients' per brand terminology.", "suggestion": "clients"},
    ]
    words_in_text = text.lower()
    matching = [v for v in mock_violations_pool if v["original_text"].lower() in words_in_text]
    violations = matching[:2] if matching else random.sample(mock_violations_pool, min(2, len(mock_violations_pool)))
    score = max(30, 100 - len(violations) * 20 - random.randint(0, 10))
    rewritten = text
    for v in violations:
        rewritten = rewritten.replace(v["original_text"], v["suggestion"])
    return {
        "brand_score": score,
        "violations": violations,
        "rewritten": rewritten,
        "summary": f"{len(violations)} brand issue{'s' if len(violations) != 1 else ''} found. [MOCK MODE — add real ANTHROPIC_API_KEY to .env to enable AI analysis]"
    }


def enforce(text: str, kit: BrandKit, context: str = "general", mode: str = "both") -> dict:
    if MOCK_MODE:
        return _mock_enforce(text)

    system_prompt = kit.compiled_prompt if kit.compiled_prompt else compile_system_prompt(kit)

    user_message = f"""Context: {context}
Mode: {mode}

Text to analyze:
---
{text}
---

Return the JSON analysis."""

    raw = _call_claude(system_prompt, user_message, max_tokens=2000)
    raw = raw.strip()

    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]

    return json.loads(raw)
