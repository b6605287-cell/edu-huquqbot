"""Gemini → Groq umumiy AI mijoz (AI ustoz — extras11 — shu modul orqali ishlaydi).

Kalitlar faqat .env da: GEMINI_API_KEY, GROQ_API_KEY. Qo'shimcha kutubxona kerak emas (aiohttp aiogram bilan keladi).
Modellar: settings.ai_model_gemini / ai_model_groq (admin /ai model ...), yoki GEMINI_MODEL / GROQ_MODEL, yoki default.
Avval Gemini, u xato bersa (limit, tarmoq, bo'sh javob) — Groq.
"""
import logging, os

import aiohttp

TIMEOUT = 40
GEMINI_DEFAULT = "gemini-flash-latest"
GROQ_DEFAULT = "llama-3.3-70b-versatile"


def key_of(name):
    return os.getenv("GEMINI_API_KEY" if name == "gemini" else "GROQ_API_KEY", "").strip()


def has_key():
    return bool(key_of("gemini") or key_of("groq"))


async def model_name(name, get_setting=None):
    env = os.getenv("GEMINI_MODEL" if name == "gemini" else "GROQ_MODEL", "").strip()
    default = env or (GEMINI_DEFAULT if name == "gemini" else GROQ_DEFAULT)
    if get_setting:
        return str(await get_setting(f"ai_model_{name}", default) or default)
    return default


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") if isinstance(b, dict) else getattr(b, "text", "") for b in content)
    return str(content or "")


def _norm(msgs):
    """Xabarlarni {'role': user|assistant, 'content': str} ko'rinishiga keltiradi: bo'shlarni tashlaydi,
    ketma-ket bir xil rolni birlashtiradi, birinchisi doim user bo'ladi."""
    out = []
    for m in msgs or []:
        role = "assistant" if m.get("role") == "assistant" else "user"
        t = _text_of(m.get("content"))
        if not t.strip():
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n" + t
        else:
            out.append({"role": role, "content": t})
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


async def _post(url, headers, body):
    timeout = aiohttp.ClientTimeout(total=TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(url, headers=headers, json=body) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status} {(await r.text())[:150]}")
            return await r.json()


async def _gemini(system, msgs, max_tokens, get_setting):
    model = await model_name("gemini", get_setting)
    data = await _post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        {"x-goog-api-key": key_of("gemini"), "Content-Type": "application/json"},
        {"systemInstruction": {"parts": [{"text": system}]},
         "contents": [{"role": "model" if m["role"] == "assistant" else "user",
                       "parts": [{"text": m["content"]}]} for m in msgs],
         # fikrlash tokenlari ham shu limitdan ayriladi, shuning uchun zaxira bilan
         "generationConfig": {"temperature": 0.4, "maxOutputTokens": int(max_tokens) + 2000}})
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


async def _groq(system, msgs, max_tokens, get_setting):
    model = await model_name("groq", get_setting)
    data = await _post(
        "https://api.groq.com/openai/v1/chat/completions",
        {"Authorization": f"Bearer {key_of('groq')}", "Content-Type": "application/json"},
        {"model": model, "temperature": 0.4, "max_tokens": int(max_tokens) + 200,
         "messages": [{"role": "system", "content": system}] + msgs})
    return data["choices"][0]["message"]["content"]


async def chat(system, msgs, max_tokens=800, get_setting=None):
    """(matn, provayder). Ikkala provayder ham ishlamasa RuntimeError."""
    msgs = _norm(msgs)
    if not msgs:
        raise RuntimeError("bo'sh suhbat")
    errs = []
    for name, fn in (("Gemini", _gemini), ("Groq", _groq)):
        if not key_of(name.lower()):
            errs.append(f"{name}: kalit yo'q")
            continue
        try:
            text = (await fn(system, msgs, max_tokens, get_setting) or "").strip()
            if text:
                return text, name
            errs.append(f"{name}: bo'sh javob")
        except Exception as e:
            logging.warning("AI %s xato: %s", name, e)
            errs.append(f"{name}: {e}")
    raise RuntimeError("; ".join(errs))
