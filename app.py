import io
import os
import re
import threading
import time
from urllib.parse import quote

import reportlab
import requests
import streamlit as st
from PIL import Image, ImageChops, ImageDraw, ImageFont, UnidentifiedImageError
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

CARD_W = 63 * mm
CARD_H = 88 * mm
PAGE_W, PAGE_H = A4
MARGIN_X = (PAGE_W - CARD_W * 3) / 2
MARGIN_Y = (PAGE_H - CARD_H * 3) / 2

API_HEADERS = {
    "User-Agent": "MTGProxyMaker/1.2",
    "Accept": "application/json;q=0.9,*/*;q=0.8",
}
IMG_HEADERS = {
    "User-Agent": "MTGProxyMaker/1.2",
    "Accept": "image/*,*/*;q=0.8",
}

_thread_local = threading.local()
_rate_lock = threading.Lock()
_last_request_ts = {"api": 0.0, "img": 0.0}

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
JAPANESE_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")

BASIC_LANDS = {
    "plains", "island", "swamp", "mountain", "forest",
    "平地", "島", "沼", "山", "森",
}

ALT_FRAME_EFFECTS = {
    "showcase", "extendedart", "etched", "inverted", "shatteredglass", "textless",
}

ALT_PROMO_TYPES = {
    "boosterfun", "universesbeyond", "serialized", "textured", "halofoil",
    "confetti", "raisedfoil", "fracturefoil", "manafoil", "galaxyfoil",
    "stepandcompleat", "oilslick", "gilded", "surgefoil", "doublerainbow",
    "concept", "firstplacefoil", "ripplefoil", "silverfoil", "poster",
    "dossier", "magnified", "scroll", "stamped", "prerelease", "promopack",
    "judgegift", "buyabox", "bundle", "boxtopper", "fnm", "gameday",
    "storechampionship", "sch", "arenaleague", "playerrewards", "release",
    "launch",
}

REGULAR_SET_TYPES = {
    "expansion", "core", "masters", "draft_innovation", "commander",
}

SET_TYPE_RANK = {
    "expansion": 3,
    "core": 3,
    "masters": 3,
    "draft_innovation": 2,
    "commander": 1,
}

NON_CARD_LAYOUTS = {"art_series", "token", "double_faced_token", "emblem"}


class ScryfallAPIError(Exception):
    """通信エラー・レート制限・破損画像など、カード未発見（404）以外の取得失敗"""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _get_session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        _thread_local.session = session
    return session


def _wait_for_slot(bucket: str, min_interval: float) -> None:
    with _rate_lock:
        now = time.monotonic()
        target = max(now, _last_request_ts[bucket] + min_interval)
        _last_request_ts[bucket] = target
        wait = target - now
    if wait > 0:
        time.sleep(wait)


def _extend_cooldown(bucket: str, wait_sec: float, min_interval: float) -> None:
    """次回 _wait_for_slot が正確に wait_sec 秒待機するようスロットを先送り"""
    with _rate_lock:
        target = time.monotonic() + max(0.0, wait_sec - min_interval)
        if target > _last_request_ts[bucket]:
            _last_request_ts[bucket] = target


def _parse_retry_after(header_value: str | None, attempt: int) -> float:
    default_wait = min(15.0, 1.5 * (2 ** attempt))
    if not header_value:
        return default_wait
    try:
        parsed = float(header_value.strip())
        return min(max(parsed, 0.5), 20.0)
    except ValueError:
        return default_wait


def scryfall_request(
    method: str,
    url: str,
    params: dict | None = None,
    json_body: dict | None = None,
    timeout: int = 15,
    max_retries: int = 4,
    bucket: str = "api",
    accept_json: bool = True,
) -> requests.Response:
    """レート制御と429/5xx自動リトライ付きのHTTPリクエスト"""
    headers = API_HEADERS if accept_json else IMG_HEADERS
    min_interval = 0.20 if bucket == "api" else 0.05
    session = _get_session()
    last_error = "不明なエラー"
    last_status = None

    for attempt in range(max_retries + 1):
        _wait_for_slot(bucket, min_interval)
        try:
            r = session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=timeout,
            )
        except requests.RequestException as e:
            last_error = f"通信エラー: {type(e).__name__}"
            if attempt >= max_retries:
                raise ScryfallAPIError(last_error) from e
            wait_sec = min(15.0, 1.5 * (2 ** attempt))
            _extend_cooldown(bucket, wait_sec, min_interval)
            continue

        if r.status_code in (200, 400, 404):
            return r

        last_status = r.status_code
        if r.status_code in RETRYABLE_STATUS_CODES:
            reason = (
                "レート制限 (HTTP 429)"
                if r.status_code == 429
                else f"サーバーエラー (HTTP {r.status_code})"
            )
            last_error = reason
            if attempt >= max_retries:
                raise ScryfallAPIError(last_error, last_status)
            wait_sec = _parse_retry_after(r.headers.get("Retry-After"), attempt)
            _extend_cooldown(bucket, wait_sec, min_interval)
            continue

        raise ScryfallAPIError(f"HTTP {r.status_code}", r.status_code)

    raise ScryfallAPIError(last_error, last_status)


def scryfall_get(
    url: str,
    params: dict | None = None,
    timeout: int = 15,
    max_retries: int = 4,
    bucket: str = "api",
    accept_json: bool = True,
) -> requests.Response:
    return scryfall_request(
        "GET",
        url,
        params=params,
        timeout=timeout,
        max_retries=max_retries,
        bucket=bucket,
        accept_json=accept_json,
    )


def append_unique(lst: list[str], item: str) -> None:
    if item not in lst:
        lst.append(item)


def normalize_card_name(name: str) -> str:
    """スマートクォートや全角スペースなどの表記ゆれを正規化"""
    trans = str.maketrans(
        {
            "\u2018": "'",
            "\u2019": "'",
            "\u02bc": "'",
            "\uff07": "'",
            "\u201c": '"',
            "\u201d": '"',
            "\uff02": '"',
            "\u3000": " ",
        }
    )
    return re.sub(r"\s+", " ", name.translate(trans)).strip()


def is_japanese_text(text: str) -> bool:
    """ひらがな・カタカナ・漢字を含むかで日本語カード名か判定"""
    return bool(JAPANESE_CHAR_RE.search(text))


def get_watermark_params(position: str) -> dict:
    """PDF描画とプレビュー画像で共通の透かし配置パラメータを返す"""
    if position == "アート枠（テキスト回避）":
        return {"rel_y_from_bottom": 0.67, "font_size_pt": 24, "angle": 0}
    return {"rel_y_from_bottom": 0.50, "font_size_pt": 34, "angle": 35}


def parse_decklist(
    text: str, exclude_basics: bool
) -> tuple[list[tuple[int, str, str | None, str | None]], int]:
    """デッキリストを (枚数, カード名, セットコード, コレクター番号) に変換"""
    cards = []
    skipped_basics = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.lower().startswith(
            ("//", "#", "deck", "sideboard", "commander", "companion")
        ) or line.startswith(("デッキ", "サイドボード")):
            continue
        # MTGO形式の "SB: 2 Dismember" に対応
        line = re.sub(r"^SB:\s*", "", line, flags=re.IGNORECASE)
        m = re.match(
            r"^(\d+)x?\s+(.+?)(?:\s+\(([A-Za-z0-9]+)\)\s+([A-Za-z0-9★\-]+).*)?$",
            line,
        )
        if m:
            count = int(m.group(1))
            name = normalize_card_name(m.group(2))
            set_code = m.group(3).upper() if m.group(3) else None
            collector_number = m.group(4) if m.group(4) else None
            if exclude_basics and name.lower() in BASIC_LANDS:
                skipped_basics += count
                continue
            cards.append((count, name, set_code, collector_number))
    return cards, skipped_basics


def extract_face_urls(
    card_obj: dict, size: str = "png"
) -> tuple[tuple[str, ...], bool]:
    """通常カード・両面カード両方から画像URL（表・裏）と要求サイズ完全一致フラグを返す"""
    fallback_order = [size, "png", "large", "normal", "small"]

    def pick_uri(uris: dict) -> tuple[str | None, bool]:
        for idx, k in enumerate(fallback_order):
            if uris.get(k):
                return uris[k], (idx == 0)
        return None, False

    urls = []
    all_exact = True
    if "image_uris" in card_obj:
        u, is_exact = pick_uri(card_obj["image_uris"])
        if u:
            urls.append(u)
            all_exact = is_exact
    elif "card_faces" in card_obj:
        for face in card_obj["card_faces"][:2]:
            if "image_uris" in face:
                u, is_exact = pick_uri(face["image_uris"])
                if u:
                    urls.append(u)
                    all_exact = all_exact and is_exact

    if not urls:
        return (), False
    return tuple(urls), all_exact


def normalize_print_info(c: dict) -> dict | None:
    """ScryfallのカードJSONから表示・出力・通常版/高画質判定に必要な情報を整理"""
    if (
        c.get("image_status") == "missing"
        or c.get("oversized")
        or c.get("digital")
        or c.get("layout") in NON_CARD_LAYOUTS
    ):
        return None

    png_urls, has_png = extract_face_urls(c, "png")
    thumb_urls, _ = extract_face_urls(c, "normal")
    if not png_urls or not thumb_urls:
        return None

    border_color = c.get("border_color") or ""
    frame = c.get("frame") or ""
    frame_effects = set(c.get("frame_effects") or [])
    promo_types = set(c.get("promo_types") or [])
    set_type = c.get("set_type") or ""
    security_stamp = c.get("security_stamp") or ""
    finishes = c.get("finishes") or []
    image_status = c.get("image_status") or ""
    highres_image_flag = bool(c.get("highres_image"))

    is_textless = bool(c.get("textless"))
    is_variation = bool(c.get("variation"))
    is_reversible = c.get("layout") == "reversible_card"
    is_ub_or_acorn = (
        security_stamp in ("triangle", "acorn")
        or "universesbeyond" in promo_types
    )
    has_alt_frame = bool(frame_effects & ALT_FRAME_EFFECTS)
    has_alt_promo_type = bool(promo_types & ALT_PROMO_TYPES)
    is_modern_frame = frame in ("2015", "2003")

    is_standard_treatment = (
        not c.get("promo")
        and not has_alt_promo_type
        and not c.get("full_art")
        and not has_alt_frame
        and not is_textless
        and not is_variation
        and not is_reversible
        and border_color in ("black", "white")
        and set_type in REGULAR_SET_TYPES
        and not is_ub_or_acorn
    )
    is_regular = is_standard_treatment and is_modern_frame
    is_usable = (image_status != "placeholder") and (not is_textless)

    if not is_usable:
        highres_rank = 0
    elif image_status == "highres_scan":
        highres_rank = 2
    elif highres_image_flag and image_status != "lowres":
        highres_rank = 1
    else:
        highres_rank = 0
    is_highres = highres_rank > 0

    tags = []
    if is_regular:
        tags.append("通常版")
    if is_highres:
        tags.append("高画質")
    elif image_status == "lowres":
        tags.append("低解像度")
    elif image_status == "placeholder":
        tags.append("仮画像")
    if border_color == "borderless":
        tags.append("ボーダーレス")
    elif border_color == "white":
        tags.append("白枠")
    elif border_color == "gold":
        tags.append("金枠")
    if c.get("full_art"):
        tags.append("フルアート")
    if "showcase" in frame_effects:
        tags.append("ショーケース")
    if "extendedart" in frame_effects:
        tags.append("拡張アート")
    if "etched" in frame_effects:
        tags.append("エッチング")
    if "inverted" in frame_effects:
        tags.append("反転")
    if "shatteredglass" in frame_effects:
        tags.append("別フレーム")
    if is_textless:
        tags.append("テキストなし")
    if frame in ("1993", "1997"):
        tags.append("旧枠")
    if c.get("promo"):
        tags.append("プロモ")
    if is_variation:
        tags.append("別アート")
    if is_reversible:
        tags.append("両面別アート")
    if set_type not in REGULAR_SET_TYPES:
        tags.append("特殊セット")
    if is_ub_or_acorn:
        tags.append("コラボ・特殊枠")

    lang = c.get("lang", "")
    lang_label = "日本語" if lang == "ja" else ("英語" if lang == "en" else lang.upper())
    set_code = (c.get("set") or "").upper()
    set_name = c.get("set_name") or ""
    collector_number = str(c.get("collector_number") or "")
    num_match = re.match(r"(\d+)", collector_number)
    collector_num_int = int(num_match.group(1)) if num_match else 999999
    released_at = c.get("released_at") or ""
    artist = c.get("artist") or ""

    tag_str = " / ".join(tags)
    label = f"{set_code} #{collector_number} [{lang_label}] ({released_at[:4]})"
    search_blob = " ".join(
        [set_code, set_name, collector_number, released_at, artist, lang_label, tag_str]
    ).lower()

    return {
        "id": c.get("id", f"{set_code}_{collector_number}_{lang}"),
        "set_code": set_code,
        "set_name": set_name,
        "set_type_rank": SET_TYPE_RANK.get(set_type, 0),
        "collector_number": collector_number,
        "collector_num_int": collector_num_int,
        "released_at": released_at,
        "lang": lang,
        "lang_label": lang_label,
        "artist": artist,
        "border_color": border_color,
        "frame": frame,
        "is_modern_frame": is_modern_frame,
        "is_standard_treatment": is_standard_treatment,
        "is_regular": is_regular,
        "is_usable": is_usable,
        "highres_rank": highres_rank,
        "is_highres": is_highres,
        "has_png": has_png,
        "is_booster": bool(c.get("booster")),
        "has_nonfoil": "nonfoil" in finishes,
        "tags": tags,
        "image_status": image_status,
        "thumb_url": thumb_urls[0],
        "png_urls": png_urls,
        "label": label,
        "search_blob": search_blob,
    }


def batch_resolve_english_oracles(card_names: list[str]) -> dict[str, tuple[str | None, dict]]:
    """英語カード名のリストを /cards/collection で75件ずつ一括解決しAPIコール数を削減"""
    unique_en = []
    seen = set()
    for n in card_names:
        norm = normalize_card_name(n)
        key = norm.lower()
        if norm and not is_japanese_text(norm) and key not in seen:
            seen.add(key)
            unique_en.append(norm)

    resolved: dict[str, tuple[str | None, dict]] = {}
    for start in range(0, len(unique_en), 75):
        chunk = unique_en[start : start + 75]
        identifiers = [{"name": n} for n in chunk]
        r = scryfall_request(
            "POST",
            "https://api.scryfall.com/cards/collection",
            json_body={"identifiers": identifiers},
            timeout=20,
        )
        if r.status_code != 200:
            continue
        for c in r.json().get("data", []):
            oid = c.get("oracle_id")
            full_name = normalize_card_name(c.get("name") or "").lower()
            if full_name:
                resolved[full_name] = (oid, c)
            for face in c.get("card_faces") or []:
                face_name = normalize_card_name(face.get("name") or "").lower()
                if face_name and face_name not in resolved:
                    resolved[face_name] = (oid, c)
    return resolved


def resolve_card_oracle(card_name: str) -> tuple[str | None, dict | None]:
    """カード名（英語・日本語）から oracle_id と基準カードオブジェクトを取得"""
    norm_name = normalize_card_name(card_name)
    card_obj = None

    if not is_japanese_text(norm_name):
        r = scryfall_get(
            "https://api.scryfall.com/cards/named",
            params={"fuzzy": norm_name},
        )
        if r.status_code == 200:
            card_obj = r.json()
    else:
        candidates = [norm_name]
        if "//" in norm_name:
            candidates.append(norm_name.split("//")[0].strip())
        for query_name in candidates:
            for q in (f'lang:ja !"{query_name}"', f'lang:ja "{query_name}"'):
                r = scryfall_get(
                    "https://api.scryfall.com/cards/search",
                    params={"q": q, "include_multilingual": "true"},
                )
                if r.status_code == 200 and r.json().get("data"):
                    card_obj = r.json()["data"][0]
                    break
            if card_obj:
                break

    if not card_obj:
        return None, None
    return card_obj.get("oracle_id"), card_obj


@st.cache_data(show_spinner=False, ttl=3600, max_entries=300)
def fetch_prints_by_oracle_id(oracle_id: str) -> tuple[dict, ...]:
    """oracle_id から再録・絵違い一覧（日本語版＋英語版）を取得"""
    url = "https://api.scryfall.com/cards/search"
    params: dict | None = {
        "q": f"oracleid:{oracle_id} (lang:ja OR lang:en)",
        "unique": "prints",
        "order": "released",
        "dir": "desc",
        "include_multilingual": "true",
    }

    raw_cards = []
    for _ in range(5):  # 175件/ページ × 最大5ページ
        r = scryfall_get(url, params=params)
        params = None
        if r.status_code in (400, 404):
            break
        if r.status_code != 200:
            raise ScryfallAPIError(f"検索エラー (HTTP {r.status_code})", r.status_code)
        data = r.json()
        raw_cards.extend(data.get("data", []))
        if not data.get("has_more") or not data.get("next_page"):
            break
        url = data["next_page"]

    prints = []
    for c in raw_cards:
        info = normalize_print_info(c)
        if info:
            prints.append(info)
    return tuple(prints)


@st.cache_data(show_spinner=False, ttl=3600, max_entries=300)
def fetch_all_prints(card_name: str) -> tuple[dict, ...]:
    """カード名から再録・絵違い一覧を取得（エラー時は例外送出してキャッシュしない）"""
    oracle_id, base_card = resolve_card_oracle(card_name)
    if not base_card:
        return ()
    if oracle_id:
        prints = fetch_prints_by_oracle_id(oracle_id)
        if prints:
            return prints
    single = normalize_print_info(base_card)
    return (single,) if single else ()


@st.cache_data(show_spinner=False, ttl=3600, max_entries=300)
def fetch_prints_by_set_number(
    set_code: str, collector_number: str
) -> tuple[dict, ...]:
    """セットコード・コレクター番号から日本語版・英語版候補を取得"""
    sc = quote(set_code.lower(), safe="")
    cn = quote(collector_number, safe="")
    found = []
    seen_ids = set()
    for suffix in ("/ja", ""):
        r = scryfall_get(f"https://api.scryfall.com/cards/{sc}/{cn}{suffix}")
        if r.status_code == 200:
            info = normalize_print_info(r.json())
            if info and info["id"] not in seen_ids:
                seen_ids.add(info["id"])
                found.append(info)
        elif r.status_code in (400, 404):
            continue
    return tuple(found)


def default_print_sort_key(
    p: dict, prefer_ja_over_highres: bool = True
) -> tuple:
    """自動選択用の優先順位（大きいタプルほど優先）"""
    if prefer_ja_over_highres:
        priority_fields = (p["lang"] == "ja", p["highres_rank"], p["has_png"])
    else:
        priority_fields = (p["highres_rank"], p["has_png"], p["lang"] == "ja")

    return (
        p["is_usable"],                  # 仮画像・テキストなしを回避
        p["is_standard_treatment"],      # 通常仕様（非プロモ・非特殊枠・非特殊セット等）
        *priority_fields,                # デフォルト: 日本語 -> 高画質 -> PNG
        p["is_modern_frame"],            # モダン通常枠（2015 / 2003）優先
        p["border_color"] == "black",    # 黒枠を白枠より優先
        p["frame"] == "2015",            # 2015枠を2003枠より優先
        p["set_type_rank"],              # 通常ブースター系 > draft_innovation > commander
        p["set_code"] != "PLST",         # The List（PLST）より通常収録を優先
        p["has_nonfoil"],                # 非Foil収録ありを優先
        p["is_booster"],                 # ブースター収録品を優先
        p["released_at"],                # 発売日が新しい順
        -p["collector_num_int"],         # 同一セット内は若い番号の通常枠を優先
    )


def pick_default_print(
    prints: tuple[dict, ...], prefer_ja_over_highres: bool = True
) -> dict | None:
    """自動選択時：通常版・日本語版・高画質を優先"""
    if not prints:
        return None
    return max(
        prints,
        key=lambda p: default_print_sort_key(p, prefer_ja_over_highres),
    )


def pick_print_by_set_number(
    set_code: str, collector_number: str, prefer_ja_over_highres: bool = True
) -> dict | None:
    """セットコード・コレクター番号指定時に仮画像を避けて優先ルールで選択"""
    candidates = [
        p
        for p in fetch_prints_by_set_number(set_code, collector_number)
        if p["image_status"] != "placeholder"
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda p: default_print_sort_key(p, prefer_ja_over_highres),
    )


def filter_prints(
    prints: tuple[dict, ...],
    lang_mode: str,
    only_regular: bool = False,
    only_highres: bool = False,
    prefer_ja_over_highres: bool = True,
) -> list[dict]:
    """言語設定・通常版・高画質絞り込みに応じてプリント候補を整理"""
    target = list(prints)
    if only_regular:
        target = [p for p in target if p["is_regular"]]
    if only_highres:
        target = [p for p in target if p["is_highres"]]

    sort_key = lambda x: default_print_sort_key(x, prefer_ja_over_highres)

    if lang_mode == "日本語版のみ":
        return sorted((p for p in target if p["lang"] == "ja"), key=sort_key, reverse=True)
    if lang_mode == "英語版も含めてすべて表示":
        return sorted(target, key=sort_key, reverse=True)

    grouped: dict[tuple[str, str], dict] = {}
    for p in target:
        gk = (p["set_code"], p["collector_number"])
        existing = grouped.get(gk)
        if existing is None or sort_key(p) > sort_key(existing):
            grouped[gk] = p
    return sorted(grouped.values(), key=sort_key, reverse=True)


@st.cache_data(show_spinner=False, ttl=3600, max_entries=150)
def download_image_bytes(url: str) -> bytes:
    """元画像のバイト列をダウンロードしてキャッシュ（OOM対策で件数上限あり）"""
    r = scryfall_get(url, bucket="img", timeout=20, accept_json=False)
    if r.status_code != 200:
        raise ScryfallAPIError(f"画像取得エラー (HTTP {r.status_code})", r.status_code)
    return r.content


def build_image_reader(raw_bytes: bytes, compress_jpeg: bool) -> ImageReader:
    """必要に応じて高品質JPEG化してPDF用のImageReaderを生成"""
    try:
        img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    except (UnidentifiedImageError, OSError) as e:
        raise ScryfallAPIError("画像データの読み込みに失敗しました") from e

    buf = io.BytesIO()
    if compress_jpeg:
        img.save(buf, format="JPEG", quality=92, optimize=True)
    else:
        img.save(buf, format="PNG")
    buf.seek(0)
    return ImageReader(buf)


def load_preview_font(font_size_px: int) -> ImageFont.ImageFont:
    """OS環境に応じて太字サンセリフ系フォントを読み込む"""
    reportlab_vera_bold = os.path.join(
        os.path.dirname(reportlab.__file__), "fonts", "VeraBd.ttf"
    )
    candidates = [
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        reportlab_vera_bold,
        "arialbd.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/Library/Fonts/Arial Bold.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, font_size_px)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=font_size_px)
    except TypeError:
        return ImageFont.load_default()


def render_watermark_preview(
    raw_bytes: bytes,
    add_watermark: bool,
    position: str,
    alpha: float,
    compress_jpeg: bool,
) -> Image.Image:
    """PDF出力に近いサイズ比率・位置・透明度で1枚分のプレビュー画像を生成"""
    try:
        img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    except (UnidentifiedImageError, OSError) as e:
        raise ScryfallAPIError("プレビュー画像の読み込みに失敗しました") from e

    if compress_jpeg:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92, optimize=True)
        buf.seek(0)
        img = Image.open(buf).convert("RGB")

    if not add_watermark:
        return img

    base = img.convert("RGBA")
    w, h = base.size
    px_per_pt = w / CARD_W

    params = get_watermark_params(position)
    font_size_px = max(8, int(round(params["font_size_pt"] * px_per_pt)))
    stroke_w = max(1, int(round(0.4 * px_per_pt)))
    angle = params["angle"]
    cx = w / 2
    cy = h * (1.0 - params["rel_y_from_bottom"])

    text = "PROXY"
    font = load_preview_font(font_size_px)

    temp_draw = ImageDraw.Draw(Image.new("L", (1, 1), 0))
    bbox = temp_draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    pad = stroke_w * 2 + 12
    cw = tw + pad * 2
    ch = th + pad * 2
    draw_x = cw / 2 - (bbox[0] + bbox[2]) / 2
    draw_y = ch / 2 - (bbox[1] + bbox[3]) / 2

    fill_mask = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(fill_mask).text((draw_x, draw_y), text, font=font, fill=255)

    stroke_mask = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(stroke_mask).text(
        (draw_x, draw_y),
        text,
        font=font,
        fill=255,
        stroke_width=stroke_w,
        stroke_fill=255,
    )

    halo_mask = ImageChops.subtract(stroke_mask, fill_mask)
    stroke_alpha_ratio = min(alpha * 1.2, 1.0)

    fill_layer = Image.new("RGBA", (cw, ch), (255, 255, 255, 0))
    fill_layer.putalpha(fill_mask.point(lambda p: int(round(p * alpha))))

    stroke_layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    stroke_layer.putalpha(halo_mask.point(lambda p: int(round(p * stroke_alpha_ratio))))

    txt_layer = Image.alpha_composite(stroke_layer, fill_layer)
    if angle:
        txt_layer = txt_layer.rotate(
            angle, expand=True, resample=Image.Resampling.BICUBIC
        )

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    paste_x = int(round(cx - txt_layer.width / 2))
    paste_y = int(round(cy - txt_layer.height / 2))
    overlay.paste(txt_layer, (paste_x, paste_y))

    return Image.alpha_composite(base, overlay).convert("RGB")


def draw_proxy_watermark(
    c: canvas.Canvas,
    x: float,
    y: float,
    position: str,
    alpha: float,
):
    """カード上にうっすら 'PROXY' の透かしを描画"""
    c.saveState()
    font_name = "Helvetica-Bold"
    text = "PROXY"

    params = get_watermark_params(position)
    cx = x + CARD_W / 2
    cy = y + CARD_H * params["rel_y_from_bottom"]
    font_size = params["font_size_pt"]
    angle = params["angle"]

    c.translate(cx, cy)
    if angle:
        c.rotate(angle)

    c.setFillColorRGB(1, 1, 1)
    c.setStrokeColorRGB(0, 0, 0)
    c.setFillAlpha(alpha)
    c.setStrokeAlpha(min(alpha * 1.2, 1.0))
    c.setLineWidth(0.8)

    text_w = c.stringWidth(text, font_name, font_size)
    tx = c.beginText(-text_w / 2, -font_size * 0.35)
    tx.setFont(font_name, font_size)
    tx.setTextRenderMode(2)
    tx.textOut(text)
    c.drawText(tx)
    c.restoreState()


def draw_crop_marks(c: canvas.Canvas):
    """切り取りガイド線（外側の余白のみ）"""
    c.setStrokeColorRGB(0.6, 0.6, 0.6)
    c.setLineWidth(0.3)
    mark_len = 5 * mm

    for col in range(4):
        x = MARGIN_X + col * CARD_W
        c.line(x, MARGIN_Y - mark_len, x, MARGIN_Y)
        c.line(x, MARGIN_Y + 3 * CARD_H, x, MARGIN_Y + 3 * CARD_H + mark_len)

    for row in range(4):
        y = MARGIN_Y + row * CARD_H
        c.line(MARGIN_X - mark_len, y, MARGIN_X, y)
        c.line(MARGIN_X + 3 * CARD_W, y, MARGIN_X + 3 * CARD_W + mark_len, y)


def generate_pdf(
    image_list: list[ImageReader],
    draw_marks: bool,
    add_watermark: bool,
    watermark_pos: str,
    watermark_alpha: float,
) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)

    for idx, img_reader in enumerate(image_list):
        pos = idx % 9
        if idx > 0 and pos == 0:
            if draw_marks:
                draw_crop_marks(c)
            c.showPage()

        col = pos % 3
        row = 2 - (pos // 3)
        x = MARGIN_X + col * CARD_W
        y = MARGIN_Y + row * CARD_H
        c.drawImage(img_reader, x, y, width=CARD_W, height=CARD_H)

        if add_watermark:
            draw_proxy_watermark(c, x, y, watermark_pos, watermark_alpha)

    if draw_marks and image_list:
        draw_crop_marks(c)

    c.save()
    return buf.getvalue()


# --- Session State 初期化 ---
st.session_state.setdefault("selected_prints", {})
st.session_state.setdefault("preview_card", None)
st.session_state.setdefault("gallery_target_name", "")
st.session_state.setdefault("add_watermark", True)
st.session_state.setdefault("watermark_pos", "アート枠（テキスト回避）")
st.session_state.setdefault("watermark_alpha", 0.25)

selected_prints: dict[str, dict] = st.session_state["selected_prints"]


# --- Streamlit UI ---
st.title("MTG 練習用プロキシPDF作成")

deck_text = st.text_area(
    "デッキリストを入力（英語・日本語 / `(SET) 番号` / `SB:` 形式に対応）",
    height=220,
    placeholder="4 Primeval Titan\n2 Amulet of Vigor (WWK) 121\n2 精力の護符\nSB: 2 Dismember\n2 森",
)

col1, col2 = st.columns(2)
with col1:
    exclude_basics = st.checkbox("基本土地を除外する", value=True)
    include_back = st.checkbox("両面カードの裏面も印刷", value=True)
with col2:
    draw_marks = st.checkbox("切り取りガイド線を入れる", value=True)
    compress_jpeg = st.checkbox("軽量化（コンビニ印刷推奨）", value=True)

prefer_ja_over_highres = st.checkbox(
    "日本語版を優先する（通常版の中で日本語版→高画質の順に選択。OFFにすると日本語が低画質な場合のみ英語高画質へ切替）",
    value=True,
)

parsed_deck, _ = parse_decklist(deck_text, exclude_basics)
unique_card_names: list[str] = []
seen_keys: set[str] = set()
for _, name, _, _ in parsed_deck:
    key = name.lower()
    if key not in seen_keys:
        seen_keys.add(key)
        unique_card_names.append(name)

# --- 再録・絵違い選択セクション ---
st.divider()
st.subheader("再録・絵違いの選択（任意）")
st.caption(
    "未指定のカードは通常版かつ日本語版・高画質を優先して自動選択します。"
    "リストに `(SET) 番号` がある場合はそのプリントを使用します。"
)

g_col1, g_col2 = st.columns([2, 1], vertical_alignment="bottom")
with g_col1:
    if unique_card_names:
        gallery_input_name = st.selectbox(
            "絵柄を選ぶカード（デッキリストから選択）",
            options=unique_card_names,
            format_func=lambda n: (
                f"{n} ★ {selected_prints[n.lower()]['label']}"
                if n.lower() in selected_prints
                else n
            ),
        )
    else:
        gallery_input_name = st.text_input(
            "絵柄を選ぶカード（未入力時は Primeval Titan）",
            placeholder="Primeval Titan",
        )
with g_col2:
    fetch_prints_btn = st.button("絵柄候補を取得", use_container_width=True)

if fetch_prints_btn:
    target = normalize_card_name(gallery_input_name or "") or "Primeval Titan"
    st.session_state["gallery_target_name"] = target
    with st.spinner(f"再録・絵違いを取得中: {target}"):
        try:
            prints = fetch_all_prints(target)
            if not prints:
                st.error(f"カード名が見つかりませんでした（404等）: {target}")
        except (ScryfallAPIError, requests.RequestException) as e:
            st.error(f"絵柄一覧の取得に失敗しました（一時エラー/制限の可能性）: {e}")

active_gallery_name = st.session_state["gallery_target_name"]
if active_gallery_name:
    try:
        all_prints = fetch_all_prints(active_gallery_name)
    except (ScryfallAPIError, requests.RequestException) as e:
        all_prints = ()
        st.error(f"絵柄一覧の取得に失敗しました（一時エラー/制限の可能性）: {e}")

    if all_prints:
        active_key = active_gallery_name.lower()
        current_sel = selected_prints.get(active_key)
        auto_default = pick_default_print(all_prints, prefer_ja_over_highres)

        f_col1, f_col2, f_col3 = st.columns([2, 1.8, 1])
        with f_col1:
            lang_mode = st.radio(
                "表示言語",
                [
                    "各絵柄で重複整理（自動優先ルール準拠）",
                    "日本語版のみ",
                    "英語版も含めてすべて表示",
                ],
                horizontal=False,
            )
        with f_col2:
            print_filter_text = st.text_input(
                "絞り込み（スペース区切りAND検索）",
                placeholder="例: 通常版 高画質, SLD, 旧枠",
            )
            t_col1, t_col2 = st.columns(2)
            with t_col1:
                only_regular = st.checkbox("通常版のみ表示", value=False)
            with t_col2:
                only_highres = st.checkbox("高画質のみ表示", value=False)
        with f_col3:
            per_page = st.selectbox("表示件数", [12, 24, 48, "すべて"], index=0)

        filtered = filter_prints(
            all_prints,
            lang_mode,
            only_regular=only_regular,
            only_highres=only_highres,
            prefer_ja_over_highres=prefer_ja_over_highres,
        )
        if print_filter_text.strip():
            tokens = print_filter_text.strip().lower().split()
            filtered = [
                p for p in filtered if all(tok in p["search_blob"] for tok in tokens)
            ]

        header_col1, header_col2 = st.columns([3, 1], vertical_alignment="center")
        with header_col1:
            status_text = (
                f"手動指定: `{current_sel['label']}`"
                if current_sel
                else (
                    f"自動選択: `{auto_default['label']}`"
                    if auto_default
                    else "自動選択"
                )
            )
            st.markdown(f"**{active_gallery_name}** の候補: {len(filtered)} 件（{status_text}）")
        with header_col2:
            if current_sel and st.button(
                "自動選択に戻す", key=f"reset_{active_key}", use_container_width=True
            ):
                selected_prints.pop(active_key, None)
                st.rerun()

        if not filtered:
            st.info("条件に一致するプリントがありません。言語設定や絞り込み条件を変えてください。")
        else:
            if per_page == "すべて":
                page_prints = filtered
            else:
                total_pages = (len(filtered) + per_page - 1) // per_page
                page_num = 1
                if total_pages > 1:
                    page_num = st.number_input(
                        f"ページ（全 {total_pages} ページ）",
                        min_value=1,
                        max_value=total_pages,
                        value=1,
                        step=1,
                    )
                start = (page_num - 1) * per_page
                page_prints = filtered[start : start + per_page]

            cols_per_row = 4
            for row_start in range(0, len(page_prints), cols_per_row):
                row_cols = st.columns(cols_per_row)
                for offset, p in enumerate(page_prints[row_start : row_start + cols_per_row]):
                    with row_cols[offset]:
                        st.image(p["thumb_url"], use_container_width=True)
                        is_auto_pick = auto_default and auto_default["id"] == p["id"]
                        first_line = f"{p['label']} **[自動選択]**" if is_auto_pick else p["label"]
                        caption_lines = [first_line]
                        if p["tags"]:
                            caption_lines.append(" / ".join(p["tags"]))
                        if p["artist"]:
                            caption_lines.append(f"Art: {p['artist']}")
                        st.caption("  \n".join(caption_lines))

                        is_selected = current_sel and current_sel["id"] == p["id"]
                        btn_label = "✓ 選択中" if is_selected else "この絵柄を使う"
                        if st.button(
                            btn_label,
                            key=f"pick_{active_key}_{p['id']}",
                            type="primary" if is_selected else "secondary",
                            use_container_width=True,
                        ):
                            selected_prints[active_key] = {
                                **p,
                                "display_name": active_gallery_name,
                            }
                            try:
                                raw = download_image_bytes(p["png_urls"][0])
                                st.session_state["preview_card"] = {
                                    "name": active_gallery_name,
                                    "label": p["label"],
                                    "raw_bytes": raw,
                                }
                            except (ScryfallAPIError, requests.RequestException) as e:
                                st.warning(f"プレビュー画像の取得に失敗しました: {e}")
                            st.rerun()

if selected_prints:
    with st.expander(f"カスタム絵柄を指定中のカード（{len(selected_prints)} 種）", expanded=False):
        for k, info in list(selected_prints.items()):
            s_col1, s_col2 = st.columns([4, 1], vertical_alignment="center")
            with s_col1:
                tag_suffix = f"（{' / '.join(info['tags'])}）" if info["tags"] else ""
                st.write(f"**{info['display_name']}** → `{info['label']}` {tag_suffix}")
            with s_col2:
                if st.button("解除", key=f"remove_{k}", use_container_width=True):
                    selected_prints.pop(k, None)
                    st.rerun()
        if st.button("カスタム絵柄をすべて解除"):
            selected_prints.clear()
            st.rerun()

# --- 透かし設定・プレビューセクション（fragmentで部分再描画） ---
st.divider()
st.subheader("透かし設定・プレビュー")

default_preview_name = unique_card_names[0] if unique_card_names else "Primeval Titan"


@st.fragment
def render_watermark_section(
    default_name: str, prefer_ja: bool, use_jpeg: bool
) -> None:
    add_wm = st.checkbox("カードに 'PROXY' の透かしを入れる", key="add_watermark")
    if add_wm:
        w_col1, w_col2 = st.columns(2)
        with w_col1:
            wm_pos = st.radio(
                "透かしの位置",
                ["アート枠（テキスト回避）", "カード中央（斜め）"],
                horizontal=True,
                key="watermark_pos",
            )
        with w_col2:
            wm_alpha = st.slider(
                "透かしの濃さ（透明度）",
                min_value=0.10,
                max_value=0.60,
                step=0.05,
                key="watermark_alpha",
            )
    else:
        wm_pos = st.session_state["watermark_pos"]
        wm_alpha = st.session_state["watermark_alpha"]

    p_col1, p_col2 = st.columns([2, 1], vertical_alignment="bottom")
    with p_col1:
        preview_card_input = st.text_input(
            "プレビュー対象カード（空欄ならリスト先頭 / 未入力時は Primeval Titan）",
            placeholder=default_name,
            key="preview_card_input",
        )
    with p_col2:
        load_preview_btn = st.button("1枚プレビューを取得", use_container_width=True)

    target_preview_name = normalize_card_name(preview_card_input) or default_name

    if load_preview_btn:
        with st.spinner(f"プレビュー画像を取得中: {target_preview_name}"):
            try:
                custom = st.session_state["selected_prints"].get(
                    target_preview_name.lower()
                )
                if custom:
                    chosen_print = custom
                else:
                    chosen_print = pick_default_print(
                        fetch_all_prints(target_preview_name), prefer_ja
                    )

                if not chosen_print:
                    st.session_state["preview_card"] = None
                    st.error(f"プレビュー用カードが見つかりませんでした: {target_preview_name}")
                else:
                    raw_bytes = download_image_bytes(chosen_print["png_urls"][0])
                    st.session_state["preview_card"] = {
                        "name": target_preview_name,
                        "label": chosen_print["label"],
                        "raw_bytes": raw_bytes,
                    }
            except (ScryfallAPIError, requests.RequestException) as e:
                st.error(f"画像の取得に失敗しました: {e}")

    preview_card = st.session_state.get("preview_card")
    if preview_card:
        try:
            preview_img = render_watermark_preview(
                preview_card["raw_bytes"],
                add_watermark=add_wm,
                position=wm_pos,
                alpha=wm_alpha,
                compress_jpeg=use_jpeg,
            )
            state_label = (
                f"{wm_pos} / 濃さ {wm_alpha:.2f}" if add_wm else "透かしなし"
            )
            st.image(
                preview_img,
                caption=f"プレビュー: {preview_card['name']} {preview_card.get('label', '')}（{state_label}）",
                width=320,
            )
            st.caption(
                "※プレビューはPillow描画のため、PDF側（ReportLabのHelvetica-Boldベクター描画）とフォント形状・輪郭の細部がわずかに異なる場合があります。"
            )
        except ScryfallAPIError as e:
            st.error(str(e))


render_watermark_section(default_preview_name, prefer_ja_over_highres, compress_jpeg)

# --- PDF生成 ---
st.divider()
btn_col1, btn_col2 = st.columns([2, 1])
with btn_col1:
    generate_btn = st.button("PDFを生成", type="primary", use_container_width=True)
with btn_col2:
    if st.button("取得キャッシュをクリア", use_container_width=True):
        st.cache_data.clear()
        st.success("取得キャッシュをクリアしました。")

if generate_btn:
    parsed, skipped_basics = parse_decklist(deck_text, exclude_basics)
    if not parsed:
        st.warning("印刷対象のカードが見つかりませんでした。")
    else:
        progress = st.progress(0)
        status = st.empty()
        pdf_images = []
        not_found: list[str] = []
        api_errors: list[str] = []
        fallback_en_for_highres: list[str] = []
        lowres_cards: list[str] = []
        non_regular_cards: list[str] = []
        reader_cache: dict[tuple[str, ...], list[ImageReader]] = {}

        # 英語カードは /cards/collection で事前に一括解決（APIリクエスト数削減）
        batch_oracles: dict[str, tuple[str | None, dict]] = {}
        en_names_to_batch = [
            name
            for _, name, set_code, collector_number in parsed
            if name.lower() not in selected_prints
            and not (set_code and collector_number)
            and not is_japanese_text(name)
        ]
        if en_names_to_batch:
            status.text("英語カード情報を一括取得中...")
            try:
                batch_oracles = batch_resolve_english_oracles(en_names_to_batch)
            except (ScryfallAPIError, requests.RequestException) as e:
                st.warning(f"一括取得に失敗したため個別取得に切り替えます: {e}")

        for i, (count, name, set_code, collector_number) in enumerate(parsed):
            status.text(f"取得中 ({i + 1}/{len(parsed)}): {name}")
            try:
                custom = selected_prints.get(name.lower())
                chosen_print = None
                all_prints_for_card: tuple[dict, ...] = ()

                if custom:
                    chosen_print = custom
                elif set_code and collector_number:
                    chosen_print = pick_print_by_set_number(
                        set_code, collector_number, prefer_ja_over_highres
                    )

                if not chosen_print:
                    batch_hit = batch_oracles.get(name.lower())
                    if batch_hit:
                        oid, base_card = batch_hit
                        if oid:
                            all_prints_for_card = fetch_prints_by_oracle_id(oid)
                        if not all_prints_for_card:
                            single = normalize_print_info(base_card)
                            all_prints_for_card = (single,) if single else ()
                    else:
                        all_prints_for_card = fetch_all_prints(name)

                    chosen_print = pick_default_print(
                        all_prints_for_card, prefer_ja_over_highres
                    )

                if not chosen_print:
                    append_unique(not_found, name)
                else:
                    if not chosen_print["is_highres"]:
                        append_unique(lowres_cards, f"{name} → {chosen_print['label']}")

                    if all_prints_for_card:
                        has_ja_standard = any(
                            p["is_usable"]
                            and p["is_standard_treatment"]
                            and p["lang"] == "ja"
                            for p in all_prints_for_card
                        )
                        if (
                            not prefer_ja_over_highres
                            and chosen_print["lang"] != "ja"
                            and has_ja_standard
                            and chosen_print["is_highres"]
                        ):
                            append_unique(
                                fallback_en_for_highres,
                                f"{name} → {chosen_print['label']}",
                            )

                        if not chosen_print["is_standard_treatment"]:
                            append_unique(
                                non_regular_cards,
                                f"{name} → {chosen_print['label']}",
                            )

                    urls = (
                        chosen_print["png_urls"]
                        if include_back
                        else chosen_print["png_urls"][:1]
                    )
                    if urls not in reader_cache:
                        reader_cache[urls] = [
                            build_image_reader(download_image_bytes(u), compress_jpeg)
                            for u in urls
                        ]
                    for _ in range(count):
                        pdf_images.extend(reader_cache[urls])
            except (ScryfallAPIError, requests.RequestException) as e:
                append_unique(api_errors, f"{name}（{e}）")

            progress.progress((i + 1) / len(parsed))

        if api_errors:
            st.error(
                "通信エラー・レート制限で取得できなかったカード（数秒おいて再度「PDFを生成」を押すと、成功済みカードはキャッシュのまま失敗分だけ再取得します）:\n- "
                + "\n- ".join(api_errors)
            )
        if not_found:
            st.error(
                "カード名が見つからなかったカード（表記・スペース・スペルを確認してください）: "
                + ", ".join(not_found)
            )

        if not pdf_images:
            status.empty()
            st.warning("PDFに出力できるカード画像が1枚も取得できませんでした。")
        else:
            status.text("PDFを生成中...")
            pdf_bytes = generate_pdf(
                pdf_images,
                draw_marks=draw_marks,
                add_watermark=st.session_state["add_watermark"],
                watermark_pos=st.session_state["watermark_pos"],
                watermark_alpha=st.session_state["watermark_alpha"],
            )
            status.empty()
            size_mb = len(pdf_bytes) / (1024 * 1024)
            pages = (len(pdf_images) + 8) // 9

            if fallback_en_for_highres:
                st.info(
                    "高画質優先のため英語版を選択したカード（日本語通常版が低画質等）:\n- "
                    + "\n- ".join(fallback_en_for_highres)
                )
            if lowres_cards:
                st.warning(
                    "高画質版が見つからず低解像度画像を使用したカード:\n- "
                    + "\n- ".join(lowres_cards)
                )
            if non_regular_cards:
                st.info(
                    "通常版が見つからず特殊仕様/特殊セットを使用したカード:\n- "
                    + "\n- ".join(non_regular_cards)
                )

            msg = f"完了！ 全 {len(pdf_images)} 枚 / {pages} ページ（{size_mb:.2f} MB）"
            if skipped_basics > 0:
                msg += f" ※基本土地 {skipped_basics} 枚を除外"
            st.success(msg)

            st.download_button(
                "PDFをダウンロード",
                data=pdf_bytes,
                file_name="mtg_proxies.pdf",
                mime="application/pdf",
            )
