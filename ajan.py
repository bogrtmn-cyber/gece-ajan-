import datetime
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.message import EmailMessage

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
REQUEST_TIMEOUT = 30
GEMINI_TIMEOUT = 180
MAX_ITEMS_TOTAL = 60
MAX_SUMMARY_LEN = 200
MAX_CONTENT_LEN = 1500
TR_TZ = datetime.timezone(datetime.timedelta(hours=3))


class ResmiGazeteParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_item = False
        self.item_depth = 0
        self.in_link = False
        self.current_href = ""
        self.current_text = []
        self.items = []

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        cls = attrs_dict.get("class", "")
        if tag == "div" and "fihrist-item" in cls.split():
            self.in_item = True
            self.item_depth = 1
        elif self.in_item and tag == "div":
            self.item_depth += 1

        if self.in_item and tag == "a" and not self.in_link:
            href = attrs_dict.get("href", "").strip()
            if href:
                self.in_link = True
                self.current_href = href
                self.current_text = []

    def handle_data(self, data):
        if self.in_link:
            self.current_text.append(data)

    def handle_endtag(self, tag):
        if self.in_link and tag == "a":
            raw_title = "".join(self.current_text)
            title = re.sub(r"\s+", " ", raw_title).strip()
            title = re.sub(r"^[–—\-•\s]+", "", title).strip()
            if title and self.current_href:
                link = self.current_href
                if not link.startswith(("http://", "https://")):
                    link = urllib.parse.urljoin("https://www.resmigazete.gov.tr", link)
                self.items.append((title, link))
            self.in_link = False
            self.current_href = ""
            self.current_text = []

        if self.in_item and tag == "div":
            self.item_depth -= 1
            if self.item_depth <= 0:
                self.in_item = False
                self.item_depth = 0


class PlainTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip_depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "head"):
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "head") and self.skip_depth > 0:
            self.skip_depth -= 1

    def handle_data(self, data):
        if self.skip_depth == 0:
            text = data.strip()
            if text:
                self.parts.append(text)

    def get_text(self):
        joined = " ".join(self.parts)
        return re.sub(r"\s+", " ", html.unescape(joined)).strip()


def log(msg):
    print(msg, flush=True)


def http_get_bytes(url, headers=None, timeout=REQUEST_TIMEOUT, retries=2):
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    last_err = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(2)
    raise last_err


def decode_bytes(data, force_win1254=False):
    if force_win1254:
        return data.decode("windows-1254", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("windows-1254", errors="replace")


def strip_html_tags(text):
    if not text:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", text)
    cleaned = re.sub(r"\s+", " ", html.unescape(cleaned)).strip()
    return cleaned


def truncate_text(text, max_len):
    text = (text or "").strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 3].rstrip() + "..."


def read_lines_file(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def parse_rss_items(xml_bytes, source_name, limit):
    text = decode_bytes(xml_bytes)
    text = text.lstrip("\ufeff")
    root = ET.fromstring(text)
    items = []

    def local_name(tag):
        return tag.split("}", 1)[-1].lower()

    entries = [el for el in root.iter() if local_name(el.tag) in ("item", "entry")]
    for entry in entries[:limit]:
        title = ""
        link = ""
        pub_date = ""
        desc = ""
        for child in entry:
            name = local_name(child.tag)
            if name == "title" and not title:
                title = (child.text or "").strip()
            elif name == "link" and not link:
                href = child.attrib.get("href", "").strip()
                link = href if href else (child.text or "").strip()
            elif name in ("pubdate", "published", "updated") and not pub_date:
                pub_date = (child.text or "").strip()
            elif name in ("description", "summary", "content") and not desc:
                desc = (child.text or "").strip()
        title = strip_html_tags(title)
        desc = truncate_text(strip_html_tags(desc), MAX_SUMMARY_LEN)
        if title and link:
            items.append(
                {
                    "title": title,
                    "link": link.strip(),
                    "date": pub_date,
                    "source": source_name,
                    "description": desc,
                }
            )
    return items


def fetch_resmi_gazete(today_str):
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={today_str}"
    raw = http_get_bytes(url)
    page_html = decode_bytes(raw)
    parser = ResmiGazeteParser()
    parser.feed(page_html)
    results = []
    for title, link in parser.items:
        results.append(
            {
                "title": title,
                "link": link,
                "date": today_str,
                "source": "Resmî Gazete",
                "description": "",
            }
        )
    return results


def fetch_previous_issue_links(repo, token):
    if not repo:
        return set()
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw = http_get_bytes(url, headers=headers)
    issues = json.loads(decode_bytes(raw))
    seen = set()
    url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
    for issue in issues:
        body = issue.get("body") or ""
        for match in url_pattern.findall(body):
            seen.add(match.rstrip(".,;:"))
    return seen


def call_gemini_single(prompt, api_key, model_name):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=GEMINI_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini boş yanıt döndürdü (model={model_name}).")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    if not text.strip():
        raise RuntimeError(f"Gemini metin üretmedi (model={model_name}).")
    return text.strip()


def call_gemini(prompt, api_key, primary_model, fallback_model):
    last_err = None
    for attempt in range(3):
        try:
            text = call_gemini_single(prompt, api_key, primary_model)
            return text, primary_model, None
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:300]
            last_err = f"HTTP {e.code} ({primary_model}): {body}"
            log(f"Gemini hatası (deneme {attempt + 1}/3): {last_err}")
            if attempt < 2:
                time.sleep(20)
        except Exception as e:
            last_err = f"{type(e).__name__} ({primary_model}): {e}"
            log(f"Gemini hatası (deneme {attempt + 1}/3): {last_err}")
            if attempt < 2:
                time.sleep(20)

    if fallback_model and fallback_model != primary_model:
        log(f"Yedek model deneniyor: {fallback_model}...")
        try:
            text = call_gemini_single(prompt, api_key, fallback_model)
            return text, fallback_model, f"Birincil model başarısız ({last_err}); yedek model kullanıldı."
        except Exception as e:
            last_err = f"{last_err} | Yedek ({fallback_model}): {e}"

    return None, None, last_err


def extract_json_array(text):
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return None
    snippet = text[start : end + 1]
    try:
        parsed = json.loads(snippet)
        return parsed if isinstance(parsed, list) else None
    except json.JSONDecodeError:
        return None


def fetch_article_text(url):
    force_win1254 = "resmigazete.gov.tr/eskiler/" in url.lower()
    raw = http_get_bytes(url, timeout=REQUEST_TIMEOUT, retries=2)
    page_html = decode_bytes(raw, force_win1254=force_win1254)
    extractor = PlainTextExtractor()
    extractor.feed(page_html)
    plain = extractor.get_text()
    return truncate_text(plain, MAX_CONTENT_LEN)


def simple_markdown_to_html(md_text):
    lines = md_text.splitlines()
    html_lines = []
    for line in lines:
        escaped = html.escape(line)
        escaped = re.sub(
            r"\[([^\]]+)\]\((https?://[^\)]+)\)",
            r'<a href="\2" target="_blank">\1</a>',
            escaped,
        )
        escaped = re.sub(r"\*([^\*]+)\*", r"<strong>\1</strong>", escaped)
        if escaped.startswith("### "):
            html_lines.append(f"<h3>{escaped[4:]}</h3>")
        elif escaped.startswith("## "):
            html_lines.append(f"<h2>{escaped[3:]}</h2>")
        elif escaped.startswith("# "):
            html_lines.append(f"<h1>{escaped[2:]}</h1>")
        elif escaped.startswith("- "):
            html_lines.append(f"<p style='margin:6px 0;'>• {escaped[2:]}</p>")
        elif escaped.strip() == "":
            html_lines.append("<br>")
        else:
            html_lines.append(f"<p style='margin:6px 0;'>{escaped}</p>")
    return "\n".join(html_lines)


def send_gmail(subject, body_md, issue_url):
    gmail_address = os.environ.get("GMAIL_ADDRESS", "").strip()
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not gmail_address or not gmail_password:
        log("Gmail bilgileri eksik; e-posta atlandı.")
        return

    full_text = f"{body_md}\n\nIssue bağlantısı: {issue_url}" if issue_url else body_md
    body_html = simple_markdown_to_html(body_md)
    if issue_url:
        body_html += f'<hr><p><a href="{html.escape(issue_url)}">GitHub Issue bağlantısını aç</a></p>'

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_address
    msg["To"] = gmail_address
    msg.set_content(full_text)
    msg.add_alternative(f"<html><body>{body_html}</body></html>", subtype="html")

    try:
        log("E-posta gönderiliyor...")
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(gmail_address, gmail_password)
            server.send_message(msg)
        log("E-posta gönderildi.")
    except Exception as e:
        log(f"E-posta gönderilemedi: {e}")


def create_github_issue(repo, token, owner, title, body):
    if not repo or not token:
        log("GITHUB_REPOSITORY veya GITHUB_TOKEN eksik; issue açılamadı.")
        return ""
    url = f"https://api.github.com/repos/{repo}/issues"
    payload_dict = {"title": title, "body": body}
    if owner:
        payload_dict["assignees"] = [owner]
    payload = json.dumps(payload_dict).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("html_url", "")


def format_source_status(status_lines):
    lines = ["## Kaynak durumu"]
    for line in status_lines:
        lines.append(f"- {line}")
    return "\n".join(lines)


def main():
    now_tr = datetime.datetime.now(TR_TZ)
    today_iso = now_tr.strftime("%Y-%m-%d")
    today_tr = now_tr.strftime("%d.%m.%Y")
    issue_title = f"Günlük bülten - {today_tr}"

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip()
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip()

    log("İlgi alanları okunuyor...")
    interests = read_lines_file("ilgi_alanlari.txt")
    log(f"{len(interests)} ilgi alanı yüklendi.")

    all_items = []
    status_lines = []

    log("Resmî Gazete okunuyor...")
    try:
        rg_items = fetch_resmi_gazete(today_iso)
        all_items.extend(rg_items)
        status_lines.append(f"Resmî Gazete ({today_iso}): {len(rg_items)} madde")
        log(f"{len(rg_items)} madde alındı (Resmî Gazete).")
    except Exception as e:
        status_lines.append(f"Resmî Gazete ({today_iso}): Hata - {e}")
        log(f"Resmî Gazete hatası: {e}")

    log("OGM duyuruları okunuyor...")
    try:
        ogm_raw = http_get_bytes("https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml")
        ogm_items = parse_rss_items(ogm_raw, "OGM", 15)
        all_items.extend(ogm_items)
        status_lines.append(f"OGM RSS: {len(ogm_items)} madde")
        log(f"{len(ogm_items)} madde alındı (OGM).")
    except Exception as e:
        status_lines.append(f"OGM RSS: Hata - {e}")
        log(f"OGM RSS hatası: {e}")

    for interest in interests:
        log(f"Google Haberler aranıyor: {interest}...")
        try:
            q = urllib.parse.quote(interest)
            url = f"https://news.google.com/rss/search?q={q}+when:1d&hl=tr&gl=TR&ceid=TR:tr"
            gn_raw = http_get_bytes(url)
            gn_items = parse_rss_items(gn_raw, "Google Haberler", 5)
            all_items.extend(gn_items)
            status_lines.append(f"Google Haberler ({interest}): {len(gn_items)} madde")
            log(f"{len(gn_items)} madde alındı ({interest}).")
        except Exception as e:
            status_lines.append(f"Google Haberler ({interest}): Hata - {e}")
            log(f"Google Haberler hatası ({interest}): {e}")

    extra_sources = read_lines_file("kaynaklar.txt")
    for rss_url in extra_sources:
        source_label = urllib.parse.urlparse(rss_url).netloc or rss_url
        log(f"Ek RSS okunuyor: {source_label}...")
        try:
            rss_raw = http_get_bytes(rss_url)
            rss_items = parse_rss_items(rss_raw, source_label, 10)
            all_items.extend(rss_items)
            status_lines.append(f"RSS ({source_label}): {len(rss_items)} madde")
            log(f"{len(rss_items)} madde alındı ({source_label}).")
        except Exception as e:
            status_lines.append(f"RSS ({source_label}): Hata - {e}")
            log(f"Ek RSS hatası ({source_label}): {e}")

    log("Önceki bülten bağlantıları kontrol ediliyor...")
    seen_links = set()
    try:
        seen_links = fetch_previous_issue_links(repo, token)
        log(f"Son 7 issue'dan {len(seen_links)} bağlantı yüklendi.")
    except Exception as e:
        status_lines.append(f"Önceki issue kontrolü: Hata - {e}")
        log(f"Önceki issue kontrolü hatası: {e}")

    unique_items = []
    current_links = set()
    for item in all_items:
        link = item["link"].rstrip(".,;:")
        if link in seen_links or link in current_links:
            continue
        current_links.add(link)
        unique_items.append(item)
        if len(unique_items) >= MAX_ITEMS_TOTAL:
            break

    log(f"Tekilleştirme sonrası toplam {len(unique_items)} madde kaldı.")

    if not unique_items or not interests:
        body = (
            "Bugün yeni bir şey yok.\n\n"
            + format_source_status(status_lines)
        )
        issue_url = create_github_issue(repo, token, owner, issue_title, body)
        send_gmail(issue_title, body, issue_url)
        log("İşlem tamamlandı (yeni madde yok).")
        return

    if not gemini_key:
        err_msg = "GEMINI_API_KEY tanımlı değil."
        log(err_msg)
        plain_list = "\n".join(f"- [{it['title']}]({it['link']}) [{it['source']}]" for it in unique_items[:20])
        body = f"# Gemini'ye ulaşılamadı\n\nHata: {err_msg}\n\n## Toplanan başlıklar (en fazla 20)\n{plain_list}\n\n{format_source_status(status_lines)}"
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", body)
        send_gmail("Gemini'ye ulaşılamadı", body, issue_url)
        return

    item_lines = []
    for idx, it in enumerate(unique_items, start=1):
        desc_part = f" | Açıklama: {it['description']}" if it["description"] else ""
        item_lines.append(f"{idx}. [{it['source']}] ({it['date']}) {it['title']}{desc_part}")

    selection_prompt = (
        "Sen bir günlük bülten editörüsün. Aşağıdaki ilgi alanları için verilen listeden en ilgili maddeleri seç.\n"
        "Kurallar:\n"
        "- Her ilgi alanı için en fazla 3 madde seç.\n"
        "- Tüm ilgi alanları genelinde toplamda en fazla 10 madde seç.\n"
        "- Listede olmayan numara veya madde uydurma.\n"
        "- Yalnızca aşağıdaki JSON biçiminde yanıt ver, başka hiçbir açıklama ekleme:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        "İlgi alanları:\n"
        + "\n".join(f"- {i}" for i in interests)
        + "\n\nMadde listesi:\n"
        + "\n".join(item_lines)
    )

    log(f"Gemini seçim yapıyor ({primary_model})...")
    sel_text, sel_model, sel_warn = call_gemini(selection_prompt, gemini_key, primary_model, fallback_model)
    selection_data = extract_json_array(sel_text) if sel_text else None

    if sel_text is None or selection_data is None:
        reason = sel_warn or "Gemini'den geçerli JSON alınamadı."
        log(f"Seçim başarısız: {reason}")
        plain_list = "\n".join(f"- [{it['title']}]({it['link']}) [{it['source']}]" for it in unique_items[:20])
        body = (
            f"# Gemini'ye ulaşılamadı\n\n"
            f"Hata: {reason}\n\n"
            f"## Toplanan başlıklar (en fazla 20)\n{plain_list}\n\n"
            f"{format_source_status(status_lines)}"
        )
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", body)
        send_gmail("Gemini'ye ulaşılamadı", body, issue_url)
        return

    log("Seçim tamamlandı, 5 saniye bekleniyor...")
    time.sleep(5)

    selected_indices = []
    grouped_selection = []
    total_selected = 0
    for group in selection_data:
        if not isinstance(group, dict):
            continue
        interest_name = str(group.get("ilgi_alani", "")).strip()
        nums = group.get("maddeler") or []
        valid_nums = []
        for n in nums:
            if isinstance(n, int) and 1 <= n <= len(unique_items) and total_selected < 10:
                valid_nums.append(n)
                total_selected += 1
                if n not in selected_indices:
                    selected_indices.append(n)
        if interest_name:
            grouped_selection.append({"ilgi_alani": interest_name, "maddeler": valid_nums})

    if not selected_indices:
        status_lines.append(f"Gemini seçim modeli: {sel_model}" + (f" ({sel_warn})" if sel_warn else ""))
        body = (
            "Seçilen madde bulunamadı. Bugün yeni bir şey yok.\n\n"
            + format_source_status(status_lines)
        )
        issue_url = create_github_issue(repo, token, owner, issue_title, body)
        send_gmail(issue_title, body, issue_url)
        log("İşlem tamamlandı (seçilen madde yok).")
        return

    log(f"{len(selected_indices)} seçilen maddenin içeriği getiriliyor...")
    articles_content = {}
    for n in selected_indices:
        it = unique_items[n - 1]
        try:
            content = fetch_article_text(it["link"])
            articles_content[n] = content if content else it["description"]
        except Exception as e:
            log(f"İçerik alınamadı ({it['link']}): {e}")
            articles_content[n] = it["description"]

    payload_for_summary = []
    for group in grouped_selection:
        entries = []
        for n in group["maddeler"]:
            it = unique_items[n - 1]
            entries.append(
                {
                    "baslik": it["title"],
                    "baglanti": it["link"],
                    "kaynak": it["source"],
                    "tarih": it["date"],
                    "metin": articles_content.get(n, ""),
                }
            )
        payload_for_summary.append({"ilgi_alani": group["ilgi_alani"], "maddeler": entries})

    summary_prompt = (
        "Aşağıdaki seçilmiş maddeleri kullanarak Türkçe bir günlük bülten (Markdown) yaz.\n"
        "Kurallar:\n"
        "- Her ilgi alanı bir ara başlık olsun (### İlgi Alanı).\n"
        "- Her madde tam şu biçimde yazılsın:\n"
        "  - *[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "    2-3 cümlelik Türkçe özet; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- İçeriği olmayan ilgi alanı için yalnızca \"Bugün yeni bir şey yok.\" yaz.\n"
        "- Yalnızca verilen metinlere dayan, kesinlikle bilgi uydurma.\n"
        "- Başlıkları ve bağlantıları aynen koru.\n"
        "- Yabancı dildeki haberleri Türkçe özetle.\n\n"
        "Veri:\n"
        + json.dumps(payload_for_summary, ensure_ascii=False, indent=2)
    )

    log(f"Gemini özet yazıyor ({primary_model})...")
    summary_text, sum_model, sum_warn = call_gemini(summary_prompt, gemini_key, primary_model, fallback_model)

    status_lines.append(f"Gemini seçim modeli: {sel_model}" + (f" ({sel_warn})" if sel_warn else ""))
    if summary_text is None:
        reason = sum_warn or "Özet çağrısı başarısız."
        status_lines.append(f"Gemini özet hatası: {reason}")
        plain_list = "\n".join(
            f"- [{unique_items[n - 1]['title']}]({unique_items[n - 1]['link']}) [{unique_items[n - 1]['source']}]"
            for n in selected_indices
        )
        body = (
            f"# Gemini'ye ulaşılamadı (özet aşaması)\n\n"
            f"Hata: {reason}\n\n"
            f"## Seçilen başlıklar\n{plain_list}\n\n"
            f"{format_source_status(status_lines)}"
        )
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", body)
        send_gmail("Gemini'ye ulaşılamadı", body, issue_url)
        return

    status_lines.append(f"Gemini özet modeli: {sum_model}" + (f" ({sum_warn})" if sum_warn else ""))
    final_body = f"{summary_text}\n\n{format_source_status(status_lines)}"

    log("GitHub Issue açılıyor...")
    issue_url = create_github_issue(repo, token, owner, issue_title, final_body)
    log(f"Issue açıldı: {issue_url}")

    send_gmail(issue_title, final_body, issue_url)
    log("Gece ajanı başarıyla tamamlandı.")


if __name__ == "__main__":
    main()
