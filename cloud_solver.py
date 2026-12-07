import os
import sys
import time
import json
import base64
import hashlib
import hmac
import re
import threading
from datetime import datetime
from bottle import Bottle, request, response, static_file, BaseRequest
from waitress import serve
import concurrent.futures
import cv2
import numpy as np
import requests

# Zwiększenie limitu body w Bottle do 25 MB (dla dużych plików PDF i zdjęć z telefonu)
BaseRequest.MEMFILE_MAX = 25 * 1024 * 1024

ai_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)

if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

# =========================================================================
# KONFIGURACJA ŚRODOWISKA I ŚCIEŻEK
# =========================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FINAL_PHOTOS_DIR = os.path.join(BASE_DIR, "final_photos")
CAPTURED_DIR = os.path.join(BASE_DIR, "captured_photos")
NOTE_DIR = os.path.join(BASE_DIR, "note_attachments")
WATCH_TEMPLATE_PATH = os.path.join(BASE_DIR, "watch_template.html")
FOTO_TEMPLATE_PATH = os.path.join(BASE_DIR, "foto_template.html")
SOLUTION_FILE = os.path.join(BASE_DIR, "latest_solution.json")
AI_MODE_FILE = os.path.join(BASE_DIR, "ai_mode.json")
NOTE_STATE_FILE = os.path.join(BASE_DIR, "note_state.json")
LIVE_FRAME_PATH = os.path.join(FINAL_PHOTOS_DIR, "latest_live_frame.jpg")

os.makedirs(FINAL_PHOTOS_DIR, exist_ok=True)
os.makedirs(CAPTURED_DIR, exist_ok=True)
os.makedirs(NOTE_DIR, exist_ok=True)

SERVER_BOOT_ID = str(int(time.time()))
AI_ENABLED = True
SOLVER_MODEL = "claude-opus-5-5"
ANTHROPIC_API_KEY = ""
PHONE_PIN = ""
PHONE_TOKEN_SECRET = "xiao-phone-auth-v1"
DEFAULT_PHONE_PIN_HASH = "74e5927a9ac148915bbfea9b0e1e0ea4a6558abe1513b00104c2b8b8543ffdaf"

state_lock = threading.Lock()
solve_lock = threading.Lock()

# Licznik generacji sesji — kliknięcie STOP inkrementuje go i unieważnia trwające zapytania AI
session_generation_id = 1
clear_epoch = 0


def load_ai_mode():
    global AI_ENABLED
    AI_ENABLED = True
    if os.path.exists(AI_MODE_FILE):
        try:
            with open(AI_MODE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
                if "ai_enabled" in d:
                    AI_ENABLED = bool(d.get("ai_enabled", True))
        except Exception:
            pass


def save_ai_mode(enabled):
    global AI_ENABLED
    AI_ENABLED = enabled
    try:
        with open(AI_MODE_FILE, "w", encoding="utf-8") as f:
            json.dump({"ai_enabled": AI_ENABLED}, f)
    except Exception as e:
        print(f"[AI MODE] Błąd zapisu: {e}")


load_ai_mode()


def reload_env():
    global AI_ENABLED, SOLVER_MODEL, ANTHROPIC_API_KEY, PHONE_PIN, PHONE_TOKEN_SECRET
    has_user_ai_override = os.path.exists(AI_MODE_FILE)

    if not has_user_ai_override and "AI_ENABLED" in os.environ:
        AI_ENABLED = (os.environ["AI_ENABLED"].strip().lower() in ("true", "1", "yes"))
    if "SOLVER_MODEL" in os.environ:
        v = os.environ["SOLVER_MODEL"].strip()
        if v:
            SOLVER_MODEL = v
    else:
        SOLVER_MODEL = "claude-opus-5-5"
    if "ANTHROPIC_API_KEY" in os.environ:
        v = os.environ["ANTHROPIC_API_KEY"].strip()
        if v:
            ANTHROPIC_API_KEY = v
    if "PHONE_PIN" in os.environ:
        v = os.environ["PHONE_PIN"].strip()
        if v:
            PHONE_PIN = v
    if "PHONE_TOKEN_SECRET" in os.environ:
        v = os.environ["PHONE_TOKEN_SECRET"].strip()
        if v:
            PHONE_TOKEN_SECRET = v

    env_file = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k, v = k.strip(), v.strip().strip('"').strip("'")
                        if k == "AI_ENABLED" and not has_user_ai_override:
                            AI_ENABLED = (v.lower() in ("true", "1", "yes"))
                        elif k == "SOLVER_MODEL" and v:
                            SOLVER_MODEL = v
                        elif k == "ANTHROPIC_API_KEY" and v:
                            ANTHROPIC_API_KEY = v
                        elif k == "PHONE_PIN" and v:
                            PHONE_PIN = v
                        elif k == "PHONE_TOKEN_SECRET" and v:
                            PHONE_TOKEN_SECRET = v
        except Exception as e:
            print(f"[ENV] Błąd wczytywania .env: {e}")


reload_env()


def _get_pin_digest():
    reload_env()
    if PHONE_PIN:
        return hashlib.sha256(PHONE_PIN.encode("utf-8")).hexdigest()
    return DEFAULT_PHONE_PIN_HASH


def verify_phone_pin(candidate):
    cand = (candidate or "").strip()
    if not cand:
        return False
    cand_hash = hashlib.sha256(cand.encode("utf-8")).hexdigest()
    return hmac.compare_digest(cand_hash, _get_pin_digest())


def get_expected_phone_token():
    secret = _get_pin_digest()
    salt = PHONE_TOKEN_SECRET or "xiao-phone-auth-v1"
    return hmac.new(salt.encode("utf-8"), secret.encode("utf-8"), hashlib.sha256).hexdigest()


def is_phone_authorized(req):
    token = (req.headers.get("X-Phone-Token") or req.query.get("token") or req.get_cookie("xiao_phone_token") or "").strip()
    if not token:
        return False
    return hmac.compare_digest(token, get_expected_phone_token())


# =========================================================================
# NOTATKA UŻYTKOWNIKA (PROMPT + ZAŁĄCZNIK PDF / OBRAZ / TEKST)
# =========================================================================
note_state = {
    "prompt": "",
    "filename": "",
    "mime_type": "",
    "file_path": "",
    "file_size": 0,
    "updated_at": ""
}


def load_note_state():
    global note_state
    if os.path.exists(NOTE_STATE_FILE):
        try:
            with open(NOTE_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    note_state.update(data)
                    fp = note_state.get("file_path", "")
                    if fp and not os.path.exists(fp):
                        note_state["filename"] = ""
                        note_state["mime_type"] = ""
                        note_state["file_path"] = ""
                        note_state["file_size"] = 0
        except Exception as e:
            print(f"[NOTE] Błąd odczytu notatki: {e}")


def save_note_state():
    try:
        with open(NOTE_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(note_state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[NOTE] Błąd zapisu notatki: {e}")


def get_note_summary():
    has_prompt = bool((note_state.get("prompt") or "").strip())
    fp = note_state.get("file_path") or ""
    has_file = bool(fp and os.path.exists(fp) and note_state.get("filename"))
    return {
        "active": has_prompt or has_file,
        "has_prompt": has_prompt,
        "prompt": note_state.get("prompt", ""),
        "has_file": has_file,
        "filename": note_state.get("filename", "") if has_file else "",
        "mime_type": note_state.get("mime_type", "") if has_file else "",
        "file_size": note_state.get("file_size", 0) if has_file else 0,
        "updated_at": note_state.get("updated_at", "")
    }


load_note_state()

# =========================================================================
# STAN BIEŻĄCEJ SESJI ZADAŃ (BEZ SAMOISTNEGO ZNIKANIA)
# =========================================================================
session_entries = []  # lista słowników: {"time": "HH:MM:SS", "html": "...", "plain_hint": "..."}

latest_solution = {
    "status": "idle",
    "stage": 0,
    "stage_text": "",
    "html": "",
    "time": "",
    "hash": "boot_" + SERVER_BOOT_ID,
    "ai_enabled": AI_ENABLED,
    "clear_epoch": 0,
    "server_boot_id": SERVER_BOOT_ID
}


def rebuild_combined_session_html():
    """Buduje łączny kod HTML wszystkich rozwiązań w bieżącej sesji (najnowsze na górze)."""
    if not session_entries:
        return ""
    parts = []
    total = len(session_entries)
    for idx, item in enumerate(reversed(session_entries)):
        num_label = total - idx
        t_str = item.get("time", "")
        header_chip = (
            f'<div style="display:flex;justify-content:space-between;align-items:center;'
            f'font-size:10px;color:#64748b;margin:{("0 0 6px 0" if idx == 0 else "18px 0 6px 0")};'
            f'padding:3px 8px;background:#070b14;border:1px solid #1e293b;border-radius:999px;">'
            f'<span style="color:#38bdf8;font-weight:800;">STRZAŁ #{num_label}</span>'
            f'<span>{t_str}</span></div>'
        )
        parts.append(header_chip + item.get("html", ""))
    return "\n".join(parts)


def persist_session_state():
    try:
        payload = {
            "latest_solution": latest_solution,
            "session_entries": session_entries,
            "clear_epoch": clear_epoch
        }
        with open(SOLUTION_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[SESSION] Błąd zapisu stanu: {e}")


def load_persisted_session_state():
    global latest_solution, session_entries, clear_epoch
    if not os.path.exists(SOLUTION_FILE):
        return
    try:
        with open(SOLUTION_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "session_entries" in data:
            session_entries = data.get("session_entries") or []
            clear_epoch = int(data.get("clear_epoch", 0))
            saved_sol = data.get("latest_solution") or {}
            if session_entries:
                latest_solution["status"] = "ready"
                latest_solution["html"] = rebuild_combined_session_html()
                latest_solution["time"] = saved_sol.get("time", "")
                latest_solution["hash"] = saved_sol.get("hash", "restored_" + SERVER_BOOT_ID)
        elif isinstance(data, dict) and data.get("html") and data.get("status") == "ready":
            # Kompatybilność ze starszym plikiem latest_solution.json
            session_entries = [{"time": data.get("time", ""), "html": data.get("html", "")}]
            latest_solution["status"] = "ready"
            latest_solution["html"] = rebuild_combined_session_html()
            latest_solution["time"] = data.get("time", "")
            latest_solution["hash"] = data.get("hash", "legacy_" + SERVER_BOOT_ID)
    except Exception as e:
        print(f"[SESSION] Błąd wczytywania sesji: {e}")


load_persisted_session_state()

burst_accumulator = {}
app = Bottle()

# =========================================================================
# GŁÓWNY PROMPT SYSTEMOWY CLAUDE OPUS (LATEX / KATEX + WYKRESY SVG + ZERO ODRZUCEŃ)
# =========================================================================
OPUS_SOLVER_PROMPT = """Jesteś profesorem nauk ścisłych, inżynierii i matematyki wyższej.
Twoim celem jest dokładne odczytanie ze zdjęcia wszystkich zadań i przedstawienie PEŁNEGO, BEZBŁĘDNEGO rozwiązania krok po kroku.

BEZWZGLĘDNY NAKAZ ROZWIĄZYWANIA:
- NIGDY, pod żadnym pozorem nie odrzucaj zdjęcia! Nie pisz, że zdjęcie jest ciemne, niewyraźne, ucięte ani nie proś o ponowne wykonanie!
- Twoim bezwzględnym zadaniem jest wytężenie wzroku, odczytanie wszystkich widocznych wzorów, cyfr, symboli i tekstu (nawet w głębokim cieniu lub przy słabym oświetleniu) i ROZWIĄZANIE ZADANIA.
- Jeśli jakiejś cyfry lub indeksu nie widać ze 100% pewnością z powodu cienia, przyjmij najbardziej logiczną i prawdopodobną wartość matematyczną oraz dokończ pełne obliczenia!
- Jeżeli użytkownik dołączył własną NOTATKĘ lub dokument PDF (np. wzory z wykładu, metodę zapisu, wytyczne prowadzącego), BEZWZGLĘDNIE stosuj się do tych wytycznych i oznaczeń!

ZASADY FORMATOWANIA DLA SMARTWATCHA (AMOLED):
1. ZERO powitań, komentarzy wstępnych, pogawędek czy usprawiedliwień.
2. Zwróć czysty kod HTML przygotowany pod głębokie czarne tło (#000000).
3. Do wszelkich wzorów, liczb i jednostek używaj LaTeX / KaTeX:
   - Blokowe: $$ ... $$
   - W tekście: $ ... $
   - Zawsze czytelne ułamki: \\frac{a}{b}, jednostki: \\text{V}, \\text{A}, \\text{s}, całki: \\int ... dx.
4. Jeśli zadanie dotyczy obwodu, belki, wykresu przebiegu, geometrii lub układu, ZAWSZE wygeneruj czytelny, profesjonalny wykres lub schemat wektorowy inline <svg viewBox="..." xmlns="http://www.w3.org/2000/svg"> w opakowaniu <div class="schematic-box"><div class="schematic-tag">...</div><svg ...>...</svg></div> z ciemnym tłem (#000000) i jasnymi liniami (#38bdf8, #10b981, #fbbf24).
5. Każdy krok obliczeń zamknij w <div class="calc-step"><div class="step-num">Krok ...</div>...</div>. Listy wypunktowane i numerowane twórz standardowo przez <ul><li>...</li></ul> albo <ol><li>...</li></ol>, albo w osobnych liniach <div>.
6. Zamknij każde zadanie w tagu <article class="full-task">. Ramka wyniku końcowego MUSI być PIERWSZYM elementem wewnątrz article (na samej górze, zaraz pod otwarciem <article class="full-task">, przed krokami i przed tytułem):
   <div class="result-box"><div class="result-label">WYNIK KOŃCOWY</div><div class="result-val">...</div></div>
7. ZASADY DLA <div class="result-val"> (EKRAN OKRĄGŁEGO ZEGARKA ~250px SZEROKOŚCI):
   - Pisz BARDZO ZWIĘŹLE (krótkie hasła/wyniki mieszczące się w 28-32 znakach w linii).
   - Każda pozycja w osobnej linii: <div class="res-line">...</div>.
   - ZAKAZ używania $$...$$ oraz \\text{...} do całych zdań lub list odpowiedzi w result-val! Słowa pisz ZWYKŁYM tekstem HTML, a znaków $...$ używaj WYŁĄCZNIE do pojedynczych krótkich symboli lub wzorów (np. $\\text{PKB}_{\\text{baz}} = \\text{PKB}_{\\text{ryn}} - \\text{pod.}$ albo $x = 5\\text{ A}$).
   - Przykład poprawnego result-val:
     <div class="result-line">1) inflacja = wzrost cen</div>
     <div class="res-line">2) $I^{\\circ}$ NBP, $II^{\\circ}$ komerc.</div>
     <div class="res-line">5) $\\text{PKB}_{\\text{baz}} = \\text{PKB}_{\\text{ryn}} - T_{\\text{pośr}}$</div>
"""


def build_note_content_blocks():
    """Buduje bloki załącznika i tekstu z notatki 📝 dla zapytania do Claude Opus."""
    blocks = []
    note_info = get_note_summary()

    if note_info["has_file"]:
        fp = note_state.get("file_path", "")
        mime = (note_state.get("mime_type") or "").lower()
        fname = note_state.get("filename") or "zalacznik"
        try:
            with open(fp, "rb") as f:
                raw_bytes = f.read()

            if mime == "application/pdf" or fname.lower().endswith(".pdf"):
                b64_pdf = base64.b64encode(raw_bytes).decode("utf-8")
                blocks.append({
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": b64_pdf
                    }
                })
                blocks.append({
                    "type": "text",
                    "text": f"[Załączony wyżej dokument PDF '{fname}' to materiał pomocniczy / wzory / wytyczne użytkownika — korzystaj z niego przy rozwiązywaniu zdjęcia zadania.]"
                })
            elif mime.startswith("image/") or fname.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
                img_mime = mime if mime.startswith("image/") else "image/jpeg"
                if fname.lower().endswith(".png"):
                    img_mime = "image/png"
                elif fname.lower().endswith(".webp"):
                    img_mime = "image/webp"
                b64_img = base64.b64encode(raw_bytes).decode("utf-8")
                blocks.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": img_mime,
                        "data": b64_img
                    }
                })
                blocks.append({
                    "type": "text",
                    "text": f"[Powyższy obraz '{fname}' to notatka / tablica wzorów użytkownika — uwzględnij go podczas rozwiązywania właściwego zdjęcia zadania poniżej.]"
                })
            else:
                txt_content = raw_bytes.decode("utf-8", errors="replace")[:30000]
                blocks.append({
                    "type": "text",
                    "text": f"=== ZAŁĄCZONY PLIK Z NOTATKI ({fname}) ===\n{txt_content}\n=== KONIEC PLIKU ==="
                })
        except Exception as e:
            print(f"[NOTE] Błąd dołączania pliku notatki: {e}")

    user_prompt = (note_state.get("prompt") or "").strip()
    if user_prompt:
        blocks.append({
            "type": "text",
            "text": f"=== WAŻNA NOTATKA / INSTRUKCJA UŻYTKOWNIKA ===\n{user_prompt}\n=== KONIEC NOTATKI ==="
        })

    return blocks


def run_opus_solver(full_image_path):
    reload_env()
    if not ANTHROPIC_API_KEY:
        print("[OPUS] Brak ANTHROPIC_API_KEY!")
        return ""
    if not os.path.exists(full_image_path):
        return ""

    headers = {
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json"
    }

    blocks = []

    # 1. Notatka użytkownika (PDF / wzory / własny prompt)
    blocks.extend(build_note_content_blocks())

    # 2. Krótki kontekst poprzedniego zadania z bieżącej sesji (jeśli istnieje)
    with state_lock:
        if session_entries:
            prev_html = session_entries[-1].get("html", "")
            prev_plain = re.sub(r"<[^>]+>", " ", prev_html)
            prev_plain = re.sub(r"\s+", " ", prev_plain).strip()[:1800]
            if prev_plain:
                blocks.append({
                    "type": "text",
                    "text": f"[Kontekst poprzedniego rozwiązania w bieżącej sesji (na wypadek kontynuacji zadania): {prev_plain}]"
                })

    # 3. Pojedyncze pełne zdjęcie zadania w wysokiej ostrości
    with open(full_image_path, "rb") as f:
        b64_shot = base64.b64encode(f.read()).decode("utf-8")

    blocks.append({
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/jpeg",
            "data": b64_shot
        }
    })
    blocks.append({
        "type": "text",
        "text": "Oto nowe zdjęcie zadania do rozwiązania. Odczytaj dokładnie wszystkie dane i podaj kompletne rozwiązanie krok po kroku z wzorami KaTeX ($$...$$) oraz schematem/wykresem SVG (jeśli pasuje do zadania):"
    })

    payload = {
        "model": SOLVER_MODEL or "claude-opus-5-5",
        "max_tokens": 8192,
        "system": OPUS_SOLVER_PROMPT,
        "messages": [{"role": "user", "content": blocks}]
    }

    try:
        r = requests.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload, timeout=90)
        if r.status_code == 200:
            data = r.json()
            text = "".join(x.get("text", "") for x in data.get("content", []))
            clean = re.sub(r"^```(?:html)?\s*", "", text.strip())
            clean = re.sub(r"\s*```$", "", clean)
            return clean
        else:
            print(f"[OPUS] Błąd API {r.status_code}: {r.text[:400]}")
    except Exception as e:
        print(f"[OPUS] Wyjątek połączenia: {e}")
    return ""


# =========================================================================
# PODGLĄD ZDJĘCIA W TRYBIE TESTOWYM (AI WYŁĄCZONE - KOSZT 0 ZŁ)
# =========================================================================
def generate_photo_test_html(full_enhanced_path, mean_brightness, capture_time):
    thumb_b64 = ""
    if os.path.exists(full_enhanced_path):
        with open(full_enhanced_path, "rb") as f:
            thumb_b64 = base64.b64encode(f.read()).decode("utf-8")

    if mean_brightness < 60.0:
        badge = '<span style="color:#ef4444; background:#450a0a; padding:2px 8px; border-radius:4px; font-weight:bold;">CIEMNO (&lt;60)</span>'
        tip = "Mało światła w kadrze - doświetl kartkę."
    elif mean_brightness < 110.0:
        badge = '<span style="color:#f59e0b; background:#451a03; padding:2px 8px; border-radius:4px; font-weight:bold;">ŚREDNIA JASNOŚĆ (60-110)</span>'
        tip = "Naturalny kadr. Możesz włączyć AI."
    else:
        badge = '<span style="color:#10b981; background:#064e3b; padding:2px 8px; border-radius:4px; font-weight:bold;">DOBRA EKSPOZYCJA (&gt;110)</span>'
        tip = "Papier jasny, tekst wyraźny."

    img_html = (
        f"<img src='data:image/jpeg;base64,{thumb_b64}' style='max-width: 100%; height: auto; border-radius: 6px; border: 1px solid #334155; display: block; margin: 8px auto;' />"
        if thumb_b64 else "<div style='color: #64748b;'>Brak zdjęcia</div>"
    )

    return f"""
    <div style="background: #1e1b4b; border: 1.5px solid #6366f1; border-radius: 8px; padding: 8px 10px; margin-bottom: 10px; font-size: 11px; display: flex; justify-content: space-between; align-items: center;">
      <span style="color: #a5b4fc; font-weight: 800;">📷 TEST KADRU (AI WYŁĄCZONE)</span>
      <span style="color: #c7d2fe;">{capture_time}</span>
    </div>

    <div style="background: #090d16; border: 1px solid #1e293b; border-radius: 8px; padding: 8px; margin-bottom: 14px; text-align: center;">
      {img_html}
      <div style="font-size: 11px; color: #cbd5e1; text-align: left; padding: 4px 6px; line-height: 1.6;">
        <div>Średnia jasność: <strong>{round(mean_brightness, 1)} / 255</strong></div>
        <div style="margin-top:2px;">Ocena: {badge}</div>
        <div style="color: #94a3b8; font-size: 10px; margin-top: 4px;">{tip}</div>
      </div>
      <div style="margin-top: 10px;">
        <button onclick="toggleAiMode(true)" style="background: #059669; color: white; border: none; padding: 8px 16px; border-radius: 8px; font-size: 11.5px; font-weight: bold; cursor: pointer;">
          ⚡ WŁĄCZ AI I ROZWIĄŻ TEN KADR
        </button>
      </div>
    </div>
    """


# =========================================================================
# OBRÓBKA OBRAZU (1 PEŁNE ZDJĘCIE BEZ CIĘCIA TRI-CROP)
# =========================================================================
def select_sharpest_frame(frames_bytes):
    if len(frames_bytes) == 1:
        return frames_bytes[0]
    best_frame = frames_bytes[0]
    max_score = -1.0
    for b in frames_bytes:
        arr = np.frombuffer(b, np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
        if img is not None:
            blurred = cv2.GaussianBlur(img, (5, 5), 1.0)
            gx = cv2.Sobel(blurred, cv2.CV_32F, 1, 0, ksize=3)
            gy = cv2.Sobel(blurred, cv2.CV_32F, 0, 1, ksize=3)
            mag = cv2.magnitude(gx, gy)
            k = max(1, int(mag.size * 0.05))
            score = float(np.mean(np.partition(mag.flatten(), -k)[-k:]))
            if score > max_score:
                max_score = score
                best_frame = b
    return best_frame


ROTATE_180 = os.environ.get("ROTATE_180", "false").lower() in ("true", "1", "yes")


def apply_camera_rotation(img):
    if img is None:
        return None
    h, w = img.shape[:2]
    if ROTATE_180:
        if w > h:
            return cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
        return cv2.rotate(img, cv2.ROTATE_180)
    else:
        if w > h:
            return cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
        return img.copy()


def prepare_single_photo(raw_jpeg_bytes, skip_rotation=False):
    nparr = np.frombuffer(raw_jpeg_bytes, np.uint8)
    img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
    if img is None:
        return None, 0.0

    raw_path = os.path.join(FINAL_PHOTOS_DIR, "raw_capture.jpg")
    cv2.imwrite(raw_path, img, [cv2.IMWRITE_JPEG_QUALITY, 93])

    if skip_rotation:
        final_full = img.copy()
    else:
        final_full = apply_camera_rotation(img)
        if final_full is None:
            final_full = img.copy()

    full_path = os.path.join(FINAL_PHOTOS_DIR, "ideal_capture.jpg")
    cv2.imwrite(full_path, final_full, [cv2.IMWRITE_JPEG_QUALITY, 94])

    mean_brightness = float(np.mean(cv2.cvtColor(final_full, cv2.COLOR_BGR2GRAY)))
    return full_path, mean_brightness


# =========================================================================
# ENDPOINTY WIDOKÓW
# =========================================================================
@app.route("/")
@app.route("/watch")
def serve_watch_ui():
    if os.path.exists(WATCH_TEMPLATE_PATH):
        response.set_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        return static_file("watch_template.html", root=BASE_DIR)
    return "<div style='color:white;background:black;padding:20px;font-family:sans-serif;'>Watch template not found.</div>"


@app.route("/foto")
@app.route("/foto/")
def serve_foto_ui():
    if os.path.exists(FOTO_TEMPLATE_PATH):
        response.set_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        return static_file("foto_template.html", root=BASE_DIR)
    return "<div style='color:white;background:black;padding:20px;font-family:sans-serif;'>Foto template not found.</div>"


# =========================================================================
# AUTORYZACJA PIN DLA /foto
# =========================================================================
@app.route("/api/phone_auth", method=["POST", "OPTIONS"])
def handle_phone_auth():
    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""

    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")
    try:
        payload = request.json or {}
    except Exception:
        payload = {}

    pin = str(payload.get("pin", "")).strip()
    if verify_phone_pin(pin):
        token = get_expected_phone_token()
        return json.dumps({"ok": True, "token": token})

    time.sleep(0.35)
    response.status = 401
    return json.dumps({"ok": False, "message": "Nieprawidłowy PIN"})


@app.route("/api/phone_verify", method=["GET", "OPTIONS"])
def handle_phone_verify():
    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""

    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")
    if is_phone_authorized(request):
        return json.dumps({"authorized": True})

    response.status = 401
    return json.dumps({"authorized": False})


# =========================================================================
# API NOTATKI 📝 (PROMPT + PLIK PDF / OBRAZ / TXT)
# =========================================================================
@app.route("/api/note", method=["GET", "POST", "OPTIONS"])
def handle_note():
    global note_state
    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""

    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")
    response.set_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")

    if request.method == "GET":
        return json.dumps(get_note_summary())

    # POST — zapis notatki (JSON z opcjonalnym base64 lub multipart/form-data)
    content_type = (request.content_type or "").lower()
    new_prompt = None
    remove_file = False
    uploaded_bytes = None
    uploaded_name = ""
    uploaded_mime = ""

    if "application/json" in content_type:
        try:
            payload = request.json or {}
        except Exception:
            payload = {}
        if "prompt" in payload:
            new_prompt = str(payload.get("prompt") or "")
        remove_file = bool(payload.get("remove_file", False))
        file_b64 = payload.get("file_b64") or ""
        if file_b64:
            try:
                if "," in file_b64 and file_b64.startswith("data:"):
                    file_b64 = file_b64.split(",", 1)[1]
                uploaded_bytes = base64.b64decode(file_b64)
                uploaded_name = os.path.basename(str(payload.get("filename") or "notatka.pdf"))
                uploaded_mime = str(payload.get("mime_type") or "application/octet-stream")
            except Exception as e:
                response.status = 400
                return json.dumps({"ok": False, "message": f"Błąd dekodowania pliku: {e}"})
    else:
        if "prompt" in request.forms:
            new_prompt = request.forms.getunicode("prompt") or ""
        remove_file = (request.forms.get("remove_file") or "").lower() in ("true", "1", "yes")
        if request.files and "file" in request.files:
            up = request.files.get("file")
            if up and up.filename:
                uploaded_bytes = up.file.read()
                uploaded_name = os.path.basename(up.filename)
                uploaded_mime = up.content_type or "application/octet-stream"

    with state_lock:
        if new_prompt is not None:
            note_state["prompt"] = new_prompt.strip()

        if remove_file:
            old_fp = note_state.get("file_path") or ""
            if old_fp and os.path.exists(old_fp):
                try:
                    os.remove(old_fp)
                except Exception:
                    pass
            note_state["filename"] = ""
            note_state["mime_type"] = ""
            note_state["file_path"] = ""
            note_state["file_size"] = 0

        if uploaded_bytes is not None and len(uploaded_bytes) > 0:
            old_fp = note_state.get("file_path") or ""
            if old_fp and os.path.exists(old_fp):
                try:
                    os.remove(old_fp)
                except Exception:
                    pass

            safe_name = re.sub(r"[^a-zA-Z0-9._ąćęłńóśźżĄĆĘŁŃÓŚŹŻ -]", "_", uploaded_name)[:80] or "zalacznik.pdf"
            dest_path = os.path.join(NOTE_DIR, f"note_{int(time.time())}_{safe_name}")
            with open(dest_path, "wb") as f:
                f.write(uploaded_bytes)

            if safe_name.lower().endswith(".pdf"):
                uploaded_mime = "application/pdf"

            note_state["filename"] = safe_name
            note_state["mime_type"] = uploaded_mime
            note_state["file_path"] = dest_path
            note_state["file_size"] = len(uploaded_bytes)

        note_state["updated_at"] = datetime.now().strftime("%H:%M:%S")
        save_note_state()

    summary = get_note_summary()
    summary["ok"] = True
    print(f"[NOTE] Zaktualizowano notatkę: prompt={len(note_state['prompt'])} zn., plik='{summary['filename']}'")
    return json.dumps(summary)


@app.route("/api/note/clear", method=["POST", "OPTIONS"])
def handle_note_clear():
    global note_state
    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""

    with state_lock:
        old_fp = note_state.get("file_path") or ""
        if old_fp and os.path.exists(old_fp):
            try:
                os.remove(old_fp)
            except Exception:
                pass
        note_state = {
            "prompt": "",
            "filename": "",
            "mime_type": "",
            "file_path": "",
            "file_size": 0,
            "updated_at": datetime.now().strftime("%H:%M:%S")
        }
        save_note_state()

    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")
    summary = get_note_summary()
    summary["ok"] = True
    return json.dumps(summary)


# =========================================================================
# HEALTH, STATUS I PRZEŁĄCZNIK AI
# =========================================================================
latest_live_frame = None
latest_live_timestamp = 0.0
live_frame_counter = 0
latest_upload_timestamp = 0.0
last_solve_trigger_time = 0.0


def build_camera_status_dict():
    now = time.time()
    is_live = (now - latest_live_timestamp < 4.0) if (latest_live_frame is not None and latest_live_timestamp > 0) else False
    is_recent_upload = (now - latest_upload_timestamp < 15.0)
    is_online = is_live or is_recent_upload

    photo_path = os.path.join(FINAL_PHOTOS_DIR, "ideal_capture.jpg")
    has_photo = os.path.exists(photo_path)
    last_photo_time = os.path.getmtime(photo_path) if has_photo else 0

    return {
        "connected": is_online,
        "is_online": is_online,
        "status": "live" if is_live else ("active" if is_recent_upload else ("cached" if has_photo else "sleeping")),
        "has_photo": has_photo,
        "last_upload_seconds_ago": round(now - latest_upload_timestamp, 1) if latest_upload_timestamp > 0 else 9999,
        "last_photo_seconds_ago": round(now - last_photo_time, 1) if last_photo_time > 0 else 9999,
        "frames_received": live_frame_counter
    }


@app.route("/health")
@app.route("/api/health")
def health_check():
    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")
    return json.dumps({
        "status": "ok",
        "service": "XIAO ESP32-S3 Autonomous Cloud Solver",
        "ai_enabled": AI_ENABLED,
        "solver_model": SOLVER_MODEL,
        "has_api_key": bool(ANTHROPIC_API_KEY),
        "entries_count": len(session_entries),
        "note_active": get_note_summary()["active"],
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    })


@app.route("/api/latest_solution")
def get_latest_solution():
    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")
    response.set_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
    with state_lock:
        sol = dict(latest_solution)
        sol["ai_enabled"] = AI_ENABLED
        sol["entries_count"] = len(session_entries)
        sol["clear_epoch"] = clear_epoch
        sol["server_boot_id"] = SERVER_BOOT_ID
        sol["camera"] = build_camera_status_dict()
        nf = get_note_summary()
        sol["note"] = {
            "active": nf["active"],
            "has_prompt": nf["has_prompt"],
            "has_file": nf["has_file"],
            "filename": nf["filename"]
        }
    return json.dumps(sol)


@app.route("/api/toggle_ai", method=["GET", "POST", "OPTIONS"])
def handle_toggle_ai():
    global AI_ENABLED
    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""

    val = request.query.get("enabled")
    if val is not None:
        AI_ENABLED = (val.lower() in ("true", "1", "yes"))
    else:
        AI_ENABLED = not AI_ENABLED

    save_ai_mode(AI_ENABLED)
    print(f"[AI TOGGLE] Stan AI: {'WŁĄCZONE (Claude Opus)' if AI_ENABLED else 'WYŁĄCZONE (Test Kadru)'}")
    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")
    return json.dumps({"status": "ok", "ai_enabled": AI_ENABLED})


@app.route("/api/ai_status", method=["GET", "OPTIONS"])
def handle_ai_status():
    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""
    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")
    return json.dumps({"ai_enabled": AI_ENABLED})


@app.route("/api/camera_status")
def get_camera_status():
    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")
    response.set_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
    return json.dumps(build_camera_status_dict())


@app.route("/api/latest_photo")
def get_latest_photo():
    photo_path = os.path.join(FINAL_PHOTOS_DIR, "ideal_capture.jpg")
    if os.path.exists(photo_path):
        response.set_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        response.set_header("Access-Control-Allow-Origin", "*")
        return static_file("ideal_capture.jpg", root=FINAL_PHOTOS_DIR, mimetype="image/jpeg")
    response.status = 404
    return "No photo captured yet"


# Kompatybilność z 2x klikiem na płytce XIAO (odbiera klatki bez błędów na ESP32)
@app.route("/upload_live", method=["POST", "OPTIONS"])
def handle_upload_live():
    global latest_live_frame, latest_live_timestamp, live_frame_counter
    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""

    body = request.body.read()
    if body:
        try:
            arr = np.frombuffer(body, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is not None:
                img_rot = apply_camera_rotation(img)
                _, enc = cv2.imencode(".jpg", img_rot, [cv2.IMWRITE_JPEG_QUALITY, 80])
                latest_live_frame = enc.tobytes()
                latest_live_timestamp = time.time()
                live_frame_counter += 1
        except Exception:
            pass

    response.set_header("Access-Control-Allow-Origin", "*")
    return json.dumps({"status": "ok", "frame": live_frame_counter})


# =========================================================================
# ZNAK STOPU 🛑 — RESET KONWERSACJI I CZYSTA KARTKA (NOTATKA 📝 ZOSTAJE)
# =========================================================================
@app.route("/api/clear", method=["POST", "GET", "OPTIONS"])
def handle_clear():
    global latest_solution, session_entries, burst_accumulator
    global latest_live_frame, latest_live_timestamp, live_frame_counter
    global session_generation_id, clear_epoch

    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""

    now_str = datetime.now().strftime("%H:%M:%S")
    with state_lock:
        session_generation_id += 1
        clear_epoch = int(time.time() * 1000)
        session_entries.clear()
        burst_accumulator.clear()
        latest_live_frame = None
        latest_live_timestamp = 0.0
        live_frame_counter = 0

        for fname in ("ideal_capture.jpg", "raw_capture.jpg", "latest_live_frame.jpg"):
            fpath = os.path.join(FINAL_PHOTOS_DIR, fname)
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass

        latest_solution = {
            "status": "cleared",
            "stage": 0,
            "stage_text": "",
            "html": "",
            "time": now_str,
            "hash": f"cleared_{clear_epoch}",
            "ai_enabled": AI_ENABLED,
            "clear_epoch": clear_epoch,
            "server_boot_id": SERVER_BOOT_ID
        }
        persist_session_state()

    print(f"[STOP / CZYSTKA] Konwersacja wyczyszczona o godz. {now_str} (epoch={clear_epoch}). Notatka zachowana.")
    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")
    return json.dumps({"status": "cleared", "time": now_str, "clear_epoch": clear_epoch})


# =========================================================================
# POTOK ROZWIĄZYWANIA (1 ZDJĘCIE -> BEZPOŚREDNIO CLAUDE OPUS)
# =========================================================================
def execute_solution_pipeline(frame_bytes, source="xiao", gen_id=1):
    global latest_solution, session_entries
    now_str = datetime.now().strftime("%H:%M:%S")

    with state_lock:
        if gen_id != session_generation_id:
            return
        latest_solution["status"] = "processing"
        latest_solution["stage"] = 1
        latest_solution["stage_text"] = "1/2: Przygotowanie zdjęcia..."
        latest_solution["time"] = now_str
        latest_solution["ai_enabled"] = AI_ENABLED

    full_img_path, mean_brightness = prepare_single_photo(
        frame_bytes, skip_rotation=(source in ("phone", "pre_oriented"))
    )
    reload_env()

    if full_img_path is None:
        err_html = "<div style='color:#f87171; padding: 14px; border: 1px solid #7f1d1d; border-radius: 10px;'>Nie udało się zdekodować zdjęcia. Zrób zdjęcie ponownie.</div>"
        with state_lock:
            if gen_id != session_generation_id:
                return
            session_entries.append({"time": now_str, "html": err_html})
            combined = rebuild_combined_session_html()
            sol_hash = "err_" + str(int(time.time()))
            latest_solution["status"] = "ready"
            latest_solution["stage"] = 2
            latest_solution["stage_text"] = "Błąd zdjęcia"
            latest_solution["html"] = combined
            latest_solution["time"] = now_str
            latest_solution["hash"] = sol_hash
            persist_session_state()
        return sol_hash

    # TRYB TESTOWY KADRU (AI WYŁĄCZONE — 0 ZŁ)
    if not AI_ENABLED:
        test_html = generate_photo_test_html(full_img_path, mean_brightness, now_str)
        with state_lock:
            if gen_id != session_generation_id:
                return
            session_entries.append({"time": now_str, "html": test_html})
            combined = rebuild_combined_session_html()
            sol_hash = "photo_" + hashlib.md5((combined + str(time.time())).encode("utf-8")).hexdigest()[:10]
            latest_solution["status"] = "ready"
            latest_solution["stage"] = 2
            latest_solution["stage_text"] = "Zdjęcie odebrane (Test)"
            latest_solution["html"] = combined
            latest_solution["time"] = now_str
            latest_solution["hash"] = sol_hash
            latest_solution["ai_enabled"] = False
            persist_session_state()
        print(f"[TEST KADRU] Opublikowano podgląd zdjęcia (jasność {mean_brightness:.1f}/255).")
        return sol_hash

    # BEZPOŚREDNIE ROZWIĄZANIE PRZEZ CLAUDE OPUS
    with state_lock:
        if gen_id != session_generation_id:
            return
        latest_solution["stage"] = 2
        latest_solution["stage_text"] = "2/2: Claude Opus rozwiązuje..."

    print(f"[OPUS] Rozwiązywanie 1 pełnego kadru ({source}) o godz. {now_str}...")
    solved_html = run_opus_solver(full_img_path)
    if not solved_html:
        solved_html = "<div style='color:#f87171; padding: 16px; border: 1px solid #7f1d1d; border-radius: 10px;'>Brak odpowiedzi z API Claude Opus. Sprawdź połączenie lub spróbuj ponownie.</div>"

    with state_lock:
        if gen_id != session_generation_id:
            print("[STOP] Wynik odrzucony — użytkownik zresetował konwersację w trakcie obliczeń.")
            return
        session_entries.append({"time": now_str, "html": solved_html})
        combined = rebuild_combined_session_html()
        sol_hash = "sol_" + hashlib.md5((combined + str(time.time())).encode("utf-8")).hexdigest()[:10]
        latest_solution["status"] = "ready"
        latest_solution["stage"] = 2
        latest_solution["stage_text"] = "Gotowe!"
        latest_solution["html"] = combined
        latest_solution["time"] = now_str
        latest_solution["hash"] = sol_hash
        latest_solution["ai_enabled"] = True
        persist_session_state()

    print(f"[SOLVER] Rozwiązanie dodane do sesji (elementów: {len(session_entries)}, hash: {sol_hash})!")
    return sol_hash


@app.route("/api/trigger_solve", method=["POST", "GET", "OPTIONS"])
@app.route("/api/solve_live", method=["POST", "GET", "OPTIONS"])
def handle_solve_cached():
    global last_solve_trigger_time
    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""

    response.set_header("Access-Control-Allow-Origin", "*")
    response.content_type = "application/json"

    with solve_lock:
        now = time.time()
        if now - last_solve_trigger_time < 3.0:
            response.status = 429
            return json.dumps({"status": "error", "message": "Odczekaj chwilę przed kolejnym wywołaniem."})

        if latest_solution.get("status") == "processing":
            response.status = 429
            return json.dumps({"status": "error", "message": "Analiza AI już trwa."})

        photo_path = os.path.join(FINAL_PHOTOS_DIR, "ideal_capture.jpg")
        if not os.path.exists(photo_path):
            response.status = 400
            return json.dumps({"status": "error", "message": "Brak zapisanego zdjęcia do rozwiązania."})

        with open(photo_path, "rb") as f:
            frame_bytes = f.read()

        last_solve_trigger_time = now

    now_str = submit_frame_to_pipeline(frame_bytes, source="pre_oriented")
    return json.dumps({"status": "processing", "time": now_str})


def submit_frame_to_pipeline(frame_bytes, source="xiao"):
    global latest_upload_timestamp, latest_solution
    now_str = datetime.now().strftime("%H:%M:%S")
    latest_upload_timestamp = time.time()
    with state_lock:
        gen_id = session_generation_id
        latest_solution["status"] = "processing"
        latest_solution["stage"] = 1
        latest_solution["stage_text"] = "1/2: Odbieranie zdjęcia..."
        latest_solution["time"] = now_str
        latest_solution["hash"] = "proc_" + str(int(time.time() * 1000))

    ai_executor.submit(execute_solution_pipeline, frame_bytes, source, gen_id)
    return now_str


@app.route("/upload", method=["POST", "OPTIONS"])
def handle_upload():
    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""

    body = request.body.read()
    if not body:
        response.status = 400
        return json.dumps({"status": "error", "message": "Empty body"})

    burst_id = request.headers.get("X-Burst-Id", str(int(time.time())))
    burst_idx = int(request.headers.get("X-Burst-Index", "1"))
    burst_total = int(request.headers.get("X-Burst-Total", "1"))
    req_source = "phone" if (request.headers.get("X-Source", "").lower() == "phone" and is_phone_authorized(request)) else "xiao"

    print(f"[UPLOAD:{req_source.upper()}] Klatka {burst_idx}/{burst_total} ({len(body)} B)")

    if burst_id not in burst_accumulator:
        burst_accumulator[burst_id] = []
    burst_accumulator[burst_id].append(body)

    if len(burst_accumulator[burst_id]) >= burst_total or burst_total == 1:
        frames = burst_accumulator.pop(burst_id)
        best_frame = select_sharpest_frame(frames) if len(frames) > 1 else frames[0]
        submit_frame_to_pipeline(best_frame, source=req_source)

    response.set_header("Access-Control-Allow-Origin", "*")
    return json.dumps({"status": "processing", "burst_id": burst_id, "index": burst_idx})


@app.route("/api/phone_upload", method=["POST", "OPTIONS"])
def handle_phone_upload():
    if request.method == "OPTIONS":
        response.set_header("Access-Control-Allow-Origin", "*")
        response.set_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        response.set_header("Access-Control-Allow-Headers", "*")
        return ""

    response.content_type = "application/json"
    response.set_header("Access-Control-Allow-Origin", "*")

    if not is_phone_authorized(request):
        response.status = 401
        return json.dumps({"status": "error", "message": "Brak autoryzacji PIN"})

    body = None
    try:
        if request.files:
            upload_file = request.files.get("file") or request.files.get("photo")
            if upload_file is None:
                first_key = next(iter(request.files), None)
                if first_key:
                    upload_file = request.files.get(first_key)
            if upload_file is not None:
                body = upload_file.file.read()
    except Exception as ef:
        print(f"[PHONE UPLOAD] Błąd multipart: {ef}")

    if not body:
        body = request.body.read()

    if not body:
        response.status = 400
        return json.dumps({"status": "error", "message": "Puste zdjęcie"})

    arr = np.frombuffer(body, np.uint8)
    probe = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if probe is None:
        response.status = 400
        return json.dumps({"status": "error", "message": "Nieobsługiwany format zdjęcia (wyślij JPG/PNG/WebP)"})

    h, w = probe.shape[:2]
    print(f"[PHONE UPLOAD] Zdjęcie z telefonu ({w}x{h}, {len(body)} B)")
    now_str = submit_frame_to_pipeline(body, source="phone")

    return json.dumps({
        "status": "processing",
        "source": "phone",
        "width": w,
        "height": h,
        "bytes": len(body),
        "time": now_str,
        "ai_enabled": AI_ENABLED
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    host = os.environ.get("HOST", "0.0.0.0")
    print(f"\n==========================================================")
    print(f"  SERWER CLOUD SOLVER · CLAUDE OPUS + NOTATKA PDF/PROMPT")
    print(f"  Host: {host} | Port: {port} | UI: http://{host}:{port}/watch")
    print(f"==========================================================\n")
    serve(app, host=host, port=port, threads=8)
